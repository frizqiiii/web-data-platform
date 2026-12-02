"""Fire-time calculation: cron + IANA timezone + DST + misfire policy.

Pure functions, no I/O (ADR-015). All inputs and outputs are timezone-aware
UTC datetimes; the cron expression is evaluated in WALL-CLOCK time of the
schedule's timezone.

Cron syntax: exactly five fields (minute hour day-of-month month
day-of-week). Six-field (seconds) expressions and `@aliases` are rejected,
so the finest granularity is one minute.

DST rules (decided in ADR-015, tested in test_firetime.py):

* Nonexistent wall time (spring forward, e.g. 02:30 on a day the clock
  jumps 02:00 -> 03:00) fires at the first valid instant, i.e. the
  transition itself (03:00). Several nonexistent times collapse into one
  fire.
* Ambiguous wall time (fall back, e.g. 01:30 happens twice) fires ONCE, at
  its first occurrence.

Implementation: cron is iterated on NAIVE wall-clock datetimes and each
result is mapped to a UTC instant with the rules above. This avoids relying
on a cron library's own DST behavior, which differs between versions.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadDateError, croniter

MAX_CRON_LENGTH = 100
# Bound on candidates examined per call; protects against pathological cron
# expressions (e.g. "0 0 31 2 *" never matches).
_MAX_CANDIDATES = 20_000
# Lookback used to start iteration safely before `after`: offsets change by
# at most a day (the largest real-world jump, a date-line shift).
_LOOKBACK = timedelta(days=1)
# Cap on fire times enumerated while catching up after downtime.
MAX_CATCHUP_ENUMERATION = 10_000
DEFAULT_ON_TIME_TOLERANCE_SECONDS = 120


class InvalidCronExpression(ValueError):
    pass


class InvalidTimezone(ValueError):
    pass


class MisfirePolicy(StrEnum):
    SKIP = "SKIP"
    RUN_ONCE = "RUN_ONCE"


def validate_cron(expression: str) -> str:
    """Return the normalized expression or raise InvalidCronExpression."""
    if not isinstance(expression, str) or not expression.strip():
        raise InvalidCronExpression("cron expression is empty")
    if len(expression) > MAX_CRON_LENGTH:
        raise InvalidCronExpression(f"cron expression longer than {MAX_CRON_LENGTH} characters")
    normalized = " ".join(expression.split())
    if len(normalized.split(" ")) != 5:
        raise InvalidCronExpression("cron expression must have exactly 5 fields")
    if normalized.startswith("@") or not croniter.is_valid(normalized):
        raise InvalidCronExpression(f"invalid cron expression: {normalized!r}")
    return normalized


def load_timezone(name: str) -> ZoneInfo:
    """Return the ZoneInfo for an IANA name or raise InvalidTimezone."""
    if not isinstance(name, str) or not name or name.startswith(("/", ".")) or "\\" in name:
        raise InvalidTimezone(f"invalid timezone: {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise InvalidTimezone(f"unknown timezone: {name!r}") from exc


def _naive_cron_iter(expression: str, start: datetime) -> Iterator[datetime]:
    """Yield naive wall-clock datetimes strictly after `start`."""
    it = croniter(expression, start)
    while True:
        try:
            yield it.get_next(datetime)
        except CroniterBadDateError:
            return  # expression can never match again (e.g. "0 0 31 2 *")


def _local_to_utc(naive: datetime, tz: ZoneInfo) -> datetime:
    """Map a naive wall time to a UTC instant using the ADR-015 DST rules."""
    first = naive.replace(tzinfo=tz, fold=0)
    utc = first.astimezone(UTC)
    # Round trip: if the wall time does not survive, it was nonexistent.
    if utc.astimezone(tz).replace(tzinfo=None) == naive:
        return utc  # normal or ambiguous (fold=0 = first occurrence)
    # Nonexistent: fire at the transition instant. `utc` is the wall time
    # interpreted with the pre-transition offset, so it lies after the
    # transition by at most the size of the gap; search back for the first
    # instant that already uses the new offset.
    after_offset = utc.astimezone(tz).utcoffset()
    low = utc - timedelta(hours=26)
    high = utc
    while (high - low).total_seconds() > 1:
        mid = low + (high - low) / 2
        mid = mid.replace(microsecond=0)
        if mid <= low:
            break
        if mid.astimezone(tz).utcoffset() == after_offset:
            high = mid
        else:
            low = mid
    return high


def _iter_fires(
    expression: str,
    tz: ZoneInfo,
    after: datetime,
    make_iter: Callable[[str, datetime], Iterator[datetime]],
) -> Iterator[datetime]:
    """Yield fire instants strictly after `after`, strictly increasing, in
    ONE pass over the cron iterator (several wall times can map to the same
    instant in a DST gap; duplicates are dropped)."""
    last = after
    start = (after - _LOOKBACK).astimezone(tz).replace(tzinfo=None)
    for count, naive in enumerate(make_iter(expression, start)):
        if count >= _MAX_CANDIDATES:
            return
        candidate = _local_to_utc(naive, tz)
        if candidate > last:
            last = candidate
            yield candidate


def next_fire_time(
    expression: str,
    timezone: str,
    after: datetime,
    *,
    _iter: Callable[[str, datetime], Iterator[datetime]] | None = None,
) -> datetime | None:
    """First fire instant STRICTLY after `after`, in UTC, or None if the
    expression has no occurrence within the search bound."""
    if after.tzinfo is None:
        raise ValueError("after must be timezone-aware")
    expr = validate_cron(expression)
    tz = load_timezone(timezone)
    make_iter = _iter if _iter is not None else _naive_cron_iter
    return next(_iter_fires(expr, tz, after.astimezone(UTC), make_iter), None)


class DueAction(StrEnum):
    FIRE = "FIRE"
    SKIP = "SKIP"


@dataclass(frozen=True)
class DueDecision:
    action: DueAction
    # The fire instant to dispatch (action FIRE) - also what the
    # idempotency key is derived from. For SKIP it is the latest due
    # instant that was dropped.
    fire_time: datetime
    # New value for schedules.next_run_at (strictly after `now`); None when
    # the expression has no further occurrence.
    next_run_at: datetime | None
    # Due fire times that were NOT dispatched (dropped as missed).
    missed_count: int


def decide_due(
    expression: str,
    timezone: str,
    *,
    next_run_at: datetime,
    now: datetime,
    misfire_policy: str,
    misfire_grace_seconds: int,
    on_time_tolerance_seconds: int = DEFAULT_ON_TIME_TOLERANCE_SECONDS,
    _iter: Callable[[str, datetime], Iterator[datetime]] | None = None,
) -> DueDecision:
    """Decide what to do with a schedule whose `next_run_at <= now`.

    All due fire times (from `next_run_at` up to `now`) are collapsed into
    ONE decision, so a long outage never produces a flood of runs:

    * the latest due fire time is "on time" when it is at most
      `on_time_tolerance_seconds` old: FIRE it (earlier ones are missed);
    * otherwise the scheduler was down/late: policy SKIP drops it, policy
      RUN_ONCE fires it once if it is at most `misfire_grace_seconds` old.

    `next_run_at` becomes the first fire time strictly after `now`.
    """
    if next_run_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("next_run_at and now must be timezone-aware")
    if misfire_policy not in {p.value for p in MisfirePolicy}:
        raise ValueError(f"unknown misfire policy: {misfire_policy!r}")
    if misfire_grace_seconds < 0 or on_time_tolerance_seconds < 0:
        raise ValueError("grace and tolerance must be >= 0")
    now = now.astimezone(UTC)
    latest = next_run_at.astimezone(UTC)
    if latest > now:
        raise ValueError("schedule is not due")

    expr = validate_cron(expression)
    tz = load_timezone(timezone)
    make_iter = _iter if _iter is not None else _naive_cron_iter

    def scan(
        after: datetime, latest_due: datetime, count: int, capped: bool
    ) -> tuple[datetime, int, datetime | None, bool]:
        """One pass: returns (latest due, due count, upcoming, hit_cap)."""
        for fire in _iter_fires(expr, tz, after, make_iter):
            if fire > now:
                return latest_due, count, fire, False
            latest_due, count = fire, count + 1
            if capped and count >= MAX_CATCHUP_ENUMERATION:
                return latest_due, count, None, True
        return latest_due, count, None, False

    latest, due_count, upcoming, hit_cap = scan(latest, latest, 1, True)
    if hit_cap:
        # Very long outage on a very frequent schedule: the newest fire is
        # within a day of `now`, so rescan from there (count is a lower bound).
        latest, _, upcoming, _ = scan(now - _LOOKBACK, latest, due_count, False)

    lateness = (now - latest).total_seconds()
    on_time = lateness <= on_time_tolerance_seconds
    catch_up = misfire_policy == MisfirePolicy.RUN_ONCE and lateness <= misfire_grace_seconds
    action = DueAction.FIRE if (on_time or catch_up) else DueAction.SKIP
    dispatched = 1 if action == DueAction.FIRE else 0
    return DueDecision(
        action=action,
        fire_time=latest,
        next_run_at=upcoming,
        missed_count=due_count - dispatched,
    )


def idempotency_key(schedule_id: object, fire_time: datetime) -> str:
    """Deterministic per (schedule, fire instant): the layer-2 duplicate
    guard of ADR-015 D3. <= 128 chars (jobs.idempotency_key limit)."""
    if fire_time.tzinfo is None:
        raise ValueError("fire_time must be timezone-aware")
    stamp = fire_time.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"sched:{schedule_id}:{stamp}"
