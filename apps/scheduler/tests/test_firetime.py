"""Unit tests for packages/scheduling/firetime.py (pure, no DB)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from packages.scheduling import firetime
from packages.scheduling.firetime import (
    DueAction,
    InvalidCronExpression,
    InvalidTimezone,
    decide_due,
    idempotency_key,
    load_timezone,
    next_fire_time,
    validate_cron,
)


def utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# --- validation -------------------------------------------------------------


def test_validate_cron_normalizes_whitespace() -> None:
    assert validate_cron("  0   * * * * ") == "0 * * * *"


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "* * * *", "* * * * * *", "@daily", "61 * * * *", "not a cron", "x" * 101],
)
def test_validate_cron_rejects(bad: str) -> None:
    with pytest.raises(InvalidCronExpression):
        validate_cron(bad)


def test_load_timezone_accepts_iana_name() -> None:
    assert load_timezone("Asia/Jakarta").key == "Asia/Jakarta"


@pytest.mark.parametrize("bad", ["", "Mars/Olympus", "../etc/passwd", "/etc/localtime", "a\\b"])
def test_load_timezone_rejects(bad: str) -> None:
    with pytest.raises(InvalidTimezone):
        load_timezone(bad)


# --- next_fire_time ---------------------------------------------------------


def test_next_fire_time_converts_wall_clock_to_utc() -> None:
    # 09:30 in Jakarta (UTC+7, no DST) == 02:30Z
    got = next_fire_time("30 9 * * *", "Asia/Jakarta", utc(2026, 12, 1, 0, 0))
    assert got == utc(2026, 12, 1, 2, 30)


def test_next_fire_time_is_strictly_after() -> None:
    at = utc(2026, 12, 1, 2, 30)
    assert next_fire_time("30 9 * * *", "Asia/Jakarta", at) == utc(2026, 12, 2, 2, 30)


def test_next_fire_time_requires_aware_datetime() -> None:
    with pytest.raises(ValueError):
        next_fire_time("* * * * *", "UTC", datetime(2026, 1, 1))


def test_never_matching_expression_yields_none_or_is_rejected() -> None:
    try:
        got = next_fire_time("0 0 31 2 *", "UTC", utc(2026, 1, 1))
    except InvalidCronExpression:
        return
    assert got is None


# --- DST --------------------------------------------------------------------


def test_spring_forward_nonexistent_time_fires_at_transition() -> None:
    # New York 2026-03-08: 02:00 EST -> 03:00 EDT; 02:30 does not exist.
    got = next_fire_time("30 2 * * *", "America/New_York", utc(2026, 3, 7, 12, 0))
    assert got == utc(2026, 3, 8, 7, 0)  # 03:00 EDT == 07:00Z, the transition
    # next day is normal: 02:30 EDT == 06:30Z
    assert next_fire_time("30 2 * * *", "America/New_York", got) == utc(2026, 3, 9, 6, 30)


def test_spring_forward_several_nonexistent_times_collapse_to_one_fire() -> None:
    first = next_fire_time("15,45 2 * * *", "America/New_York", utc(2026, 3, 7, 12, 0))
    assert first == utc(2026, 3, 8, 7, 0)
    second = next_fire_time("15,45 2 * * *", "America/New_York", first)
    assert second == utc(2026, 3, 9, 6, 15)


def test_spring_forward_london() -> None:
    # 2026-03-29: 01:00 GMT -> 02:00 BST; 01:30 does not exist.
    got = next_fire_time("30 1 * * *", "Europe/London", utc(2026, 3, 28, 12, 0))
    assert got == utc(2026, 3, 29, 1, 0)


def test_fall_back_ambiguous_time_fires_once_at_first_occurrence() -> None:
    # New York 2026-11-01: 02:00 EDT -> 01:00 EST; 01:30 happens twice.
    first = next_fire_time("30 1 * * *", "America/New_York", utc(2026, 10, 31, 12, 0))
    assert first == utc(2026, 11, 1, 5, 30)  # 01:30 EDT
    nxt = next_fire_time("30 1 * * *", "America/New_York", first)
    assert nxt == utc(2026, 11, 2, 6, 30)  # next day 01:30 EST, not the repeat


def test_after_inside_repeated_hour_does_not_go_backwards() -> None:
    # 06:30Z is the SECOND 01:30 (EST); the next fire must be later than that.
    got = next_fire_time("30 1 * * *", "America/New_York", utc(2026, 11, 1, 6, 30))
    assert got == utc(2026, 11, 2, 6, 30)


def test_fire_times_are_strictly_increasing_across_dst_changes() -> None:
    cursor = utc(2026, 3, 1)
    seen: list[datetime] = []
    for _ in range(40):
        nxt = next_fire_time("30 2 * * *", "America/New_York", cursor)
        assert nxt is not None
        seen.append(nxt)
        cursor = nxt
    assert seen == sorted(set(seen))


# --- decide_due -------------------------------------------------------------

HOURLY = "0 * * * *"


def _decide(now: datetime, policy: str = "SKIP", grace: int = 3600) -> firetime.DueDecision:
    return decide_due(
        HOURLY,
        "UTC",
        next_run_at=utc(2026, 12, 1, 10, 0),
        now=now,
        misfire_policy=policy,
        misfire_grace_seconds=grace,
    )


def test_on_time_fire() -> None:
    d = _decide(utc(2026, 12, 1, 10, 0, 30))
    assert d.action == DueAction.FIRE
    assert d.fire_time == utc(2026, 12, 1, 10, 0)
    assert d.next_run_at == utc(2026, 12, 1, 11, 0)
    assert d.missed_count == 0


def test_several_due_but_latest_on_time_fires_latest_only() -> None:
    d = _decide(utc(2026, 12, 1, 13, 0, 30))
    assert d.action == DueAction.FIRE
    assert d.fire_time == utc(2026, 12, 1, 13, 0)
    assert d.missed_count == 3  # 10:00, 11:00, 12:00 dropped
    assert d.next_run_at == utc(2026, 12, 1, 14, 0)


def test_skip_policy_drops_late_fire() -> None:
    d = _decide(utc(2026, 12, 1, 13, 30), policy="SKIP")
    assert d.action == DueAction.SKIP
    assert d.fire_time == utc(2026, 12, 1, 13, 0)
    assert d.missed_count == 4
    assert d.next_run_at == utc(2026, 12, 1, 14, 0)


def test_run_once_within_grace_fires_once() -> None:
    d = _decide(utc(2026, 12, 1, 13, 30), policy="RUN_ONCE", grace=3600)
    assert d.action == DueAction.FIRE
    assert d.fire_time == utc(2026, 12, 1, 13, 0)
    assert d.missed_count == 3


def test_run_once_beyond_grace_is_skipped() -> None:
    d = _decide(utc(2026, 12, 1, 13, 30), policy="RUN_ONCE", grace=600)
    assert d.action == DueAction.SKIP
    assert d.missed_count == 4


def test_not_due_is_rejected() -> None:
    with pytest.raises(ValueError):
        _decide(utc(2026, 12, 1, 9, 0))


def test_unknown_policy_is_rejected() -> None:
    with pytest.raises(ValueError):
        _decide(utc(2026, 12, 1, 10, 0, 30), policy="BACKFILL")


def test_long_outage_does_not_enumerate_unbounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(firetime, "MAX_CATCHUP_ENUMERATION", 50)
    now = utc(2026, 12, 1, 12, 0, 20)
    d = decide_due(
        "* * * * *",
        "UTC",
        next_run_at=now - timedelta(hours=6),
        now=now,
        misfire_policy="SKIP",
        misfire_grace_seconds=3600,
    )
    assert d.action == DueAction.FIRE  # the newest minute is on time
    assert d.fire_time == utc(2026, 12, 1, 12, 0)
    assert d.next_run_at == utc(2026, 12, 1, 12, 1)


# --- idempotency key --------------------------------------------------------


def test_idempotency_key_is_deterministic_and_short() -> None:
    sid = uuid4()
    a = idempotency_key(sid, utc(2026, 12, 1, 10, 0))
    assert a == idempotency_key(sid, utc(2026, 12, 1, 10, 0))
    assert a != idempotency_key(sid, utc(2026, 12, 1, 11, 0))
    assert a == f"sched:{sid}:20261201T100000Z"
    assert len(a) <= 128
