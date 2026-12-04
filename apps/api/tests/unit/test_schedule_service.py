"""Pure unit tests for schedule_service (no database).

`apply_update`, `pause` and `resume` only mutate an object, so a plain
(unpersisted) `Schedule` instance is enough.
"""

import uuid
from datetime import UTC, datetime

import pytest
from app.models.schedule import Schedule
from app.schemas.schedule import ScheduleCreate, ScheduleUpdate
from app.services.schedule_service import (
    InvalidScheduleDefinition,
    apply_update,
    compute_definition,
    pause,
    resume,
)
from pydantic import ValidationError

NOW = datetime(2031, 6, 1, 12, 0, 0, tzinfo=UTC)


def _schedule(**kw: object) -> Schedule:
    base: dict[str, object] = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "scraper_id": uuid.uuid4(),
        "cron_expression": "0 * * * *",
        "timezone": "UTC",
        "enabled": True,
        "misfire_policy": "SKIP",
        "misfire_grace_seconds": 3600,
        "next_run_at": datetime(2031, 6, 1, 13, 0, tzinfo=UTC),
    }
    base.update(kw)
    return Schedule(**base)


def test_compute_definition_normalizes_and_returns_next_fire() -> None:
    cron, nxt = compute_definition("  0   9 * * *  ", "Asia/Jakarta", now=NOW)
    assert cron == "0 9 * * *"
    # 09:00 Jakarta (UTC+7) = 02:00 UTC, next one is on 2031-06-02.
    assert nxt == datetime(2031, 6, 2, 2, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("cron", "tz"),
    [
        ("", "UTC"),
        ("* * * *", "UTC"),  # 4 fields
        ("* * * * * *", "UTC"),  # 6 fields
        ("@daily", "UTC"),
        ("61 * * * *", "UTC"),
        ("* * * * *", "Mars/Olympus"),
        ("* * * * *", "../etc/passwd"),
        ("0 0 31 2 *", "UTC"),  # never occurs
    ],
)
def test_compute_definition_rejects_bad_input(cron: str, tz: str) -> None:
    with pytest.raises(InvalidScheduleDefinition):
        compute_definition(cron, tz, now=NOW)


def test_update_cron_recomputes_next_run_when_enabled() -> None:
    s = _schedule()
    changed = apply_update(
        s,
        cron_expression="30 * * * *",
        timezone=None,
        misfire_policy=None,
        misfire_grace_seconds=None,
        now=NOW,
    )
    assert changed == ["cron_expression"]
    assert s.next_run_at == datetime(2031, 6, 1, 12, 30, tzinfo=UTC)


def test_update_on_paused_schedule_keeps_next_run_null() -> None:
    s = _schedule(enabled=False, next_run_at=None)
    apply_update(
        s,
        cron_expression="30 * * * *",
        timezone="Asia/Jakarta",
        misfire_policy=None,
        misfire_grace_seconds=None,
        now=NOW,
    )
    assert s.enabled is False
    assert s.next_run_at is None


def test_update_misfire_fields_does_not_touch_next_run() -> None:
    s = _schedule()
    before = s.next_run_at
    changed = apply_update(
        s,
        cron_expression=None,
        timezone=None,
        misfire_policy="RUN_ONCE",
        misfire_grace_seconds=600,
        now=NOW,
    )
    assert changed == ["misfire_policy", "misfire_grace_seconds"]
    assert s.next_run_at == before


def test_update_with_identical_values_reports_no_change() -> None:
    s = _schedule()
    assert (
        apply_update(
            s,
            cron_expression="0 * * * *",
            timezone="UTC",
            misfire_policy="SKIP",
            misfire_grace_seconds=3600,
            now=NOW,
        )
        == []
    )


def test_update_invalid_cron_leaves_schedule_untouched() -> None:
    s = _schedule()
    with pytest.raises(InvalidScheduleDefinition):
        apply_update(
            s,
            cron_expression="nope",
            timezone=None,
            misfire_policy=None,
            misfire_grace_seconds=None,
            now=NOW,
        )
    assert s.cron_expression == "0 * * * *"
    assert s.next_run_at == datetime(2031, 6, 1, 13, 0, tzinfo=UTC)


def test_pause_clears_next_run_and_is_idempotent() -> None:
    s = _schedule()
    assert pause(s) is True
    assert (s.enabled, s.next_run_at) == (False, None)
    assert pause(s) is False


def test_resume_recomputes_from_now_not_from_the_paused_period() -> None:
    s = _schedule(enabled=False, next_run_at=None)
    assert resume(s, now=NOW) is True
    assert s.enabled is True
    assert s.next_run_at == datetime(2031, 6, 1, 13, 0, tzinfo=UTC)
    assert resume(s, now=NOW) is False


def test_create_schema_defaults_and_bounds() -> None:
    c = ScheduleCreate(cron_expression="* * * * *")
    assert (c.timezone, c.enabled, c.misfire_policy.value) == ("UTC", True, "SKIP")
    for bad in (
        {"misfire_grace_seconds": -1},
        {"misfire_grace_seconds": 7 * 24 * 3600 + 1},
        {"misfire_policy": "ALWAYS"},
        {"cron_expression": "x" * 101},
    ):
        with pytest.raises(ValidationError):
            ScheduleCreate.model_validate({"cron_expression": "* * * * *", **bad})


def test_update_schema_requires_at_least_one_field() -> None:
    with pytest.raises(ValidationError):
        ScheduleUpdate()
    assert ScheduleUpdate(timezone="UTC").timezone == "UTC"
