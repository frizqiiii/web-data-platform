"""Extraction config stored in `Scraper.configuration["extraction"]`
(HTTP engine only; additive field under ADR-005).

HTML::

    {"dataset_id": "<uuid>", "parser": "html",
     "record_selector": "div.product",
     "fields": {"sku": {"selector": ".sku"},
                "link": {"selector": "a.more", "attr": "href"}}}

JSON::

    {"dataset_id": "<uuid>", "parser": "json",
     "record_path": "data.items",
     "fields": {"sku": {"path": "id"}, "price": {"path": "pricing.amount"}}}

Selectors are CSS (soupsieve); an empty selector means the record element
itself. JSON paths are dotted keys with optional `[n]` indices. Neither
language can execute code, and neither accepts regular expressions.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import soupsieve

from packages.pipeline.errors import ConfigError, FieldError
from packages.pipeline.schema import FIELD_NAME_RE, MAX_FIELDS

PARSERS = frozenset({"html", "json"})
MAX_SELECTOR_LENGTH = 500
MAX_PATH_LENGTH = 200
MAX_ATTR_LENGTH = 100
_ATTR_RE = re.compile(r"^[A-Za-z_:][A-Za-z0-9_:.-]*$")
_TOP_KEYS = frozenset({"dataset_id", "parser", "record_selector", "record_path", "fields"})
_HTML_FIELD_KEYS = frozenset({"selector", "attr"})
_JSON_FIELD_KEYS = frozenset({"path"})

# JSON path: segments `key` or `[index]`, separated by dots.
_SEGMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]{0,63})?((?:\[\d{1,6}\])*)$")
_INDEX_RE = re.compile(r"\[(\d+)\]")


@dataclass(frozen=True, slots=True)
class FieldRule:
    selector: str = ""  # html: CSS relative to the record ("" = record itself)
    attr: str | None = None  # html: attribute to read instead of text
    path: tuple[str | int, ...] = ()  # json: compiled path


@dataclass(frozen=True, slots=True)
class ExtractionConfig:
    dataset_id: UUID
    parser: str
    fields: Mapping[str, FieldRule]
    record_selector: str = ""
    record_path: tuple[str | int, ...] = ()


def compile_json_path(path: str) -> tuple[str | int, ...]:
    """`a.b[0].c` -> ("a", "b", 0, "c"); "" or "$" -> () (the root).

    Raises ValueError for anything outside the tiny supported grammar.
    """
    if path in ("", "$"):
        return ()
    if len(path) > MAX_PATH_LENGTH:
        raise ValueError("too long")
    out: list[str | int] = []
    for segment in path.split("."):
        m = _SEGMENT_RE.match(segment)
        if not m or (not m.group(1) and not m.group(2)):
            raise ValueError("bad segment")
        if m.group(1):
            out.append(m.group(1))
        out.extend(int(i) for i in _INDEX_RE.findall(m.group(2)))
    return tuple(out)


def _check_selector(selector: str, *, allow_empty: bool) -> bool:
    if selector == "":
        return allow_empty
    if len(selector) > MAX_SELECTOR_LENGTH:
        return False
    try:
        soupsieve.compile(selector)
    except (soupsieve.SelectorSyntaxError, ValueError, NotImplementedError):
        return False
    return True


def parse_extraction_config(raw: object, *, schema_fields: frozenset[str]) -> ExtractionConfig:
    """Validate against the dataset's field names; raise ConfigError."""
    issues: list[FieldError] = []

    def bad(path: str, code: str) -> None:
        issues.append(FieldError(path, code))

    if not isinstance(raw, dict):
        raise ConfigError([FieldError("$.extraction", "invalid_type")])
    for extra in sorted(set(raw) - _TOP_KEYS):
        bad(f"$.extraction.{extra}", "unknown_key")

    dataset_id: UUID | None = None
    try:
        dataset_id = UUID(str(raw.get("dataset_id")))
    except ValueError:
        bad("$.extraction.dataset_id", "invalid_value")

    parser = raw.get("parser")
    if parser not in PARSERS:
        bad("$.extraction.parser", "invalid_value")
        raise ConfigError(issues)

    record_selector = ""
    record_path: tuple[str | int, ...] = ()
    if parser == "html":
        record_selector = raw.get("record_selector") or ""
        if not isinstance(record_selector, str) or not _check_selector(
            record_selector, allow_empty=False
        ):
            bad("$.extraction.record_selector", "invalid_value")
        if "record_path" in raw:
            bad("$.extraction.record_path", "not_applicable")
    else:
        try:
            rp = raw.get("record_path", "")
            if not isinstance(rp, str):
                raise ValueError
            record_path = compile_json_path(rp)
        except ValueError:
            bad("$.extraction.record_path", "invalid_value")
        if "record_selector" in raw:
            bad("$.extraction.record_selector", "not_applicable")

    raw_fields = raw.get("fields")
    rules: dict[str, FieldRule] = {}
    if not isinstance(raw_fields, dict) or not raw_fields:
        bad("$.extraction.fields", "required")
    else:
        if len(raw_fields) > MAX_FIELDS:
            bad("$.extraction.fields", "too_many")
        for name, rule in raw_fields.items():
            p = f"$.extraction.fields.{name}"
            if not isinstance(name, str) or not FIELD_NAME_RE.match(name):
                bad(p, "invalid_name")
            elif name not in schema_fields:
                bad(p, "unknown_field")
            elif not isinstance(rule, dict):
                bad(p, "invalid_type")
            else:
                parsed = _parse_rule(str(parser), rule, p, bad)
                if parsed is not None:
                    rules[name] = parsed
    if issues or dataset_id is None:
        raise ConfigError(issues)
    return ExtractionConfig(
        dataset_id=dataset_id,
        parser=str(parser),
        record_selector=record_selector,
        record_path=record_path,
        fields=rules,
    )


def _parse_rule(parser: str, rule: dict[str, Any], path: str, bad: Any) -> FieldRule | None:
    allowed = _HTML_FIELD_KEYS if parser == "html" else _JSON_FIELD_KEYS
    ok = True
    for extra in sorted(set(rule) - allowed):
        bad(f"{path}.{extra}", "unknown_key")
        ok = False
    if parser == "html":
        selector = rule.get("selector", "")
        attr = rule.get("attr")
        if not isinstance(selector, str) or not _check_selector(selector, allow_empty=True):
            bad(f"{path}.selector", "invalid_value")
            ok = False
        if attr is not None and (
            not isinstance(attr, str) or len(attr) > MAX_ATTR_LENGTH or not _ATTR_RE.match(attr)
        ):
            bad(f"{path}.attr", "invalid_value")
            ok = False
        return FieldRule(selector=selector, attr=attr) if ok else None
    try:
        p = rule.get("path")
        if not isinstance(p, str):
            raise ValueError
        compiled = compile_json_path(p)
    except ValueError:
        bad(f"{path}.path", "invalid_value")
        return None
    return FieldRule(path=compiled) if ok else None
