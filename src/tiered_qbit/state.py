"""SQLite state store: what the service knows about each torrent and file.

The store is the source of truth across restarts: a file is admitted (given
SSD quota) by writing it here first, then setting its priority in qBit. After a
crash the service re-applies the priorities from here, so nothing is admitted
twice and nothing is forgotten.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any


class FileStatus(StrEnum):
    PENDING = "pending"        # waiting for SSD quota (priority 0)
    HELD = "held"              # oversize under hold policy (priority 0, never admitted)
    ACTIVE = "active"          # admitted: downloading on the SSD
    DOWNLOADED = "downloaded"  # complete on the SSD, waiting to move
    COPIED = "copied"          # verified copy on the RAID, SSD file still in place (batched swaps)
    MOVED = "moved"            # on the RAID (the SSD path is our symlink to it)
    SKIPPED = "skipped"        # set to "do not download" by the user/ARR before intake; left alone


class TorrentMode(StrEnum):
    INTAKE = "intake"    # seen, being taken over (stop, ATM off, prios 0, move to staging)
    TIERED = "tiered"    # staged on the SSD, files admitted by the scheduler
    DIRECT = "direct"    # left untiered: downloads straight to its original path
    FINALIZING = "finalizing"  # every file is on the RAID; pointing qBit at the RAID path
    DONE = "done"        # a plain qBit torrent on the RAID again; the service leaves it alone


# Allowed status changes. Same-status writes are always allowed (no-op).
_TRANSITIONS: dict[FileStatus, set[FileStatus]] = {
    FileStatus.PENDING: {FileStatus.ACTIVE, FileStatus.HELD},
    FileStatus.HELD: {FileStatus.PENDING, FileStatus.ACTIVE},
    FileStatus.ACTIVE: {FileStatus.PENDING, FileStatus.DOWNLOADED},
    FileStatus.DOWNLOADED: {FileStatus.MOVED, FileStatus.COPIED, FileStatus.ACTIVE},
    FileStatus.COPIED: {FileStatus.MOVED, FileStatus.DOWNLOADED, FileStatus.ACTIVE},
    FileStatus.MOVED: {FileStatus.ACTIVE},  # e.g. failed recheck forces a re-download
    FileStatus.SKIPPED: set(),
}


class InvalidTransition(ValueError):
    pass


@dataclass(frozen=True)
class TorrentRecord:
    hash: str
    name: str
    category: str
    original_save_path: str
    original_auto_tmm: bool
    target_save_path: str
    staging_path: str
    piece_size: int
    added_on: float          # qBit's added_on: FIFO order
    mode: TorrentMode
    added_at: float          # when this service first saw it
    updated_at: float
    finalize_phase: str = ""     # progress through finalize (see service.py)
    finalize_since: float = 0.0  # when the current phase started
    we_stopped: bool = False     # stopped by this service (intake, swap, finalize): ours to start again.
                                 # A torrent the user stopped is never started by the service.


@dataclass(frozen=True)
class FileRecord:
    torrent_hash: str
    file_index: int
    path: str
    size: int
    status: FileStatus
    admit_seq: int | None    # global admission order, set when first made active
    updated_at: float
    move_error: str = ""     # last failed move attempt, if any
    move_retry_at: float = 0.0  # do not try to move again before this time
    orig_priority: int = 1   # qBit priority before intake (restored at finalize)
    created_dst: bool = False  # the RAID copy was written by this service
    dst_hash: str = ""       # BLAKE2b of the RAID copy we wrote


SCHEMA_VERSION = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS torrents (
    hash               TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    category           TEXT NOT NULL DEFAULT '',
    original_save_path TEXT NOT NULL,
    original_auto_tmm  INTEGER NOT NULL DEFAULT 0,
    target_save_path   TEXT NOT NULL,
    staging_path       TEXT NOT NULL DEFAULT '',
    piece_size         INTEGER NOT NULL DEFAULT 0,
    added_on           REAL NOT NULL,
    mode               TEXT NOT NULL DEFAULT 'intake'
                       CHECK (mode IN ('intake','tiered','direct','finalizing','done')),
    added_at           REAL NOT NULL,
    updated_at         REAL NOT NULL,
    finalize_phase     TEXT NOT NULL DEFAULT '',
    finalize_since     REAL NOT NULL DEFAULT 0,
    we_stopped         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS files (
    torrent_hash TEXT    NOT NULL REFERENCES torrents(hash) ON DELETE CASCADE,
    file_index   INTEGER NOT NULL,
    path         TEXT    NOT NULL,
    size         INTEGER NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('pending','held','active','downloaded','copied','moved','skipped')),
    admit_seq    INTEGER,
    updated_at   REAL    NOT NULL,
    move_error   TEXT    NOT NULL DEFAULT '',
    move_retry_at REAL   NOT NULL DEFAULT 0,
    orig_priority INTEGER NOT NULL DEFAULT 1,
    created_dst  INTEGER NOT NULL DEFAULT 0,
    dst_hash     TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (torrent_hash, file_index)
);
CREATE INDEX IF NOT EXISTS files_by_status ON files(status);
CREATE UNIQUE INDEX IF NOT EXISTS files_by_admit_seq ON files(admit_seq) WHERE admit_seq IS NOT NULL;
"""


