"""Dataset schema + extraction config validation (ADR-016 D3)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from packages.pipeline.errors import ConfigError
from packages.pipeline.extraction import compile_json_path, parse_extraction_config
from packages.pipeline.schema import parse_schema_definition

DS = str(uuid.uuid4())


def _schema(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "fields": {
            "sku": {"type": "string", "required": True, "max_length": 64},
            "price": {"type": "number", "decimal_separator": ","},
            "seen": {"type": "date", "format": "%d/%m/%Y"},
        },
        "key_fields": ["sku"],
    }
    base.update(over)
    return base


def _issues(defn: Any) -> set[tuple[str, str]]:
    with pytest.raises(ConfigError) as exc:
        parse_schema_definition(defn)
    return {(i.path, i.code) for i in exc.value.issues}


def test_valid_schema_parses() -> None:
    s = parse_schema_definition(_schema())
    assert s.key_fields == ("sku",)
    assert s.fields["price"].decimal_separator == ","
    assert s.fields["sku"].required is True


def test_schema_without_key_fields_is_allowed() -> None:
    s = parse_schema_definition({"fields": {"a": {"type": "string"}}})
    assert s.key_fields == ()


@pytest.mark.parametrize("bad", [None, [], "x", 1])
def test_schema_must_be_object(bad: Any) -> None:
    assert _issues(bad) == {("$", "invalid_type")}


def test_unknown_keys_rejected_everywhere() -> None:
    d = _schema(extra=1)
    d["fields"]["sku"]["pattern"] = "^a+$"  # regex is deliberately unsupported
    got = _issues(d)
    assert {("$.extra", "unknown_key"), ("$.fields.sku.pattern", "unknown_key")} <= got


def test_ref_is_not_a_thing() -> None:
    d = {"fields": {"a": {"$ref": "http://evil/x"}}}
    assert ("$.fields.a.$ref", "unknown_key") in _issues(d)


@pytest.mark.parametrize("name", ["Sku", "1a", "a-b", "", "a" * 65, "é"])
def test_field_names_restricted(name: str) -> None:
    assert (f"$.fields.{name}", "invalid_name") in _issues({"fields": {name: {"type": "string"}}})


def test_key_fields_rules() -> None:
    d = _schema(key_fields=["price", "nope", "sku", "sku"])
    got = _issues(d)
    assert ("$.key_fields[0]", "key_must_be_required") in got
    assert ("$.key_fields[1]", "unknown_field") in got
    assert ("$.key_fields[3]", "duplicate") in got


def test_option_applicability() -> None:
    d = {
        "fields": {
            "a": {"type": "integer", "max_length": 5},
            "b": {"type": "boolean", "enum": [True]},
            "c": {"type": "string", "decimal_separator": ","},
            "d": {"type": "string", "format": "%Y"},
        }
    }
    assert _issues(d) == {
        ("$.fields.a.max_length", "not_applicable"),
        ("$.fields.b.enum", "not_applicable"),
        ("$.fields.c.decimal_separator", "not_applicable"),
        ("$.fields.d.format", "not_applicable"),
    }


@pytest.mark.parametrize("fmt", ["%B %d", "%a", "%c", "%", "plain", "%Y%", "%x"])
def test_locale_dependent_or_malformed_date_formats_rejected(fmt: str) -> None:
    d = {"fields": {"d": {"type": "date", "format": fmt}}}
    assert ("$.fields.d.format", "invalid_value") in _issues(d)


def test_enum_validation() -> None:
    assert _issues({"fields": {"a": {"type": "string", "enum": ["x", "x"]}}})
    assert _issues({"fields": {"a": {"type": "integer", "enum": ["1"]}}})
    assert _issues({"fields": {"a": {"type": "string", "enum": []}}})
    ok = parse_schema_definition({"fields": {"a": {"type": "integer", "enum": [1, 2]}}})
    assert ok.fields["a"].enum == (1, 2)


def test_bool_is_not_an_int_for_limits() -> None:
    assert _issues({"fields": {"a": {"type": "string", "max_length": True}}})


# --- extraction config ------------------------------------------------------

FIELDS = frozenset({"sku", "price", "seen"})


def _html(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "dataset_id": DS,
        "parser": "html",
        "record_selector": "div.p",
        "fields": {"sku": {"selector": ".sku"}, "price": {"selector": "a", "attr": "href"}},
    }
    base.update(over)
    return base


def _cfg_issues(raw: Any) -> set[tuple[str, str]]:
    with pytest.raises(ConfigError) as exc:
        parse_extraction_config(raw, schema_fields=FIELDS)
    return {(i.path, i.code) for i in exc.value.issues}


def test_valid_html_config() -> None:
    c = parse_extraction_config(_html(), schema_fields=FIELDS)
    assert c.parser == "html" and c.record_selector == "div.p"
    assert c.fields["price"].attr == "href"


def test_valid_json_config() -> None:
    raw = {
        "dataset_id": DS,
        "parser": "json",
        "record_path": "data.items",
        "fields": {"sku": {"path": "id"}, "price": {"path": "p.amount[0]"}},
    }
    c = parse_extraction_config(raw, schema_fields=FIELDS)
    assert c.record_path == ("data", "items")
    assert c.fields["price"].path == ("p", "amount", 0)


def test_html_config_errors() -> None:
    got = _cfg_issues(
        _html(
            record_selector="div[",
            fields={"nope": {"selector": "a"}, "sku": {"selector": "(((", "attr": "on click"}},
        )
    )
    assert ("$.extraction.record_selector", "invalid_value") in got
    assert ("$.extraction.fields.nope", "unknown_field") in got
    assert ("$.extraction.fields.sku.selector", "invalid_value") in got
    assert ("$.extraction.fields.sku.attr", "invalid_value") in got


def test_html_record_selector_cannot_be_empty_and_dataset_must_be_uuid() -> None:
    got = _cfg_issues(_html(record_selector="", dataset_id="nope"))
    assert ("$.extraction.record_selector", "invalid_value") in got
    assert ("$.extraction.dataset_id", "invalid_value") in got


def test_mixing_parser_options_rejected() -> None:
    assert ("$.extraction.record_path", "not_applicable") in _cfg_issues(_html(record_path="a"))
    j = {
        "dataset_id": DS,
        "parser": "json",
        "record_selector": "a",
        "fields": {"sku": {"path": "x"}},
    }
    assert ("$.extraction.record_selector", "not_applicable") in _cfg_issues(j)


def test_selector_length_capped() -> None:
    assert _cfg_issues(_html(record_selector="a" * 501))


@pytest.mark.parametrize("path", ["a..b", "a.", ".a", "a[x]", "a[1", "a b", "a-" * 150, "a[1]b"])
def test_bad_json_paths(path: str) -> None:
    with pytest.raises(ValueError):
        compile_json_path(path)


@pytest.mark.parametrize(
    ("path", "want"),
    [("", ()), ("$", ()), ("a", ("a",)), ("a.b[2][3].c", ("a", "b", 2, 3, "c")), ("[0]", (0,))],
)
def test_json_paths(path: str, want: tuple[Any, ...]) -> None:
    assert compile_json_path(path) == want
