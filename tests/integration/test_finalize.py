"""Step 6 end to end: finalize back to a plain torrent on the RAID, ARR hiding, deletion."""

from __future__ import annotations

import hashlib
import time

from conftest import SEEDED_STATES, drive, live_log, log_result
from harness import MiB, make_season, wait_for

from tiered_qbit.state import FileStatus, TorrentMode

PIECE = 1 * MiB
RATE = 8 * MiB  # test-only throttle
UP_STATES = SEEDED_STATES | {"stalledUP", "uploading"}


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup(qbit, swarm, make_service, seed, skip=(), **settings):
    """A season added like Sonarr would: its own category (ATM on, path = the RAID dir)."""
    st = swarm.seed(make_season, "Fin.Show.S01", episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                    piece_size=PIECE, seed=seed)
    cat = f"tv-{swarm.run_id}"
    qbit.api.torrents_create_category(name=cat, save_path=swarm.final_path)
    quota = sum(sorted(st.payload.files.values())[-2:]) + 2 * PIECE
    swarm.add(st, save_path=None, category=cat, use_auto_torrent_management=True)
    wait_for(lambda: qbit.torrent(st.hash).state in ("stoppedDL", "pausedDL"), 30, what="stop on metadata")
    if skip:
        qbit.set_file_priority(st.hash, list(skip), 0)
    svc = make_service(quota, **settings)
    live_log(f"test throttle: {st.hash[:8]} download limited to {RATE // MiB} MiB/s")
    qbit.set_download_limit(st.hash, RATE)
    return st, svc, quota, cat


def _leech_back(qbit, seeder, swarm, st, files):
    seeder.delete(st.hash, delete_files=True)
    wait_for(lambda: seeder.torrent(st.hash) is None, 30, what="seeder to drop it")
    seeder.add_torrent(st.data, save_path=f"/data/payloads/{swarm.run_id}", is_paused=False)
    if len(files) != len(st.payload.files):
        skipped = [i for i, f in enumerate(seeder.files(st.hash)) if f.name not in files]
        seeder.set_file_priority(st.hash, skipped, 0)

    def done():
        seeder.add_peers(st.hash, [swarm.qbit_peer])
        qbit.add_peers(st.hash, [swarm.seeder_peer])
        t = seeder.torrent(st.hash)
        return t and t.progress == 1.0 and t.state in UP_STATES

    wait_for(done, 120, 1, what="seeder to download it back from the RAID-seeded torrent")
    for rel in files:
        assert sha(swarm.seed_dir / rel) == sha(swarm.host_final / rel)


def test_season_finalized_to_raid(qbit, seeder, swarm, make_service):
    st, svc, quota, cat = _setup(qbit, swarm, make_service, seed=41)
    seen_categories: set[str] = set()

    def watch(rep):
        t = qbit.torrent(st.hash)
        rec = svc.state.get_torrent(st.hash)
        if rec and rec.mode in (TorrentMode.TIERED,):
            seen_categories.add(t.category)

    run = drive(svc, swarm, until=lambda: (r := svc.state.get_torrent(st.hash)) and r.mode is TorrentMode.DONE,
                after_step=watch)
    t = wait_for(lambda: (t := qbit.torrent(st.hash)) and t.state in UP_STATES and t, 30, what="seeding")
    log_result(f"finalize: categories while staged={seen_categories} final category={t.category!r} "
               f"atm={t.auto_tmm} save={t.save_path} state={t.state} max_allocated={run.max_allocated / 2**20:.2f} "
               f"MiB quota={quota / 2**20:.2f} MiB")
    assert seen_categories == {"tiered-staging"}
    assert t.category == cat and t.auto_tmm and t.save_path.rstrip("/") == swarm.final_path
    assert t.progress == 1.0
    assert not swarm.host_staging_dir(st.hash).exists(), "staging dir should be gone"
    for rel in st.payload.files:
        p = swarm.host_final / rel
        assert p.is_file() and not p.is_symlink()
    assert run.max_allocated <= quota
    _leech_back(qbit, seeder, swarm, st, list(st.payload.files))
    log_result("finalize: seeder downloaded the whole season back from the RAID path")


