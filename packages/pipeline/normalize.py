"""NORMALIZED stage: deterministic, pure per-type value normalization.

Every function maps a raw value to its canonical form or raises
`ValueFault(code)`. Same input, same output, on every machine: no locale,
no timezone database, no current time.

Canonical forms
  string    NFC, internal whitespace collapsed to single spaces, trimmed
  integer   int (|v| <= 2**53-1 so the value survives JSON consumers)
  number    canonical decimal STRING (no exponent, no trailing zeros)
  boolean   bool
  date      "YYYY-MM-DD"
  datetime  UTC "YYYY-MM-DDTHH:MM:SS[.ffffff]Z"; naive input is taken as UTC
  url       absolute http(s) URL, lowercase scheme/host, default port and
            fragment dropped, no credentials
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from packages.pipeline.errors import (
    INVALID_FORMAT,
    INVALID_TYPE,
    NOT_IN_ENUM,
    OUT_OF_RANGE,
    TOO_LONG,
)
from packages.pipeline.schema import MAX_STRING_LENGTH, MAX_URL_LENGTH, FieldSpec

MAX_SAFE_INTEGER = 2**53 - 1
MAX_DECIMAL_DIGITS = 38
_WS_RE = re.compile(r"\s+")
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")  # ASCII digits only
_NUMBER_RE = re.compile(r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)$")  # ASCII digits only
_DEFAULT_PORTS = {"http": 80, "https": 443}
_TRUE = frozenset({"true", "yes", "y", "1"})
_FALSE = frozenset({"false", "no", "n", "0"})


class ValueFault(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def normalize_value(raw: Any, spec: FieldSpec, *, base_url: str | None = None) -> Any:
    """Return the canonical value, or None when the value is blank/missing.

    Raises ValueFault for a present-but-bad value.
    """
    if raw is None:
        return None
    if spec.type == "boolean":
        value: Any = _boolean(raw)
    else:
        text = _as_text(raw)
        if text is None:
            return None
        if len(text) > MAX_STRING_LENGTH + 1 and spec.type != "string":
            raise ValueFault(TOO_LONG)
        if spec.type == "string":
            value = _string(text, spec)
        elif spec.type == "url":
            value = _url(text, spec, base_url)
        elif spec.type == "integer":
            value = _integer(raw, text, spec)
        elif spec.type == "number":
            value = _number(raw, text, spec)
        elif spec.type == "date":
            value = _date(text, spec)
        else:
            value = _datetime(text, spec)
    if value is not None and spec.enum is not None and value not in spec.enum:
        raise ValueFault(NOT_IN_ENUM)
    return value


def _as_text(raw: Any) -> str | None:
    if isinstance(raw, bool | dict | list):
        raise ValueFault(INVALID_TYPE)
    if isinstance(raw, int | Decimal):
        return str(raw)
    if not isinstance(raw, str):
        raise ValueFault(INVALID_TYPE)
    text = _WS_RE.sub(" ", unicodedata.normalize("NFC", raw)).strip()
    return text or None


def _string(text: str, spec: FieldSpec) -> str:
    limit = spec.max_length if spec.max_length is not None else MAX_STRING_LENGTH
    if len(text) > limit:
        raise ValueFault(TOO_LONG)
    return text


def _strip_grouping(text: str, spec: FieldSpec) -> str:
    """Remove grouping separators; map the decimal separator to '.'."""
    text = text.replace(" ", "").replace(" ", "")
    if spec.decimal_separator == ",":
        return text.replace(".", "").replace(",", ".")
    return text.replace(",", "")


def _decimal(text: str, spec: FieldSpec) -> Decimal:
    cleaned = _strip_grouping(text, spec)
    if not _NUMBER_RE.match(cleaned):
        raise ValueFault(INVALID_FORMAT)
    try:
        d = Decimal(cleaned)
    except InvalidOperation as exc:  # pragma: no cover - regex already guards
        raise ValueFault(INVALID_FORMAT) from exc
    if len(d.as_tuple().digits) > MAX_DECIMAL_DIGITS:
        raise ValueFault(OUT_OF_RANGE)
    return d


def _integer(raw: Any, text: str, spec: FieldSpec) -> int:
    d = raw if isinstance(raw, Decimal) else _decimal(text, spec)
    if d != d.to_integral_value():
        raise ValueFault(INVALID_FORMAT)
    value = int(d)
    if abs(value) > MAX_SAFE_INTEGER:
        raise ValueFault(OUT_OF_RANGE)
    return value


def canonical_decimal(d: Decimal) -> str:
    if d == 0:
        return "0"
    text = format(d.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _number(raw: Any, text: str, spec: FieldSpec) -> str:
    d = raw if isinstance(raw, Decimal) else _decimal(text, spec)
    if not d.is_finite():
        raise ValueFault(INVALID_FORMAT)
    if len(d.as_tuple().digits) > MAX_DECIMAL_DIGITS:
        raise ValueFault(OUT_OF_RANGE)
    return canonical_decimal(d)


def _boolean(raw: Any) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        if raw in (0, 1):
            return bool(raw)
        raise ValueFault(INVALID_FORMAT)
    if not isinstance(raw, str):
        raise ValueFault(INVALID_TYPE)
    t = raw.strip().casefold()
    if not t:
        return None
    if t in _TRUE:
        return True
    if t in _FALSE:
        return False
    raise ValueFault(INVALID_FORMAT)


def _date(text: str, spec: FieldSpec) -> str:
    try:
        if spec.format:
            return datetime.strptime(text, spec.format).date().isoformat()
        if not _ISO_DATE_RE.match(text):
            raise ValueFault(INVALID_FORMAT)
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueFault(INVALID_FORMAT) from exc


def _datetime(text: str, spec: FieldSpec) -> str:
    try:
        dt = datetime.strptime(text, spec.format) if spec.format else datetime.fromisoformat(text)
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError as exc:
        raise ValueFault(INVALID_FORMAT) from exc
    except OverflowError as exc:  # e.g. 9999-12-31T23:59:59-01:00 leaves year 9999 in UTC
        raise ValueFault(OUT_OF_RANGE) from exc
    return dt.isoformat().replace("+00:00", "Z")


def _url(text: str, spec: FieldSpec, base_url: str | None) -> str:
    try:
        absolute = urljoin(base_url, text) if base_url else text
        parts = urlsplit(absolute)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise ValueFault(INVALID_FORMAT) from exc
    if scheme not in _DEFAULT_PORTS or not host:
        raise ValueFault(INVALID_FORMAT)
    if parts.username is not None or parts.password is not None:
        raise ValueFault(INVALID_FORMAT)  # never store credentials
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    result = urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))
    limit = min(spec.max_length or MAX_URL_LENGTH, MAX_URL_LENGTH)
    if len(result) > limit:
        raise ValueFault(TOO_LONG)
    return result
