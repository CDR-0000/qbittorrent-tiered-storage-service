"""Step 5 end to end: real SSD -> RAID moves against the test qBit."""

from __future__ import annotations

import hashlib
import os
import time

import pytest
from conftest import SEEDED_STATES, drive, live_log, log_result, open_deleted_files, report_line
from harness import MiB, disk_usage, make_season, wait_for

from tiered_qbit.state import FileStatus

PIECE = 1 * MiB
RATE = 8 * MiB  # test-only throttle, see test_tiering.py
UP_STATES = SEEDED_STATES | {"stalledUP", "uploading"}


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def all_moved(svc, h):
    files = svc.state.files_for(h)
    return bool(files) and all(f.status is FileStatus.MOVED for f in files)


def _season(swarm, seed):
    return swarm.seed(make_season, "Move.Show.S01", episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                      piece_size=PIECE, seed=seed)


def _run_season(qbit, swarm, make_service, seed, **settings):
    settings.setdefault("finalize_enabled", False)  # these tests look at the symlinked (staged) state
    st = _season(swarm, seed)
    quota = sum(sorted(st.payload.files.values())[-2:]) + 2 * PIECE
    svc = make_service(quota, **settings)
    swarm.add(st)
    live_log(f"test throttle: {st.hash[:8]} download limited to {RATE // MiB} MiB/s")
    qbit.set_download_limit(st.hash, RATE)
    run = drive(svc, swarm, until=lambda: all_moved(svc, st.hash))
    return st, svc, run, quota


def _check_on_raid_and_symlinked(swarm, st):
    staging = swarm.host_staging_dir(st.hash)
    for rel, size in st.payload.files.items():
        on_raid = swarm.host_final / rel
        assert on_raid.is_file() and on_raid.stat().st_size == size, rel
        assert sha(on_raid) == sha(swarm.seed_dir / rel), f"content differs: {rel}"
        link = staging / rel
        assert link.is_symlink() and os.readlink(link) == f"{swarm.final_path}/{rel}"
        assert not (on_raid.parent / f".{on_raid.name}.tieredpart").exists()


def test_season_end_to_end_with_real_moves(qbit, seeder, swarm, make_service):
    st, svc, run, quota = _run_season(qbit, swarm, make_service, seed=31, swap_pause=True)
    pauses = [p for r in run.reports for p in r.swap_pauses]

    _check_on_raid_and_symlinked(swarm, st)
    alloc, apparent, hidden = disk_usage(swarm.host_staging)
    log_result(report_line("moves season", run, quota)
               + f" staging_after={alloc / 2**20:.2f} MiB (hidden {sum(hidden.values()) / 2**20:.2f} MiB)"
               + f" swap_pause max={max(pauses):.3f}s mean={sum(pauses) / len(pauses):.3f}s n={len(pauses)}")
    assert run.max_allocated <= quota
    assert alloc <= 2 * PIECE + 64 * 1024, "staging should be near-empty (only the .parts file may remain)"
    left_open = open_deleted_files("qbt-tiered-test", "/data/ssd")
    log_result(f"moves season: deleted-but-open SSD files in qBit after swaps (with pause): {left_open}")
    assert left_open == []

    # qBit keeps seeding from the symlinks: the torrent is complete and seeding.
    t = wait_for(lambda: (t := qbit.torrent(st.hash)) and t.state in UP_STATES and t, timeout=30,
                 what="test qBit to be seeding")
    assert t.progress == 1.0

    # Leech it back: drop the seeder's copy and download everything from the test qBit.
    seeder.delete(st.hash, delete_files=True)
    wait_for(lambda: seeder.torrent(st.hash) is None, timeout=30, what="seeder to drop the torrent")
    wait_for(lambda: not (swarm.seed_dir / "Move.Show.S01").exists(), timeout=30, what="seeder files to go")
    seeder.add_torrent(st.data, save_path=f"/data/payloads/{swarm.run_id}", is_paused=False)

    def leeched():
        seeder.add_peers(st.hash, [swarm.qbit_peer])
        qbit.add_peers(st.hash, [swarm.seeder_peer])
        lt = seeder.torrent(st.hash)
        return lt and lt.progress == 1.0 and lt.state in UP_STATES

    t0 = time.monotonic()
    wait_for(leeched, timeout=120, interval=1, what="seeder to download the season back from the test qBit")
    for rel in st.payload.files:
        assert sha(swarm.seed_dir / rel) == sha(swarm.host_final / rel)
    log_result(f"moves season: leeched back {sum(st.payload.files.values()) / 2**20:.1f} MiB from the "
               f"symlinked torrent in {time.monotonic() - t0:.1f}s")


def test_swap_without_pause(qbit, swarm, make_service):
    """Is stopping the torrent for the swap needed? Swap under the running torrent and look."""
    st, svc, run, quota = _run_season(qbit, swarm, make_service, seed=32, swap_pause=False)
    _check_on_raid_and_symlinked(swarm, st)
    left_open = open_deleted_files("qbt-tiered-test", "/data/ssd")
    t = qbit.torrent(st.hash)
    log_result(f"no-pause swap: state={t.state} progress={t.progress} deleted-but-open SSD files={left_open} "
               f"files={[(f.index, round(f.progress, 3), f.priority) for f in qbit.files(st.hash)]}")
    time.sleep(5)
    t = qbit.torrent(st.hash)
    log_result(f"no-pause swap +5s: state={t.state} progress={t.progress} "
               f"files={[(f.index, round(f.progress, 3)) for f in qbit.files(st.hash)]}")
    assert t.state not in ("error", "missingFiles")
    assert run.max_allocated <= quota


def test_raid_unwritable_holds_on_ssd_then_recovers(qbit, swarm, make_service):
    st = _season(swarm, seed=33)
    quota = sum(sorted(st.payload.files.values())[-2:]) + 2 * PIECE
    errors: list[tuple[str, int, str]] = []
    swarm.host_final.mkdir(parents=True, exist_ok=True)
    swarm.host_final.chmod(0o500)  # the service's user cannot write to the RAID target
    try:
        svc = make_service(quota, move_retry_seconds=2, finalize_enabled=False)
        swarm.add(st)
        qbit.set_download_limit(st.hash, RATE)

        def held_long_enough():
            downloaded = svc.state.files_with_status(FileStatus.DOWNLOADED)
            return len(errors) >= 3 and len(downloaded) >= 1

        run = drive(svc, swarm, timeout=120, until=held_long_enough, after_step=lambda r: errors.extend(r.move_errors))
        assert "PermissionError" in errors[0][2]
        assert svc.state.files_with_status(FileStatus.MOVED) == []
        for f in svc.state.files_with_status(FileStatus.DOWNLOADED):
            staged = swarm.host_staging_dir(st.hash) / f.path
            assert staged.is_file() and not staged.is_symlink()
        assert run.max_allocated <= quota  # nothing admitted beyond the quota while moves fail
        assert not list(swarm.host_final.rglob("*.tieredpart"))
    finally:
        swarm.host_final.chmod(0o700)

    run = drive(svc, swarm, timeout=180, until=lambda: all_moved(svc, st.hash), run=run)
    _check_on_raid_and_symlinked(swarm, st)
    log_result(f"unwritable RAID: {len(errors)} failed attempts held files on the SSD; after fixing permissions "
               f"all {len(st.payload.files)} files moved; max_allocated={run.max_allocated / 2**20:.2f} MiB "
               f"quota={quota / 2**20:.2f} MiB")
