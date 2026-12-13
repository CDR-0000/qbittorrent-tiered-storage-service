"""Helpers for integration tests against the throwaway containers in testenv/."""

from __future__ import annotations

import json
import os
import random
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import qbittorrentapi
import torf

REPO = Path(__file__).resolve().parents[2]
ENV_FILE = REPO / "testenv" / ".env"
MiB = 1024 * 1024

# Keep the test instances talking only to each other.
ISOLATION_PREFS: dict[str, Any] = {
    "dht": False,
    "pex": False,
    "lsd": False,
    "upnp": False,
    "queueing_enabled": False,
    "anonymous_mode": False,
    # TCP only: libtorrent's uTP between the two containers crawled at ~1 MB/s.
    "bittorrent_protocol": 1,
}


@dataclass(frozen=True)
class Instance:
    container: str
    url_key: str
    password_key: str
    default_url: str
    torrent_port: int
    extra_prefs: dict[str, Any] = field(default_factory=dict)


TEST_QBIT = Instance("qbt-tiered-test", "QBT_URL", "QBT_PASSWORD", "http://localhost:18080", 16881,
                     {"save_path": "/data/raid", "temp_path_enabled": False,
                      # Intake relies on new torrents stopping once metadata is known.
                      "torrent_stop_condition": "MetadataReceived", "add_stopped_enabled": False,
                      # 2 = POSIX-compliant disk IO. The default (mmap, libtorrent 2) fails with
                      # "partfile_write ... file too short" when skipped files are re-enabled.
                      "disk_io_type": 2})
SEEDER = Instance("qbt-tiered-seeder", "QBT_SEEDER_URL", "QBT_SEEDER_PASSWORD", "http://localhost:18081", 16882,
                  {"save_path": "/data"})
INSTANCES = (TEST_QBIT, SEEDER)


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if k.startswith("QBT_")})
    return env


def data_root(env: dict[str, str]) -> Path:
    return Path(os.path.expanduser(env.get("QBT_TEST_ROOT", "~/qbt-tiered-test")))


def try_client(url: str, password: str, username: str = "admin") -> qbittorrentapi.Client | None:
    if not password:
        return None
    client = qbittorrentapi.Client(host=url, username=username, password=password,
                                   REQUESTS_ARGS={"timeout": (3, 30)})
    try:
        client.auth_log_in()
    except (qbittorrentapi.LoginFailed, qbittorrentapi.APIConnectionError, qbittorrentapi.Forbidden403Error):
        return None
    return client


def container_ip(container: str) -> str:
    out = subprocess.run(
        ["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container],
        capture_output=True, text=True, check=True,
    ).stdout
    nets = json.loads(out)
    return next(iter(nets.values()))["IPAddress"]


T = TypeVar("T")


def wait_for(fn: Callable[[], T], timeout: float, interval: float = 1.0, what: str = "condition") -> T:
    deadline = time.monotonic() + timeout
    last: T | None = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout}s waiting for {what}; last value: {last!r}")


# --- payloads and torrents ---

@dataclass(frozen=True)
class Payload:
    path: Path               # file or top-level folder on the host
    files: dict[str, int]    # path relative to the torrent's save path -> size


def _write_random(path: Path, size: int, rng: random.Random) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    chunk = 4 * MiB
    with path.open("wb") as fh:
        left = size
        while left:
            n = min(chunk, left)
            fh.write(rng.randbytes(n))
            left -= n


def make_season(root: Path, name: str, episodes: int = 6, min_size: int = 20 * MiB, max_size: int = 200 * MiB,
                seed: int = 1) -> Payload:
    rng = random.Random(seed)
    files: dict[str, int] = {}
    for ep in range(1, episodes + 1):
        rel = f"{name}/{name}.E{ep:02d}.mkv"
        size = rng.randint(min_size, max_size)
        _write_random(root / rel, size, rng)
        files[rel] = size
    return Payload(root / name, files)


def make_single(root: Path, name: str, size: int = 50 * MiB, seed: int = 2) -> Payload:
    rng = random.Random(seed)
    rel = f"{name}.mkv"
    _write_random(root / rel, size, rng)
    return Payload(root / rel, {rel: size})


def make_torrent(payload: Payload, piece_size: int | None = None, private: bool = True) -> tuple[bytes, str]:
    """Torrent with no trackers. Returns (bytes, info hash)."""
    t = torf.Torrent(path=payload.path, private=private, trackers=[], created_by="tiered-qbit tests")
    if piece_size:
        t.piece_size = piece_size
    t.generate()
    return t.dump(), t.infohash


def disk_usage(path: Path) -> tuple[int, int, dict[str, int]]:
    """(allocated bytes, apparent bytes, allocated bytes per hidden file) under path."""
    allocated = apparent = 0
    hidden: dict[str, int] = {}
    for dirpath, _dirs, names in os.walk(path):
        for n in names:
            try:
                st = os.lstat(os.path.join(dirpath, n))
            except FileNotFoundError:
                continue
            allocated += st.st_blocks * 512
            apparent += st.st_size
            if n.startswith("."):
                hidden[n] = st.st_blocks * 512
    return allocated, apparent, hidden


def make_files(root: Path, name: str, sizes: list[int], seed: int = 3) -> Payload:
    """Multi-file torrent folder with exact file sizes (files f00.bin, f01.bin, ...)."""
    rng = random.Random(seed)
    files: dict[str, int] = {}
    for i, size in enumerate(sizes):
        rel = f"{name}/f{i:02d}.bin"
        _write_random(root / rel, size, rng)
        files[rel] = size
    return Payload(root / name, files)
