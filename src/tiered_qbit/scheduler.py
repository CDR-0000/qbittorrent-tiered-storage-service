"""SSD quota scheduler. Pure functions: no I/O, no qBit, no SQLite.

Accounting
----------
Committed SSD bytes = sizes of files that are on the SSD or being written to it
(status active, downloaded or copied) + a boundary margin per torrent.

Why a margin: pieces do not line up with file boundaries. When a piece straddles
a wanted file and a skipped (priority 0) file, libtorrent still downloads the
whole piece and keeps the skipped file's share of it in the torrent's part file
(".<infohash>.parts" in the save path). Each boundary between a skipped file and
a non-skipped one can therefore hold up to one piece of extra data, and that data
stays until the skipped file is admitted. So:

    margin(torrent) = piece_size * margin_pieces * boundaries(torrent)

where boundaries = adjacent file pairs (by index) with exactly one side skipped
(pending or held). A torrent with nothing admitted, or everything admitted, has 0.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .state import FileStatus

ON_SSD = frozenset({FileStatus.ACTIVE, FileStatus.DOWNLOADED, FileStatus.COPIED})
SKIPPED = frozenset({FileStatus.PENDING, FileStatus.HELD, FileStatus.SKIPPED})


@dataclass(frozen=True)
class FileView:
    index: int
    size: int
    status: FileStatus


@dataclass(frozen=True)
class TorrentView:
    hash: str
    added_on: float          # FIFO key (qBit's added_on); hash breaks ties
    piece_size: int
    files: Sequence[FileView]


@dataclass(frozen=True)
class Plan:
    admit: list[tuple[str, int]] = field(default_factory=list)  # (hash, file index), in admission order
    committed_before: int = 0
    committed_after: int = 0
    blocked_by: tuple[str, int] | None = None  # first file that could not be admitted, if any
    blocked_reason: str = ""


def boundaries(statuses: Sequence[FileStatus]) -> int:
    return sum((a in SKIPPED) != (b in SKIPPED) for a, b in zip(statuses, statuses[1:]))


def torrent_committed(t: TorrentView, margin_pieces: float, statuses: Mapping[int, FileStatus] | None = None) -> int:
    """Committed bytes for one torrent. `statuses` overrides file statuses by index."""
    files = sorted(t.files, key=lambda f: f.index)
    st = [statuses.get(f.index, f.status) if statuses else f.status for f in files]
    data = sum(f.size for f, s in zip(files, st) if s in ON_SSD)
    return data + int(t.piece_size * margin_pieces * boundaries(st))


def committed_bytes(torrents: Iterable[TorrentView], margin_pieces: float) -> int:
    return sum(torrent_committed(t, margin_pieces) for t in torrents)


def is_oversize(file_size: int, piece_size: int, quota: int, margin_pieces: float) -> bool:
    """True if the file could never be admitted, even with the SSD otherwise empty.

    Worst case alone: the file sits between two skipped files (2 boundaries).
    """
    return file_size + int(2 * piece_size * margin_pieces) > quota


def piece_ranges(t: TorrentView) -> dict[int, tuple[int, int]]:
    """First and last piece index of each file (files laid out in index order).
    Empty files get an empty range (first > last)."""
    out: dict[int, tuple[int, int]] = {}
    offset = 0
    for f in sorted(t.files, key=lambda f: f.index):
        if t.piece_size <= 0 or f.size == 0:
            out[f.index] = (1, 0)
        else:
            out[f.index] = (offset // t.piece_size, (offset + f.size - 1) // t.piece_size)
        offset += f.size
    return out


def shares_piece_with_active(t: TorrentView, index: int, ranges: dict[int, tuple[int, int]] | None = None) -> bool:
    """True if file `index` shares a piece with a file that is still downloading.

    Re-enabling a skipped file makes libtorrent copy that file's share of boundary
    pieces out of the part file. If such a piece is only partly downloaded, the copy
    reads past the end of the part file and qBit puts the torrent in "error"
    ("partfile_write ... file too short", seen with qBit 5.3.1 / libtorrent 2.1.3,
    with both mmap and POSIX disk IO). So a file waits until its piece-sharing
    neighbours are complete.
    """
    ranges = ranges or piece_ranges(t)
    lo, hi = ranges[index]
    if lo > hi:
        return False
    for f in t.files:
        if f.index != index and f.status is FileStatus.ACTIVE:
            a, b = ranges[f.index]
            if a <= hi and lo <= b:
                return True
    return False


def plan_admissions(torrents: Sequence[TorrentView], quota: int, margin_pieces: float) -> Plan:
    """Admit pending files in strict FIFO order (torrent added_on, then file index)
    while the committed total stays within the quota. Stops at the first pending
    file that cannot be admitted yet (does not fit, or shares a piece with a file
    that is still downloading), so later files cannot starve an earlier one.
    Held files are skipped (they never get admitted while held).
    """
    ordered = sorted(torrents, key=lambda t: (t.added_on, t.hash))
    per_torrent = {t.hash: torrent_committed(t, margin_pieces) for t in ordered}
    before = sum(per_torrent.values())
    total = before
    admit: list[tuple[str, int]] = []
    for t in ordered:
        ranges = piece_ranges(t)
        overrides: dict[int, FileStatus] = {}
        for f in sorted(t.files, key=lambda f: f.index):
            if f.status is not FileStatus.PENDING:
                continue
            if shares_piece_with_active(t, f.index, ranges):
                return Plan(admit, before, total, (t.hash, f.index), "shares a piece with a downloading file")
            trial = {**overrides, f.index: FileStatus.ACTIVE}
            new_t = torrent_committed(t, margin_pieces, trial)
            new_total = total - per_torrent[t.hash] + new_t
            if new_total > quota:
                return Plan(admit, before, total, (t.hash, f.index), "quota")
            overrides = trial
            total = new_total
            per_torrent[t.hash] = new_t
            admit.append((t.hash, f.index))
    return Plan(admit, before, total, None)
