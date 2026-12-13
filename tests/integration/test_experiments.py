"""Measurements, not regression tests: run with TIERED_EXPERIMENTS=1.

A. Swap without stopping the torrent (swap_pause=false): any SSD files left open or mapped
   after the swap, any error, and can a peer still download everything from the symlinks?
   Run once per qBit disk IO mode (Options -> Advanced -> Disk IO type).
B. The "do not download" idea: set a finished file to priority 0 and delete it while the
   torrent keeps running (no symlink). Does a peer asking for its pieces put the torrent in
   error? Control: priority 0 with the file left in place.
"""

from __future__ import annotations

import os
import subprocess
import time

import pytest
from conftest import SEEDED_STATES, drive, live_log, log_result, open_deleted_files
from harness import MiB, make_season, wait_for

from tiered_qbit.state import FileStatus

pytestmark = pytest.mark.skipif(os.environ.get("TIERED_EXPERIMENTS") != "1", reason="set TIERED_EXPERIMENTS=1")

PIECE = 1 * MiB
RATE = 8 * MiB
UP_STATES = SEEDED_STATES | {"stalledUP", "uploading"}
IO_NAMES = {0: "default", 1: "mmap", 2: "posix", 3: "simple pread/pwrite"}


def io_mode(qbit) -> str:
    v = qbit.preferences().get("disk_io_type")
    return f"{IO_NAMES.get(v, v)}({v})"


def mapped_deleted_files(container: str, under: str) -> list[str]:
    """Deleted files under `under` still memory-mapped by a process in the container."""
    out = subprocess.run(["docker", "exec", container, "sh", "-c", "cat /proc/[0-9]*/maps 2>/dev/null"],
                         capture_output=True, text=True).stdout
    found = {line.split(None, 5)[5].replace(" (deleted)", "") for line in out.splitlines()
             if line.endswith("(deleted)") and len(line.split(None, 5)) == 6
             and line.split(None, 5)[5].startswith(under)}
    return sorted(found)


def qbit_log_errors(root, since: str, name: str) -> list[str]:
    log = root / "config" / "qBittorrent" / "logs" / "qbittorrent.log"
    if not log.exists():
        return []
    return [line for line in log.read_text(errors="replace").splitlines()
            if line[4:23] >= since and name in line and ("(C)" in line or "(W)" in line or "rror" in line)]


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def leech_back(qbit, seeder, swarm, st, seconds: float, sample) -> float:
    """Drop the seeder's copy and let it download the torrent from the test qBit.
    Returns the seeder's progress at the end. `sample()` runs every second."""
    seeder.delete(st.hash, delete_files=True)
    wait_for(lambda: seeder.torrent(st.hash) is None, 30, what="seeder to drop it")
    wait_for(lambda: not any((swarm.seed_dir / rel).exists() for rel in st.payload.files), 30,
             what="seeder files to go")
    seeder.add_torrent(st.data, save_path=f"/data/payloads/{swarm.run_id}", is_paused=False)
    wait_for(lambda: seeder.torrent(st.hash), 30, what="seeder to list it")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        seeder.add_peers(st.hash, [swarm.qbit_peer])
        qbit.add_peers(st.hash, [swarm.seeder_peer])
        sample()
        t = seeder.torrent(st.hash)
        if t and t.progress == 1.0:
            break
        time.sleep(1)
    return seeder.torrent(st.hash).progress


# --- A ---------------------------------------------------------------------------------

