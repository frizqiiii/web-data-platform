"""Unit tests for the heartbeat/healthcheck and the scheduler settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError
from scheduler import healthcheck
from scheduler.config import SchedulerSettings
from scheduler.heartbeat import heartbeat_age, is_healthy, write_heartbeat

DB = "postgresql+asyncpg://u:p@localhost:5432/db"
REDIS = "redis://localhost:6379/0"


def _settings(**kw: object) -> SchedulerSettings:
    return SchedulerSettings(  # type: ignore[call-arg]
        _env_file=None,
        database_url=DB,  # type: ignore[arg-type]
        redis_url=REDIS,  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


def test_heartbeat_roundtrip_and_age(tmp_path: Path) -> None:
    path = str(tmp_path / "hb")
    write_heartbeat(path, now=1000.0)
    assert heartbeat_age(path, now=1012.0) == 12.0
    assert is_healthy(path, 30, now=1012.0)
    assert not is_healthy(path, 30, now=1031.0)


def test_missing_or_corrupt_heartbeat_is_unhealthy(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    assert not is_healthy(str(path), 30)
    path.write_text("not a number")
    assert heartbeat_age(str(path)) is None and not is_healthy(str(path), 30)


def test_healthcheck_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = str(tmp_path / "hb")
    monkeypatch.setenv("HEARTBEAT_PATH", path)
    monkeypatch.setenv("HEARTBEAT_MAX_AGE_SECONDS", "30")
    assert healthcheck.main() == 1  # no heartbeat yet
    write_heartbeat(path)
    assert healthcheck.main() == 0
    write_heartbeat(path, now=1.0)  # ancient
    assert healthcheck.main() == 1


def test_defaults_are_valid() -> None:
    s = _settings()
    assert (s.poll_interval_seconds, s.batch_size, s.job_default_max_attempts) == (5.0, 50, 3)


def test_missing_database_url_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        SchedulerSettings(_env_file=None, redis_url=REDIS)  # type: ignore[call-arg,arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        {"poll_interval_seconds": 0},
        {"poll_interval_seconds": 61},
        {"batch_size": 0},
        {"job_default_max_attempts": 11},
        {"heartbeat_max_age_seconds": 5.0, "poll_interval_seconds": 5.0},
    ],
)
def test_invalid_settings_are_rejected(bad: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        _settings(**bad)
