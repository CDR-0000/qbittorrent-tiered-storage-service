from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from harness import (
    SEEDER, TEST_QBIT, Payload, container_ip, data_root, disk_usage, load_env, make_torrent, try_client, wait_for,
)

from tiered_qbit.config import Settings
from tiered_qbit.qbit import QbitClient
from tiered_qbit.service import Service, StepReport
from tiered_qbit.state import FileStatus, StateStore

SEEDED_STATES = {"uploading", "stalledUP", "queuedUP", "forcedUP"}


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/integration" in str(item.fspath).replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def env() -> dict[str, str]:
    return load_env()


def _client(env, inst) -> QbitClient:
    url = env.get(inst.url_key, inst.default_url)
    pw = env.get(inst.password_key, "")
    if try_client(url, pw) is None:
        pytest.skip(f"{inst.container} not reachable at {url}; run `docker compose up -d` and testenv/bootstrap.py")
    c = QbitClient(url, "admin", pw)
    c.login()
    return c


@pytest.fixture(scope="session")
def qbit(env) -> QbitClient:
    """Client for the test instance (the one the service manages)."""
    return _client(env, TEST_QBIT)


@pytest.fixture(scope="session")
def seeder(env) -> QbitClient:
    return _client(env, SEEDER)


@pytest.fixture(scope="session")
def root(env) -> Path:
    return data_root(env)


@dataclass
class SwarmTorrent:
    hash: str
    name: str
    payload: Payload
    data: bytes


@pytest.fixture
def swarm(qbit, seeder, root) -> Iterator["Swarm"]:
    s = Swarm(qbit, seeder, root)
    yield s
    s.cleanup()