def test_a_swap_without_stop(qbit, seeder, swarm, make_service, root):
    mode = io_mode(qbit)
    st = swarm.seed(make_season, "ExpA.Show.S01", episodes=6, min_size=6 * MiB, max_size=10 * MiB,
                    piece_size=PIECE, seed=61)
    quota = sum(sorted(st.payload.files.values())[-2:]) + 2 * PIECE
    svc = make_service(quota, swap_pause=False, finalize_enabled=False)
    since = utc_now()
    swarm.add(st)
    qbit.set_download_limit(st.hash, RATE)
    states: set[str] = set()
    open_during: set[str] = set()
    mapped_during: set[str] = set()

    def watch(_rep=None):
        t = qbit.torrent(st.hash)
        if t:
            states.add(t.state)
        open_during.update(open_deleted_files("qbt-tiered-test", "/data/ssd"))
        mapped_during.update(mapped_deleted_files("qbt-tiered-test", "/data/ssd"))

    files_moved = lambda: all(f.status is FileStatus.MOVED for f in svc.state.files_for(st.hash))  # noqa: E731
    run = drive(svc, swarm, until=lambda: bool(svc.state.files_for(st.hash)) and files_moved(), after_step=watch)
    stops = sum(len(r.swap_pauses) for r in run.reports)
    time.sleep(3)
    open_after = open_deleted_files("qbt-tiered-test", "/data/ssd")
    mapped_after = mapped_deleted_files("qbt-tiered-test", "/data/ssd")
    progress = leech_back(qbit, seeder, swarm, st, 90, watch)
    t = qbit.torrent(st.hash)
    errors = qbit_log_errors(root, since, "ExpA.Show.S01")
    log_result(f"EXP A [{mode}] swap without stop: swaps={len(st.payload.files)} stops={stops} "
               f"states={sorted(states)} final_state={t.state} "
               f"ssd_deleted_open_during={len(open_during)} mapped_during={len(mapped_during)} "
               f"open_after={open_after} mapped_after={mapped_after} "
               f"peer_downloaded_back={progress * 100:.1f}% qbit_log_errors={errors}")
    assert stops == 0


# --- B ---------------------------------------------------------------------------------

def _download_plain(qbit, swarm, st):
    """No service: download straight to the final path and wait until it is seeding."""
    swarm.add(st)
    qbit.resume(st.hash)
    end = time.monotonic() + 120
    while not ((t := qbit.torrent(st.hash)) and t.progress == 1.0 and t.state in UP_STATES):
        if time.monotonic() > end:
            raise TimeoutError(f"download: {t}")
        swarm.keep_connected()
        time.sleep(0.5)


@pytest.mark.parametrize("delete", [True, False], ids=["deleted", "control-kept"])
def test_b_priority_zero_then_delete(qbit, seeder, swarm, root, delete):
    mode = io_mode(qbit)
    name = f"ExpB{'del' if delete else 'keep'}.Show.S01"
    st = swarm.seed(make_season, name, episodes=4, min_size=6 * MiB, max_size=8 * MiB,
                    piece_size=PIECE, seed=62 if delete else 63)
    _download_plain(qbit, swarm, st)
    since = utc_now()
    files = qbit.files(st.hash)
    target = files[1]
    live_log(f"EXP B: setting [{target.index}] {target.name} to do-not-download"
             + (" and deleting it" if delete else ""))
    qbit.set_file_priority(st.hash, [target.index], 0)
    time.sleep(2)
    after_prio = qbit.torrent(st.hash)
    path = swarm.host_final / target.name
    if delete:
        path.unlink()
    time.sleep(2)
    after_delete = qbit.torrent(st.hash)
    states: set[str] = set()

    def sample():
        t = qbit.torrent(st.hash)
        if t:
            states.add(t.state)

    progress = leech_back(qbit, seeder, swarm, st, 60, sample)
    seeder_files = {f.name: round(f.progress, 3) for f in seeder.files(st.hash)}
    t = qbit.torrent(st.hash)
    errors = qbit_log_errors(root, since, name)
    log_result(f"EXP B [{mode}] prio 0 {'+ delete' if delete else '(file kept)'}: "
               f"state after prio0={after_prio.state} progress={after_prio.progress:.3f}; "
               f"after delete={after_delete.state}; states while a peer downloads={sorted(states)} "
               f"final={t.state}; peer got {progress * 100:.1f}% overall, "
               f"skipped file {seeder_files.get(target.name)} of it; qbit_log_errors={errors}")
