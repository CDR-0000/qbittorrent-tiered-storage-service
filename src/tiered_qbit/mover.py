"""Move one finished file from the SSD to the RAID, then point qBit at it via a symlink.

All of this is plain filesystem work (no qBit, no SQLite) so it can run in a worker
thread and be tested on its own. Every step is safe to repeat after a crash:

    1. copy   src -> <dst dir>/.<name>.tieredpart   (one sequential write, fsync)
    2. verify size and BLAKE2b of the copy against the source
    3. rename .tieredpart -> dst                     (atomic; dst now complete)
    4. swap   src -> symlink to dst (qBit's view)    (symlink at .<name>.tieredlink,
                                                       then atomic rename over src)

What a restart finds, and what `copy_verified` then does:
    stale .tieredpart            -> deleted, copy again
    dst exists, same content     -> no copy, just swap (crash between 3 and 4, or
                                    the file was already on the RAID)
    dst exists, other content    -> conflict: never overwritten, file stays on SSD
    src already our symlink      -> nothing to do (crash between 4 and the state write)
    stale .tieredlink            -> deleted by `swap_symlink`, swap again

The only copy is never at risk: src is replaced only after dst is complete and
verified, and dst is never overwritten.
"""

from __future__ import annotations

import errno
import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path

CHUNK = 8 * 1024 * 1024
TMP_SUFFIX = ".tieredpart"
LINK_SUFFIX = ".tieredlink"


@dataclass(frozen=True)
class MovePlan:
    torrent_hash: str
    file_index: int
    size: int
    src: Path        # file on the SSD, as this process sees it
    dst: Path        # final RAID location, as this process sees it
    dst_qbit: str    # the same RAID location as qBit sees it (the symlink target)


@dataclass(frozen=True)
class MoveResult:
    plan: MovePlan
    ok: bool
    created_dst: bool = False   # this attempt created dst (so we may remove it if the torrent vanished)
    already_swapped: bool = False
    copied_bytes: int = 0
    dst_hash: str = ""          # BLAKE2b of the RAID copy (when we wrote or checked it)
    seconds: float = 0.0
    error: str = ""
    permanent: bool = False     # needs a person (e.g. a different file already at dst)


def tmp_for(dst: Path) -> Path:
    return dst.with_name(f".{dst.name}{TMP_SUFFIX}")


def link_tmp_for(src: Path) -> Path:
    return src.with_name(f".{src.name}{LINK_SUFFIX}")


def is_our_symlink(src: Path, dst_qbit: str) -> bool:
    return src.is_symlink() and os.readlink(src) == dst_qbit


def file_hash(path: Path, limiter: "RateLimiter | None" = None) -> str:
    h = hashlib.blake2b(digest_size=32)
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
            if limiter:
                limiter.consume(len(chunk))
    return h.hexdigest()


class RateLimiter:
    """Simple bytes-per-second cap for the copy (None or 0 = unlimited)."""

    def __init__(self, bytes_per_second: int | None):
        self.rate = bytes_per_second or 0
        self.start = time.monotonic()
        self.done = 0

    def consume(self, n: int) -> None:
        if not self.rate:
            return
        self.done += n
        ahead = self.done / self.rate - (time.monotonic() - self.start)
        if ahead > 0:
            time.sleep(ahead)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _copy_hashing(src: Path, tmp: Path, limiter: RateLimiter) -> tuple[int, str]:
    h = hashlib.blake2b(digest_size=32)
    n = 0
    with src.open("rb") as fin, tmp.open("xb") as fout:
        while chunk := fin.read(CHUNK):
            fout.write(chunk)
            h.update(chunk)
            n += len(chunk)
            limiter.consume(len(chunk))
        fout.flush()
        os.fsync(fout.fileno())
    return n, h.hexdigest()


def copy_verified(plan: MovePlan, bandwidth: int | None = None) -> MoveResult:
    """Steps 1-3 (or detect they are already done). Never raises for I/O errors."""
    t0 = time.monotonic()
    src, dst, tmp = plan.src, plan.dst, tmp_for(plan.dst)

    def fail(msg: str, permanent: bool = False) -> MoveResult:
        return MoveResult(plan, False, error=msg, permanent=permanent, seconds=time.monotonic() - t0)

    try:
        if src.is_symlink():
            if is_our_symlink(src, plan.dst_qbit) and dst.is_file() and dst.stat().st_size == plan.size:
                return MoveResult(plan, True, already_swapped=True, seconds=time.monotonic() - t0)
            return fail(f"{src} is already a symlink to {os.readlink(src)!r}, not to {plan.dst_qbit!r}", True)
        if not src.is_file():
            return fail(f"source {src} is missing")
        if src.stat().st_size != plan.size:
            return fail(f"source {src} is {src.stat().st_size} bytes, expected {plan.size}")

        tmp.unlink(missing_ok=True)  # leftover from a crash mid-copy

        if dst.exists() or dst.is_symlink():
            if dst.is_file() and dst.stat().st_size == plan.size and (h := file_hash(dst)) == file_hash(src):
                return MoveResult(plan, True, created_dst=False, dst_hash=h, seconds=time.monotonic() - t0)
            return fail(f"a different file already exists at {dst}; not overwriting it", True)

        dst.parent.mkdir(parents=True, exist_ok=True)
        limiter = RateLimiter(bandwidth)
        try:
            copied, src_hash = _copy_hashing(src, tmp, limiter)
            if copied != plan.size or tmp.stat().st_size != plan.size:
                raise OSError(errno.EIO, f"copied {copied} bytes, expected {plan.size}")
            if file_hash(tmp) != src_hash:
                raise OSError(errno.EIO, "copy does not match the source (hash mismatch)")
            if dst.exists():  # appeared while we copied: do not overwrite
                raise FileExistsError(errno.EEXIST, f"{dst} appeared during the copy")
            os.replace(tmp, dst)
            _fsync_dir(dst.parent)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return MoveResult(plan, True, created_dst=True, copied_bytes=copied, dst_hash=src_hash,
                          seconds=time.monotonic() - t0)
    except FileExistsError as e:
        return fail(str(e), True)
    except OSError as e:
        return fail(f"{type(e).__name__}: {e}")


def swap_symlink(plan: MovePlan) -> None:
    """Step 4: replace src with a symlink to dst (qBit's path), atomically."""
    if is_our_symlink(plan.src, plan.dst_qbit):
        return
    if not (plan.dst.is_file() and plan.dst.stat().st_size == plan.size):
        raise FileNotFoundError(f"refusing to swap: {plan.dst} is not a complete copy")
    link = link_tmp_for(plan.src)
    link.unlink(missing_ok=True)
    os.symlink(plan.dst_qbit, link)
    os.replace(link, plan.src)
    _fsync_dir(plan.src.parent)


def cleanup_staging(staging_dir: Path) -> list[Path]:
    """After a torrent is gone: remove our temp links and empty folders under its
    staging dir. Real files are left alone (the user may have kept them). Returns
    whatever is left."""
    if not staging_dir.is_dir():
        return []
    for p in staging_dir.rglob(f".*{LINK_SUFFIX}"):
        p.unlink(missing_ok=True)
    for d in sorted((p for p in staging_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        staging_dir.rmdir()
    except OSError:
        pass
    return sorted(p for p in staging_dir.rglob("*") if not p.is_dir()) if staging_dir.exists() else []
