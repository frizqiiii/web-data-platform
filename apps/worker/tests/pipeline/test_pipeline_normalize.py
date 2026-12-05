"""NORMALIZED stage: canonical per-type values (ADR-016)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from packages.pipeline.errors import (
    INVALID_FORMAT,
    INVALID_TYPE,
    NOT_IN_ENUM,
    OUT_OF_RANGE,
    TOO_LONG,
)
from packages.pipeline.normalize import ValueFault, canonical_decimal, normalize_value
from packages.pipeline.schema import FieldSpec


def spec(type_: str, **kw: Any) -> FieldSpec:
    return FieldSpec(name="f", type=type_, **kw)


def norm(raw: Any, type_: str, base_url: str | None = None, **kw: Any) -> Any:
    return normalize_value(raw, spec(type_, **kw), base_url=base_url)


def fault(raw: Any, type_: str, **kw: Any) -> str:
    with pytest.raises(ValueFault) as e:
        norm(raw, type_, **kw)
    return e.value.code


# --- string -----------------------------------------------------------------


def test_string_nfc_and_whitespace() -> None:
    decomposed = "Café   au\n\tlait "
    assert norm(decomposed, "string") == "Café au lait"
    assert norm("a b", "string") == "a b"  # NBSP counts as whitespace


@pytest.mark.parametrize("blank", [None, "", "   ", "\n\t"])
def test_blank_is_none(blank: Any) -> None:
    for t in ("string", "integer", "number", "boolean", "date", "datetime", "url"):
        assert norm(blank, t) is None


def test_string_max_length_and_enum() -> None:
    assert norm("abc", "string", max_length=3) == "abc"
    assert fault("abcd", "string", max_length=3) == TOO_LONG
    assert fault("z", "string", enum=("a", "b")) == NOT_IN_ENUM
    assert norm(" a ", "string", enum=("a",)) == "a"  # compared after normalizing


@pytest.mark.parametrize("raw", [{}, [], {"a": 1}, [1]])
def test_non_scalars_rejected(raw: Any) -> None:
    for t in ("string", "integer", "number", "boolean", "date", "datetime", "url"):
        assert fault(raw, t) == INVALID_TYPE


def test_bool_is_not_a_string_or_number() -> None:
    assert fault(True, "string") == INVALID_TYPE
    assert fault(True, "integer") == INVALID_TYPE
    assert fault(False, "number") == INVALID_TYPE


def test_numbers_become_strings_for_string_fields() -> None:
    assert norm(5, "string") == "5"
    assert norm(Decimal("1.50"), "string") == "1.50"


# --- integer / number -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [("42", 42), ("-7", -7), ("+3", 3), (" 1,234 ", 1234), ("1 234", 1234), (5, 5), ("12.0", 12)],
)
def test_integer_ok(raw: Any, want: int) -> None:
    assert norm(raw, "integer") == want


def test_integer_from_json_decimal() -> None:
    assert norm(Decimal("3"), "integer") == 3
    assert fault(Decimal("3.5"), "integer") == INVALID_FORMAT


@pytest.mark.parametrize("raw", ["1.5", "abc", "1e3", "--1", "1.2.3", "$5", "0x10", "٣"])
def test_integer_bad(raw: str) -> None:
    assert fault(raw, "integer") == INVALID_FORMAT


def test_integer_range() -> None:
    assert norm(2**53 - 1, "integer") == 2**53 - 1
    assert fault(2**53, "integer") == OUT_OF_RANGE
    assert fault("9" * 39, "integer") == OUT_OF_RANGE


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("1.50", "1.5"),
        ("1,234.50", "1234.5"),
        ("0.000", "0"),
        ("-0", "0"),
        (".5", "0.5"),
        ("5.", "5"),
        ("100", "100"),
        ("1000000", "1000000"),
        (Decimal("1E+3"), "1000"),
        (Decimal("1.2300"), "1.23"),
        (7, "7"),
    ],
)
def test_number_canonical(raw: Any, want: str) -> None:
    assert norm(raw, "number") == want


def test_number_decimal_separator_comma() -> None:
    assert norm("1.234,50", "number", decimal_separator=",") == "1234.5"
    assert norm("12,5", "number", decimal_separator=",") == "12.5"
    # the default separator interprets the comma as grouping, not decimal
    assert norm("12,5", "number") == "125"


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "1e5", "abc", "1..2", "€5"])
def test_number_bad(raw: str) -> None:
    assert fault(raw, "number") == INVALID_FORMAT


def test_number_digit_cap() -> None:
    assert fault("1" * 39, "number") == OUT_OF_RANGE


def test_canonical_decimal_is_stable() -> None:
    assert canonical_decimal(Decimal("1.10")) == canonical_decimal(Decimal("1.1")) == "1.1"
    assert canonical_decimal(Decimal("-0.0")) == "0"


# --- boolean ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("true", True),
        ("YES", True),
        (" y ", True),
        ("1", True),
        (True, True),
        (1, True),
        ("false", False),
        ("No", False),
        ("0", False),
        (False, False),
        (0, False),
    ],
)
def test_boolean(raw: Any, want: bool) -> None:
    assert norm(raw, "boolean") is want


@pytest.mark.parametrize("raw", ["maybe", "2", 2, 1.5])
def test_boolean_bad(raw: Any) -> None:
    assert fault(raw, "boolean") in (INVALID_FORMAT, INVALID_TYPE)


# --- date / datetime --------------------------------------------------------


def test_date_iso_only_by_default() -> None:
    assert norm("2024-02-29", "date") == "2024-02-29"
    for bad in ("2023-02-29", "2024-2-9", "20240229", "29/02/2024", "2024-13-01"):
        assert fault(bad, "date") == INVALID_FORMAT


def test_date_custom_format() -> None:
    assert norm("29/02/2024", "date", format="%d/%m/%Y") == "2024-02-29"
    assert fault("2024-02-29", "date", format="%d/%m/%Y") == INVALID_FORMAT


def test_datetime_normalizes_to_utc() -> None:
    assert norm("2024-05-01T10:00:00+02:00", "datetime") == "2024-05-01T08:00:00Z"
    assert norm("2024-05-01T10:00:00Z", "datetime") == "2024-05-01T10:00:00Z"
    assert norm("2024-05-01 10:00:00", "datetime") == "2024-05-01T10:00:00Z"  # naive = UTC
    assert norm("2024-05-01T10:00:00.5Z", "datetime") == "2024-05-01T10:00:00.500000Z"


def test_datetime_custom_format_and_bad() -> None:
    assert norm("01.05.2024 10:30", "datetime", format="%d.%m.%Y %H:%M") == "2024-05-01T10:30:00Z"
    assert fault("yesterday", "datetime") == INVALID_FORMAT


def test_datetime_day_overflow_via_offset_is_handled() -> None:
    # 9999-12-31T23:59:59 at -01:00 is past year 9999 in UTC: must be a fault, not a crash
    assert fault("9999-12-31T23:59:59-01:00", "datetime") in (INVALID_FORMAT, OUT_OF_RANGE)


# --- url --------------------------------------------------------------------


def test_url_resolution_and_canonical_form() -> None:
    base = "https://Shop.example.com/cat/"
    assert norm("../item/1#frag", "url", base) == "https://shop.example.com/item/1"
    assert norm("//cdn.example.com/a", "url", base) == "https://cdn.example.com/a"
    assert norm("HTTP://EXAMPLE.com:80", "url") == "http://example.com/"
    assert norm("https://example.com:443/a?b=1", "url") == "https://example.com/a?b=1"
    assert norm("https://example.com:8443/a", "url") == "https://example.com:8443/a"


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "file:///etc/passwd",
        "ftp://example.com/x",
        "https://user:pw@example.com/",
        "https://user@example.com/",
        "/relative/only",
        "https://",
        "http://[::1",
    ],
)
def test_url_rejects_unsafe_or_unresolvable(raw: str) -> None:
    assert fault(raw, "url") == INVALID_FORMAT


def test_url_length_cap() -> None:
    assert fault("https://example.com/" + "a" * 2100, "url") == TOO_LONG
    assert fault("https://example.com/" + "a" * 50, "url", max_length=30) == TOO_LONG


# --- determinism ------------------------------------------------------------


def test_same_input_same_output_every_time() -> None:
    cases = [("1,234.5", "number"), ("2024-05-01T10:00:00+02:00", "datetime"), (" Ünï  ", "string")]
    for raw, t in cases:
        assert {repr(norm(raw, t)) for _ in range(50)} == {repr(norm(raw, t))}
