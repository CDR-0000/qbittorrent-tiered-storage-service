"""Service logic against an in-memory fake qBit (no containers)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace

import pytest

from tiered_qbit.config import Settings
from tiered_qbit.qbit import FileInfo, TorrentInfo
from tiered_qbit.service import Service
from tiered_qbit.state import FileStatus, StateStore, TorrentMode

MiB = 2**20


@dataclass
class FakeTorrent:
    info: TorrentInfo
    files: list[FileInfo]
    piece_size: int = MiB
    calls: list[str] = field(default_factory=list)


class FakeQbit:
    def __init__(self):
        self.t: dict[str, FakeTorrent] = {}
        self.prefs = {"torrent_stop_condition": "MetadataReceived", "temp_path_enabled": False,
                      "save_path": "/data"}
        self.cats = {"tv": {"name": "tv", "savePath": "/data/tv"}}

    def add(self, h, sizes, save_path="/data/tv", added_on=1.0, auto_tmm=True, state="stoppedDL"):
        info = TorrentInfo(h, f"T{h}", state, 0.0, save_path, "", "", "tv", sum(sizes), sum(sizes), auto_tmm,
                           added_on, True)
        files = [FileInfo(i, f"T{h}/f{i}", s, 0.0, 1) for i, s in enumerate(sizes)]
        self.t[h] = FakeTorrent(info, files)

    # API surface used by Service
    version = "v5.3.1"

    def app_version(self):
        return self.version

    def preferences(self):
        return dict(self.prefs)

    def set_preferences(self, prefs):
        self.prefs.update(prefs)

    def torrents(self):
        return [ft.info for ft in self.t.values()]

    def torrent(self, h):
        ft = self.t.get(h)
        return ft.info if ft else None

    def files(self, h):
        return list(self.t[h].files)

    def piece_size(self, h):
        return self.t[h].piece_size

    def pause(self, h):
        self.t[h].calls.append("pause")
        self._set(h, state="stoppedDL")

    def resume(self, h):
        self.t[h].calls.append("resume")
        self._set(h, state="downloading")

    def set_auto_management(self, h, enable):
        self._set(h, auto_tmm=enable)

    def set_location(self, h, path):
        self._set(h, save_path=path)

    def set_file_priority(self, h, ids, prio):
        ft = self.t[h]
        ft.files = [replace(f, priority=prio) if f.index in ids else f for f in ft.files]

    def reannounce(self, hashes):
        pass

    def categories(self):
        return dict(self.cats)

    def create_category(self, name, save_path=""):
        self.cats[name] = {"name": name, "savePath": save_path}

    def set_category(self, h, cat):
        self.t[h].calls.append(f"category:{cat}")
        self._set(h, category=cat)

    def recheck(self, h):
        self.t[h].calls.append("recheck")
        self._set(h, state="checkingUP")

    # test helpers
    def _set(self, h, **kw):
        self.t[h].info = replace(self.t[h].info, **kw)

    def complete(self, h, idx):
        ft = self.t[h]
        ft.files = [replace(f, progress=1.0) if f.index == idx else f for f in ft.files]

    def prios(self, h):
        return [f.priority for f in self.t[h].files]


def make(tmp_path, quota=25 * MiB, policy="direct", db="s.sqlite3"):
    s = Settings(ssd_staging_path="/ssd", ssd_quota_bytes=quota, oversize_policy=policy,
                 boundary_margin_pieces=1, state_db_path=tmp_path / db)
    return s


@pytest.fixture
def fake():
    return FakeQbit()


def test_intake_takes_over_and_admits(tmp_path, fake):
    fake.add("a" * 40, [10 * MiB, 10 * MiB, 10 * MiB])
    h = "a" * 40
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(make(tmp_path), fake, st)
        assert svc.check_qbit_prefs() == []
        rep = svc.step()
        assert rep.intake == [h]
        info = fake.t[h].info
        assert (info.save_path, info.auto_tmm) == ("/ssd/" + h, False)
        rec = st.get_torrent(h)
        assert (rec.original_save_path, rec.original_auto_tmm, rec.mode) == ("/data/tv", True, TorrentMode.TIERED)
        # 25 MiB quota, 1 MiB pieces: file0+file1 = 20 MiB + 1 boundary = 21 MiB fits; file2 would not.
        assert rep.admitted == [(h, 0), (h, 1)]
        assert fake.prios(h) == [1, 1, 0]

        rep = svc.step()
        assert rep.resumed == [h]

        fake.complete(h, 0)
        rep = svc.step()
        assert rep.completed == [(h, 0)]
        assert rep.admitted == []  # still no room until something moves
        st.set_file_status(h, 0, FileStatus.MOVED)
        fake.complete(h, 1)
        rep = svc.step()
        assert rep.admitted == [(h, 2)]
        assert fake.prios(h) == [1, 1, 1]


def test_waits_for_settled_metadata(tmp_path, fake):
    fake.add("b" * 40, [MiB], state="metaDL")
    with StateStore(tmp_path / "s.sqlite3") as st:
        rep = Service(make(tmp_path), fake, st).step()
        assert rep.waiting_metadata == ["b" * 40] and st.get_torrent("b" * 40) is None


def test_oversize_direct_leaves_torrent_alone(tmp_path, fake):
    h = "c" * 40
    fake.add(h, [MiB, 40 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        rep = Service(make(tmp_path), fake, st).step()
        assert rep.direct == [h]
        info = fake.t[h].info
        assert (info.save_path, info.auto_tmm, info.state) == ("/data/tv", True, "downloading")
        assert fake.prios(h) == [1, 1]
        assert st.get_torrent(h).mode is TorrentMode.DIRECT


def test_oversize_hold(tmp_path, fake):
    h = "d" * 40
    fake.add(h, [MiB, 40 * MiB, MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        rep = Service(make(tmp_path, policy="hold"), fake, st).step()
        assert rep.held == [(h, 1)]
        assert rep.admitted == [(h, 0), (h, 2)]
        assert fake.prios(h) == [1, 0, 1]


def test_restart_restores_priorities_and_does_not_readmit(tmp_path, fake):
    h = "e" * 40
    fake.add(h, [10 * MiB, 10 * MiB, 10 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        Service(make(tmp_path), fake, st).step()
        seqs = [(f.file_index, f.admit_seq) for f in st.admitted_in_order()]
    # Something (a crash, a user, an ARR) reset the priorities in qBit.
    fake.set_file_priority(h, [0, 1, 2], 0)
    with StateStore(tmp_path / "s.sqlite3") as st:
        rep = Service(make(tmp_path), fake, st).step()
        assert rep.intake == [] and rep.admitted == []
        assert rep.priority_fixes == 2
        assert fake.prios(h) == [1, 1, 0]
        assert [(f.file_index, f.admit_seq) for f in st.admitted_in_order()] == seqs


def test_interrupted_intake_is_finished_on_restart(tmp_path, fake):
    h = "f" * 40
    fake.add(h, [MiB, MiB])

    class Boom(Exception):
        pass

    def broken(h_, path):
        raise Boom

    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(make(tmp_path), fake, st)
        fake.set_location, real = broken, fake.set_location
        with pytest.raises(Boom):
            svc.step()
        assert st.get_torrent(h).mode is TorrentMode.INTAKE
    fake.set_location = real
    with StateStore(tmp_path / "s.sqlite3") as st:
        rep = Service(make(tmp_path), fake, st).step()
        assert rep.intake == [h]
        assert fake.t[h].info.save_path == "/ssd/" + h
        assert st.get_torrent(h).original_save_path == "/data/tv"


def test_forgets_removed_torrents(tmp_path, fake):
    h = "9" * 40
    fake.add(h, [MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(make(tmp_path), fake, st)
        svc.step()
        del fake.t[h]
        assert svc.step().forgotten == [h]
        assert st.get_torrent(h) is None


def test_warns_on_missing_stop_condition(tmp_path, fake):
    fake.prefs["torrent_stop_condition"] = "None"
    with StateStore(tmp_path / "s.sqlite3") as st:
        assert len(Service(make(tmp_path), fake, st).check_qbit_prefs()) == 1


# --- moving to the RAID (real files in tmp_path, fake qBit) ---

def move_settings(tmp_path, quota=25 * MiB, **kw):
    args = dict(ssd_staging_path="/ssd", ssd_quota_bytes=quota, boundary_margin_pieces=1,
                state_db_path=tmp_path / "s.sqlite3",
                qbit_path_map={"/ssd": str(tmp_path / "ssd"), "/data": str(tmp_path / "data")})
    args.update(kw)
    return Settings(**args)


def write_staged(tmp_path, fake, h, idx):
    f = fake.t[h].files[idx]
    p = tmp_path / "ssd" / h / f.name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(bytes([idx]) * f.size)
    fake.complete(h, idx)
    return p


def step_until(svc, cond, n=200):
    for _ in range(n):
        rep = svc.step()
        if cond(rep):
            return rep
        import time as _t
        _t.sleep(0.01)
    raise AssertionError("condition not reached")


def test_move_frees_quota_and_admits_next(tmp_path, fake):
    h = "1" * 40
    fake.add(h, [10 * MiB, 10 * MiB, 10 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, swap_pause=True), fake, st)
        svc.step()
        assert fake.prios(h) == [1, 1, 0]
        svc.step()  # resume
        src = write_staged(tmp_path, fake, h, 0)
        rep = step_until(svc, lambda r: r.moved)
        assert rep.moved == [(h, 0)]
        dst = tmp_path / "data" / "tv" / f"T{h}" / "f0"
        assert dst.read_bytes() == bytes([0]) * 10 * MiB
        assert src.is_symlink() and os.readlink(src) == f"/data/tv/T{h}/f0"
        assert fake.t[h].calls[-2:] == ["pause", "resume"] and len(rep.swap_pauses) == 1
        assert st.get_file(h, 0).status is FileStatus.MOVED
        # file1 still downloading shares no piece with file2 (aligned), so file2 is admitted
        assert rep.admitted == [(h, 2)]
        svc.close()


def test_torrent_removed_mid_move_deletes_our_copy(tmp_path, fake):
    h = "2" * 40
    fake.add(h, [10 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        write_staged(tmp_path, fake, h, 0)
        rep = svc.step()
        assert rep.move_started == [(h, 0)]
        svc._inflight[(h, 0)].result()  # copy finished...
        del fake.t[h]                     # ...but the user removed the torrent before the swap
        rep = svc.step()
        assert rep.forgotten == [h] and rep.moved == []
        assert not (tmp_path / "data" / "tv" / f"T{h}" / "f0").exists()
        svc.close()


def test_conflict_holds_file_on_ssd(tmp_path, fake):
    h = "3" * 40
    fake.add(h, [10 * MiB, 10 * MiB, 10 * MiB])
    other = tmp_path / "data" / "tv" / f"T{h}" / "f0"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"not the same")
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        src = write_staged(tmp_path, fake, h, 0)
        rep = step_until(svc, lambda r: r.move_errors)
        assert "not overwriting" in rep.move_errors[0][2]
        assert other.read_bytes() == b"not the same" and src.is_file() and not src.is_symlink()
        f = st.get_file(h, 0)
        assert f.status is FileStatus.DOWNLOADED and f.move_retry_at > 0
        for _ in range(5):  # still holding quota: nothing more is admitted, no retry yet
            rep = svc.step()
            assert rep.admitted == [] and rep.move_started == []
        svc.close()


def test_restart_after_copy_before_swap_only_links(tmp_path, fake):
    h = "4" * 40
    fake.add(h, [10 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        src = write_staged(tmp_path, fake, h, 0)
        svc.step()                         # marks downloaded, starts the copy
        svc._inflight[(h, 0)].result()
        svc.close()                        # "crash": copy done, never swapped
    dst = tmp_path / "data" / "tv" / f"T{h}" / "f0"
    assert dst.is_file() and src.is_file() and not src.is_symlink()
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        rep = step_until(svc, lambda r: r.moved)
        assert src.is_symlink() and st.get_file(h, 0).status is FileStatus.MOVED
        svc.close()


def test_no_pause_by_default(tmp_path, fake):
    h = "5" * 40
    fake.add(h, [MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        write_staged(tmp_path, fake, h, 0)
        rep = step_until(svc, lambda r: r.moved)
        assert rep.swap_pauses == []  # (a "pause" in calls here is finalize stopping it)
        svc.close()


# --- finalize, hiding from ARR, deletion ---

def finish_all(tmp_path, fake, svc, h, n):
    """Download and move every file, then return the step report that started finalize."""
    for i in range(n):
        write_staged(tmp_path, fake, h, i)
    return step_until(svc, lambda r: r.finalize_started)


def _finish_check(fake, svc, h):
    """Play qBit: a recheck finishes once the service has seen it running."""
    rec = svc.state.get_torrent(h)
    if fake.t[h].info.state == "checkingUP" and rec and rec.finalize_phase == "checking":
        fake._set(h, state="stoppedUP")


def run_finalize(fake, svc, h):
    """Drive the finalize phases, playing qBit's part (stop, move, check)."""
    for _ in range(50):
        _finish_check(fake, svc, h)
        rep = svc.step()
        if rep.finalized:
            return rep
    raise AssertionError(f"not finalized; phase {svc.state.get_torrent(h).finalize_phase}")


