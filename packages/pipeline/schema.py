"""Dataset schema definition: a small typed field spec (ADR-016 D3).

No regular expressions, no `$ref`, no remote references. Untrusted
definitions therefore cannot cause ReDoS or reference tricks.

Shape::

    {
      "fields": {
        "sku":   {"type": "string", "required": true, "max_length": 64},
        "price": {"type": "number", "decimal_separator": ","},
        "seen":  {"type": "date", "format": "%d/%m/%Y"}
      },
      "key_fields": ["sku"]
    }
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from packages.pipeline.errors import ConfigError, FieldError

FIELD_TYPES = frozenset({"string", "integer", "number", "boolean", "date", "datetime", "url"})
FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_FIELDS = 100
MAX_KEY_FIELDS = 5
MAX_ENUM_VALUES = 200
MAX_STRING_LENGTH = 10_000
MAX_URL_LENGTH = 2048
# strptime directives whose output does not depend on the process locale
# (%a %A %b %B %c %x %X %p are locale dependent and therefore refused).
ALLOWED_DATE_DIRECTIVES = frozenset("YymdHMSzjf%")
_FIELD_KEYS = frozenset({"type", "required", "max_length", "enum", "decimal_separator", "format"})
_TOP_KEYS = frozenset({"fields", "key_fields"})


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    type: str
    required: bool = False
    max_length: int | None = None
    enum: tuple[str | int, ...] | None = None
    decimal_separator: str = "."
    format: str | None = None


@dataclass(frozen=True, slots=True)
class DatasetSchema:
    fields: Mapping[str, FieldSpec]
    key_fields: tuple[str, ...] = ()


def parse_schema_definition(definition: object) -> DatasetSchema:
    """Validate a stored/submitted definition; raise ConfigError on any issue."""
    issues: list[FieldError] = []

    def bad(path: str, code: str) -> None:
        issues.append(FieldError(path, code))

    if not isinstance(definition, dict):
        raise ConfigError([FieldError("$", "invalid_type")])
    for extra in sorted(set(definition) - _TOP_KEYS):
        bad(f"$.{extra}", "unknown_key")

    raw_fields = definition.get("fields")
    if not isinstance(raw_fields, dict) or not raw_fields:
        bad("$.fields", "required")
        raise ConfigError(issues)
    if len(raw_fields) > MAX_FIELDS:
        bad("$.fields", "too_many")

    fields: dict[str, FieldSpec] = {}
    for name, spec in raw_fields.items():
        path = f"$.fields.{name}"
        if not isinstance(name, str) or not FIELD_NAME_RE.match(name):
            bad(path, "invalid_name")
            continue
        parsed = _parse_field(name, spec, path, bad)
        if parsed is not None:
            fields[name] = parsed

    key_fields = _parse_key_fields(definition.get("key_fields", []), fields, bad)
    if issues:
        raise ConfigError(issues)
    return DatasetSchema(fields=fields, key_fields=key_fields)


def _parse_key_fields(raw: object, fields: Mapping[str, FieldSpec], bad: Any) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_KEY_FIELDS:
        bad("$.key_fields", "invalid_type")
        return ()
    keys: list[str] = []
    for i, k in enumerate(raw):
        p = f"$.key_fields[{i}]"
        if not isinstance(k, str) or k not in fields:
            bad(p, "unknown_field")
        elif k in keys:
            bad(p, "duplicate")
        elif not fields[k].required:
            # A record without its key cannot be versioned: keys are required.
            bad(p, "key_must_be_required")
        else:
            keys.append(k)
    return tuple(keys)


def _parse_field(name: str, spec: object, path: str, bad: Any) -> FieldSpec | None:
    if not isinstance(spec, dict):
        bad(path, "invalid_type")
        return None
    ok = True
    for extra in sorted(set(spec) - _FIELD_KEYS):
        bad(f"{path}.{extra}", "unknown_key")
        ok = False
    ftype = spec.get("type")
    if ftype not in FIELD_TYPES:
        bad(f"{path}.type", "invalid_value")
        return None
    required = spec.get("required", False)
    if not isinstance(required, bool):
        bad(f"{path}.required", "invalid_type")
        ok = False

    max_length = spec.get("max_length")
    if max_length is not None:
        if ftype not in ("string", "url"):
            bad(f"{path}.max_length", "not_applicable")
            ok = False
        elif not _is_int(max_length) or not 1 <= max_length <= (
            MAX_URL_LENGTH if ftype == "url" else MAX_STRING_LENGTH
        ):
            bad(f"{path}.max_length", "out_of_range")
            ok = False

    enum = spec.get("enum")
    enum_t: tuple[str | int, ...] | None = None
    if enum is not None:
        if ftype not in ("string", "integer"):
            bad(f"{path}.enum", "not_applicable")
            ok = False
        elif (
            not isinstance(enum, list)
            or not 1 <= len(enum) <= MAX_ENUM_VALUES
            or len(set(enum)) != len(enum)
            or not all((isinstance(v, str) if ftype == "string" else _is_int(v)) for v in enum)
        ):
            bad(f"{path}.enum", "invalid_value")
            ok = False
        else:
            enum_t = tuple(enum)

    sep = spec.get("decimal_separator", ".")
    if "decimal_separator" in spec and ftype not in ("number", "integer"):
        bad(f"{path}.decimal_separator", "not_applicable")
        ok = False
    elif sep not in (".", ","):
        bad(f"{path}.decimal_separator", "invalid_value")
        ok = False

    fmt = spec.get("format")
    if fmt is not None:
        if ftype not in ("date", "datetime"):
            bad(f"{path}.format", "not_applicable")
            ok = False
        elif not isinstance(fmt, str) or not _valid_format(fmt):
            bad(f"{path}.format", "invalid_value")
            ok = False
    if not ok:
        return None
    return FieldSpec(
        name=name,
        type=str(ftype),
        required=required,
        max_length=max_length,
        enum=enum_t,
        decimal_separator=str(sep),
        format=fmt,
    )


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _valid_format(fmt: str) -> bool:
    if not fmt or len(fmt) > 64:
        return False
    i = 0
    real = 0
    while i < len(fmt):
        if fmt[i] == "%":
            if i + 1 >= len(fmt) or fmt[i + 1] not in ALLOWED_DATE_DIRECTIVES:
                return False
            real += fmt[i + 1] != "%"
            i += 2
        else:
            i += 1
    return real > 0