class Swarm:
    """Puts generated payloads on the seeder and the matching torrents on the test qBit.

    Paths as the test qBit sees them:
      final ("ARR category") path: /data/raid/<run_id>
      SSD staging root:            /data/ssd/<run_id>   (service puts each torrent in <root>/<hash>)
    """

    def __init__(self, qbit: QbitClient, seeder: QbitClient, root: Path):
        self.qbit, self.seeder, self.root = qbit, seeder, root
        self.run_id = uuid.uuid4().hex[:8]
        self.seed_dir = root / "seeder" / "data" / "payloads" / self.run_id
        self.final_path = f"/data/raid/{self.run_id}"
        self.staging_root = f"/data/ssd/{self.run_id}"
        self.host_final = root / "data" / "raid" / self.run_id
        self.host_staging = root / "data" / "ssd" / self.run_id
        self.hashes: list[str] = []
        self._progress_seen: dict[str, tuple[int, float]] = {}  # hash -> (amount_left, since)
        self._torrent_data: dict[str, bytes] = {}
        self.seeder_peer = f"{container_ip(SEEDER.container)}:{SEEDER.torrent_port}"
        self.qbit_peer = f"{container_ip(TEST_QBIT.container)}:{TEST_QBIT.torrent_port}"
        leftovers = [t.hash for t in qbit.torrents()]
        if leftovers:  # the service manages everything in the test qBit, so start clean
            qbit.delete(leftovers, delete_files=True)
            wait_for(lambda: not qbit.torrents(), timeout=30, what="leftover torrents to go")

    def seed(self, make, *args, piece_size: int | None = None, private: bool = True, **kwargs) -> SwarmTorrent:
        payload = make(self.seed_dir, *args, **kwargs)
        data, ih = make_torrent(payload, piece_size=piece_size, private=private)
        self.hashes.append(ih)
        self._torrent_data[ih] = data
        self.seeder.add_torrent(data, save_path=f"/data/payloads/{self.run_id}", is_paused=False)
        t = wait_for(lambda: (t := self.seeder.torrent(ih)) and t.progress == 1.0 and t.state in SEEDED_STATES
                     and t, timeout=120, what=f"seeder to seed {ih[:8]}")
        return SwarmTorrent(ih, t.name, payload, data)

    def add(self, st: SwarmTorrent, **options) -> None:
        """Add to the test qBit the way an ARR app would: to its final path, not stopped."""
        options.setdefault("save_path", self.final_path)
        if options["save_path"] is None:  # e.g. ATM with a category decides the path
            del options["save_path"]
        else:
            options.setdefault("use_auto_torrent_management", False)
        self.qbit.add_torrent(st.data, **options)
        wait_for(lambda: self.qbit.torrent(st.hash), timeout=30, what=f"test qBit to list {st.hash[:8]}")
        self.connect(st.hash)

    def connect(self, ih: str) -> None:
        self.qbit.add_peers(ih, [self.seeder_peer])

    def keep_connected(self) -> None:
        """Keep torrents that want data connected to the seeder.

        When a torrent has every wanted piece, the seeder and the test qBit are both
        seeds and libtorrent drops the connection. The seeder then remembers the test
        qBit as a seed and will not connect to it again, and the test qBit's own
        reconnects back off. So:
          * whenever a torrent wants data and has no seed, add the peer on both sides;
          * if it still makes no progress for 5 s, re-add the torrent on the seeder
            (fresh peer list, data already there) and connect again.
        """
        now = time.monotonic()
        for t in self.qbit.torrents():
            if t.state not in ("stalledDL", "metaDL", "forcedMetaDL", "downloading"):
                self._progress_seen.pop(t.hash, None)
                continue
            if t.num_seeds == 0:
                self.connect(t.hash)
                if t.hash in self._torrent_data:
                    self.seeder.add_peers(t.hash, [self.qbit_peer])
            left, since = self._progress_seen.get(t.hash, (None, now))
            if left != t.amount_left:
                self._progress_seen[t.hash] = (t.amount_left, now)
            elif now - since > 5 and t.hash in self._torrent_data:
                live_log(f"harness: {t.hash[:8]} no progress for {now - since:.0f}s, re-adding it on the seeder")
                self._reseed(t.hash)
                self._progress_seen[t.hash] = (t.amount_left, time.monotonic())

    def _reseed(self, ih: str) -> None:
        self.seeder.delete(ih, delete_files=False)
        wait_for(lambda: self.seeder.torrent(ih) is None, timeout=30, what="seeder to drop torrent")
        self.seeder.add_torrent(self._torrent_data[ih], save_path=f"/data/payloads/{self.run_id}",
                                is_paused=False, is_skip_checking=True)
        wait_for(lambda: (t := self.seeder.torrent(ih)) and t.state in SEEDED_STATES, timeout=60,
                 what="seeder to seed again")
        self.seeder.add_peers(ih, [self.qbit_peer])
        self.connect(ih)

    def host_staging_dir(self, ih: str) -> Path:
        return self.host_staging / ih

    def cleanup(self) -> None:
        for client in (self.qbit, self.seeder):
            try:
                if self.hashes:
                    client.delete(self.hashes, delete_files=True)
            except Exception:
                pass
        time.sleep(0.5)
        for d in (self.seed_dir, self.host_staging, self.host_final):
            shutil.rmtree(d, ignore_errors=True)


# --- running the service ---

@pytest.fixture
def make_service(qbit, swarm, tmp_path) -> Callable[..., Service]:
    stores: list[StateStore] = []

    services: list[Service] = []

    def make(quota: int, policy: str = "direct", margin: float = 1.0, db: Path | None = None, **extra) -> Service:
        settings = Settings(
            qbit_path_map={"/data": str(swarm.root / "data")},
            **extra,
            ssd_staging_path=swarm.staging_root,
            ssd_quota_bytes=quota,
            oversize_policy=policy,
            boundary_margin_pieces=margin,
            poll_interval_seconds=0.5,
            state_db_path=db or tmp_path / "state.sqlite3",
        )
        store = StateStore(settings.state_db_path)
        stores.append(store)
        svc = Service(settings, qbit, store)
        services.append(svc)
        return svc

    yield make
    for svc in services:
        svc.close(wait=True)
    for s in stores:
        try:
            s.close()
        except Exception:
            pass


