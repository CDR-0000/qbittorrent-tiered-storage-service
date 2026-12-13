"""Intake + SSD quota queue against the real test qBit and seeder."""

from __future__ import annotations

import time

import pytest
from conftest import drive, live_log, log_result, report_line
from harness import MiB, disk_usage, make_files, make_season, wait_for

from tiered_qbit.qbit import PRIO_NORMAL, PRIO_SKIP
from tiered_qbit.state import FileStatus, TorrentMode

PIECE = 1 * MiB
# Deliberate per-torrent download limit, set only in these tests, so disk sampling
# sees files mid-download. Torrents are deleted at the end of each test.
RATE = 8 * MiB


def all_status(service, h, *statuses):
    files = service.state.files_for(h)
    return bool(files) and all(f.status in statuses for f in files)


def limit(qbit, h):
    live_log(f"test throttle: {h[:8]} download limited to {RATE // MiB} MiB/s (quota sampling)")
    qbit.set_download_limit(h, RATE)


def quota_for_two(sizes, margin_pieces=2):
    return sum(sorted(sizes)[-2:]) + margin_pieces * PIECE


# --- stop on metadata ---

def test_torrent_file_add_stops_on_metadata(qbit, swarm):
    st = swarm.seed(make_files, "Stop.File", [3 * MiB, 3 * MiB], piece_size=PIECE)
    swarm.add(st)
    t = wait_for(lambda: (t := qbit.torrent(st.hash)) and t.state not in ("checkingResumeData", "metaDL") and t,
                 timeout=30, what="torrent to settle")
    time.sleep(2)
    t = qbit.torrent(st.hash)
    alloc, _, _ = disk_usage(swarm.host_final)
    log_result(f"stop-on-metadata (.torrent file): state={t.state} progress={t.progress} bytes_on_disk={alloc}")
    assert t.state in ("stoppedDL", "pausedDL")
    assert t.progress == 0 and alloc == 0


def test_magnet_add_stops_on_metadata(qbit, swarm):
    st = swarm.seed(make_files, "Stop.Magnet", [3 * MiB, 3 * MiB], piece_size=PIECE, private=False)
    qbit.add_magnet(f"magnet:?xt=urn:btih:{st.hash}&dn=Stop.Magnet", save_path=swarm.final_path)
    wait_for(lambda: qbit.torrent(st.hash), timeout=30, what="magnet to be listed")

    def has_meta():
        swarm.connect(st.hash)
        t = qbit.torrent(st.hash)
        return t if t.has_metadata else None

    wait_for(has_meta, timeout=60, interval=1, what="metadata from the seeder")
    time.sleep(2)
    t = qbit.torrent(st.hash)
    alloc, _, _ = disk_usage(swarm.host_final)
    log_result(f"stop-on-metadata (magnet): state={t.state} progress={t.progress} bytes_on_disk={alloc}")
    assert t.state in ("stoppedDL", "pausedDL")
    assert t.progress == 0 and alloc == 0


# --- (a) quota is never exceeded ---

def test_season_stays_within_quota(qbit, swarm, make_service):
    st = swarm.seed(make_season, "Quota.Show.S01", episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                    piece_size=PIECE)
    quota = quota_for_two(st.payload.files.values())
    svc = make_service(quota)
    assert svc.check_qbit_prefs() == []
    swarm.add(st)
    limit(qbit, st.hash)

    run = drive(svc, swarm, until=lambda: all_status(svc, st.hash, FileStatus.MOVED))

    rec = svc.state.get_torrent(st.hash)
    assert rec.mode in (TorrentMode.TIERED, TorrentMode.FINALIZING, TorrentMode.DONE)  # step 6 finalizes it
    assert rec.original_save_path == swarm.final_path
    assert rec.staging_path == f"{swarm.staging_root}/{st.hash}"
    assert max(s.committed for s in run.samples) <= quota
    log_result(report_line("quota season", run, quota))
    assert run.max_allocated <= quota, report_line("quota season", run, quota)
    # It really queued: at most 2 files were ever on the SSD at once.
    assert len(svc.state.admitted_in_order()) == 6


# --- (b) FIFO between torrents ---

def test_two_torrents_served_fifo(qbit, swarm, make_service):
    t1 = swarm.seed(make_season, "Fifo.One.S01", episodes=3, min_size=4 * MiB, max_size=6 * MiB,
                    piece_size=PIECE, seed=11)
    t2 = swarm.seed(make_season, "Fifo.Two.S01", episodes=3, min_size=4 * MiB, max_size=6 * MiB,
                    piece_size=PIECE, seed=12)
    quota = quota_for_two(list(t1.payload.files.values()) + list(t2.payload.files.values()))
    svc = make_service(quota)
    swarm.add(t1)
    time.sleep(1.2)  # added_on has 1 s resolution
    swarm.add(t2)
    for h in (t1.hash, t2.hash):
        limit(qbit, h)

    run = drive(svc, swarm, until=lambda: all(all_status(svc, h, FileStatus.MOVED) for h in (t1.hash, t2.hash)))

    order = [(f.torrent_hash, f.file_index) for f in svc.state.admitted_in_order()]
    log_result(f"fifo admission order: {[(h[:6], i) for h, i in order]}")
    assert order == [(t1.hash, i) for i in range(3)] + [(t2.hash, i) for i in range(3)]
    assert run.max_allocated <= quota, report_line("fifo", run, quota)