def test_hidden_while_staged_then_finalized(tmp_path, fake):
    h = "6" * 40
    fake.add(h, [4 * MiB, 4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step()
        assert fake.t[h].info.category == "tiered-staging" and "tiered-staging" in fake.cats
        assert fake.t[h].calls.index("category:tiered-staging") >= 0
        assert fake.t[h].info.auto_tmm is False
        svc.step()
        finish_all(tmp_path, fake, svc, h, 2)
        assert st.get_torrent(h).mode is TorrentMode.FINALIZING
        rep = run_finalize(fake, svc, h)
        info = fake.t[h].info
        assert (info.save_path, info.category, info.auto_tmm, info.state) == ("/data/tv", "tv", True, "downloading")
        assert "recheck" in fake.t[h].calls
        assert st.get_torrent(h).mode is TorrentMode.DONE
        assert not (tmp_path / "ssd" / h).exists()  # staging cleaned up
        for i in range(2):
            assert (tmp_path / "data" / "tv" / f"T{h}" / f"f{i}").is_file()
        # A finished torrent is left alone from now on.
        rep = svc.step()
        assert rep.intake == [] and rep.finalize_started == []
        svc.close()


def test_hide_from_arr_off(tmp_path, fake):
    h = "7" * 40
    fake.add(h, [MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, hide_from_arr=False), fake, st)
        svc.step()
        assert fake.t[h].info.category == "tv"
        svc.close()


def test_user_skipped_files_stay_skipped(tmp_path, fake):
    h = "8" * 40
    fake.add(h, [2 * MiB, 2 * MiB, 2 * MiB])
    fake.set_file_priority(h, [1], 0)  # the user/ARR skipped file 1 before we saw it
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        rep = svc.step()
        assert st.get_file(h, 1).status is FileStatus.SKIPPED
        assert rep.admitted == [(h, 0), (h, 2)] and fake.prios(h) == [1, 0, 1]
        svc.step()
        write_staged(tmp_path, fake, h, 0)
        write_staged(tmp_path, fake, h, 2)
        step_until(svc, lambda r: r.finalize_started)
        run_finalize(fake, svc, h)
        assert fake.prios(h) == [1, 0, 1]  # original priorities back, file 1 still skipped
        svc.close()


@pytest.mark.parametrize("crash_after", ["stop", "unlink", "locate", "locating", "rechecking", "checking"])
def test_finalize_survives_restart_in_every_phase(tmp_path, fake, crash_after):
    h = "a1" * 20
    fake.add(h, [3 * MiB, 3 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        finish_all(tmp_path, fake, svc, h, 2)
        # "stop" and "locate" are written and acted on in the same step; reach the next
        # phase, then rewind to simulate dying right after the write.
        reach = {"stop": "unlink", "locate": "locating"}.get(crash_after, crash_after)
        for _ in range(50):
            if st.get_torrent(h).finalize_phase == reach:
                break
            svc.step()
        else:
            raise AssertionError("phase not reached")
        if reach != crash_after:
            st.set_finalize_phase(h, crash_after)
        svc.close()
    with StateStore(tmp_path / "s.sqlite3") as st:  # restarted service
        svc = Service(move_settings(tmp_path), fake, st)
        rep = run_finalize(fake, svc, h)
        assert rep.finalized == [h]
        info = fake.t[h].info
        assert (info.save_path, info.category) == ("/data/tv", "tv")
        for i in range(2):
            raid = tmp_path / "data" / "tv" / f"T{h}" / f"f{i}"
            assert raid.read_bytes() == bytes([i]) * 3 * MiB
        svc.close()


def _staged_and_moved(tmp_path, fake, st, h, sizes, **kw):
    fake.add(h, sizes)
    svc = Service(move_settings(tmp_path, quota=100 * MiB, **kw), fake, st)
    svc.step(); svc.step()
    write_staged(tmp_path, fake, h, 0)
    step_until(svc, lambda r: r.moved)
    return svc


def test_deleted_with_files_mirrors_to_raid(tmp_path, fake):
    h = "b2" * 20
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = _staged_and_moved(tmp_path, fake, st, h, [2 * MiB, 2 * MiB])
        raid = tmp_path / "data" / "tv" / f"T{h}" / "f0"
        assert raid.is_file()
        unrelated = tmp_path / "data" / "tv" / f"T{h}" / "not-ours.nfo"
        unrelated.write_bytes(b"x")
        # qBit "delete with files": removes the symlink (not its target) and the staged files
        for p in (tmp_path / "ssd" / h).rglob("*"):
            if p.is_symlink() or p.is_file():
                p.unlink()
        del fake.t[h]
        rep = svc.step()
        assert rep.raid_deleted == [str(raid)]
        assert not raid.exists() and unrelated.exists()
        svc.close()


def test_deleted_without_files_keeps_raid(tmp_path, fake):
    h = "c3" * 20
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = _staged_and_moved(tmp_path, fake, st, h, [2 * MiB, 2 * MiB])
        del fake.t[h]  # "delete without files": symlinks stay
        rep = svc.step()
        assert rep.raid_deleted == []
        assert (tmp_path / "data" / "tv" / f"T{h}" / "f0").is_file()
        svc.close()


def test_mirror_never_and_changed_files_are_kept(tmp_path, fake):
    h = "d4" * 20
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = _staged_and_moved(tmp_path, fake, st, h, [2 * MiB])
        raid = tmp_path / "data" / "tv" / f"T{h}" / "f0"
        raid.write_bytes(b"edited by someone")  # no longer what we wrote
        (tmp_path / "ssd" / h / f"T{h}" / "f0").unlink()
        del fake.t[h]
        assert svc.step().raid_deleted == [] and raid.exists()
        svc.close()
    h2 = "e5" * 20
    with StateStore(tmp_path / "s2.sqlite3") as st:
        fake.add(h2, [2 * MiB])
        svc = Service(move_settings(tmp_path, quota=100 * MiB, delete_raid_on_torrent_delete="never",
                                    state_db_path=tmp_path / "s2.sqlite3"), fake, st)
        svc.step(); svc.step()
        write_staged(tmp_path, fake, h2, 0)
        step_until(svc, lambda r: r.moved or r.finalize_started)
        (tmp_path / "ssd" / h2 / f"T{h2}" / "f0").unlink(missing_ok=True)
        del fake.t[h2]
        assert svc.step().raid_deleted == []
        assert (tmp_path / "data" / "tv" / f"T{h2}" / "f0").is_file()
        svc.close()


def test_startup_checks(tmp_path, fake):
    fake.version = "v4.4.5"
    fake.prefs.update({"torrent_stop_condition": "None", "temp_path_enabled": True})
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        problems = svc.check_startup()
        assert any("too old" in p for p in problems)
        assert any("stop condition" in p.lower() for p in problems)
        assert any("incomplete" in p for p in problems)
        assert fake.prefs["torrent_stop_condition"] == "None"  # never changed without opt-in
        svc.close()


def test_apply_qbit_prefs_opt_in(tmp_path, fake):
    fake.prefs["torrent_stop_condition"] = "None"
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, apply_qbit_prefs=True), fake, st)
        assert svc.check_startup() == []
        assert fake.prefs["torrent_stop_condition"] == "MetadataReceived"
        svc.close()


def test_unwritable_staging_is_reported(tmp_path, fake):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as root")
        settings = move_settings(tmp_path, qbit_path_map={"/ssd": str(ro / "x")})
        with StateStore(tmp_path / "s.sqlite3") as st:
            svc = Service(settings, fake, st)
            assert any("cannot write" in p for p in svc.check_startup())
            svc.close()
    finally:
        ro.chmod(0o700)


def test_healthcheck(tmp_path, monkeypatch):
    from tiered_qbit.main import healthcheck
    hb = tmp_path / "hb"
    s = Settings(ssd_staging_path="/ssd", ssd_quota_bytes=1, heartbeat_path=hb, poll_interval_seconds=10)
    assert healthcheck(s) == 1
    hb.touch()
    assert healthcheck(s) == 0
    os.utime(hb, (0, 0))
    assert healthcheck(s) == 1


# --- user stops are respected ---

def test_user_stop_is_not_undone(tmp_path, fake):
    h = "u" * 40
    fake.add(h, [4 * MiB, 4 * MiB, 20 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step()
        assert svc.step().resumed == [h]           # we stopped it at intake, so we start it
        assert st.get_torrent(h).we_stopped is False
        svc.step()                                 # the service sees it running
        fake._set(h, state="stoppedDL")            # the user presses stop
        for _ in range(3):
            assert svc.step().resumed == []
        assert fake.t[h].info.state == "stoppedDL"
        # A finished file is still moved, without starting the torrent for the swap.
        write_staged(tmp_path, fake, h, 0)
        rep = step_until(svc, lambda r: r.moved)
        assert rep.swap_pauses == [] and fake.t[h].info.state == "stoppedDL"
        # Newly admitted files do not start it either; the user's start does.
        fake.resume(h)
        fake._set(h, state="downloading")
        assert svc.step().resumed == []
        svc.close()


def test_finalize_leaves_user_stopped_torrent_stopped(tmp_path, fake):
    h = "v" * 40
    fake.add(h, [4 * MiB, 4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step(); svc.step()         # started, and seen running
        fake._set(h, state="stoppedDL")            # user stop
        finish_all(tmp_path, fake, svc, h, 2)
        run_finalize(fake, svc, h)
        assert fake.t[h].info.state == "stoppedUP"
        assert (fake.t[h].info.save_path, st.get_torrent(h).mode) == ("/data/tv", TorrentMode.DONE)
        svc.close()


def test_crash_during_swap_pause_is_resumed(tmp_path, fake):
    h = "w" * 40
    fake.add(h, [4 * MiB, 4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        svc.step(); svc.step()
        svc._stop(h)                               # "crash" right after stopping for a swap
        svc.close()
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        assert svc.step().resumed == [h]
        svc.close()


# --- batched swaps ---

def copy_file(tmp_path, fake, svc, h, i):
    """Finish file i and step until it is copied (or swapped); returns the reports seen."""
    write_staged(tmp_path, fake, h, i)
    reps = []
    for _ in range(200):
        reps.append(svc.step())
        if svc.state.get_file(h, i).status in (FileStatus.COPIED, FileStatus.MOVED):
            return reps
        import time as _t
        _t.sleep(0.01)
    raise AssertionError("file not copied")


def test_batched_small_torrent_needs_no_swap(tmp_path, fake):
    h = "b" * 40
    fake.add(h, [4 * MiB, 4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, swap_mode="batched"), fake, st)
        svc.step(); svc.step()
        calls_before = len(fake.t[h].calls)
        reps = copy_file(tmp_path, fake, svc, h, 0)
        assert st.get_file(h, 0).status is FileStatus.COPIED
        src0 = tmp_path / "ssd" / h / f"T{h}" / "f0"
        assert src0.is_file() and not src0.is_symlink()        # SSD copy kept, no swap yet
        assert "pause" not in fake.t[h].calls[calls_before:]
        assert all(r.swap_pauses == [] for r in reps)
        write_staged(tmp_path, fake, h, 1)
        step_until(svc, lambda r: r.finalize_started)
        run_finalize(fake, svc, h)
        # Only finalize stopped it: once.
        assert fake.t[h].calls[calls_before:].count("pause") == 1
        assert st.get_torrent(h).mode is TorrentMode.DONE and fake.t[h].info.state == "downloading"
        for i in range(2):
            assert (tmp_path / "data" / "tv" / f"T{h}" / f"f{i}").read_bytes() == bytes([i]) * 4 * MiB
        assert not (tmp_path / "ssd" / h).exists()
        svc.close()


def test_batched_swaps_in_one_stop_when_batch_is_full(tmp_path, fake):
    h = "c" * 40
    fake.add(h, [4 * MiB] * 8)
    with StateStore(tmp_path / "s.sqlite3") as st:
        # quota 25 MiB, batch 12.5 MiB: files 0-5 admitted (24 MiB), 6-7 wait.
        svc = Service(move_settings(tmp_path, swap_mode="batched", swap_pause=True), fake, st)
        svc.step(); svc.step()
        assert fake.prios(h) == [1] * 6 + [0, 0]
        for i in range(3):                                       # 12 MiB copied: below the batch
            reps = copy_file(tmp_path, fake, svc, h, i)
            assert all(r.swap_batches == [] for r in reps)
        assert fake.prios(h)[6:] == [0, 0]                       # copies still hold the quota
        reps = copy_file(tmp_path, fake, svc, h, 3)              # 16 MiB: batch full
        reps += [svc.step()]
        batch = [r for r in reps if r.swap_batches]
        assert len(batch) == 1 and len(batch[0].swap_pauses) == 1
        assert sorted(batch[0].moved) == [(h, i) for i in range(4)]
        for i in range(4):
            assert (tmp_path / "ssd" / h / f"T{h}" / f"f{i}").is_symlink()
        step_until(svc, lambda r: r.admitted or fake.prios(h)[6:] == [1, 1])
        assert fake.prios(h)[6:] == [1, 1]
        svc.close()


def test_batched_flushes_when_quota_full_and_idle(tmp_path, fake):
    h = "d" * 40
    fake.add(h, [8 * MiB] * 4)
    with StateStore(tmp_path / "s.sqlite3") as st:
        # Batch bigger than the quota: only the "quota full, nothing downloading" rule can swap.
        svc = Service(move_settings(tmp_path, swap_mode="batched", swap_batch_bytes="30MiB"), fake, st)
        svc.step(); svc.step()
        assert fake.prios(h) == [1, 1, 1, 0]
        for i in range(2):
            reps = copy_file(tmp_path, fake, svc, h, i)
            assert all(r.swap_batches == [] for r in reps)       # file 2 still downloading
        reps = copy_file(tmp_path, fake, svc, h, 2) + [svc.step()]
        batch = [r for r in reps if r.swap_batches]
        assert len(batch) == 1 and len(batch[0].moved) == 3
        step_until(svc, lambda r: fake.prios(h)[3] == 1)
        svc.close()


def test_batched_deleted_with_files_mirrors_copies(tmp_path, fake):
    h = "e" * 40
    fake.add(h, [4 * MiB, 4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, swap_mode="batched", finalize_enabled=False), fake, st)
        svc.step(); svc.step()
        copy_file(tmp_path, fake, svc, h, 0)
        dst = tmp_path / "data" / "tv" / f"T{h}" / "f0"
        assert dst.is_file()
        import shutil
        shutil.rmtree(tmp_path / "ssd" / h)                     # qBit removes it with its files
        del fake.t[h]
        rep = svc.step()
        assert rep.forgotten == [h] and str(dst) in rep.raid_deleted and not dst.exists()
        svc.close()


def test_batched_missing_raid_copy_is_copied_again_at_finalize(tmp_path, fake):
    h = "f" * 40
    fake.add(h, [4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, swap_mode="batched", finalize_enabled=False), fake, st)
        svc.step(); svc.step()
        copy_file(tmp_path, fake, svc, h, 0)
        dst = tmp_path / "data" / "tv" / f"T{h}" / "f0"
        dst.unlink()                                             # someone deleted the RAID copy
        svc.s = move_settings(tmp_path, swap_mode="batched")    # finalize on again
        rep = step_until(svc, lambda r: r.finalize_started)
        for _ in range(3):
            svc.step()
        src = tmp_path / "ssd" / h / f"T{h}" / "f0"
        assert src.is_file()                                     # SSD copy was never deleted
        rep = step_until(svc, lambda r: r.finalize_started)      # copied again, then finalize again
        assert dst.is_file()
        run_finalize(fake, svc, h)
        assert dst.read_bytes() == bytes([0]) * 4 * MiB
        svc.close()


def test_stale_stopped_state_after_our_start_is_not_trusted(tmp_path, fake):
    """qBit can report "stopped" just after a start: finalize must still stop it before unlinking."""
    h = "g" * 40
    fake.add(h, [4 * MiB])
    real_resume = fake.resume
    fake.resume = lambda x: (fake.t[x].calls.append("resume"))  # start accepted, state not updated yet
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path, swap_pause=True), fake, st)
        svc.step(); svc.step()                     # intake, start (state still says stoppedDL)
        assert fake.t[h].info.state == "stoppedDL" and fake.t[h].calls[-1] == "resume"
        write_staged(tmp_path, fake, h, 0)
        step_until(svc, lambda r: r.moved)
        assert "pause" in fake.t[h].calls          # the swap stopped it despite the stale state
        fake.resume = real_resume
        svc.close()


def test_finished_copy_wakes_the_loop(tmp_path):
    import threading
    from tiered_qbit.main import _sleep
    stop, wake = threading.Event(), threading.Event()
    threading.Timer(0.1, wake.set).start()
    import time as _t
    t0 = _t.monotonic()
    assert _sleep(10, stop, wake) is False and _t.monotonic() - t0 < 1 and not wake.is_set()
    threading.Timer(0.1, stop.set).start()
    assert _sleep(10, stop, wake) is True


def test_logging_survives_odd_names(tmp_path):
    """Emoji and undecodable bytes in names reach the log instead of a logging error."""
    import io
    import logging
    import subprocess
    import sys
    code = (
        "import io,sys,logging\n"
        "sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='ascii')\n"
        "from tiered_qbit.main import _safe_console\n"
        "_safe_console()\n"
        "logging.basicConfig(level='INFO')\n"
        "logging.getLogger('t').info('name %s', 'Beats\\u2b50 ' + b'bad\\xff'.decode('utf-8', 'surrogateescape'))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "Logging error" not in r.stderr and "name Beats\\u2b50 bad\\udcff" in r.stderr, r.stderr


# --- torrents that were there before the service ---

def test_existing_torrents_are_left_alone(tmp_path, fake):
    done, partial, user_stopped, new = "h" * 40, "i" * 40, "j" * 40, "k" * 40
    for h in (done, partial, user_stopped):
        fake.add(h, [4 * MiB, 4 * MiB], save_path="/data/raid/lib", state="stalledUP")
    fake._set(done, progress=1.0)
    fake._set(partial, progress=0.4, state="downloading")
    fake._set(user_stopped, progress=0.7, state="stoppedDL")
    fake.add(new, [4 * MiB])
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        rep = svc.step()
        assert sorted(rep.untouched) == sorted([done, partial, user_stopped]) and rep.intake == [new]
        for h in (done, partial, user_stopped):
            info, calls = fake.t[h].info, fake.t[h].calls
            assert info.save_path == "/data/raid/lib" and info.category == "tv" and info.auto_tmm is True
            assert fake.prios(h) == [1, 1] and calls == [], (h, calls)
            assert st.get_torrent(h).mode is TorrentMode.DIRECT
        for _ in range(3):
            rep = svc.step()
            assert rep.untouched == [] and all(fake.t[h].calls == [] for h in (done, partial, user_stopped))
        svc.close()


def test_startup_warnings_are_logged_once(tmp_path, fake, caplog):
    fake.prefs["torrent_stop_condition"] = "None"
    with StateStore(tmp_path / "s.sqlite3") as st:
        svc = Service(move_settings(tmp_path), fake, st)
        with caplog.at_level("WARNING"):
            problems = svc.check_startup()
        assert len(problems) == 1
        assert sum("stop condition" in r.getMessage() for r in caplog.records) == 1
        svc.close()
