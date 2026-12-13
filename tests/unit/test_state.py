import itertools

import pytest

from tiered_qbit.state import FileStatus, InvalidTransition, StateStore, TorrentMode

H = "a" * 40


@pytest.fixture
def store(tmp_path):
    ticks = itertools.count(1000)
    with StateStore(tmp_path / "state.sqlite3", clock=lambda: float(next(ticks))) as s:
        yield s


def test_torrent_upsert_keeps_original_path(store):
    first = store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    again = store.upsert_torrent(H, "Show (renamed)", "/somewhere/else", "/raid/tv2")
    assert again.original_save_path == "/data/tv"  # original is fixed at first sight
    assert again.target_save_path == "/raid/tv2"
    assert again.name == "Show (renamed)"
    assert again.added_at == first.added_at
    assert again.updated_at > first.updated_at
    assert [t.hash for t in store.list_torrents()] == [H]


def test_files_default_pending_and_keep_status(store):
    store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    f = store.ensure_file(H, 0, "Show/e01.mkv", 100)
    assert f.status is FileStatus.PENDING
    store.set_file_status(H, 0, FileStatus.ACTIVE)
    f = store.ensure_file(H, 0, "Show/e01.mkv", 100)
    assert f.status is FileStatus.ACTIVE


def test_full_lifecycle_and_queries(store):
    store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    for i, size in enumerate([10, 20, 30]):
        store.ensure_file(H, i, f"Show/e{i}.mkv", size)
    for s in (FileStatus.ACTIVE, FileStatus.DOWNLOADED, FileStatus.MOVED):
        store.set_file_status(H, 0, s)
    store.set_file_status(H, 1, FileStatus.ACTIVE)
    assert store.get_file(H, 0).status is FileStatus.MOVED
    assert [f.file_index for f in store.files_with_status(FileStatus.PENDING)] == [2]
    assert store.bytes_with_status(FileStatus.ACTIVE, FileStatus.DOWNLOADED) == 20
    assert store.bytes_with_status() == 0
    assert [f.file_index for f in store.files_for(H)] == [0, 1, 2]


@pytest.mark.parametrize(
    "path",
    [
        [FileStatus.DOWNLOADED],
        [FileStatus.MOVED],
        [FileStatus.ACTIVE, FileStatus.MOVED],
        [FileStatus.ACTIVE, FileStatus.DOWNLOADED, FileStatus.PENDING],
    ],
)
def test_invalid_transitions(store, path):
    store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    store.ensure_file(H, 0, "Show/e0.mkv", 1)
    *ok, bad = path
    for s in ok:
        store.set_file_status(H, 0, s)
    before = store.get_file(H, 0)
    with pytest.raises(InvalidTransition):
        store.set_file_status(H, 0, bad)
    assert store.get_file(H, 0) == before  # rolled back


def test_same_status_is_noop(store):
    store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    store.ensure_file(H, 0, "x", 1)
    assert store.set_file_status(H, 0, FileStatus.PENDING).status is FileStatus.PENDING


def test_unknown_file(store):
    with pytest.raises(KeyError):
        store.set_file_status(H, 9, FileStatus.ACTIVE)


def test_file_needs_torrent(store):
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        store.ensure_file("b" * 40, 0, "x", 1)


def test_remove_torrent_cascades(store):
    store.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
    store.ensure_file(H, 0, "x", 1)
    store.remove_torrent(H)
    assert store.get_torrent(H) is None
    assert store.files_for(H) == []


def test_new_torrent_fields_and_mode(store):
    rec = store.upsert_torrent(H, "Show", "/data/tv", "/data/tv", category="tv", original_auto_tmm=True,
                               staging_path="/ssd/" + H, piece_size=4096, added_on=123.0)
    assert (rec.category, rec.original_auto_tmm, rec.piece_size, rec.added_on) == ("tv", True, 4096, 123.0)
    assert rec.mode is TorrentMode.INTAKE
    again = store.upsert_torrent(H, "Show", "/moved", "/data/tv", category="other", added_on=999.0)
    assert (again.category, again.added_on, again.original_save_path) == ("tv", 123.0, "/data/tv")
    assert again.staging_path == "/ssd/" + H and again.piece_size == 4096  # not wiped by empty values
    assert store.set_torrent_mode(H, TorrentMode.TIERED).mode is TorrentMode.TIERED
    assert [t.hash for t in store.list_torrents(TorrentMode.TIERED)] == [H]
    assert store.list_torrents(TorrentMode.DIRECT) == []
    with pytest.raises(KeyError):
        store.set_torrent_mode("c" * 40, TorrentMode.TIERED)


def test_admit_seq_is_global_and_stable(store):
    h2 = "b" * 40
    for h in (H, h2):
        store.upsert_torrent(h, h[:3], "/d", "/d")
        for i in range(2):
            store.ensure_file(h, i, f"f{i}", 1)
    store.set_file_status(h2, 1, FileStatus.ACTIVE)
    store.set_file_status(H, 0, FileStatus.ACTIVE)
    store.set_file_status(H, 0, FileStatus.DOWNLOADED)
    store.set_file_status(H, 0, FileStatus.ACTIVE)  # re-download keeps its original seq
    assert [(f.torrent_hash, f.file_index, f.admit_seq) for f in store.admitted_in_order()] == [
        (h2, 1, 1), (H, 0, 2),
    ]


def test_held_transitions(store):
    store.upsert_torrent(H, "x", "/d", "/d")
    store.ensure_file(H, 0, "big", 10**12)
    store.set_file_status(H, 0, FileStatus.HELD)
    with pytest.raises(InvalidTransition):
        store.set_file_status(H, 0, FileStatus.DOWNLOADED)
    store.set_file_status(H, 0, FileStatus.PENDING)


def test_old_schema_refused(tmp_path):
    import sqlite3
    db = tmp_path / "old.sqlite3"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); INSERT INTO meta VALUES ('schema_version','1');")
    con.close()
    with pytest.raises(RuntimeError, match="schema 1"):
        StateStore(db)


def test_persists_across_reopen(tmp_path):
    db = tmp_path / "s.sqlite3"
    with StateStore(db) as s:
        s.upsert_torrent(H, "Show", "/data/tv", "/raid/tv")
        s.ensure_file(H, 0, "x", 5)
        s.set_file_status(H, 0, FileStatus.ACTIVE)
    with StateStore(db) as s:
        assert s.get_file(H, 0).status is FileStatus.ACTIVE


def test_second_instance_on_same_db_is_refused(tmp_path):
    from tiered_qbit.state import AlreadyRunning
    db = tmp_path / "s.sqlite3"
    first = StateStore(db)
    with pytest.raises(AlreadyRunning):
        StateStore(db)
    first.close()
    StateStore(db).close()