@dataclass
class DiskSample:
    allocated: int
    apparent: int
    hidden: dict[str, int]
    committed: int


@dataclass
class Run:
    reports: list[StepReport] = field(default_factory=list)
    samples: list[DiskSample] = field(default_factory=list)

    @property
    def max_allocated(self) -> int:
        return max((s.allocated for s in self.samples), default=0)

    @property
    def max_hidden(self) -> int:
        return max((sum(s.hidden.values()) for s in self.samples), default=0)


def drive(service: Service, swarm: Swarm, until: Callable[[], bool], timeout: float = 180,
          interval: float = 0.25, run: Run | None = None,
          after_step: Callable[[StepReport], None] | None = None) -> Run:
    """Step the service, keep peers connected, and sample SSD usage."""
    run = run or Run()
    deadline = time.monotonic() + timeout
    while True:
        rep = service.step()
        run.reports.append(rep)
        if after_step:
            after_step(rep)
        swarm.keep_connected()
        alloc, apparent, hidden = disk_usage(swarm.host_staging)
        run.samples.append(DiskSample(alloc, apparent, hidden, rep.committed))
        if until():
            return run
        if time.monotonic() > deadline:
            raise TimeoutError(f"service did not finish in {timeout}s; last report {rep}\n{debug_dump(service)}")
        time.sleep(interval)


def report_line(name: str, run: Run, quota: int) -> str:
    return (f"{name}: steps={len(run.reports)} max_allocated={run.max_allocated / 2**20:.2f} MiB "
            f"quota={quota / 2**20:.2f} MiB max_hidden(.parts)={run.max_hidden / 2**20:.2f} MiB")


LIVE_LOG = Path(__file__).resolve().parents[2] / "testenv" / "logs" / "live.log"
_FMT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def live_log(line: str) -> None:
    logging.getLogger("tests").info(line)


def log_result(line: str) -> None:
    live_log("RESULT " + line)
    out = Path(os.environ.get("TIERED_TEST_LOG", "/tmp/tiered-qbit-integration.log"))
    with out.open("a") as fh:
        fh.write(line + "\n")
    print(line)


def pytest_configure(config):
    """Append service and harness logs (INFO) to testenv/logs/live.log for watching live."""
    LIVE_LOG.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(LIVE_LOG, mode="a")
    handler.setFormatter(logging.Formatter(_FMT))
    handler.setLevel(logging.INFO)
    for name in ("tiered_qbit", "tests"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.INFO)
        lg.addHandler(handler)


@pytest.fixture(autouse=True)
def _announce_test(request):
    live_log(f"===== start {request.node.nodeid}")
    yield
    live_log(f"===== end {request.node.nodeid}")


def debug_dump(service: Service) -> str:
    lines = []
    for t in service.qbit.torrents():
        lines.append(f"qbit {t.hash[:8]} state={t.state} progress={t.progress:.3f} save={t.save_path} "
                     f"atm={t.auto_tmm}")
        db = {f.file_index: f for f in service.state.files_for(t.hash)}
        for f in service.qbit.files(t.hash):
            d = db.get(f.index)
            lines.append(f"   [{f.index}] prio={f.priority} progress={f.progress:.4f} size={f.size} "
                         f"db={d.status if d else None}")
    return "\n".join(lines)


def open_deleted_files(container: str, under: str) -> list[str]:
    """Files under `under` that a process in the container still holds open after they were deleted."""
    out = subprocess.run(["docker", "exec", container, "sh", "-c", "ls -l /proc/[0-9]*/fd/ 2>/dev/null"],
                         capture_output=True, text=True).stdout
    return [line.split("-> ", 1)[1] for line in out.splitlines()
            if "-> " in line and "(deleted)" in line and line.split("-> ", 1)[1].startswith(under)]
