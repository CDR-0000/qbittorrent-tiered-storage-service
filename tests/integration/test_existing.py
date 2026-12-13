"""Installing the service next to a qBittorrent that already has torrents."""

from __future__ import annotations

import time

from conftest import SEEDED_STATES, drive, log_result
from harness import MiB, make_season

from tiered_qbit.state import TorrentMode

PIECE = 1 * MiB
UP_STATES = SEEDED_STATES | {"stalledUP", "uploading"}


def test_existing_library_is_left_alone(qbit, swarm, make_service):
    # A torrent that finished before the service was installed: seeding from the RAID.
    old = swarm.seed(make_season, "Old.Show.S01", episodes=3, min_size=4 * MiB, max_size=6 * MiB,
                     piece_size=PIECE, seed=71)
    swarm.add(old)
    qbit.resume(old.hash)
    end = time.monotonic() + 120
    while not ((t := qbit.torrent(old.hash)) and t.progress == 1.0 and t.state in UP_STATES):
        assert time.monotonic() < end, f"old torrent did not finish: {t}"
        swarm.keep_connected()
        time.sleep(0.5)
    before = qbit.torrent(old.hash)
    on_raid = {rel: (swarm.host_final / rel).stat().st_ino for rel in old.payload.files}

    # Now the service starts (empty state db), and a new torrent arrives.
    new = swarm.seed(make_season, "New.Show.S01", episodes=3, min_size=4 * MiB, max_size=6 * MiB,
                     piece_size=PIECE, seed=72)
    quota = sum(new.payload.files.values()) + 4 * PIECE
    svc = make_service(quota)
    first = svc.step()
    swarm.add(new)
    drive(svc, swarm, until=lambda: (r := svc.state.get_torrent(new.hash)) is not None and r.mode is TorrentMode.DONE)

    after = qbit.torrent(old.hash)
    log_result(f"existing library: untouched={first.untouched} old state {before.state} -> {after.state}, "
               f"save {before.save_path} -> {after.save_path}; new torrent finalized")
    assert first.untouched == [old.hash]
    assert svc.state.get_torrent(old.hash).mode is TorrentMode.DIRECT
    assert after.save_path == before.save_path and after.category == before.category
    assert after.progress == 1.0 and after.state in UP_STATES
    assert [f.priority for f in qbit.files(old.hash)] == [1, 1, 1]
    for rel, ino in on_raid.items():  # same files, never moved
        assert (swarm.host_final / rel).stat().st_ino == ino