# --- (c) oversize policies ---

SIZES = [3 * MiB, 12 * MiB, 3 * MiB]  # the middle file is bigger than the quota
OVERSIZE_QUOTA = 8 * MiB


def test_oversize_direct(qbit, swarm, make_service):
    st = swarm.seed(make_files, "Big.Direct", SIZES, piece_size=PIECE)
    svc = make_service(OVERSIZE_QUOTA, policy="direct")
    swarm.add(st)

    drive(svc, swarm, until=lambda: qbit.torrent(st.hash).progress == 1.0)

    assert svc.state.get_torrent(st.hash).mode is TorrentMode.DIRECT
    t = qbit.torrent(st.hash)
    assert t.save_path.rstrip("/") == swarm.final_path
    for rel, size in st.payload.files.items():
        assert (swarm.host_final / rel).stat().st_size == size
    assert not swarm.host_staging_dir(st.hash).exists()


def test_oversize_hold(qbit, swarm, make_service):
    st = swarm.seed(make_files, "Big.Hold", SIZES, piece_size=PIECE)
    svc = make_service(OVERSIZE_QUOTA, policy="hold")
    swarm.add(st)
    limit(qbit, st.hash)

    def small_files_moved():
        files = {f.file_index: f.status for f in svc.state.files_for(st.hash)}
        return files.get(0) is FileStatus.MOVED and files.get(2) is FileStatus.MOVED

    run = drive(svc, swarm, until=small_files_moved)
    for _ in range(3):  # a few more steps: the held file must stay skipped
        svc.step()
        time.sleep(0.5)

    assert svc.state.get_file(st.hash, 1).status is FileStatus.HELD
    prios = {f.index: f.priority for f in qbit.files(st.hash)}
    assert prios[1] == PRIO_SKIP
    assert next(f for f in qbit.files(st.hash) if f.index == 1).progress < 1.0
    log_result(report_line("oversize hold", run, OVERSIZE_QUOTA))
    assert run.max_allocated <= OVERSIZE_QUOTA


# --- (d) restart mid-download, including a crash between state write and qBit call ---

class _CrashOnAdmit:
    """Proxy that fails the priority call that follows an admission, as if the process died there."""

    def __init__(self, inner):
        self.inner = inner
        self.crashed = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def set_file_priority(self, h, ids, priority):
        if priority == PRIO_NORMAL and ids and not self.crashed:
            self.crashed = True
            raise RuntimeError("simulated crash after the state write")
        return self.inner.set_file_priority(h, ids, priority)


def test_restart_mid_download(qbit, swarm, make_service, tmp_path):
    st = swarm.seed(make_season, "Restart.Show.S01", episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                    piece_size=PIECE, seed=21)
    quota = quota_for_two(st.payload.files.values())
    db = tmp_path / "restart.sqlite3"
    svc1 = make_service(quota, db=db)
    swarm.add(st)
    limit(qbit, st.hash)

    # Phase 1: run until two files have gone through, then crash on the next admission.
    run = drive(svc1, swarm, until=lambda: len(svc1.state.files_with_status(FileStatus.MOVED)) >= 2)
    svc1.qbit = _CrashOnAdmit(qbit)
    with pytest.raises(RuntimeError, match="simulated crash"):
        drive(svc1, swarm, until=lambda: False, run=run, timeout=60)
    stranded = [f for f in svc1.state.files_for(st.hash) if f.status is FileStatus.ACTIVE]
    prios = {f.index: f.priority for f in qbit.files(st.hash)}
    assert any(prios[f.file_index] == PRIO_SKIP for f in stranded), "crash should leave an admitted file at prio 0"
    admitted_before = len(svc1.state.admitted_in_order())
    svc1.close(wait=True)  # a dead process has no mover thread left running
    svc1.state.close()

    # Phase 2: a fresh service on the same database picks up where it left off.
    svc2 = make_service(quota, db=db)
    first = svc2.step()
    assert first.priority_fixes >= 1
    assert not first.intake  # it did not take the torrent over a second time
    drive(svc2, swarm, until=lambda: all_status(svc2, st.hash, FileStatus.MOVED), run=run)

    admitted = svc2.state.admitted_in_order()
    assert len(admitted) == 6 >= admitted_before
    assert len({(f.torrent_hash, f.file_index) for f in admitted}) == 6
    log_result(report_line("restart", run, quota))
    assert run.max_allocated <= quota
