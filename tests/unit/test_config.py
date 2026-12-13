from pathlib import PurePosixPath

import pytest
from pydantic import ValidationError

from tiered_qbit.config import Settings, parse_size


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os
    for key in list(os.environ):
        if key.startswith("TIERED_"):
            monkeypatch.delenv(key)


@pytest.mark.parametrize(
    "value, expected",
    [
        (123, 123),
        ("123", 123),
        ("1kb", 1000),
        ("1 KiB", 1024),
        ("1.5GiB", int(1.5 * 1024**3)),
        ("2TB", 2 * 1000**4),
    ],
)
def test_parse_size(value, expected):
    assert parse_size(value) == expected


@pytest.mark.parametrize("bad", ["", "GB", "12 parsecs", True])
def test_parse_size_rejects(bad):
    with pytest.raises(ValueError):
        parse_size(bad)


def test_from_kwargs_with_defaults():
    s = Settings(ssd_staging_path="/ssd", ssd_quota_bytes="10GiB")
    assert s.ssd_staging_path == PurePosixPath("/ssd")
    assert s.ssd_quota_bytes == 10 * 1024**3
    assert s.poll_interval_seconds == 10.0
    assert s.qbit_password.get_secret_value() == ""
    assert "secret" not in repr(Settings(ssd_staging_path="/ssd", ssd_quota_bytes=1, qbit_password="secret"))


def test_from_env(monkeypatch):
    monkeypatch.setenv("TIERED_SSD_STAGING_PATH", "/ssd")
    monkeypatch.setenv("TIERED_SSD_QUOTA_BYTES", "500GB")
    monkeypatch.setenv("TIERED_QBIT_PASSWORD", "pw")
    monkeypatch.setenv("TIERED_RAID_PATH_MAP", '{"/data/torrents/": "/raid/torrents"}')
    s = Settings.load()
    assert s.ssd_quota_bytes == 500 * 1000**3
    assert s.qbit_password.get_secret_value() == "pw"
    assert s.raid_path_map == {"/data/torrents": "/raid/torrents"}


def test_yaml_with_env_override(tmp_path, monkeypatch):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "qbit_url: http://qbit:8080\n"
        "ssd_staging_path: /ssd\n"
        "ssd_quota_bytes: 1GiB\n"
        "poll_interval_seconds: 3\n"
        "raid_path_map:\n  /data/tv: /raid/tv\n"
    )
    monkeypatch.setenv("TIERED_POLL_INTERVAL_SECONDS", "7")
    s = Settings.load(cfg)
    assert isinstance(s, Settings)
    assert s.qbit_url == "http://qbit:8080"
    assert s.poll_interval_seconds == 7  # env beats YAML
    assert s.raid_path_map == {"/data/tv": "/raid/tv"}
    assert Settings.load(cfg, poll_interval_seconds=1).poll_interval_seconds == 1  # kwargs beat env


def test_yaml_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        Settings.load(tmp_path / "nope.yaml")


def test_unknown_key_rejected(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("ssd_staging_path: /ssd\nssd_quota_bytes: 1\ntypo_key: 1\n")
    with pytest.raises(ValidationError):
        Settings.load(cfg)


@pytest.mark.parametrize("quota", [0, -5])
def test_quota_must_be_positive(quota):
    with pytest.raises(ValidationError):
        Settings(ssd_staging_path="/ssd", ssd_quota_bytes=quota)


def test_staging_inside_raid_rejected():
    with pytest.raises(ValidationError):
        Settings(ssd_staging_path="/raid/staging", ssd_quota_bytes=1, raid_path_map={"/data": "/raid"})


def test_raid_path_for_longest_prefix():
    s = Settings(
        ssd_staging_path="/ssd",
        ssd_quota_bytes=1,
        raid_path_map={"/data": "/raid/all", "/data/tv": "/raid/tv"},
    )
    assert s.raid_path_for("/data/tv/Show S01") == "/raid/tv/Show S01"
    assert s.raid_path_for("/data/tv") == "/raid/tv"
    assert s.raid_path_for("/data/movies") == "/raid/all/movies"
    assert s.raid_path_for("/database") is None
    assert s.raid_path_for("/elsewhere") is None
