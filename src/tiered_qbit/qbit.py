"""Thin wrapper over the qBittorrent WebUI API calls the service needs."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import qbittorrentapi

from .config import Settings

# qBittorrent file priorities.
PRIO_SKIP = 0
PRIO_NORMAL = 1
PRIO_HIGH = 6
PRIO_MAX = 7


@dataclass(frozen=True)
class TorrentInfo:
    hash: str
    name: str
    state: str
    progress: float
    save_path: str
    download_path: str
    content_path: str
    category: str
    size: int
    amount_left: int
    auto_tmm: bool
    added_on: float
    has_metadata: bool
    num_seeds: int = 0
    num_leechs: int = 0

    @classmethod
    def from_api(cls, t: Any) -> "TorrentInfo":
        return cls(
            hash=t["hash"],
            name=t["name"],
            state=t["state"],
            progress=float(t["progress"]),
            save_path=t["save_path"],
            download_path=t.get("download_path", "") or "",
            content_path=t.get("content_path", "") or "",
            category=t.get("category", "") or "",
            size=int(t["size"]),
            amount_left=int(t.get("amount_left", 0)),
            auto_tmm=bool(t.get("auto_tmm", False)),
            added_on=float(t.get("added_on", 0)),
            has_metadata=bool(t.get("has_metadata", t["state"] not in ("metaDL", "forcedMetaDL"))),
            num_seeds=int(t.get("num_seeds", 0)),
            num_leechs=int(t.get("num_leechs", 0)),
        )


@dataclass(frozen=True)
class FileInfo:
    index: int
    name: str  # path relative to the torrent's save path
    size: int
    progress: float
    priority: int

    @classmethod
    def from_api(cls, f: Any) -> "FileInfo":
        return cls(
            index=int(f["index"]),
            name=f["name"],
            size=int(f["size"]),
            progress=float(f["progress"]),
            priority=int(f["priority"]),
        )


def _join(hashes: str | Iterable[str]) -> str | list[str]:
    return hashes if isinstance(hashes, str) else list(hashes)


class QbitClient:
    def __init__(self, url: str, username: str, password: str, verify_tls: bool = True):
        self.api = qbittorrentapi.Client(
            host=url,
            username=username,
            password=password,
            VERIFY_WEBUI_CERTIFICATE=verify_tls,
            REQUESTS_ARGS={"timeout": (5, 30)},
        )

    @classmethod
    def from_settings(cls, s: Settings) -> "QbitClient":
        return cls(s.qbit_url, s.qbit_username, s.qbit_password.get_secret_value(), s.qbit_verify_tls)

    # --- session / app ---
    def login(self) -> None:
        self.api.auth_log_in()

    def app_version(self) -> str:
        return str(self.api.app_version())

    def webapi_version(self) -> str:
        return str(self.api.app_web_api_version())

    def preferences(self) -> dict[str, Any]:
        return dict(self.api.app_preferences())

    def set_preferences(self, prefs: dict[str, Any]) -> None:
        self.api.app_set_preferences(prefs=prefs)

    # --- reading ---
    def torrents(self, hashes: str | Iterable[str] | None = None, category: str | None = None) -> list[TorrentInfo]:
        kwargs: dict[str, Any] = {}
        if hashes is not None:
            kwargs["torrent_hashes"] = _join(hashes)
        if category is not None:
            kwargs["category"] = category
        return [TorrentInfo.from_api(t) for t in self.api.torrents_info(**kwargs)]

    def torrent(self, torrent_hash: str) -> TorrentInfo | None:
        found = self.torrents(hashes=torrent_hash)
        return found[0] if found else None

    def files(self, torrent_hash: str) -> list[FileInfo]:
        return [FileInfo.from_api(f) for f in self.api.torrents_files(torrent_hash=torrent_hash)]

    def piece_size(self, torrent_hash: str) -> int:
        return int(self.api.torrents_properties(torrent_hash=torrent_hash)["piece_size"])

    # --- changing ---
    def add_torrent(self, torrent_bytes: bytes, **options: Any) -> None:
        result = self.api.torrents_add(torrent_files=torrent_bytes, **options)
        # WebAPI >= 2.13 returns a JSON summary; older versions return "Ok." / "Fails.".
        if hasattr(result, "get") and "failure_count" in result:
            ok = int(result.get("failure_count", 0)) == 0 and int(result.get("success_count", 0)) > 0
        else:
            ok = str(result).strip().lower() in ("ok.", "ok")
        if not ok:
            raise RuntimeError(f"qBittorrent refused the torrent: {result!r}")

    def add_magnet(self, uri: str, **options: Any) -> None:
        self.api.torrents_add(urls=uri, **options)

    def set_auto_management(self, hashes: str | Iterable[str], enable: bool) -> None:
        self.api.torrents_set_auto_management(enable=enable, torrent_hashes=_join(hashes))

    def set_download_limit(self, hashes: str | Iterable[str], bytes_per_second: int) -> None:
        self.api.torrents_set_download_limit(limit=bytes_per_second, torrent_hashes=_join(hashes))

    def set_file_priority(self, torrent_hash: str, file_ids: Sequence[int], priority: int) -> None:
        if file_ids:
            self.api.torrents_file_priority(torrent_hash=torrent_hash, file_ids=list(file_ids), priority=priority)

    def set_location(self, hashes: str | Iterable[str], location: str) -> None:
        self.api.torrents_set_location(location=location, torrent_hashes=_join(hashes))

    def set_download_path(self, hashes: str | Iterable[str], path: str) -> None:
        self.api.torrents_set_download_path(path=path, torrent_hashes=_join(hashes))

    def pause(self, hashes: str | Iterable[str]) -> None:
        self.api.torrents_stop(torrent_hashes=_join(hashes))

    def resume(self, hashes: str | Iterable[str]) -> None:
        self.api.torrents_start(torrent_hashes=_join(hashes))

    def recheck(self, hashes: str | Iterable[str]) -> None:
        self.api.torrents_recheck(torrent_hashes=_join(hashes))

    def categories(self) -> dict[str, Any]:
        return dict(self.api.torrents_categories())

    def create_category(self, name: str, save_path: str = "") -> None:
        self.api.torrents_create_category(name=name, save_path=save_path)

    def set_category(self, hashes: str | Iterable[str], category: str) -> None:
        self.api.torrents_set_category(category=category, torrent_hashes=_join(hashes))

    def reannounce(self, hashes: str | Iterable[str]) -> None:
        self.api.torrents_reannounce(torrent_hashes=_join(hashes))

    def add_peers(self, hashes: str | Iterable[str], peers: Iterable[str]) -> None:
        self.api.torrents_add_peers(peers=list(peers), torrent_hashes=_join(hashes))

    def delete(self, hashes: str | Iterable[str], delete_files: bool) -> None:
        self.api.torrents_delete(delete_files=delete_files, torrent_hashes=_join(hashes))