class AlreadyRunning(RuntimeError):
    pass


class StateStore:
    def __init__(self, path: str | Path, clock=time.time):
        self.path = str(path)
        self._clock = clock
        self._lock_fh = None
        if self.path != ":memory:":
            # One service per state db: two would copy the same files at the same time.
            import fcntl
            self._lock_fh = open(self.path + ".lock", "w")
            try:
                fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self._lock_fh.close()
                raise AlreadyRunning(f"another tiered-qbit is already using {self.path}") from None
        self._db = sqlite3.connect(self.path, isolation_level=None)  # autocommit; explicit txns below
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        row = None
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
            row = self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is not None and int(row["value"]) != SCHEMA_VERSION:
            raise RuntimeError(
                f"state db {self.path} has schema {row['value']}, this version needs {SCHEMA_VERSION}; "
                "delete it to start fresh (no migration yet)"
            )
        self._db.executescript(_SCHEMA)
        if row is None:
            self._db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                             (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self._db.close()
        if self._lock_fh is not None:
            self._lock_fh.close()  # releases the lock
            self._lock_fh = None

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    # --- torrents ---
    def upsert_torrent(
        self,
        torrent_hash: str,
        name: str,
        original_save_path: str,
        target_save_path: str,
        *,
        category: str = "",
        original_auto_tmm: bool = False,
        staging_path: str = "",
        piece_size: int = 0,
        added_on: float | None = None,
    ) -> TorrentRecord:
        """Insert a torrent, or update an existing one. The original_* fields, category
        and added_on are fixed the first time a torrent is seen."""
        now = self._clock()
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO torrents(hash, name, category, original_save_path, original_auto_tmm,
                                     target_save_path, staging_path, piece_size, added_on, added_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(hash) DO UPDATE SET
                    name = excluded.name,
                    target_save_path = excluded.target_save_path,
                    staging_path = CASE WHEN excluded.staging_path != '' THEN excluded.staging_path
                                        ELSE torrents.staging_path END,
                    piece_size = CASE WHEN excluded.piece_size > 0 THEN excluded.piece_size
                                      ELSE torrents.piece_size END,
                    updated_at = excluded.updated_at
                """,
                (torrent_hash, name, category, original_save_path, int(original_auto_tmm), target_save_path,
                 staging_path, piece_size, now if added_on is None else added_on, now, now),
            )
        rec = self.get_torrent(torrent_hash)
        assert rec is not None
        return rec

    def set_torrent_mode(self, torrent_hash: str, mode: TorrentMode) -> TorrentRecord:
        with self._tx() as db:
            cur = db.execute("UPDATE torrents SET mode = ?, updated_at = ? WHERE hash = ?",
                             (TorrentMode(mode).value, self._clock(), torrent_hash))
            if cur.rowcount == 0:
                raise KeyError(torrent_hash)
        rec = self.get_torrent(torrent_hash)
        assert rec is not None
        return rec

    def get_torrent(self, torrent_hash: str) -> TorrentRecord | None:
        row = self._db.execute("SELECT * FROM torrents WHERE hash = ?", (torrent_hash,)).fetchone()
        return _torrent(row) if row else None

    def list_torrents(self, mode: TorrentMode | None = None) -> list[TorrentRecord]:
        if mode is None:
            rows = self._db.execute("SELECT * FROM torrents ORDER BY added_on, hash")
        else:
            rows = self._db.execute("SELECT * FROM torrents WHERE mode = ? ORDER BY added_on, hash",
                                    (TorrentMode(mode).value,))
        return [_torrent(r) for r in rows]

    def remove_torrent(self, torrent_hash: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM torrents WHERE hash = ?", (torrent_hash,))

    # --- files ---
    def ensure_file(self, torrent_hash: str, file_index: int, path: str, size: int,
                    status: FileStatus = FileStatus.PENDING, orig_priority: int = 1) -> FileRecord:
        """Insert a file if new; an existing row keeps its status and original priority."""
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO files(torrent_hash, file_index, path, size, status, updated_at, orig_priority)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(torrent_hash, file_index) DO UPDATE SET path = excluded.path, size = excluded.size
                """,
                (torrent_hash, file_index, path, size, FileStatus(status).value, self._clock(), orig_priority),
            )
        rec = self.get_file(torrent_hash, file_index)
        assert rec is not None
        return rec

    def get_file(self, torrent_hash: str, file_index: int) -> FileRecord | None:
        row = self._db.execute(
            "SELECT * FROM files WHERE torrent_hash = ? AND file_index = ?", (torrent_hash, file_index)
        ).fetchone()
        return _file(row) if row else None

    def files_for(self, torrent_hash: str) -> list[FileRecord]:
        rows = self._db.execute("SELECT * FROM files WHERE torrent_hash = ? ORDER BY file_index", (torrent_hash,))
        return [_file(r) for r in rows]

    def files_with_status(self, status: FileStatus) -> list[FileRecord]:
        rows = self._db.execute(
            "SELECT * FROM files WHERE status = ? ORDER BY torrent_hash, file_index", (FileStatus(status).value,)
        )
        return [_file(r) for r in rows]

    def admitted_in_order(self) -> list[FileRecord]:
        rows = self._db.execute("SELECT * FROM files WHERE admit_seq IS NOT NULL ORDER BY admit_seq")
        return [_file(r) for r in rows]

    def set_file_status(self, torrent_hash: str, file_index: int, status: FileStatus) -> FileRecord:
        new = FileStatus(status)
        with self._tx() as db:
            row = db.execute(
                "SELECT status, admit_seq FROM files WHERE torrent_hash = ? AND file_index = ?",
                (torrent_hash, file_index),
            ).fetchone()
            if row is None:
                raise KeyError((torrent_hash, file_index))
            old = FileStatus(row["status"])
            if new != old and new not in _TRANSITIONS[old]:
                raise InvalidTransition(f"{torrent_hash}[{file_index}]: {old} -> {new} not allowed")
            seq = row["admit_seq"]
            if new is FileStatus.ACTIVE and seq is None:
                seq = db.execute("SELECT COALESCE(MAX(admit_seq), 0) + 1 FROM files").fetchone()[0]
            db.execute(
                "UPDATE files SET status = ?, admit_seq = ?, updated_at = ? WHERE torrent_hash = ? AND file_index = ?",
                (new.value, seq, self._clock(), torrent_hash, file_index),
            )
        rec = self.get_file(torrent_hash, file_index)
        assert rec is not None
        return rec

    def files_to_move(self, now: float) -> list[FileRecord]:
        """Downloaded files whose move may be tried now, in admission order."""
        rows = self._db.execute(
            "SELECT * FROM files WHERE status = 'downloaded' AND move_retry_at <= ? "
            "ORDER BY admit_seq, torrent_hash, file_index", (now,))
        return [_file(r) for r in rows]

    def set_move_error(self, torrent_hash: str, file_index: int, error: str, retry_at: float) -> None:
        with self._tx() as db:
            db.execute("UPDATE files SET move_error = ?, move_retry_at = ?, updated_at = ? "
                       "WHERE torrent_hash = ? AND file_index = ?",
                       (error, retry_at, self._clock(), torrent_hash, file_index))

    def clear_move_error(self, torrent_hash: str, file_index: int) -> None:
        self.set_move_error(torrent_hash, file_index, "", 0.0)

    def record_created(self, torrent_hash: str, file_index: int, dst_hash: str) -> None:
        """Remember that the RAID copy of this file was written by us (and its hash)."""
        with self._tx() as db:
            db.execute("UPDATE files SET created_dst = 1, dst_hash = ? WHERE torrent_hash = ? AND file_index = ?",
                       (dst_hash, torrent_hash, file_index))

    def set_finalize_phase(self, torrent_hash: str, phase: str) -> None:
        now = self._clock()
        with self._tx() as db:
            db.execute("UPDATE torrents SET finalize_phase = ?, finalize_since = ?, updated_at = ? WHERE hash = ?",
                       (phase, now, now, torrent_hash))

    def set_we_stopped(self, torrent_hash: str, value: bool) -> None:
        with self._tx() as db:
            db.execute("UPDATE torrents SET we_stopped = ?, updated_at = ? WHERE hash = ?",
                       (int(value), self._clock(), torrent_hash))

    def bytes_with_status(self, *statuses: FileStatus) -> int:
        if not statuses:
            return 0
        marks = ",".join("?" * len(statuses))
        row = self._db.execute(
            f"SELECT COALESCE(SUM(size), 0) AS total FROM files WHERE status IN ({marks})",
            [FileStatus(s).value for s in statuses],
        ).fetchone()
        return int(row["total"])


def _torrent(row: sqlite3.Row) -> TorrentRecord:
    d: dict[str, Any] = dict(row)
    d["mode"] = TorrentMode(d["mode"])
    d["original_auto_tmm"] = bool(d["original_auto_tmm"])
    d["we_stopped"] = bool(d["we_stopped"])
    return TorrentRecord(**d)


def _file(row: sqlite3.Row) -> FileRecord:
    d: dict[str, Any] = dict(row)
    d["status"] = FileStatus(d["status"])
    d["created_dst"] = bool(d["created_dst"])
    return FileRecord(**d)
