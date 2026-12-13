"""The service: one `step()` per poll.

Each step:
  1. forget torrents that are gone from qBit;
  2. take over new torrents (intake);
  3. reconcile tiered torrents with the state store (completed files,
     priorities, staging location);
  4. move finished files to the RAID (mover.py, in a worker thread) and swap
     them for symlinks; a moved file frees its SSD quota;
  5. admit pending files within the SSD quota (scheduler.plan_admissions);
  6. start tiered torrents that have work to do.

Every action is idempotent and driven by the state store, so a restart (or a
crash between two calls) simply converges on the next step.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .config import Settings
from .qbit import PRIO_NORMAL, PRIO_SKIP, FileInfo, QbitClient, TorrentInfo
from .mover import MovePlan, MoveResult, cleanup_staging, copy_verified, file_hash, is_our_symlink, swap_symlink
from .scheduler import FileView, Plan, TorrentView, committed_bytes, is_oversize, plan_admissions
from .state import FileRecord, FileStatus, StateStore, TorrentMode, TorrentRecord

log = logging.getLogger(__name__)

STOPPED_STATES = frozenset({"stoppedDL", "stoppedUP", "pausedDL", "pausedUP"})
# Transient states: wait for them to settle before taking a torrent over.
UNSETTLED_STATES = frozenset({"metaDL", "forcedMetaDL", "checkingResumeData", "checkingDL", "checkingUP",
                              "moving", "allocating"})
SKIPPED = frozenset({FileStatus.PENDING, FileStatus.HELD, FileStatus.SKIPPED})
# Every byte is on the RAID (COPIED: the SSD copy is still there, finalize removes it).
ON_RAID_OR_SKIPPED = frozenset({FileStatus.MOVED, FileStatus.COPIED, FileStatus.SKIPPED})
ON_RAID = frozenset({FileStatus.MOVED, FileStatus.COPIED})
STOP_CONDITION = "MetadataReceived"
START_CONFIRM_SECONDS = 10.0


@dataclass
class StepReport:
    intake: list[str] = field(default_factory=list)          # hashes taken over (tiered)
    direct: list[str] = field(default_factory=list)          # hashes left untiered
    untouched: list[str] = field(default_factory=list)       # already had data when first seen: left alone
    waiting_metadata: list[str] = field(default_factory=list)
    forgotten: list[str] = field(default_factory=list)
    completed: list[tuple[str, int]] = field(default_factory=list)
    admitted: list[tuple[str, int]] = field(default_factory=list)
    held: list[tuple[str, int]] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)
    move_started: list[tuple[str, int]] = field(default_factory=list)
    moved: list[tuple[str, int]] = field(default_factory=list)
    copied: list[tuple[str, int]] = field(default_factory=list)  # batched: on the RAID, swap deferred
    swap_batches: list[str] = field(default_factory=list)         # batched: torrents swapped in one stop
    move_errors: list[tuple[str, int, str]] = field(default_factory=list)
    swap_pauses: list[float] = field(default_factory=list)   # seconds each torrent was stopped for a swap
    finalize_started: list[str] = field(default_factory=list)
    finalized: list[str] = field(default_factory=list)
    raid_deleted: list[str] = field(default_factory=list)    # RAID files removed (mirror delete)
    priority_fixes: int = 0
    committed: int = 0


def _same_path(a: str, b: str) -> bool:
    return PurePosixPath(a) == PurePosixPath(b)


class Service:
    def __init__(self, settings: Settings, client: QbitClient, state: StateStore, clock=time.time):
        self.s = settings
        self.qbit = client
        self.state = state
        self._clock = clock
        self._mover = ThreadPoolExecutor(max_workers=settings.max_concurrent_moves, thread_name_prefix="mover")
        self._inflight: dict[tuple[str, int], Future[MoveResult]] = {}
        # Set when a copy finishes, so the main loop can step again at once instead of
        # waiting out the poll interval (else the next copy starts up to one interval later).
        self.move_done = threading.Event()
        self._staging_category_ok = False
        # Torrents we started that qBit has not yet reported running: its state can say
        # "stopped" for a moment after a start, which must not be taken at face value.
        self._unconfirmed_start: dict[str, float] = {}

    def close(self, wait: bool = True) -> None:
        """Stop the mover. With wait=True a running copy is finished (not swapped)."""
        self._mover.shutdown(wait=wait, cancel_futures=True)

    def moves_in_flight(self) -> int:
        return len(self._inflight)

    # --- startup ---
    def check_qbit_prefs(self) -> list[str]:
        """Warn about qBit settings that break intake. Returns the warnings."""
        prefs = self.qbit.preferences()
        warnings = []
        if prefs.get("torrent_stop_condition") != STOP_CONDITION:
            if self.s.apply_qbit_prefs:
                self.qbit.set_preferences({"torrent_stop_condition": STOP_CONDITION})
                log.warning("set qBit torrent_stop_condition to %r (apply_qbit_prefs is on)", STOP_CONDITION)
            else:
                warnings.append(
                    f"qBit setting 'When adding a torrent -> Torrent stop condition' (torrent_stop_condition) is "
                    f"{prefs.get('torrent_stop_condition')!r}, not {STOP_CONDITION!r}: new torrents can start "
                    "writing to their final path before this service takes them over. Set it in qBit "
                    "(Options -> Downloads) or set apply_qbit_prefs: true"
                )
        if prefs.get("temp_path_enabled"):
            warnings.append("qBit 'Keep incomplete torrents in' (temp_path_enabled) is on: incomplete files go to "
                            "that folder instead of the SSD staging path; turn it off")
        if prefs.get("add_stopped_enabled") or prefs.get("start_paused_enabled"):
            log.info("qBit adds torrents stopped; that is fine, this service starts them when it admits files")
        for w in warnings:
            log.warning(w)
        return warnings

    def check_startup(self) -> list[str]:
        """All startup checks: qBit version, qBit prefs, and whether our paths are usable."""
        problems = []
        version = self.qbit.app_version().lstrip("v")
        try:
            major, minor = (int(x) for x in version.split(".")[:2])
            if (major, minor) < (4, 5):
                problems.append(f"qBittorrent {version} is too old: 4.5 or newer is needed (torrent stop condition)")
        except ValueError:
            pass
        pref_problems = self.check_qbit_prefs()  # logs its own warnings
        staging = self.s.to_local(str(self.s.ssd_staging_path))
        try:
            staging.mkdir(parents=True, exist_ok=True)
            probe = staging / ".tiered-qbit-write-test"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError as e:
            problems.append(f"cannot write to the SSD staging path {staging} ({e}); check the volume mounts "
                            "and qbit_path_map")
        for p in problems:
            log.warning(p)
        problems += pref_problems
        return problems

    def staging_path(self, torrent_hash: str) -> str:
        return str(self.s.ssd_staging_path / torrent_hash)

    def _oversize(self, size: int, piece_size: int) -> bool:
        return is_oversize(size, piece_size, self.s.ssd_quota_bytes, self.s.boundary_margin_pieces)

    # --- one poll ---
    def step(self) -> StepReport:
        rep = StepReport()
        live = {t.hash: t for t in self.qbit.torrents()}
        now = time.monotonic()
        for h, since in list(self._unconfirmed_start.items()):
            t = live.get(h)
            if t is None or t.state not in STOPPED_STATES or now - since > START_CONFIRM_SECONDS:
                del self._unconfirmed_start[h]

        for rec in self.state.list_torrents():
            if rec.hash not in live:
                self._forget(rec, rep)

        for t in sorted(live.values(), key=lambda t: (t.added_on, t.hash)):
            rec = self.state.get_torrent(t.hash)
            if rec is None or rec.mode is TorrentMode.INTAKE:
                self._intake(t, rec, rep)

        tiered = [r for r in self.state.list_torrents(TorrentMode.TIERED) if r.hash in live]
        files_by_hash: dict[str, list[FileInfo]] = {r.hash: self.qbit.files(r.hash) for r in tiered}
        for rec in tiered:
            if rec.hash not in rep.intake:  # its TorrentInfo predates this step's intake changes
                self._reconcile(rec, live[rec.hash], files_by_hash[rec.hash], rep)

        self._moves(live, rep)
        self._finalize_all(live, rep)
        tiered = [r for r in self.state.list_torrents(TorrentMode.TIERED) if r.hash in live]
        plan = self._admit(tiered, rep)
        if self.s.swap_mode == "batched":
            self._flush_swaps(live, plan.blocked_reason == "quota", rep)

        for rec in tiered:
            if rec.hash not in rep.intake:
                self._maybe_resume(rec, live[rec.hash], rep)

        if rep.untouched:
            log.info("left %d torrent(s) alone that already had data when first seen "
                     "(only new torrents are tiered)", len(rep.untouched))
        rep.committed = committed_bytes(self._views(tiered), self.s.boundary_margin_pieces)
        if rep.admitted or rep.completed or rep.intake or rep.direct or rep.moved or rep.copied or rep.finalized:
            log.info("step: intake=%d direct=%d completed=%d copied=%d moved=%d admitted=%d "
                     "committed=%.1f MiB of %.1f MiB",
                     len(rep.intake), len(rep.direct), len(rep.completed), len(rep.copied), len(rep.moved),
                     len(rep.admitted), rep.committed / 2**20, self.s.ssd_quota_bytes / 2**20)
        return rep

    # --- intake ---
    def _intake(self, t: TorrentInfo, rec: TorrentRecord | None, rep: StepReport) -> None:
        if not t.has_metadata or t.state in UNSETTLED_STATES:
            rep.waiting_metadata.append(t.hash)
            return
        if rec is None and t.progress > 0:
            # Already has data: a torrent from before this service was installed (a whole
            # seeding library, perhaps), one re-added over existing files, or one that started
            # downloading because the stop condition is not set. Taking it over would move its
            # data to the SSD. Leave it exactly as it is.
            self.state.upsert_torrent(t.hash, t.name, t.save_path, t.save_path, category=t.category,
                                      original_auto_tmm=t.auto_tmm, added_on=t.added_on)
            self.state.set_torrent_mode(t.hash, TorrentMode.DIRECT)
            rep.untouched.append(t.hash)
            if t.progress < 1.0 and t.state not in STOPPED_STATES:
                log.warning("%s (%s) was already downloading when first seen (%.1f%%); leaving it untiered. "
                            "Is qBit's torrent stop condition set to Metadata received?",
                            t.hash[:8], t.name, t.progress * 100)
            else:
                log.debug("%s (%s) already has data (%.1f%%); leaving it alone", t.hash[:8], t.name, t.progress * 100)
            return
        files = self.qbit.files(t.hash)
        if rec is None:
            rec = self.state.upsert_torrent(
                t.hash, t.name, t.save_path, t.save_path,
                category=t.category, original_auto_tmm=t.auto_tmm,
                staging_path=self.staging_path(t.hash), piece_size=self.qbit.piece_size(t.hash),
                added_on=t.added_on,
            )
            for f in files:
                if f.priority == PRIO_SKIP:  # skipped by the user/ARR before we got it: leave it skipped
                    self.state.ensure_file(t.hash, f.index, f.name, f.size, FileStatus.SKIPPED, orig_priority=0)
                else:
                    self.state.ensure_file(t.hash, f.index, f.name, f.size, orig_priority=f.priority)

        skipped = {f.file_index for f in self.state.files_for(t.hash) if f.status is FileStatus.SKIPPED}
        oversize = [f for f in files if f.index not in skipped and self._oversize(f.size, rec.piece_size)]
        if oversize and self.s.oversize_policy == "direct":
            log.warning("%s (%s): %d file(s) larger than the SSD quota; leaving the torrent untiered "
                        "(downloads straight to %s)", t.hash[:8], t.name, len(oversize), rec.original_save_path)
            self.state.set_torrent_mode(t.hash, TorrentMode.DIRECT)
            if t.state in STOPPED_STATES:
                self.qbit.resume(t.hash)
            rep.direct.append(t.hash)
            return

        # Take over: stop, ATM off, skip every file, move to the per-torrent staging dir.
        if t.state not in STOPPED_STATES:
            self.qbit.pause(t.hash)
        if t.auto_tmm:
            self.qbit.set_auto_management(t.hash, False)  # before the category change: no files move
        self._hide_from_arr(t)
        self.qbit.set_file_priority(t.hash, [f.index for f in files if f.priority != PRIO_SKIP], PRIO_SKIP)
        if not _same_path(t.save_path, rec.staging_path):
            self.qbit.set_location(t.hash, rec.staging_path)
        for f in oversize:  # hold policy
            if self.state.get_file(t.hash, f.index).status is FileStatus.PENDING:
                log.warning("%s (%s): holding %s (%.1f GiB > quota)", t.hash[:8], t.name, f.name, f.size / 2**30)
                self.state.set_file_status(t.hash, f.index, FileStatus.HELD)
                rep.held.append((t.hash, f.index))
        self.state.set_we_stopped(t.hash, True)  # stopped by the stop condition or by us: ours to start
        self.state.set_torrent_mode(t.hash, TorrentMode.TIERED)
        log.info("intake %s (%s): %d files, staging at %s, final path %s",
                 t.hash[:8], t.name, len(files), rec.staging_path, rec.original_save_path)
        rep.intake.append(t.hash)

    # --- reconcile ---
    def _reconcile(self, rec: TorrentRecord, t: TorrentInfo, files: list[FileInfo], rep: StepReport) -> None:
        if t.state in ("error", "missingFiles"):
            log.warning("%s (%s) is in qBit state %r; see the qBit log", rec.hash[:8], rec.name, t.state)
        by_index = {f.index: f for f in files}
        to_on: list[int] = []
        to_off: list[int] = []
        for fr in self.state.files_for(rec.hash):
            qf = by_index.get(fr.file_index)
            if qf is None:
                continue
            status = fr.status
            if status is FileStatus.ACTIVE and qf.progress >= 1.0:
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.DOWNLOADED)
                rep.completed.append((rec.hash, fr.file_index))
                status = FileStatus.DOWNLOADED
            elif status is FileStatus.DOWNLOADED and qf.progress < 1.0:
                log.warning("%s[%d] was complete but qBit now has %.1f%%: downloading again",
                            rec.hash[:8], fr.file_index, qf.progress * 100)
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.ACTIVE)
                status = FileStatus.ACTIVE
            elif status is FileStatus.MOVED and qf.progress < 1.0:
                # qBit lost pieces of a moved file (e.g. a failed recheck). It re-downloads them
                # through the symlink, i.e. onto the RAID; track it as active until complete again.
                log.warning("%s[%d] is on the RAID but qBit now has %.1f%% of it: it is being downloaded again",
                            rec.hash[:8], fr.file_index, qf.progress * 100)
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.ACTIVE)
                status = FileStatus.ACTIVE
            elif status is FileStatus.COPIED and qf.progress < 1.0:
                # qBit lost pieces of a file we had already copied: the RAID copy is stale.
                log.warning("%s[%d] was copied to the RAID but qBit now has %.1f%%: downloading again",
                            rec.hash[:8], fr.file_index, qf.progress * 100)
                if fr.created_dst:
                    self.plan_move(rec, fr).dst.unlink(missing_ok=True)
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.ACTIVE)
                status = FileStatus.ACTIVE
            elif status is FileStatus.HELD and not self._oversize(fr.size, rec.piece_size):
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.PENDING)
                status = FileStatus.PENDING
            elif (status is FileStatus.PENDING and self.s.oversize_policy == "hold"
                  and self._oversize(fr.size, rec.piece_size)):
                self.state.set_file_status(rec.hash, fr.file_index, FileStatus.HELD)
                rep.held.append((rec.hash, fr.file_index))
                status = FileStatus.HELD

            if status in SKIPPED and qf.priority != PRIO_SKIP:
                to_off.append(fr.file_index)
            elif status not in SKIPPED and qf.priority == PRIO_SKIP:
                to_on.append(fr.file_index)
        if to_off or to_on:
            log.info("%s: restoring priorities from state (%d off, %d on)", rec.hash[:8], len(to_off), len(to_on))
            self.qbit.set_file_priority(rec.hash, to_off, PRIO_SKIP)
            self.qbit.set_file_priority(rec.hash, to_on, PRIO_NORMAL)
            rep.priority_fixes += len(to_off) + len(to_on)
        if t.auto_tmm:
            self.qbit.set_auto_management(rec.hash, False)
        self._hide_from_arr(t)
        if not _same_path(t.save_path, rec.staging_path) and t.state != "moving":
            log.info("%s: save path is %s, moving back to staging %s", rec.hash[:8], t.save_path, rec.staging_path)
            self.qbit.set_location(rec.hash, rec.staging_path)

    # --- admission ---
    def _views(self, recs: list[TorrentRecord]) -> list[TorrentView]:
        return [
            TorrentView(r.hash, r.added_on, r.piece_size,
                        [FileView(f.file_index, f.size, f.status) for f in self.state.files_for(r.hash)])
            for r in recs
        ]

    def _admit(self, tiered: list[TorrentRecord], rep: StepReport) -> Plan:
        plan = plan_admissions(self._views(tiered), self.s.ssd_quota_bytes, self.s.boundary_margin_pieces)
        if not plan.admit:
            return plan
        by_torrent: dict[str, list[int]] = defaultdict(list)
        for h, idx in plan.admit:
            self.state.set_file_status(h, idx, FileStatus.ACTIVE)  # state first: restart-safe
            by_torrent[h].append(idx)
            rep.admitted.append((h, idx))
        for h, idxs in by_torrent.items():
            self.qbit.set_file_priority(h, idxs, PRIO_NORMAL)
        # A torrent that had every wanted piece has usually been dropped by the seeds
        # it was connected to (seed-to-seed). Ask the trackers for peers again.
        self.qbit.reannounce(list(by_torrent))
        log.info("admitted %d file(s); committed %.1f -> %.1f MiB%s", len(plan.admit),
                 plan.committed_before / 2**20, plan.committed_after / 2**20,
                 f"; next waits ({plan.blocked_reason})" if plan.blocked_by else "")
        return plan

    def _maybe_resume(self, rec: TorrentRecord, t: TorrentInfo, rep: StepReport) -> None:
        if t.state not in STOPPED_STATES or not _same_path(t.save_path, rec.staging_path):
            return
        rec = self.state.get_torrent(rec.hash) or rec
        if not rec.we_stopped:
            return  # stopped by the user: theirs to start
        if any(f.status is FileStatus.ACTIVE for f in self.state.files_for(rec.hash)):
            self._start(rec.hash)
            rep.resumed.append(rec.hash)

    def _stop(self, h: str) -> None:
        """Stop a torrent and remember that we did (so we, not the user, start it again)."""
        self.state.set_we_stopped(h, True)  # first: restart-safe
        self._unconfirmed_start.pop(h, None)
        self.qbit.pause(h)

    def _start(self, h: str) -> None:
        self.qbit.resume(h)
        self._unconfirmed_start[h] = time.monotonic()
        self.state.set_we_stopped(h, False)

    def _stopped_now(self, h: str) -> bool:
        """Is the torrent stopped right now? Asks qBit (not the step's snapshot), and does
        not believe "stopped" for a torrent we started that has not been seen running yet."""
        if h in self._unconfirmed_start:
            return False
        t = self.qbit.torrent(h)
        return t is None or t.state in STOPPED_STATES

    # --- moving to the RAID ---
    def plan_move(self, rec: TorrentRecord, f: FileRecord) -> MovePlan:
        raid_root = self.s.raid_path_for(rec.target_save_path) or rec.target_save_path
        src_qbit = str(PurePosixPath(rec.staging_path) / f.path)
        dst_qbit = str(PurePosixPath(raid_root) / f.path)
        return MovePlan(rec.hash, f.file_index, f.size, self.s.to_local(src_qbit), self.s.to_local(dst_qbit), dst_qbit)

    def _moves(self, live: dict[str, TorrentInfo], rep: StepReport) -> None:
        for key, fut in list(self._inflight.items()):
            if fut.done():
                del self._inflight[key]
                self._finish_move(fut.result(), live, rep)

        for f in self.state.files_to_move(self._clock()):
            if len(self._inflight) >= self.s.max_concurrent_moves:
                break
            key = (f.torrent_hash, f.file_index)
            if key in self._inflight:
                continue
            rec = self.state.get_torrent(f.torrent_hash)
            t = live.get(f.torrent_hash)
            if rec is None or rec.mode is not TorrentMode.TIERED or t is None or t.state in UNSETTLED_STATES:
                continue
            plan = self.plan_move(rec, f)
            log.info("moving %s[%d] %s (%.1f MiB) -> %s", rec.hash[:8], f.file_index, f.path, f.size / 2**20,
                     plan.dst_qbit)
            fut = self._mover.submit(copy_verified, plan, self.s.move_bandwidth_bytes)
            fut.add_done_callback(lambda _f: self.move_done.set())
            self._inflight[key] = fut
            rep.move_started.append(key)

    def _finish_move(self, res: MoveResult, live: dict[str, TorrentInfo], rep: StepReport) -> None:
        p = res.plan
        h, i = p.torrent_hash, p.file_index
        rec = self.state.get_torrent(h)
        if rec is None or h not in live:
            if res.ok and res.created_dst:
                p.dst.unlink(missing_ok=True)  # we made it moments ago; its torrent is gone
                log.info("%s[%d]: torrent removed during the move; deleted the RAID copy we had just made", h[:8], i)
            return
        fr = self.state.get_file(h, i)
        if fr is None or fr.status is not FileStatus.DOWNLOADED:
            return
        if not res.ok:
            wait = self.s.conflict_retry_seconds if res.permanent else self.s.move_retry_seconds
            self.state.set_move_error(h, i, res.error, self._clock() + wait)
            (log.error if res.permanent else log.warning)(
                "%s[%d]: move failed, file stays on the SSD (retry in %.0f s): %s", h[:8], i, wait, res.error)
            rep.move_errors.append((h, i, res.error))
            return

        if self.s.swap_mode == "batched" and not res.already_swapped:
            if res.created_dst:
                self.state.record_created(h, i, res.dst_hash)
            self.state.set_file_status(h, i, FileStatus.COPIED)
            self.state.clear_move_error(h, i)
            rep.copied.append((h, i))
            speed = res.copied_bytes / res.seconds / 2**20 if res.seconds > 0 and res.copied_bytes else 0.0
            log.info("copied %s[%d] to %s (%s, %.1f s at %.0f MiB/s); swap deferred (batched)", h[:8], i,
                     p.dst_qbit, "already there" if not res.created_dst else f"{res.copied_bytes / 2**20:.1f} MiB",
                     res.seconds, speed)
            return

        paused_for = 0.0
        if not res.already_swapped:
            pause = self.s.swap_pause and not self._stopped_now(h)
            t0 = time.monotonic()
            try:
                if pause:
                    self._stop(h)
                    self._wait_stopped(h)
                swap_symlink(p)
            except OSError as e:
                self.state.set_move_error(h, i, f"swap failed: {e}", self._clock() + self.s.move_retry_seconds)
                log.error("%s[%d]: swap to symlink failed, file stays on the SSD: %s", h[:8], i, e)
                rep.move_errors.append((h, i, str(e)))
                return
            finally:
                if pause:
                    self._start(h)
                    paused_for = time.monotonic() - t0
                    rep.swap_pauses.append(paused_for)
        if res.created_dst:
            self.state.record_created(h, i, res.dst_hash)
        self.state.set_file_status(h, i, FileStatus.MOVED)
        self.state.clear_move_error(h, i)
        rep.moved.append((h, i))
        speed = res.copied_bytes / res.seconds / 2**20 if res.seconds > 0 and res.copied_bytes else 0.0
        log.info("moved %s[%d] to %s (%s, copy %.1f s at %.0f MiB/s, torrent stopped %.2f s)", h[:8], i, p.dst_qbit,
                 "already there" if not res.created_dst else f"{res.copied_bytes / 2**20:.1f} MiB copied",
                 res.seconds, speed, paused_for)

    def _flush_swaps(self, live: dict[str, TorrentInfo], quota_blocked: bool, rep: StepReport) -> None:
        """Batched mode: swap copied files for symlinks, one stop per torrent.

        Runs when swap_batch_bytes of copies are waiting and some file waits for quota, or
        when admission is blocked by the quota and nothing that could still become a copy is
        in progress (else a batch smaller than swap_batch_bytes could hold the quota for ever)."""
        copied = self.state.files_with_status(FileStatus.COPIED)
        if not copied:
            return
        waiting = sum(f.size for f in copied)
        busy = bool(self._inflight) or bool(self.state.files_with_status(FileStatus.DOWNLOADED)) or any(
            (t := live.get(f.torrent_hash)) is not None and t.state not in STOPPED_STATES
            for f in self.state.files_with_status(FileStatus.ACTIVE))
        # Swapping only frees SSD quota: pointless while no file is waiting for it.
        full = waiting >= self.s.swap_batch_limit and bool(self.state.files_with_status(FileStatus.PENDING))
        if not (full or (quota_blocked and not busy)):
            return
        log.info("swapping %d copied file(s) (%.1f MiB) for symlinks: %s", len(copied), waiting / 2**20,
                 "batch full" if full else "quota full and nothing downloading")
        by_torrent: dict[str, list[FileRecord]] = defaultdict(list)
        for f in copied:
            by_torrent[f.torrent_hash].append(f)
        for h, files in by_torrent.items():
            rec, t = self.state.get_torrent(h), live.get(h)
            if rec is None or rec.mode is not TorrentMode.TIERED or t is None or t.state in UNSETTLED_STATES:
                continue
            pause = self.s.swap_pause and not self._stopped_now(h)
            t0 = time.monotonic()
            swapped = 0
            try:
                if pause:
                    self._stop(h)
                    self._wait_stopped(h)
                for f in files:
                    plan = self.plan_move(rec, f)
                    try:
                        swap_symlink(plan)
                    except OSError as e:
                        # RAID copy gone or wrong: copy it again (the SSD file is untouched).
                        log.error("%s[%d]: swap to symlink failed, copying it again: %s", h[:8], f.file_index, e)
                        self.state.set_file_status(h, f.file_index, FileStatus.DOWNLOADED)
                        rep.move_errors.append((h, f.file_index, str(e)))
                        continue
                    self.state.set_file_status(h, f.file_index, FileStatus.MOVED)
                    rep.moved.append((h, f.file_index))
                    swapped += 1
            finally:
                if pause:
                    self._start(h)
            paused_for = time.monotonic() - t0 if pause else 0.0
            if pause:
                rep.swap_pauses.append(paused_for)
            rep.swap_batches.append(h)
            log.info("swapped %d file(s) of %s (%s) in one go (torrent stopped %.2f s)", swapped, h[:8], rec.name,
                     paused_for)

    def _wait_stopped(self, h: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = self.qbit.torrent(h)
            if t is None or t.state in STOPPED_STATES:
                return
            time.sleep(0.05)
        log.warning("%s did not report stopped within %.0f s; swapping anyway", h[:8], timeout)

    # --- hiding staged torrents from Sonarr/Radarr ---
    def _hide_from_arr(self, t: TorrentInfo) -> None:
        if not self.s.hide_from_arr or t.category == self.s.staging_category:
            return
        if not self._staging_category_ok:
            if self.s.staging_category not in self.qbit.categories():
                log.info("creating qBit category %r for staged torrents", self.s.staging_category)
                self.qbit.create_category(self.s.staging_category, str(self.s.ssd_staging_path))
            self._staging_category_ok = True
        self.qbit.set_category(t.hash, self.s.staging_category)
        log.info("%s: category %r -> %r while staged (hidden from Sonarr/Radarr)",
                 t.hash[:8], t.category, self.s.staging_category)

    # --- finalize: hand the torrent back as a plain qBit torrent on the RAID ---
    #
    # Phases (stored in the state db, each step does what it can and comes back):
    #   stop       stop the torrent
    #   unlink     once stopped: remove our symlinks from the staging dir, so the
    #              location change below has nothing to move
    #   locate     set the save path to the RAID path (the files are already there)
    #   locating   wait for the move to finish, then recheck
    #   rechecking wait for qBit to start checking (or 10 s for tiny torrents)
    #   checking   wait for the check; then restore priorities, category and ATM,
    #              start the torrent, clean up the staging dir -> DONE
    # Each phase is safe to repeat after a crash.

    def raid_root(self, rec: TorrentRecord) -> str:
        return self.s.raid_path_for(rec.target_save_path) or rec.target_save_path

    def _finalize_all(self, live: dict[str, TorrentInfo], rep: StepReport) -> None:
        busy = {h for h, _ in self._inflight}
        for rec in self.state.list_torrents(TorrentMode.TIERED) if self.s.finalize_enabled else []:
            if rec.hash not in live or rec.hash in busy or rec.hash in rep.intake:
                continue
            files = self.state.files_for(rec.hash)
            if files and all(f.status in ON_RAID_OR_SKIPPED for f in files) and any(
                    f.status in ON_RAID for f in files):
                log.info("finalize %s (%s): every file is on the RAID; handing it back at %s",
                         rec.hash[:8], rec.name, self.raid_root(rec))
                self.state.set_torrent_mode(rec.hash, TorrentMode.FINALIZING)
                self.state.set_finalize_phase(rec.hash, "stop")
                rep.finalize_started.append(rec.hash)
        for rec in self.state.list_torrents(TorrentMode.FINALIZING):
            if rec.hash in live:
                self._advance_finalize(rec, live[rec.hash], rep)

    def _advance_finalize(self, rec: TorrentRecord, t: TorrentInfo, rep: StepReport) -> None:
        h, phase = rec.hash, rec.finalize_phase
        waited = self._clock() - rec.finalize_since
        raid = self.raid_root(rec)

        if phase == "stop":
            if not self._stopped_now(h):
                self._stop(h)
            self.state.set_finalize_phase(h, "unlink")
            return

        if phase == "unlink":
            if not self._stopped_now(h):  # never delete anything under a running torrent
                if waited > 10:
                    self._stop(h)
                return
            staging = self.s.to_local(rec.staging_path)
            files = self.state.files_for(h)
            # Batched mode: files never swapped still have their SSD copy. Remove it only if
            # the RAID copy is there and complete; otherwise go back and copy it again.
            bad = []
            for f in files:
                if f.status is FileStatus.COPIED:
                    plan = self.plan_move(rec, f)
                    if not (plan.dst.is_file() and plan.dst.stat().st_size == f.size):
                        bad.append(f)
            if bad:
                for f in bad:
                    log.error("finalize %s: RAID copy of [%d] %s is missing or incomplete; copying it again",
                              h[:8], f.file_index, f.path)
                    self.state.set_file_status(h, f.file_index, FileStatus.DOWNLOADED)
                self.state.set_finalize_phase(h, "")
                self.state.set_torrent_mode(h, TorrentMode.TIERED)
                if (self.state.get_torrent(h) or rec).we_stopped:
                    self._start(h)
                return
            links = copies = 0
            for f in files:
                if f.status not in ON_RAID:
                    continue
                plan = self.plan_move(rec, f)
                if is_our_symlink(plan.src, plan.dst_qbit):
                    plan.src.unlink()
                    links += 1
                elif f.status is FileStatus.COPIED and plan.src.is_file() and not plan.src.is_symlink():
                    plan.src.unlink()
                    copies += 1
            log.info("finalize %s: removed %d symlink(s) and %d SSD cop(ies) from %s", h[:8], links, copies, staging)
            self.state.set_finalize_phase(h, "locate")
            phase = "locate"

        if phase == "locate":
            self.qbit.set_location(h, raid)
            self.state.set_finalize_phase(h, "locating")
            return

        if phase == "locating":
            if t.state == "moving":
                return
            if not _same_path(t.save_path, raid):
                if waited > 30:
                    self.qbit.set_location(h, raid)
                    self.state.set_finalize_phase(h, "locating")
                return
            self.qbit.recheck(h)
            self.state.set_finalize_phase(h, "rechecking")
            return

        if phase == "rechecking":
            if not t.state.startswith("checking") and waited < 10:
                return
            self.state.set_finalize_phase(h, "checking")
            phase = "checking"

        if phase == "checking":
            if t.state.startswith("checking"):
                return
            if t.progress < 1.0:
                log.warning("finalize %s: recheck from the RAID found %.2f%%; qBit will download the rest "
                            "straight to %s", h[:8], t.progress * 100, raid)
            else:
                log.info("finalize %s: recheck from the RAID: 100%%", h[:8])
            self._restore(rec, t)
            if (self.state.get_torrent(h) or rec).we_stopped:
                self._start(h)
            else:
                log.info("finalize %s: leaving it stopped (you stopped it)", h[:8])
            self._cleanup_after_finalize(rec)
            self.state.set_finalize_phase(h, "done")
            self.state.set_torrent_mode(h, TorrentMode.DONE)
            rep.finalized.append(h)
            log.info("finalized %s (%s): seeding from %s, category %r", h[:8], rec.name, raid, rec.category)

    def _restore(self, rec: TorrentRecord, t: TorrentInfo) -> None:
        by_prio: dict[int, list[int]] = defaultdict(list)
        for f in self.state.files_for(rec.hash):
            by_prio[f.orig_priority].append(f.file_index)
        for prio, idxs in by_prio.items():
            self.qbit.set_file_priority(rec.hash, idxs, prio)
        if t.category != rec.category:
            self.qbit.set_category(rec.hash, rec.category)
            log.info("finalize %s: category %r restored", rec.hash[:8], rec.category)
        if rec.original_auto_tmm:
            cat_path = self._category_path(rec.category)
            if cat_path is not None and _same_path(cat_path, self.raid_root(rec)):
                self.qbit.set_auto_management(rec.hash, True)
            else:
                log.warning("finalize %s: not turning ATM back on: category %r points at %s, not %s "
                            "(turning it on would make qBit move the files)",
                            rec.hash[:8], rec.category, cat_path, self.raid_root(rec))

    def _category_path(self, category: str) -> str | None:
        """Where ATM would put a torrent of this category (qBit's view), or None if unknown."""
        prefs = self.qbit.preferences()
        default = prefs.get("save_path", "")
        if not category:
            return default or None
        sp = (self.qbit.categories().get(category) or {}).get("savePath", "")
        if not sp:
            return str(PurePosixPath(default) / category) if default else None
        return sp if sp.startswith("/") else str(PurePosixPath(default) / sp)

    def _cleanup_after_finalize(self, rec: TorrentRecord) -> None:
        staging = self.s.to_local(rec.staging_path)
        (staging / f".{rec.hash}.parts").unlink(missing_ok=True)  # qBit uses the one at the RAID path now
        left = cleanup_staging(staging)
        if left:
            log.warning("finalize %s: %d unexpected file(s) left in %s, not deleted", rec.hash[:8], len(left), staging)

    # --- torrents removed from qBit ---
    def _forget(self, rec: TorrentRecord, rep: StepReport) -> None:
        log.info("forgetting %s (%s): no longer in qBittorrent (mode %s)", rec.hash[:8], rec.name, rec.mode)
        staged = rec.mode is TorrentMode.TIERED or (
            rec.mode is TorrentMode.FINALIZING and rec.finalize_phase in ("stop", "unlink"))
        if staged:
            self._mirror_delete(rec, rep)
            for f in self.state.files_for(rec.hash):  # our symlinks are of no use without the torrent
                if f.status is FileStatus.MOVED:
                    plan = self.plan_move(rec, f)
                    if is_our_symlink(plan.src, plan.dst_qbit):
                        plan.src.unlink()
            left = cleanup_staging(self.s.to_local(rec.staging_path))
            if left:
                log.info("  %d file(s) left in its staging dir %s (not ours to delete)", len(left), rec.staging_path)
        self.state.remove_torrent(rec.hash)
        rep.forgotten.append(rec.hash)

    def _mirror_delete(self, rec: TorrentRecord, rep: StepReport) -> None:
        """Deleted with files (our symlinks are gone too) -> delete the RAID copies we made.
        Deleted without files (symlinks still there) -> keep them."""
        files = self.state.files_for(rec.hash)
        ours = [f for f in files if f.status in ON_RAID and f.created_dst]
        if not ours:
            return
        plans = [self.plan_move(rec, f) for f in ours]
        links_left = sum(1 for p in plans if p.src.is_symlink())
        staged_left = sum(1 for f in files if f.status not in (FileStatus.MOVED, FileStatus.SKIPPED)
                          and self.plan_move(rec, f).src.is_file())
        if self.s.delete_raid_on_torrent_delete == "never" or links_left or staged_left:
            log.info("  keeping its %d RAID file(s) (policy %s, %d symlink(s) and %d staged file(s) still there)",
                     len(ours), self.s.delete_raid_on_torrent_delete, links_left, staged_left)
            return
        raid_root = self.s.to_local(self.raid_root(rec))
        for f, p in zip(ours, plans):
            if not p.dst.is_file() or p.dst.is_symlink():
                continue
            if p.dst.stat().st_size != f.size or file_hash(p.dst) != f.dst_hash:
                log.warning("  not deleting %s: it changed since we wrote it", p.dst)
                continue
            p.dst.unlink()
            rep.raid_deleted.append(str(p.dst))
            log.info("  deleted RAID copy %s (torrent was deleted with its files)", p.dst)
            parent = p.dst.parent
            while parent != raid_root and raid_root in parent.parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
