import pytest

from tiered_qbit.scheduler import (
    FileView, TorrentView, boundaries, committed_bytes, is_oversize, plan_admissions, torrent_committed,
)
from tiered_qbit.state import FileStatus as S

P, H, A, D, M = S.PENDING, S.HELD, S.ACTIVE, S.DOWNLOADED, S.MOVED
MB = 1_000_000


def tv(h, added_on, sizes, statuses=None, piece=0):
    statuses = statuses or [P] * len(sizes)
    return TorrentView(h, added_on, piece, [FileView(i, s, st) for i, (s, st) in enumerate(zip(sizes, statuses))])


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ([], 0),
        ([P, P, P], 0),
        ([A, A, A], 0),
        ([A, P, P], 1),
        ([P, A, P], 2),
        ([M, D, A, P], 1),
        ([A, P, A, P], 3),
        ([H, A, H], 2),
        ([M, P], 1),  # the moved file's last piece left the pending file's share in .parts
    ],
)
def test_boundaries(statuses, expected):
    assert boundaries(statuses) == expected


def test_committed_counts_active_and_downloaded_plus_margin():
    t = tv("a", 0, [10, 20, 30, 40], [M, D, A, P], piece=4)
    assert torrent_committed(t, margin_pieces=1) == 20 + 30 + 4
    assert torrent_committed(t, margin_pieces=2) == 20 + 30 + 8
    assert torrent_committed(t, margin_pieces=0) == 50
    assert committed_bytes([t, tv("b", 1, [5], [A])], 1) == 54 + 5


def test_admits_fifo_until_quota():
    t1 = tv("t1", 1, [30, 30, 30])
    plan = plan_admissions([t1], quota=65, margin_pieces=0)
    assert plan.admit == [("t1", 0), ("t1", 1)]
    assert plan.committed_after == 60
    assert plan.blocked_by == ("t1", 2)


def test_margin_reduces_what_fits():
    t1 = tv("t1", 1, [30, 30, 30], piece=4)
    # file0 alone: 30 + 1 boundary * 4 = 34; file0+1: 60 + 4 = 64; +file2: 90
    assert plan_admissions([t1], quota=63, margin_pieces=1).admit == [("t1", 0)]
    assert plan_admissions([t1], quota=64, margin_pieces=1).admit == [("t1", 0), ("t1", 1)]


def test_strict_fifo_blocks_later_torrents():
    t1 = tv("t1", 1, [50, 50])
    t2 = tv("t2", 2, [1, 1])  # small, but added later
    plan = plan_admissions([t2, t1], quota=60, margin_pieces=0)
    assert plan.admit == [("t1", 0)]
    assert plan.blocked_by == ("t1", 1)


def test_fifo_spills_into_next_torrent_when_first_is_done():
    t1 = tv("t1", 1, [10, 10], [D, A])
    t2 = tv("t2", 2, [10, 10, 10])
    plan = plan_admissions([t1, t2], quota=40, margin_pieces=0)
    assert plan.admit == [("t2", 0), ("t2", 1)]
    assert plan.committed_before == 20 and plan.committed_after == 40


def test_moved_files_free_quota():
    t1 = tv("t1", 1, [30, 30, 30], [M, M, P])
    assert plan_admissions([t1], quota=30, margin_pieces=0).admit == [("t1", 2)]


def test_held_files_are_skipped_not_blocking():
    t1 = tv("t1", 1, [1000, 10], [H, P])
    assert plan_admissions([t1], quota=50, margin_pieces=0).admit == [("t1", 1)]


def test_tie_on_added_on_breaks_by_hash():
    a = tv("aaa", 5, [10])
    b = tv("bbb", 5, [10])
    assert plan_admissions([b, a], quota=10, margin_pieces=0).admit == [("aaa", 0)]


def test_zero_size_files_always_fit_when_quota_full():
    t1 = tv("t1", 1, [10, 0], [A, P])
    assert plan_admissions([t1], quota=10, margin_pieces=0).admit == [("t1", 1)]


def test_already_over_quota_admits_nothing():
    t1 = tv("t1", 1, [100, 10], [A, P])
    plan = plan_admissions([t1], quota=50, margin_pieces=0)
    assert plan.admit == [] and plan.blocked_by == ("t1", 1)


def test_nothing_pending():
    plan = plan_admissions([tv("t1", 1, [10], [M])], quota=1, margin_pieces=1)
    assert plan.admit == [] and plan.blocked_by is None


@pytest.mark.parametrize(
    "size, piece, quota, margin, expected",
    [
        (100, 0, 100, 1, False),
        (101, 0, 100, 1, True),
        (90, 5, 100, 1, False),   # 90 + 2*5 = 100
        (91, 5, 100, 1, True),
        (91, 5, 100, 0, False),
    ],
)
def test_is_oversize(size, piece, quota, margin, expected):
    assert is_oversize(size, piece, quota, margin) is expected


def test_plan_is_pure():
    t1 = tv("t1", 1, [10, 10])
    plan_admissions([t1], quota=100, margin_pieces=0)
    assert [f.status for f in t1.files] == [P, P]


def test_piece_ranges():
    from tiered_qbit.scheduler import piece_ranges
    t = tv("t", 0, [10, 0, 5, 7], piece=4)  # offsets 0, 10, 10, 15
    assert piece_ranges(t) == {0: (0, 2), 1: (1, 0), 2: (2, 3), 3: (3, 5)}


def test_waits_for_piece_sharing_neighbour_to_finish():
    # file0 [0,10) pieces 0-2, file1 [10,20) pieces 2-4: piece 2 is shared.
    t = tv("t", 0, [10, 10], [A, P], piece=4)
    plan = plan_admissions([t], quota=1000, margin_pieces=0)
    assert plan.admit == [] and plan.blocked_by == ("t", 1)
    assert plan.blocked_reason.startswith("shares a piece")
    done = tv("t", 0, [10, 10], [D, P], piece=4)
    assert plan_admissions([done], quota=1000, margin_pieces=0).admit == [("t", 1)]


def test_piece_aligned_neighbour_does_not_block():
    t = tv("t", 0, [8, 8], [A, P], piece=4)
    assert plan_admissions([t], quota=1000, margin_pieces=0).admit == [("t", 1)]


def test_files_admitted_together_do_not_block_each_other():
    t = tv("t", 0, [10, 10, 10], piece=4)
    assert plan_admissions([t], quota=1000, margin_pieces=0).admit == [("t", 0), ("t", 1), ("t", 2)]


def test_piece_spanning_three_files_blocks_the_far_one():
    # file1 is tiny and inside piece 2 together with file0's end and file2's start.
    t = tv("t", 0, [10, 1, 10], [A, M, P], piece=4)
    plan = plan_admissions([t], quota=1000, margin_pieces=0)
    assert plan.blocked_by == ("t", 2)


def test_neighbour_block_is_strict_fifo():
    t1 = tv("t1", 1, [10, 10], [A, P], piece=4)
    t2 = tv("t2", 2, [1])
    assert plan_admissions([t1, t2], quota=1000, margin_pieces=0).admit == []