def test_user_skipped_file(qbit, seeder, swarm, make_service):
    st, svc, quota, cat = _setup(qbit, swarm, make_service, seed=42, skip=(2,))
    drive(svc, swarm, until=lambda: (r := svc.state.get_torrent(st.hash)) and r.mode is TorrentMode.DONE)
    files = qbit.files(st.hash)
    assert svc.state.get_file(st.hash, 2).status is FileStatus.SKIPPED
    assert [f.priority for f in files] == [1, 1, 0, 1, 1, 1]
    skipped_name = files[2].name
    p = swarm.host_final / skipped_name
    assert not p.exists() or p.stat().st_blocks * 512 < 2 * PIECE  # at most boundary bytes
    wanted = [f.name for f in files if f.index != 2]
    _leech_back(qbit, seeder, swarm, st, wanted)
    log_result(f"user-skipped file stayed skipped; {skipped_name} on RAID: "
               f"{p.stat().st_size if p.exists() else 'absent'}")


def test_restart_during_finalize(qbit, swarm, make_service, tmp_path):
    st, svc1, quota, cat = _setup(qbit, swarm, make_service, seed=43)
    db = svc1.s.state_db_path
    drive(svc1, swarm, until=lambda: (r := svc1.state.get_torrent(st.hash)) and r.finalize_phase == "locating")
    svc1.close(wait=True)
    svc1.state.close()
    svc2 = make_service(quota, db=db)
    drive(svc2, swarm, until=lambda: (r := svc2.state.get_torrent(st.hash)) and r.mode is TorrentMode.DONE)
    t = qbit.torrent(st.hash)
    assert t.save_path.rstrip("/") == swarm.final_path and t.category == cat and t.progress == 1.0


def _until_some_moved(svc, h, n=2):
    return lambda: len(svc.state.files_with_status(FileStatus.MOVED)) >= n


def test_deleted_with_files_removes_our_raid_copies(qbit, swarm, make_service):
    st, svc, quota, cat = _setup(qbit, swarm, make_service, seed=44)
    drive(svc, swarm, until=_until_some_moved(svc, st.hash))
    moved = [f.path for f in svc.state.files_with_status(FileStatus.MOVED)]
    assert all((swarm.host_final / m).is_file() for m in moved)
    qbit.delete(st.hash, delete_files=True)
    wait_for(lambda: qbit.torrent(st.hash) is None, 30, what="torrent removed")
    time.sleep(1)
    rep = svc.step()
    log_result(f"delete with files: forgotten={len(rep.forgotten)} raid_deleted={len(rep.raid_deleted)} "
               f"of {len(moved)} moved")
    assert rep.forgotten == [st.hash]
    assert not any((swarm.host_final / m).exists() for m in moved)
    assert not swarm.host_staging_dir(st.hash).exists()


def test_deleted_without_files_keeps_raid_copies(qbit, swarm, make_service):
    st, svc, quota, cat = _setup(qbit, swarm, make_service, seed=45)
    drive(svc, swarm, until=_until_some_moved(svc, st.hash))
    moved = [f.path for f in svc.state.files_with_status(FileStatus.MOVED)]
    qbit.delete(st.hash, delete_files=False)
    wait_for(lambda: qbit.torrent(st.hash) is None, 30, what="torrent removed")
    rep = svc.step()
    assert rep.forgotten == [st.hash] and rep.raid_deleted == []
    assert all((swarm.host_final / m).is_file() for m in moved)
    staging = swarm.host_staging_dir(st.hash)
    leftovers = [p for p in staging.rglob("*") if p.is_symlink()] if staging.exists() else []
    assert leftovers == []
    log_result(f"delete without files: kept {len(moved)} RAID copies; staging leftovers (real files only): "
               f"{sorted(str(p.name) for p in staging.rglob('*') if p.is_file()) if staging.exists() else []}")
