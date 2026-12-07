"""Unit tests for the scheduler loop (no database, no broker)."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from scheduler.dispatch import Dispatched, Outcome, TickResult
from scheduler.loop import QUEUE_MAINTENANCE, RECLAIM_TASK_NAME, SchedulerLoop
from scheduler.periodic import PeriodicTask
from scheduler.publisher import QUEUE_SCRAPE_DEFAULT, SCRAPE_TARGET_TASK_NAME


class _Sender:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[tuple[str, list[Any], str]] = []
        self._fail = fail

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
        if self._fail:
            raise ConnectionError("broker down")
        self.sent.append((name, args, queue))


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _result(run_ids: list[uuid.UUID]) -> TickResult:
    schedule_id = uuid.uuid4()
    return TickResult(
        dispatched=[
            Dispatched(
                schedule_id=schedule_id,
                job_id=uuid.uuid4(),
                run_ids=run_ids,
                fire_time=datetime(2031, 6, 1, 12, 0, tzinfo=UTC),
                missed_count=0,
            )
        ],
        outcomes=[(schedule_id, Outcome.DISPATCHED)],
    )


def _loop(
    tick: Any,
    sender: _Sender,
    beats: list[int],
    clock: _Clock | None = None,
    poll: float = 0.01,
    sweep: float = 60.0,
) -> SchedulerLoop:
    return SchedulerLoop(
        tick=tick,
        sender=sender,
        poll_interval_seconds=poll,
        sweeper_interval_seconds=sweep,
        heartbeat=lambda: beats.append(1),
        clock=clock or _Clock(),
    )


@pytest.mark.asyncio
async def test_run_once_publishes_run_ids_after_tick_and_beats() -> None:
    ids = [uuid.uuid4(), uuid.uuid4()]

    async def tick() -> TickResult:
        return _result(ids)

    sender = _Sender()
    beats: list[int] = []
    assert await _loop(tick, sender, beats).run_once() is True
    assert sender.sent == [(SCRAPE_TARGET_TASK_NAME, [str(i)], QUEUE_SCRAPE_DEFAULT) for i in ids]
    assert beats == [1]


@pytest.mark.asyncio
async def test_failing_tick_is_survived_and_does_not_beat() -> None:
    async def tick() -> TickResult:
        raise RuntimeError("database unavailable")

    sender = _Sender()
    beats: list[int] = []
    assert await _loop(tick, sender, beats).run_once() is False
    assert beats == [] and sender.sent == []


@pytest.mark.asyncio
async def test_broker_failure_does_not_raise_and_still_beats() -> None:
    async def tick() -> TickResult:
        return _result([uuid.uuid4()])

    beats: list[int] = []
    assert await _loop(tick, _Sender(fail=True), beats).run_once() is True
    assert beats == [1]  # the database tick worked; the sweeper republishes later


@pytest.mark.asyncio
async def test_idle_tick_publishes_nothing_but_beats() -> None:
    async def tick() -> TickResult:
        return TickResult()

    sender = _Sender()
    beats: list[int] = []
    await _loop(tick, sender, beats).run_once()
    assert sender.sent == [] and beats == [1]


@pytest.mark.asyncio
async def test_sweeper_is_triggered_only_after_its_interval() -> None:
    async def tick() -> TickResult:
        return TickResult()

    clock, sender = _Clock(), _Sender()
    loop = _loop(tick, sender, [], clock=clock, sweep=60.0)

    assert await loop.maybe_sweep() is False
    clock.now += 59
    assert await loop.maybe_sweep() is False
    clock.now += 2
    assert await loop.maybe_sweep() is True
    assert sender.sent == [(RECLAIM_TASK_NAME, [], QUEUE_MAINTENANCE)]
    assert await loop.maybe_sweep() is False  # interval restarted
    clock.now += 61
    assert await loop.maybe_sweep() is True


@pytest.mark.asyncio
async def test_sweeper_trigger_failure_is_swallowed() -> None:
    async def tick() -> TickResult:
        return TickResult()

    clock = _Clock()
    loop = _loop(tick, _Sender(fail=True), [], clock=clock, sweep=1.0)
    clock.now += 2
    assert await loop.maybe_sweep() is False


@pytest.mark.asyncio
async def test_run_continues_after_a_failed_tick_and_stops_on_event() -> None:
    calls = 0
    stop = asyncio.Event()

    async def tick() -> TickResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient")
        if calls == 3:
            stop.set()
        return TickResult()

    beats: list[int] = []
    await asyncio.wait_for(_loop(tick, _Sender(), beats).run(stop), timeout=5)
    assert calls == 3
    assert beats == [1, 1]  # the failed first tick did not beat


@pytest.mark.asyncio
async def test_stop_interrupts_the_wait_promptly() -> None:
    stop = asyncio.Event()

    async def tick() -> TickResult:
        stop.set()
        return TickResult()

    loop = _loop(tick, _Sender(), [], poll=60.0)
    await asyncio.wait_for(loop.run(stop), timeout=2)  # would take 60 s without the event


# --- Phase 8 stage 5: periodic maintenance triggers --------------------------


def _periodic_loop(sender: _Sender, clock: _Clock, tasks: list[PeriodicTask]) -> SchedulerLoop:
    async def tick() -> TickResult:
        return TickResult()

    return SchedulerLoop(
        tick=tick,
        sender=sender,
        poll_interval_seconds=0.01,
        sweeper_interval_seconds=60.0,
        heartbeat=lambda: None,
        clock=clock,
        periodic=tasks,
        periodic_initial_delay_seconds=10.0,
    )


@pytest.mark.asyncio
async def test_periodic_tasks_fire_after_initial_delay_then_every_interval() -> None:
    clock, sender = _Clock(), _Sender()
    fast = PeriodicTask("fast", "worker.tasks.x.fast", 30.0)
    daily = PeriodicTask("daily", "worker.tasks.x.daily", 86400.0, args=(True,))
    loop = _periodic_loop(sender, clock, [fast, daily])

    assert await loop.maybe_trigger_periodic() == []
    clock.now += 11  # both are due: the first trigger is min(interval, initial delay)
    assert await loop.maybe_trigger_periodic() == ["fast", "daily"]
    assert sender.sent == [
        ("worker.tasks.x.fast", [], "maintenance"),
        ("worker.tasks.x.daily", [True], "maintenance"),
    ]
    clock.now += 29
    assert await loop.maybe_trigger_periodic() == []
    clock.now += 2
    assert await loop.maybe_trigger_periodic() == ["fast"]  # daily waits a whole day


@pytest.mark.asyncio
async def test_periodic_trigger_failure_is_swallowed_and_rescheduled() -> None:
    clock = _Clock()
    loop = _periodic_loop(_Sender(fail=True), clock, [PeriodicTask("t", "worker.tasks.x.t", 30.0)])
    clock.now += 11
    assert await loop.maybe_trigger_periodic() == []
    clock.now += 1
    assert await loop.maybe_trigger_periodic() == []  # not retried every poll


@pytest.mark.asyncio
async def test_loop_without_periodic_tasks_triggers_nothing() -> None:
    clock = _Clock()
    loop = _periodic_loop(_Sender(), clock, [])
    clock.now += 10_000
    assert await loop.maybe_trigger_periodic() == []
