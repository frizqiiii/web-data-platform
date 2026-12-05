"""PARSED stage: document bytes -> list of raw records (ADR-016 D4).

HTML uses beautifulsoup4 with the stdlib `html.parser` (pure Python, no
network, no entity expansion beyond HTML character references). JSON uses
the stdlib parser with exact decimals. Both are bounded by a size cap and a
record cap; exceeding either is a run-level ParseError, not a partial
result.
"""

from __future__ import annotations

import codecs
import json
import re
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from bs4.element import Tag

from packages.pipeline.errors import (
    DOCUMENT_TOO_LARGE,
    MALFORMED_DOCUMENT,
    PARSE_TIMEOUT,
    RECORDS_NOT_FOUND,
    TOO_MANY_RECORDS,
    ParseError,
)
from packages.pipeline.extraction import ExtractionConfig, FieldRule

# A raw record maps schema field name -> raw value (str for HTML; any JSON
# value for JSON; None when the rule matched nothing).
RawRecord = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Limits:
    max_parse_bytes: int = 5 * 1024 * 1024
    max_records: int = 1000
    max_field_chars: int = 10_000
    # Wall-clock budget for the extraction loop. Hostile pages (deeply nested
    # records, each re-scanned per field) can otherwise cost O(n^2).
    max_extract_seconds: float = 10.0


DEFAULT_LIMITS = Limits()


_CHARSET_RE = re.compile(r"""charset\s*=\s*["']?([A-Za-z0-9._:-]{1,40})""", re.IGNORECASE)


def encoding_from_content_type(content_type: str | None) -> str:
    """Charset named by a Content-Type header, else utf-8.

    Unknown labels fall back to utf-8 instead of failing the run: a wrong
    guess only produces replacement characters, which validation catches.
    """
    if content_type:
        m = _CHARSET_RE.search(content_type)
        if m:
            try:
                return codecs.lookup(m.group(1)).name
            except LookupError:
                pass
    return "utf-8"


def parse_document(
    body: bytes,
    config: ExtractionConfig,
    *,
    limits: Limits = DEFAULT_LIMITS,
    encoding: str = "utf-8",
    clock: Callable[[], float] = time.monotonic,
) -> list[RawRecord]:
    if len(body) > limits.max_parse_bytes:
        raise ParseError(DOCUMENT_TOO_LARGE)
    try:
        text = body.decode(encoding, errors="replace")
    except LookupError as exc:  # unknown charset label from the server
        raise ParseError(MALFORMED_DOCUMENT) from exc
    try:
        if config.parser == "html":
            return _parse_html(text, config, limits, clock)
        return _parse_json(text, config, limits)
    except RecursionError as exc:  # pathologically nested input
        raise ParseError(MALFORMED_DOCUMENT) from exc


# --- HTML -------------------------------------------------------------------


def _parse_html(
    text: str, config: ExtractionConfig, limits: Limits, clock: Callable[[], float]
) -> list[RawRecord]:
    deadline = clock() + limits.max_extract_seconds
    with warnings.catch_warnings():
        # Pages that start with <?xml ...?> trigger this on every parse; we
        # deliberately use the HTML parser for them (no XML features, no
        # entity expansion), so the warning is only log noise.
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        soup = BeautifulSoup(text, "html.parser")
    # iselect() is lazy, so a hostile page cannot make us build a huge list
    # before the record cap trips.
    elements: list[Tag] = []
    for el in soup.css.iselect(config.record_selector):
        elements.append(el)
        if len(elements) > limits.max_records:
            raise ParseError(TOO_MANY_RECORDS)
        if clock() > deadline:
            raise ParseError(PARSE_TIMEOUT)
    if not elements:
        raise ParseError(RECORDS_NOT_FOUND)
    records: list[RawRecord] = []
    for el in elements:
        record: RawRecord = {}
        for name, rule in config.fields.items():
            if clock() > deadline:
                raise ParseError(PARSE_TIMEOUT)
            record[name] = _html_value(el, rule, limits)
        records.append(record)
    return records


def _bounded_text(node: Tag, limit: int) -> str:
    """Same text as get_text(" ", strip=True) but stops once `limit` chars
    were produced, so one huge subtree cannot be materialised per field."""
    parts: list[str] = []
    size = 0
    for piece in node.stripped_strings:
        parts.append(piece)
        size += len(piece) + 1
        if size > limit:
            break
    return " ".join(parts)


def _html_value(record: Tag, rule: FieldRule, limits: Limits) -> str | None:
    node: Tag | None = record.select_one(rule.selector) if rule.selector else record
    if node is None:
        return None
    if rule.attr is not None:
        value = node.get(rule.attr)
        if value is None:
            return None
        # multi-valued attributes (class, rel) come back as lists
        raw = " ".join(value) if isinstance(value, list) else str(value)
    else:
        raw = _bounded_text(node, limits.max_field_chars + 1)
    return raw[: limits.max_field_chars + 1]  # one over the cap: validation flags too_long


# --- JSON -------------------------------------------------------------------

_MISSING = object()


def resolve_json_path(value: Any, path: tuple[str | int, ...]) -> Any:
    for seg in path:
        if isinstance(seg, int):
            if not isinstance(value, list) or seg >= len(value):
                return _MISSING
            value = value[seg]
        else:
            if not isinstance(value, dict) or seg not in value:
                return _MISSING
            value = value[seg]
    return value


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _parse_json(text: str, config: ExtractionConfig, limits: Limits) -> list[RawRecord]:
    try:
        doc = json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
    except ValueError as exc:  # JSONDecodeError is a ValueError
        raise ParseError(MALFORMED_DOCUMENT) from exc
    found = resolve_json_path(doc, config.record_path)
    if found is _MISSING or found is None:
        raise ParseError(RECORDS_NOT_FOUND)
    items = found if isinstance(found, list) else [found]
    if not items:
        raise ParseError(RECORDS_NOT_FOUND)
    if len(items) > limits.max_records:
        raise ParseError(TOO_MANY_RECORDS)
    out: list[RawRecord] = []
    for item in items:
        record: RawRecord = {}
        for name, rule in config.fields.items():
            v = resolve_json_path(item, rule.path)
            record[name] = None if v is _MISSING else v
        out.append(record)
    return out
