"""Mover: copy/verify/rename/swap, and every crash point, on a real (temp) filesystem."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from tiered_qbit import mover
from tiered_qbit.mover import (
    MovePlan, RateLimiter, cleanup_staging, copy_verified, is_our_symlink, link_tmp_for, swap_symlink, tmp_for,
)


@pytest.fixture
def plan(tmp_path) -> MovePlan:
    """SSD at tmp/ssd, RAID at tmp/raid; qBit sees the RAID as /data/raid."""
    src = tmp_path / "ssd" / "H" / "Show" / "e01.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(os.urandom(3 * 1024 * 1024 + 123))
    dst = tmp_path / "raid" / "Show" / "e01.mkv"
    return MovePlan("H", 0, src.stat().st_size, src, dst, "/data/raid/Show/e01.mkv")


def content(p: Path) -> bytes:
    return p.read_bytes()


def test_happy_path(plan):
    data = content(plan.src)
    res = copy_verified(plan)
    assert res.ok and res.created_dst and res.copied_bytes == plan.size
    assert content(plan.dst) == data
    assert not tmp_for(plan.dst).exists()
    assert plan.src.is_file() and not plan.src.is_symlink()  # untouched until the swap
    swap_symlink(plan)
    assert is_our_symlink(plan.src, plan.dst_qbit)
    assert not link_tmp_for(plan.src).exists()
    # Running everything again is a no-op.
    again = copy_verified(plan)
    assert again.ok and again.already_swapped
    swap_symlink(plan)
    assert content(plan.dst) == data


def test_crash_mid_copy_leaves_tmp_which_is_redone(plan):
    data = content(plan.src)
    plan.dst.parent.mkdir(parents=True)
    tmp_for(plan.dst).write_bytes(data[:1000])  # partial copy from a dead process
    res = copy_verified(plan)
    assert res.ok and res.created_dst
    assert content(plan.dst) == data and not tmp_for(plan.dst).exists()


def test_crash_after_rename_before_swap_just_links(plan):
    data = content(plan.src)
    plan.dst.parent.mkdir(parents=True)
    plan.dst.write_bytes(data)  # rename happened, swap did not
    res = copy_verified(plan)
    assert res.ok and not res.created_dst and res.copied_bytes == 0
    swap_symlink(plan)
    assert is_our_symlink(plan.src, plan.dst_qbit)


def test_crash_mid_swap_leftover_link_tmp(plan):
    copy_verified(plan)
    os.symlink(plan.dst_qbit, link_tmp_for(plan.src))  # symlink made, rename not done
    assert copy_verified(plan).ok
    swap_symlink(plan)
    assert is_our_symlink(plan.src, plan.dst_qbit) and not link_tmp_for(plan.src).is_symlink()


def test_crash_after_swap_before_state_write(plan):
    copy_verified(plan)
    swap_symlink(plan)
    res = copy_verified(plan)
    assert res.ok and res.already_swapped and not res.created_dst


def test_existing_different_file_is_never_overwritten(plan):
    plan.dst.parent.mkdir(parents=True)
    plan.dst.write_bytes(b"someone else's file")
    res = copy_verified(plan)
    assert not res.ok and res.permanent and "not overwriting" in res.error
    assert content(plan.dst) == b"someone else's file"
    assert plan.src.is_file() and not plan.src.is_symlink()


def test_existing_same_size_different_content_is_a_conflict(plan):
    plan.dst.parent.mkdir(parents=True)
    plan.dst.write_bytes(os.urandom(plan.size))
    res = copy_verified(plan)
    assert not res.ok and res.permanent


def test_unwritable_raid_keeps_file_on_ssd(plan, tmp_path):
    raid = tmp_path / "raid"
    raid.mkdir()
    raid.chmod(0o500)
    try:
        if os.access(raid, os.W_OK):
            pytest.skip("running as root; cannot make the dir unwritable")
        res = copy_verified(plan)
    finally:
        raid.chmod(0o700)
    assert not res.ok and not res.permanent and "PermissionError" in res.error
    assert plan.src.is_file() and not plan.dst.exists() and not tmp_for(plan.dst).exists()


def test_raid_full_cleans_up_tmp(plan, monkeypatch):
    def full(src, tmp, limiter):
        tmp.write_bytes(b"partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mover, "_copy_hashing", full)
    res = copy_verified(plan)
    assert not res.ok and not res.permanent and "No space" in res.error
    assert not tmp_for(plan.dst).exists() and not plan.dst.exists() and plan.src.is_file()


def test_corrupt_copy_is_detected(plan, monkeypatch):
    real = mover._copy_hashing

    def corrupting(src, tmp, limiter):
        n, h = real(src, tmp, limiter)
        with tmp.open("r+b") as fh:
            fh.seek(10)
            fh.write(b"X")
        return n, h

    monkeypatch.setattr(mover, "_copy_hashing", corrupting)
    res = copy_verified(plan)
    assert not res.ok and "hash mismatch" in res.error
    assert not plan.dst.exists() and not tmp_for(plan.dst).exists()


def test_missing_or_short_source(plan):
    plan.src.write_bytes(b"short")
    assert "expected" in copy_verified(plan).error
    plan.src.unlink()
    res = copy_verified(plan)
    assert not res.ok and not res.permanent and "missing" in res.error


def test_foreign_symlink_is_not_touched(plan):
    plan.src.unlink()
    os.symlink("/somewhere/else", plan.src)
    res = copy_verified(plan)
    assert not res.ok and res.permanent


def test_swap_refuses_without_complete_copy(plan):
    with pytest.raises(FileNotFoundError):
        swap_symlink(plan)
    assert plan.src.is_file() and not plan.src.is_symlink()


def test_rate_limiter():
    lim = RateLimiter(10 * 1024 * 1024)
    t0 = time.monotonic()
    for _ in range(4):
        lim.consume(1024 * 1024)
    assert time.monotonic() - t0 >= 0.35
    RateLimiter(None).consume(10**12)  # unlimited: returns at once


def test_cleanup_staging_removes_only_our_leftovers(tmp_path):
    d = tmp_path / "H"
    (d / "Show").mkdir(parents=True)
    os.symlink("/x", d / "Show" / ".e01.mkv.tieredlink")
    (d / "Empty").mkdir()
    assert cleanup_staging(d) == []
    assert not d.exists()
    (d / "Show").mkdir(parents=True)
    (d / "Show" / "kept.mkv").write_bytes(b"data")
    assert cleanup_staging(d) == [d / "Show" / "kept.mkv"]
