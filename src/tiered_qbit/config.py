"""Settings, read from environment variables (prefix TIERED_) and/or a YAML file.

Precedence, highest first: keyword arguments, environment variables, YAML file,
defaults. Nested values in env vars use "__", and dicts can be given as JSON,
e.g. TIERED_RAID_PATH_MAP='{"/data/torrents": "/raid/torrents"}'.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

ENV_PREFIX = "TIERED_"

_SIZE_UNITS = {
    "": 1, "b": 1,
    "k": 1000, "kb": 1000, "kib": 1024,
    "m": 1000**2, "mb": 1000**2, "mib": 1024**2,
    "g": 1000**3, "gb": 1000**3, "gib": 1024**3,
    "t": 1000**4, "tb": 1000**4, "tib": 1024**4,
}


def parse_size(value: int | str) -> int:
    """Turn 500000, "500GB", "1.5 TiB" into a byte count."""
    if isinstance(value, bool):
        raise ValueError("size cannot be a boolean")
    if isinstance(value, int):
        return value
    text = str(value).strip().lower().replace(" ", "")
    number = text.rstrip("abcdefghijklmnopqrstuvwxyz")
    unit = text[len(number):]
    if not number or unit not in _SIZE_UNITS:
        raise ValueError(f"cannot parse size {value!r}")
    return int(float(number) * _SIZE_UNITS[unit])


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="forbid")

    qbit_url: str = "http://localhost:8080"
    qbit_username: str = "admin"
    qbit_password: SecretStr = SecretStr("")
    qbit_verify_tls: bool = True

    # Where qBit writes while downloading (path as qBit sees it).
    ssd_staging_path: PurePosixPath
    # Prefix map from a final (ARR-facing) save path to the RAID path it lives on,
    # e.g. {"/data/torrents": "/raid/torrents"}. Longest prefix wins.
    raid_path_map: dict[str, str] = Field(default_factory=dict)
    ssd_quota_bytes: int = Field(gt=0)

    # A file too big to ever fit the quota: "direct" leaves its whole torrent untiered
    # (downloads straight to its original save path); "hold" keeps that file skipped.
    oversize_policy: Literal["direct", "hold"] = "direct"
    # Pieces reserved per boundary between a skipped file and an admitted one (see scheduler.py).
    boundary_margin_pieces: float = Field(default=1.0, ge=0)

    # Moving finished files from the SSD to the RAID.
    # qBit path prefix -> path prefix as this service sees it (both empty = same paths,
    # e.g. when the service container has the same mounts as qBit's).
    qbit_path_map: dict[str, str] = Field(default_factory=dict)
    max_concurrent_moves: int = Field(default=1, ge=1)   # SMR drives hate concurrent writes
    move_bandwidth_bytes: int | None = None               # bytes/s cap per copy, None = unlimited
    # Stop the torrent while its file is swapped for a symlink. Off: the swap is one atomic
    # rename to an identical file, and measurements (qBit 5.3.1 / libtorrent 2.1.3, POSIX and
    # mmap disk IO) showed no error and no SSD file left open; a stop only drops every peer.
    # A fallback for other qBit versions, deliberately not in the examples.
    swap_pause: bool = False
    # When to swap a moved file's SSD copy for a symlink. Only matters with swap_pause on
    # (each swap then stops the torrent); with the default no-stop swap, per_file frees SSD
    # room sooner, so batched is a fallback and deliberately not in the examples:
    #   per_file  right after each file is copied to the RAID.
    #   batched   copy each file at once, but keep the SSD copy (it still counts against the
    #             quota) and swap a torrent's copied files together, in one stop, once
    #             swap_batch_bytes of copies are waiting, or when the quota is full and nothing
    #             is downloading. A torrent whose files are all copied is handed back without
    #             any swap. Fewer stops, at the cost of SSD room for downloading.
    swap_mode: Literal["per_file", "batched"] = "per_file"
    swap_batch_bytes: int | None = None   # batched: default half of ssd_quota_bytes
    move_retry_seconds: float = Field(default=300.0, gt=0)      # after an I/O error (RAID full, ...)
    conflict_retry_seconds: float = Field(default=3600.0, gt=0)  # after a conflict needing a person

    # Hand fully moved torrents back to qBit at their RAID path. Off = they keep
    # seeding through the symlinks in the staging dir (useful for debugging).
    finalize_enabled: bool = True
    # While staged, a torrent is put in this category (ATM off) so Sonarr/Radarr do not
    # import it from the SSD; its own category comes back at finalize.
    hide_from_arr: bool = True
    staging_category: str = "tiered-staging"
    # A staged torrent removed from qBit: "mirror" deletes the RAID copies we made if its
    # files were deleted too (our symlinks are gone); "never" always keeps them.
    delete_raid_on_torrent_delete: Literal["mirror", "never"] = "mirror"

    # Startup: set the qBit preferences this service needs (only torrent_stop_condition)
    # instead of just warning. Off by default: your qBit settings are yours.
    apply_qbit_prefs: bool = False
    # Touched after every step; `tiered-qbit --healthcheck` checks its age.
    heartbeat_path: Path | None = None

    poll_interval_seconds: float = Field(default=10.0, gt=0)
    state_db_path: Path = Path("tiered_qbit.sqlite3")
    log_level: str = "INFO"

    @field_validator("ssd_quota_bytes", mode="before")
    @classmethod
    def _parse_quota(cls, v: Any) -> int:
        return parse_size(v)

    @field_validator("swap_batch_bytes", mode="before")
    @classmethod
    def _parse_batch(cls, v: Any) -> int | None:
        return None if v in (None, "", 0, "0") else parse_size(v)

    @property
    def swap_batch_limit(self) -> int:
        return self.swap_batch_bytes or self.ssd_quota_bytes // 2

    @field_validator("move_bandwidth_bytes", mode="before")
    @classmethod
    def _parse_bw(cls, v: Any) -> int | None:
        return None if v in (None, "", 0, "0") else parse_size(v)

    @field_validator("raid_path_map", "qbit_path_map")
    @classmethod
    def _normalise_map(cls, v: dict[str, str]) -> dict[str, str]:
        return {str(PurePosixPath(k)): str(PurePosixPath(val)) for k, val in v.items()}

    @field_validator("log_level")
    @classmethod
    def _upper_level(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _check_staging_not_in_raid(self) -> "Settings":
        staging = self.ssd_staging_path
        for raid in map(PurePosixPath, self.raid_path_map.values()):
            if staging == raid or raid in staging.parents:
                raise ValueError(f"ssd_staging_path {staging} is inside RAID path {raid}")
        return self

    def raid_path_for(self, save_path: str) -> str | None:
        """Map a final save path to its RAID location, or None if it is not mapped."""
        p = PurePosixPath(save_path)
        for src in sorted(self.raid_path_map, key=len, reverse=True):
            sp = PurePosixPath(src)
            if p == sp or sp in p.parents:
                return str(PurePosixPath(self.raid_path_map[src]) / p.relative_to(sp))
        return None

    def to_local(self, qbit_path: str) -> Path:
        """Translate a path as qBit sees it into a path this process can open."""
        p = PurePosixPath(qbit_path)
        for src in sorted(self.qbit_path_map, key=len, reverse=True):
            sp = PurePosixPath(src)
            if p == sp or sp in p.parents:
                return Path(self.qbit_path_map[src]) / p.relative_to(sp)
        return Path(str(p))

    @classmethod
    def load(cls, yaml_path: str | Path | None = None, **overrides: Any) -> "Settings":
        """Build settings from env vars, with an optional YAML file below them."""
        if yaml_path is None:
            return cls(**overrides)
        path = Path(yaml_path)
        if not path.is_file():
            raise FileNotFoundError(path)

        class _WithYaml(cls):  # type: ignore[valid-type, misc]
            model_config = SettingsConfigDict(**{**cls.model_config, "yaml_file": path})

            @classmethod
            def settings_customise_sources(
                c, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (init_settings, env_settings, YamlConfigSettingsSource(settings_cls), file_secret_settings)

        return _WithYaml(**overrides)
