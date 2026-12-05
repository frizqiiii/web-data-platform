"""VALIDATED/DEDUPLICATED stages, keys, hashes and version planning."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest

from packages.pipeline.errors import (
    DUPLICATE_KEY_CONFLICT,
    KEY_TOO_LONG,
    REQUIRED,
    ParseError,
)
from packages.pipeline.extraction import parse_extraction_config
from packages.pipeline.keys import canonical_json, content_hash, record_key, source_hash
from packages.pipeline.parse import Limits
from packages.pipeline.process import (
    CREATED,
    MAX_FAILURES_PER_RUN,
    UNCHANGED,
    UPDATED,
    ProcessedBatch,
    VersionPlan,
    plan_versions,
    process_document,
    process_records,
    validate_record,
)
from packages.pipeline.schema import DatasetSchema, parse_schema_definition

SCHEMA = parse_schema_definition(
    {
        "fields": {
            "sku": {"type": "string", "required": True, "max_length": 20},
            "price": {"type": "number", "required": True},
            "stock": {"type": "integer"},
            "url": {"type": "url"},
        },
        "key_fields": ["sku"],
    }
)


def rec(sku: Any = "A", price: Any = "1.00", **extra: Any) -> dict[str, Any]:
    return {"sku": sku, "price": price, **extra}


def partition(batch: ProcessedBatch, plan: VersionPlan | None = None) -> int:
    created = plan.created if plan else 0
    updated = plan.updated if plan else 0
    unchanged = plan.unchanged if plan else 0
    return batch.records_invalid + batch.records_duplicate + created + updated + unchanged


# --- keys and hashes --------------------------------------------------------


def test_canonical_json_is_order_independent_and_compact() -> None:
    assert canonical_json({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})


def test_content_hash_value_is_pinned() -> None:
    # Pinned so an accidental change to the canonical form (which would
    # re-version every stored record) fails loudly.
    want = hashlib.sha256(b'{"a":"x","n":1}').hexdigest()
    assert content_hash({"n": 1, "a": "x"}) == want


def test_source_hash() -> None:
    assert source_hash(b"abc") == hashlib.sha256(b"abc").hexdigest()


def test_record_key_uses_key_fields_as_unambiguous_json() -> None:
    assert record_key({"sku": "A", "price": "1"}, SCHEMA) == '["A"]'
    multi = parse_schema_definition(
        {
            "fields": {
                "a": {"type": "string", "required": True},
                "b": {"type": "string", "required": True},
            },
            "key_fields": ["a", "b"],
        }
    )
    assert record_key({"a": "x,y", "b": "z"}, multi) != record_key({"a": "x", "b": "y,z"}, multi)


def test_record_key_without_key_fields_is_the_content_hash() -> None:
    s = parse_schema_definition({"fields": {"a": {"type": "string"}}})
    d = {"a": "x"}
    assert record_key(d, s) == content_hash(d)


# --- validation -------------------------------------------------------------


def test_validate_collects_all_errors_with_paths_and_codes_only() -> None:
    data, errors = validate_record({"sku": "x" * 21, "price": "abc", "stock": "1.5"}, SCHEMA)
    assert {(e.path, e.code) for e in errors} == {
        ("$.sku", "too_long"),
        ("$.price", "invalid_format"),
        ("$.stock", "invalid_format"),
    }
    assert data == {}
    # nothing from the raw values leaks into an error
    assert all("abc" not in repr(e) and "xxx" not in repr(e) for e in errors)


def test_missing_required_and_optional_omitted() -> None:
    data, errors = validate_record({"sku": "A"}, SCHEMA)
    assert [(e.path, e.code) for e in errors] == [("$.price", REQUIRED)]
    data, errors = validate_record(rec(), SCHEMA)
    assert errors == [] and data == {"sku": "A", "price": "1"}  # optional absent keys omitted


def test_unknown_raw_keys_are_ignored() -> None:
    data, errors = validate_record({**rec(), "evil": "<script>"}, SCHEMA)
    assert errors == [] and "evil" not in data


def test_relative_urls_resolved_against_base() -> None:
    data, _ = validate_record(rec(url="/p/1"), SCHEMA, base_url="https://x.example/shop/")
    assert data["url"] == "https://x.example/p/1"


# --- batch processing -------------------------------------------------------


def test_counts_partition_the_batch() -> None:
    raws = [
        rec("A"),
        rec("B", "2"),
        rec("A", "1.0"),  # exact duplicate of A after normalization
        rec("A", "9"),  # conflicting duplicate of A
        {"sku": "C"},  # invalid
    ]
    b = process_records(raws, SCHEMA, source=b"doc")
    assert b.records_found == 5
    assert [r.key for r in b.records] == ['["A"]', '["B"]']
    assert b.records_duplicate == 1
    assert b.records_invalid == 2
    assert {e.code for f in b.failures for e in f.errors} == {DUPLICATE_KEY_CONFLICT, REQUIRED}
    assert partition(b) + len(b.records) == b.records_found
    plan = plan_versions(b.records, {})
    assert partition(b, plan) == b.records_found


def test_first_occurrence_wins_and_failure_index_is_document_position() -> None:
    b = process_records([rec("A", "1"), rec("A", "2")], SCHEMA)
    assert b.records[0].data["price"] == "1"
    assert b.failures[0].index == 1


def test_key_too_long_is_a_validation_failure() -> None:
    s = parse_schema_definition(
        {"fields": {"k": {"type": "string", "required": True}}, "key_fields": ["k"]}
    )
    b = process_records([{"k": "x" * 600}], s)
    assert b.records == [] and b.records_invalid == 1
    assert b.failures[0].errors[0].code == KEY_TOO_LONG


def test_failure_rows_are_capped_but_counts_are_exact() -> None:
    n = MAX_FAILURES_PER_RUN + 25
    b = process_records([{"sku": "A"} for _ in range(n)], SCHEMA)
    assert b.records_invalid == n
    assert len(b.failures) == MAX_FAILURES_PER_RUN
    assert b.failures_truncated is True


def test_no_truncation_flag_at_exactly_the_cap() -> None:
    b = process_records([{"sku": "A"} for _ in range(MAX_FAILURES_PER_RUN)], SCHEMA)
    assert b.failures_truncated is False and len(b.failures) == MAX_FAILURES_PER_RUN


def test_empty_batch() -> None:
    b = process_records([], SCHEMA)
    assert b.records_found == 0 and b.records == []


# --- version planning (ADR-016 D2) ------------------------------------------


def test_plan_created_unchanged_updated() -> None:
    b = process_records([rec("A", "1"), rec("B", "2"), rec("C", "3")], SCHEMA)
    a, bb, c = b.records
    latest = {a.key: (1, a.content_hash), bb.key: (4, "0" * 64)}
    plan = plan_versions(b.records, latest)
    got = {d.record.key: (d.action, d.version) for d in plan.decisions}
    assert got == {'["A"]': (UNCHANGED, 1), '["B"]': (UPDATED, 5), '["C"]': (CREATED, 1)}
    assert (plan.created, plan.updated, plan.unchanged) == (1, 1, 1)


def test_a_b_a_produces_three_versions() -> None:
    latest: dict[str, tuple[int, str]] = {}
    versions: list[tuple[str, int]] = []
    for price in ("1", "2", "1", "1"):
        batch = process_records([rec("A", price)], SCHEMA)
        decision = plan_versions(batch.records, latest).decisions[0]
        versions.append((decision.action, decision.version))
        if decision.action != UNCHANGED:
            latest[decision.record.key] = (decision.version, decision.record.content_hash)
    assert versions == [(CREATED, 1), (UPDATED, 2), (UPDATED, 3), (UNCHANGED, 3)]


def test_rerunning_the_same_document_is_a_no_op() -> None:
    batch = process_records([rec("A"), rec("B")], SCHEMA)
    latest = {r.key: (1, r.content_hash) for r in batch.records}
    again = plan_versions(process_records([rec("A"), rec("B")], SCHEMA).records, latest)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)


def test_no_key_fields_means_changed_content_is_a_new_record_not_a_version() -> None:
    s = parse_schema_definition({"fields": {"a": {"type": "string"}}})
    latest: dict[str, tuple[int, str]] = {}
    first = process_records([{"a": "x"}], s).records
    for d in plan_versions(first, latest).decisions:
        latest[d.record.key] = (d.version, d.record.content_hash)
    plan = plan_versions(process_records([{"a": "y"}], s).records, latest)
    assert plan.created == 1 and plan.updated == 0


# --- end to end over a document --------------------------------------------

HTML = b"""<ul>
<li class="i"><b>A-1</b><i>$ 1,299.50</i><em>12</em></li>
<li class="i"><b>A-2</b><i>5</i></li>
<li class="i"><b>A-2</b><i>5.00</i></li>
<li class="i"><b></b><i>7</i></li>
</ul>"""


def _config() -> Any:
    return parse_extraction_config(
        {
            "dataset_id": str(uuid.uuid4()),
            "parser": "html",
            "record_selector": "li.i",
            "fields": {
                "sku": {"selector": "b"},
                "price": {"selector": "i"},
                "stock": {"selector": "em"},
            },
        },
        schema_fields=frozenset(SCHEMA.fields),
    )


def test_process_document_end_to_end_html() -> None:
    b = process_document(HTML, _config(), SCHEMA)
    # "$ 1,299.50" is not a number: currency symbols are not guessed at.
    assert b.records_found == 4
    assert [r.data["sku"] for r in b.records] == ["A-2"]
    assert b.records_duplicate == 1
    assert b.records_invalid == 2
    assert b.source_content_hash == hashlib.sha256(HTML).hexdigest()
    assert b.source_content_length == len(HTML)
    assert partition(b) + len(b.records) == 4


def test_process_document_end_to_end_json() -> None:
    cfg = parse_extraction_config(
        {
            "dataset_id": str(uuid.uuid4()),
            "parser": "json",
            "record_path": "items",
            "fields": {"sku": {"path": "id"}, "price": {"path": "p"}, "stock": {"path": "n"}},
        },
        schema_fields=frozenset(SCHEMA.fields),
    )
    body = b'{"items": [{"id": "A", "p": 1.10, "n": 3}, {"id": "B", "p": "2,5", "n": 2.5}]}'
    b = process_document(body, cfg, SCHEMA)
    assert b.records[0].data == {"sku": "A", "price": "1.1", "stock": 3}
    assert b.records_invalid == 1  # B: stock 2.5 is not an integer


def test_process_document_unusable_document_raises_parse_error() -> None:
    with pytest.raises(ParseError):
        process_document(b"<p>nothing</p>", _config(), SCHEMA)
    with pytest.raises(ParseError):
        process_document(HTML, _config(), SCHEMA, limits=Limits(max_parse_bytes=5))


def test_schema_object_is_immutable_value() -> None:
    assert isinstance(SCHEMA, DatasetSchema)
    with pytest.raises(AttributeError):
        SCHEMA.key_fields = ()  # type: ignore[misc]
