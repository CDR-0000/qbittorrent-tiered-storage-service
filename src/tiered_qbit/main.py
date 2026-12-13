"""Service entry point: `tiered-qbit [-c config.yaml] [--once | --healthcheck]`."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .config import Settings
from .qbit import QbitClient
from .service import Service
from .state import StateStore

log = logging.getLogger("tiered_qbit")

DEFAULT_CONFIG = Path("/config/config.yaml")


def _connect(settings: Settings, stop: threading.Event) -> QbitClient | None:
    """Log in to qBit, retrying with back-off (qBit may still be starting)."""
    delay = 2.0
    while not stop.is_set():
        client = QbitClient.from_settings(settings)
        try:
            client.login()
            log.info("connected to qBittorrent %s (WebAPI %s) at %s",
                     client.app_version(), client.webapi_version(), settings.qbit_url)
            return client
        except Exception as e:  # noqa: BLE001 - any failure: report and retry
            log.warning("cannot reach qBittorrent at %s (%s: %s); retrying in %.0f s",
                        settings.qbit_url, type(e).__name__, e, delay)
            stop.wait(delay)
            delay = min(delay * 2, 60)
    return None


def _safe_console() -> None:
    """Never lose a log line to a character the console cannot encode.

    Torrent names often carry emoji; that is fine with UTF-8 (the Docker image). But a
    file name with bytes that are not valid UTF-8 (read back as surrogates), or a console
    in a legacy code page, would make logging drop the whole line with an encoding
    error. Such characters are written as escapes instead."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass


def _beat(settings: Settings) -> None:
    if settings.heartbeat_path:
        try:
            settings.heartbeat_path.touch()
        except OSError as e:
            log.debug("heartbeat: %s", e)


def _sleep(seconds: float, stop: threading.Event, wake: threading.Event) -> bool:
    """Wait up to `seconds`; return early when `wake` is set. True if asked to stop."""
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        if stop.wait(min(left, 0.25)):
            return True
        if wake.is_set():
            wake.clear()
            return False
    return stop.is_set()


def run(settings: Settings, once: bool = False, stop: threading.Event | None = None) -> None:
    stop = stop or threading.Event()
    client = _connect(settings, stop)
    if client is None:
        return
    with StateStore(settings.state_db_path) as state:
        service = Service(settings, client, state)
        service.check_startup()
        try:
            while True:
                try:
                    service.step()
                    _beat(settings)
                except Exception:
                    log.exception("step failed")
                if once or _sleep(settings.poll_interval_seconds, stop, service.move_done):
                    break
        finally:
            if service.moves_in_flight():
                log.info("stopping; waiting for the running copy to finish (it is swapped in on the next start)")
            else:
                log.info("stopping")
            service.close(wait=True)


def healthcheck(settings: Settings) -> int:
    """Exit 0 if the service completed a step recently (for Docker HEALTHCHECK)."""
    hb = settings.heartbeat_path
    if hb is None:
        print("no heartbeat_path configured")
        return 0
    try:
        age = time.time() - hb.stat().st_mtime
    except FileNotFoundError:
        print(f"no heartbeat yet at {hb}")
        return 1
    limit = max(3 * settings.poll_interval_seconds, 60)
    print(f"last step {age:.0f} s ago (limit {limit:.0f} s)")
    return 0 if age <= limit else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tiered-qbit")
    parser.add_argument("-c", "--config", type=Path,
                        help="YAML config file (env vars TIERED_* override it). Default: $TIERED_CONFIG_FILE, "
                             f"else {DEFAULT_CONFIG} if it exists")
    parser.add_argument("--once", action="store_true", help="run one step and exit")
    parser.add_argument("--healthcheck", action="store_true", help="exit 0 if the service is stepping")
    args = parser.parse_args(argv)

    config = args.config or (Path(os.environ["TIERED_CONFIG_FILE"]) if os.environ.get("TIERED_CONFIG_FILE")
                             else DEFAULT_CONFIG if DEFAULT_CONFIG.is_file() else None)
    settings = Settings.load(config)
    if args.healthcheck:
        sys.exit(healthcheck(settings))

    _safe_console()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if config:
        log.info("config file: %s", config)

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run(settings, once=args.once, stop=stop)


if __name__ == "__main__":
    main()
