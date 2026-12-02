"""Unit tests for the scheduler's broker publisher (no broker)."""

import uuid
from typing import Any

from scheduler.publisher import (
    QUEUE_SCRAPE_DEFAULT,
    SCRAPE_TARGET_TASK_NAME,
    publish_runs,
)


class _Sender:
    def __init__(self, fail_on: set[str] | None = None) -> None:
        self.sent: list[tuple[str, list[Any], str]] = []
        self._fail_on = fail_on or set()

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
        if args[0] in self._fail_on:
            raise ConnectionError("broker down")
        self.sent.append((name, args, queue))


def test_publishes_run_ids_only_on_the_default_scrape_queue() -> None:
    ids = [uuid.uuid4(), uuid.uuid4()]
    sender = _Sender()
    result = publish_runs(ids, sender=sender)
    assert result.published == ids and result.failed == []
    assert sender.sent == [(SCRAPE_TARGET_TASK_NAME, [str(i)], QUEUE_SCRAPE_DEFAULT) for i in ids]


def test_broker_failure_is_returned_not_raised() -> None:
    ok, bad = uuid.uuid4(), uuid.uuid4()
    result = publish_runs([ok, bad], sender=_Sender(fail_on={str(bad)}))
    assert result.published == [ok]
    assert result.failed == [bad]
