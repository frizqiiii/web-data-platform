"""VALIDATED -> NORMALIZED -> DEDUPLICATED planning for one document.

`process_document` turns document bytes into a `ProcessedBatch`: the valid,
normalized, de-duplicated records plus counts and capped failure details.
`plan_versions` then compares that batch with the latest stored versions
and decides, per record, created / updated / unchanged (ADR-016 D2).

Counter partition (enforced by a CHECK on run_extractions):
    found = invalid + duplicate + unchanged + created + updated
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from packages.pipeline.errors import (
    DUPLICATE_KEY_CONFLICT,
    KEY_TOO_LONG,
    REQUIRED,
    FieldError,
)
from packages.pipeline.extraction import ExtractionConfig
from packages.pipeline.keys import (
    MAX_RECORD_KEY_LENGTH,
    content_hash,
    record_key,
    source_hash,
)
from packages.pipeline.normalize import ValueFault, normalize_value
from packages.pipeline.parse import DEFAULT_LIMITS, Limits, RawRecord, parse_document
from packages.pipeline.schema import DatasetSchema

MAX_FAILURES_PER_RUN = 100  # mirrors record_validation_failures cap

CREATED = "created"
UPDATED = "updated"
UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class ValidRecord:
    index: int  # position in the parsed document (lineage / failure rows)
    key: str
    data: dict[str, Any]
    content_hash: str


@dataclass(frozen=True, slots=True)
class RecordFailure:
    index: int
    errors: tuple[FieldError, ...]


@dataclass(slots=True)
class ProcessedBatch:
    source_content_hash: str
    source_content_length: int
    records_found: int
    records: list[ValidRecord] = field(default_factory=list)
    records_invalid: int = 0
    records_duplicate: int = 0
    failures: list[RecordFailure] = field(default_factory=list)  # capped
    failures_truncated: bool = False


@dataclass(frozen=True, slots=True)
class VersionDecision:
    record: ValidRecord
    action: str  # created | updated | unchanged
    version: int  # version to store (created/updated) or the existing one


@dataclass(frozen=True, slots=True)
class VersionPlan:
    decisions: list[VersionDecision]
    created: int
    updated: int
    unchanged: int


def validate_record(
    raw: Mapping[str, Any], schema: DatasetSchema, *, base_url: str | None = None
) -> tuple[dict[str, Any], list[FieldError]]:
    """Normalize every schema field; collect ALL errors (path + code only)."""
    data: dict[str, Any] = {}
    errors: list[FieldError] = []
    for name, spec in schema.fields.items():
        try:
            value = normalize_value(raw.get(name), spec, base_url=base_url)
        except ValueFault as fault:
            errors.append(FieldError(f"$.{name}", fault.code))
            continue
        if value is None:
            if spec.required:
                errors.append(FieldError(f"$.{name}", REQUIRED))
        else:
            data[name] = value
    return data, errors


def process_records(
    raw_records: Sequence[RawRecord],
    schema: DatasetSchema,
    *,
    base_url: str | None = None,
    source: bytes = b"",
) -> ProcessedBatch:
    batch = ProcessedBatch(
        source_content_hash=source_hash(source),
        source_content_length=len(source),
        records_found=len(raw_records),
    )
    seen: dict[str, str] = {}  # key -> content hash of the first occurrence

    def fail(index: int, errors: list[FieldError]) -> None:
        batch.records_invalid += 1
        if len(batch.failures) < MAX_FAILURES_PER_RUN:
            batch.failures.append(RecordFailure(index, tuple(errors)))
        else:
            batch.failures_truncated = True

    for index, raw in enumerate(raw_records):
        data, errors = validate_record(raw, schema, base_url=base_url)
        if errors:
            fail(index, errors)
            continue
        key = record_key(data, schema)
        if len(key) > MAX_RECORD_KEY_LENGTH:
            fail(index, [FieldError("$", KEY_TOO_LONG)])
            continue
        digest = content_hash(data)
        first = seen.get(key)
        if first is None:
            seen[key] = digest
            batch.records.append(ValidRecord(index, key, data, digest))
        elif first == digest:
            batch.records_duplicate += 1  # exact repeat: first wins
        else:
            fail(index, [FieldError("$", DUPLICATE_KEY_CONFLICT)])
    return batch


def process_document(
    body: bytes,
    config: ExtractionConfig,
    schema: DatasetSchema,
    *,
    base_url: str | None = None,
    limits: Limits = DEFAULT_LIMITS,
    encoding: str = "utf-8",
) -> ProcessedBatch:
    """Parse + validate + normalize + de-duplicate. Raises ParseError when the
    document as a whole is unusable (the worker then fails the run)."""
    raw = parse_document(body, config, limits=limits, encoding=encoding)
    return process_records(raw, schema, base_url=base_url, source=body)


def plan_versions(
    records: Sequence[ValidRecord], latest: Mapping[str, tuple[int, str]]
) -> VersionPlan:
    """`latest` maps record_key -> (highest stored version, its content_hash).

    Unseen key -> created, version 1. Same hash as latest -> unchanged.
    Different hash -> updated, version + 1 (A->B->A is a third version).
    """
    decisions: list[VersionDecision] = []
    created = updated = unchanged = 0
    for rec in records:
        current = latest.get(rec.key)
        if current is None:
            decisions.append(VersionDecision(rec, CREATED, 1))
            created += 1
        elif current[1] == rec.content_hash:
            decisions.append(VersionDecision(rec, UNCHANGED, current[0]))
            unchanged += 1
        else:
            decisions.append(VersionDecision(rec, UPDATED, current[0] + 1))
            updated += 1
    return VersionPlan(decisions, created, updated, unchanged)
