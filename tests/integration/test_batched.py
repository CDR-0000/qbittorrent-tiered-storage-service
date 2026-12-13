"""Batched swaps and user stops, end to end against the test qBit."""

from __future__ import annotations

import hashlib
import time

from conftest import SEEDED_STATES, drive, live_log, log_result, open_deleted_files, report_line
from harness import MiB, make_season, wait_for

from tiered_qbit.service import STOPPED_STATES
from tiered_qbit.state import TorrentMode

PIECE = 1 * MiB
RATE = 8 * MiB  # test-only throttle, see test_tiering.py
UP_STATES = SEEDED_STATES | {"stalledUP", "uploading"}


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _season(swarm, seed, name="Batch.Show.S01"):
    return swarm.seed(make_season, name, episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                      piece_size=PIECE, seed=seed)


def _done(svc, h):
    return lambda: (r := svc.state.get_torrent(h)) is not None and r.mode is TorrentMode.DONE


def _check_finalized(qbit, swarm, st):
    t = wait_for(lambda: (t := qbit.torrent(st.hash)) and t.state in UP_STATES and t, 30, what="seeding")
    assert t.progress == 1.0 and t.save_path.rstrip("/") == swarm.final_path
    assert not swarm.host_staging_dir(st.hash).exists(), "staging dir should be gone"
    for rel in st.payload.files:
        p = swarm.host_final / rel
        assert p.is_file() and not p.is_symlink()
        assert sha(p) == sha(swarm.seed_dir / rel), f"content differs: {rel}"


def _states(qbit, h, seen):
    def watch(rep):
        t = qbit.torrent(h)
        if t is not None:
            seen.add(t.state)
    return watch


def test_batched_season_fewer_stops(qbit, swarm, make_service):
    """Quota of two episodes: copies wait on the SSD and are swapped in batches."""
    st = _season(swarm, seed=51)
    quota = sum(sorted(st.payload.files.values())[-2:]) + 2 * PIECE
    svc = make_service(quota, swap_mode="batched")
    swarm.add(st)
    qbit.set_download_limit(st.hash, RATE)
    seen: set[str] = set()
    run = drive(svc, swarm, until=_done(svc, st.hash), after_step=_states(qbit, st.hash, seen))
    pauses = [p for r in run.reports for p in r.swap_pauses]
    batches = sum(len(r.swap_batches) for r in run.reports)
    copied = sum(len(r.copied) for r in run.reports)
    log_result(report_line("batched season", run, quota)
               + f" files={len(st.payload.files)} copied={copied} swap_batches={batches} swap_stops={len(pauses)}"
               + (f" max_stop={max(pauses):.3f}s" if pauses else "") + f" states={sorted(seen)}")
    assert copied == len(st.payload.files)
    assert len(pauses) < len(st.payload.files), "batched mode should stop the torrent less than once per file"
    assert "error" not in seen and "missingFiles" not in seen
    assert run.max_allocated <= quota
    _check_finalized(qbit, swarm, st)
    assert open_deleted_files("qbt-tiered-test", "/data/ssd") == []


def test_batched_torrent_within_quota_never_swaps(qbit, swarm, make_service):
    st = _season(swarm, seed=52)
    quota = sum(st.payload.files.values()) + 4 * PIECE
    svc = make_service(quota, swap_mode="batched")
    swarm.add(st)
    qbit.set_download_limit(st.hash, RATE)
    seen: set[str] = set()
    run = drive(svc, swarm, until=_done(svc, st.hash), after_step=_states(qbit, st.hash, seen))
    pauses = [p for r in run.reports for p in r.swap_pauses]
    log_result(report_line("batched within quota", run, quota) + f" swap_stops={len(pauses)} states={sorted(seen)}")
    assert pauses == [] and sum(len(r.swap_batches) for r in run.reports) == 0
    assert "error" not in seen and "missingFiles" not in seen
    _check_finalized(qbit, swarm, st)


def test_user_stop_is_respected(qbit, swarm, make_service):
    st = _season(swarm, seed=53, name="Stop.Show.S01")
    quota = sum(st.payload.files.values()) + 4 * PIECE
    svc = make_service(quota, finalize_enabled=False)
    swarm.add(st)
    qbit.set_download_limit(st.hash, 2 * MiB)  # slow enough to stop it mid-download
    drive(svc, swarm, timeout=60, until=lambda: (t := qbit.torrent(st.hash)) and 0.1 < t.progress < 0.9)
    live_log(f"test: user stops {st.hash[:8]}")
    qbit.pause(st.hash)
    wait_for(lambda: qbit.torrent(st.hash).state in STOPPED_STATES, 10, what="torrent to stop")
    progress = qbit.torrent(st.hash).progress
    t_end = time.monotonic() + 8
    run = drive(svc, swarm, timeout=30, until=lambda: time.monotonic() > t_end)
    t = qbit.torrent(st.hash)
    log_result(f"user stop: state after 8 s of service steps={t.state} progress {progress:.2f} -> {t.progress:.2f} "
               f"resumed={sum(len(r.resumed) for r in run.reports)}")
    assert t.state in STOPPED_STATES and sum(len(r.resumed) for r in run.reports) == 0
    qbit.set_download_limit(st.hash, RATE)
    qbit.resume(st.hash)  # the user's start
    drive(svc, swarm, until=lambda: all(f.status.value == "moved" for f in svc.state.files_for(st.hash)))
