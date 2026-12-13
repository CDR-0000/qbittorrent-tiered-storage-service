"""End-to-end: the harness can download a torrent from the seeder into the test qBit (no service)."""

import os

from harness import MiB, make_season, make_single, wait_for

COMPLETE_STATES = {"uploading", "stalledUP", "queuedUP", "forcedUP", "stoppedUP"}
FULL_SIZE = bool(os.environ.get("QBT_TEST_FULL_SIZE"))  # 20-200 MB episodes instead of 2-8 MB


def test_instances_are_isolated(qbit, seeder):
    for c in (qbit, seeder):
        p = c.preferences()
        assert (p["dht"], p["pex"], p["lsd"]) == (False, False, False)
    assert qbit.preferences()["torrent_stop_condition"] == "MetadataReceived"


def _download_and_check(qbit, swarm, st, timeout=300):
    swarm.add(st)
    wait_for(lambda: qbit.torrent(st.hash).state in ("stoppedDL", "pausedDL"), timeout=30, what="stop on metadata")
    qbit.resume(st.hash)

    def done():
        swarm.keep_connected()
        t = qbit.torrent(st.hash)
        return t if t and t.progress == 1.0 and t.state in COMPLETE_STATES else None

    wait_for(done, timeout=timeout, interval=1, what=f"{st.name} to finish")
    files = qbit.files(st.hash)
    assert {f.name: f.size for f in files} == st.payload.files
    assert all(f.progress == 1.0 for f in files)
    for rel, size in st.payload.files.items():
        on_disk = swarm.host_final / rel
        assert on_disk.is_file(), on_disk
        assert on_disk.stat().st_size == size


def test_smoke_multifile_download(qbit, swarm):
    sizes = {} if FULL_SIZE else {"min_size": 2 * MiB, "max_size": 8 * MiB}
    st = swarm.seed(make_season, "Smoke.Show.S01", episodes=6, **sizes)
    assert len(st.payload.files) == 6
    _download_and_check(qbit, swarm, st)


def test_smoke_single_file_download(qbit, swarm):
    st = swarm.seed(make_single, "Smoke.Movie.2026", size=5 * MiB)
    _download_and_check(qbit, swarm, st)
