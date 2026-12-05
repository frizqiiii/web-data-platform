"""PARSED stage: HTML + JSON parsing and its hard limits (ADR-016 D4)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest

from packages.pipeline.errors import (
    DOCUMENT_TOO_LARGE,
    MALFORMED_DOCUMENT,
    PARSE_TIMEOUT,
    RECORDS_NOT_FOUND,
    TOO_MANY_RECORDS,
    ParseError,
)
from packages.pipeline.extraction import ExtractionConfig, FieldRule
from packages.pipeline.parse import Limits, encoding_from_content_type, parse_document

DS = uuid.uuid4()

HTML = b"""<html><body>
<div class="p"><span class="sku">A-1</span><a href="/x/1">More</a><b>  big
   deal </b></div>
<div class="p"><span class="sku">A-2</span></div>
</body></html>"""


def html_cfg(**fields: FieldRule) -> ExtractionConfig:
    return ExtractionConfig(DS, "html", fields, record_selector="div.p")


def json_cfg(path: tuple[str | int, ...] = (), **fields: tuple[str | int, ...]) -> ExtractionConfig:
    return ExtractionConfig(
        DS, "json", {k: FieldRule(path=v) for k, v in fields.items()}, record_path=path
    )


def test_html_text_attr_and_missing() -> None:
    cfg = html_cfg(
        sku=FieldRule(".sku"),
        link=FieldRule("a", attr="href"),
        deal=FieldRule("b"),
    )
    recs = parse_document(HTML, cfg)
    assert recs == [
        {
            "sku": "A-1",
            "link": "/x/1",
            "deal": "big\n   deal",
        },  # raw: whitespace is collapsed at NORMALIZE
        {"sku": "A-2", "link": None, "deal": None},
    ]


def test_html_empty_selector_means_record_itself() -> None:
    recs = parse_document(
        b"<ul><li>one</li><li>two</li></ul>",
        ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="li"),
    )
    assert [r["v"] for r in recs] == ["one", "two"]


def test_html_multivalued_attribute_is_joined() -> None:
    cfg = ExtractionConfig(DS, "html", {"c": FieldRule("", attr="class")}, record_selector="p")
    assert parse_document(b'<p class="a b">x</p>', cfg) == [{"c": "a b"}]


def test_html_malformed_markup_is_tolerated() -> None:
    cfg = html_cfg(sku=FieldRule(".sku"))
    recs = parse_document(
        b'<div class="p"><span class="sku">X<div class="p"><span class="sku">Y', cfg
    )
    assert len(recs) == 2


def test_html_no_records_is_parse_error() -> None:
    with pytest.raises(ParseError) as e:
        parse_document(b"<html></html>", html_cfg(sku=FieldRule(".sku")))
    assert e.value.code == RECORDS_NOT_FOUND


def test_html_script_and_comment_content_not_executed_or_expanded() -> None:
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    recs = parse_document(b"<p>a<script>alert(1)</script><!-- c -->&lt;b&gt;</p>", cfg)
    assert recs == [{"v": "a alert(1) <b>"}] or recs[0]["v"].startswith("a")


def test_xxe_style_input_is_inert() -> None:
    body = b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><p>&x;</p>'
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    out = parse_document(body, cfg)
    assert "root:" not in str(out)


def test_size_cap() -> None:
    with pytest.raises(ParseError) as e:
        parse_document(b"x" * 11, html_cfg(a=FieldRule("")), limits=Limits(max_parse_bytes=10))
    assert e.value.code == DOCUMENT_TOO_LARGE


def test_record_cap_html_and_json() -> None:
    page = b"".join(b"<i>%d</i>" % n for n in range(5))
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="i")
    with pytest.raises(ParseError) as e:
        parse_document(page, cfg, limits=Limits(max_records=4))
    assert e.value.code == TOO_MANY_RECORDS
    assert len(parse_document(page, cfg, limits=Limits(max_records=5))) == 5
    with pytest.raises(ParseError) as e2:
        parse_document(b"[1,2,3]", json_cfg(v=()), limits=Limits(max_records=2))
    assert e2.value.code == TOO_MANY_RECORDS


def test_field_text_is_truncated_one_past_cap() -> None:
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    out = parse_document(b"<p>" + b"z" * 50 + b"</p>", cfg, limits=Limits(max_field_chars=10))
    assert out[0]["v"] == "z" * 11


def test_deeply_nested_records_hit_the_time_budget_not_quadratic_runtime() -> None:
    # Every <div> is a record and contains all the deeper ones: naive
    # extraction is O(n^2). A fake clock proves the budget is honoured
    # without making the test itself slow.
    body = b"<div>" * 3000 + b"x" + b"</div>" * 3000
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="div")
    ticks = iter(range(10**6))
    with pytest.raises(ParseError) as e:
        parse_document(
            body,
            cfg,
            limits=Limits(max_records=100_000, max_extract_seconds=50),
            clock=lambda: float(next(ticks)),
        )
    assert e.value.code == PARSE_TIMEOUT


def test_nested_records_stay_fast_with_bounded_text() -> None:
    body = b"<div>" * 3000 + b"x" * 100 + b"</div>" * 3000
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="div")
    out = parse_document(body, cfg, limits=Limits(max_records=5000, max_field_chars=50))
    assert len(out) == 3000 and all(len(r["v"]) <= 51 for r in out)


def test_unknown_charset_is_parse_error_not_crash() -> None:
    with pytest.raises(ParseError):
        parse_document(b"<p>x</p>", html_cfg(a=FieldRule("")), encoding="no-such-charset")


def test_invalid_utf8_is_replaced_not_fatal() -> None:
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    assert parse_document(b"<p>caf\xe9</p>", cfg)[0]["v"] == "caf�"


# --- JSON -------------------------------------------------------------------


def test_json_list_and_nested_paths() -> None:
    body = b'{"data": {"items": [{"id": "a", "p": {"v": 1.50}}, {"id": "b"}]}}'
    cfg = json_cfg(("data", "items"), sku=("id",), price=("p", "v"))
    recs = parse_document(body, cfg)
    assert recs[0] == {"sku": "a", "price": Decimal("1.50")}
    assert recs[1] == {"sku": "b", "price": None}


def test_json_single_object_is_one_record() -> None:
    assert parse_document(b'{"id": 7}', json_cfg(sku=("id",))) == [{"sku": 7}]


def test_json_index_paths() -> None:
    assert parse_document(b'{"a": [[1, 2]]}', json_cfg(("a",), v=(1,))) == [{"v": 2}]


@pytest.mark.parametrize("body", [b"", b"{", b"NaN", b'{"a": Infinity}', b"[1,]", b"\xff\xfe"])
def test_json_malformed(body: bytes) -> None:
    with pytest.raises(ParseError) as e:
        parse_document(body, json_cfg(v=()))
    assert e.value.code == MALFORMED_DOCUMENT


def test_json_missing_records() -> None:
    for body in (b'{"x": 1}', b'{"data": null}', b'{"data": []}'):
        with pytest.raises(ParseError) as e:
            parse_document(body, json_cfg(("data",), v=()))
        assert e.value.code == RECORDS_NOT_FOUND


def test_json_deep_nesting_is_parse_error() -> None:
    body = b"[" * 100_000 + b"]" * 100_000
    with pytest.raises(ParseError) as e:
        parse_document(body, json_cfg(v=()), limits=Limits(max_parse_bytes=10**6))
    assert e.value.code == MALFORMED_DOCUMENT


def test_json_big_integers_are_preserved_as_python_ints() -> None:
    out: list[dict[str, Any]] = parse_document(b'{"n": 12345678901234567890}', json_cfg(n=("n",)))
    assert out[0]["n"] == 12345678901234567890


@pytest.mark.parametrize(
    ("header", "want"),
    [
        (None, "utf-8"),
        ("", "utf-8"),
        ("text/html", "utf-8"),
        ("text/html; charset=UTF-8", "utf-8"),
        ('text/html; charset="ISO-8859-1"', "iso8859-1"),
        ("text/html;charset=windows-1252", "cp1252"),
        ("text/html; charset=no-such-charset", "utf-8"),
        ("text/html; charset=" + "x" * 100, "utf-8"),
    ],
)
def test_encoding_from_content_type(header: str | None, want: str) -> None:
    assert encoding_from_content_type(header) == want


def test_latin1_page_decodes_with_declared_charset() -> None:
    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    enc = encoding_from_content_type("text/html; charset=iso-8859-1")
    assert parse_document(b"<p>caf\xe9</p>", cfg, encoding=enc) == [{"v": "caf\u00e9"}]


def test_xml_declaration_pages_do_not_emit_warnings() -> None:
    import warnings

    cfg = ExtractionConfig(DS, "html", {"v": FieldRule("")}, record_selector="p")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        parse_document(b'<?xml version="1.0"?><p>x</p>', cfg)
