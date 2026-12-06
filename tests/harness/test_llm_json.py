"""harness/models/llm_json.py: one parser for JSON in model replies (C9, DUP-4).

``tests/golden/harness/llm_json.json`` holds what each caller's own copy of
the parsing code returned for every input below (recorded from verbatim
copies before they were replaced, D-61). Each caller now uses
``parse_llm_json`` with its options and must give the same outcome, KB-15
(derive's fence regex that never matches) included.
"""

from __future__ import annotations

import json

import pytest

from gotham.harness.models.llm_json import (
    NoJSONObjectError,
    parse_llm_json,
    strip_json_fences,
)
from tests.support.golden import assert_golden_json

INPUTS = [
    '{"a": 1}',
    '  {"a": 1}  ',
    '```json\n{"a": 1}\n```',
    '```\n{"a": 1}\n```',
    '```JSON\n{"a": 1}\n```',
    '```json{"a": 1}```',
    '```json\\s{"a": 1}\\s```',  # what KB-15's regex actually matches
    'Here you go: {"a": {"b": [1, 2]}} hope it helps',
    'prefix {"a": 1} suffix }',
    '{"a": 1}\n```',
    '```json\n{"a": 1}\n```\ntrailing note',
    "[1, 2]",
    '```\n[{"a": 1}]\n```',
    '"just a string"',
    "42",
    "",
    "   ",
    "no json here",
    "}{",
    '{"a": 1',
    '{"a": }',
    "{",
    "```",
    "```json```",
    '{"a": "x}y"} tail',
    None,
]


def _outcome(fn, raw):
    try:
        return {"value": fn(raw)}
    except Exception as exc:  # noqa: BLE001 - the outcome is what we pin
        return {"raises": type(exc).__name__}


def _or_none(fn):
    def wrapped(raw):
        try:
            return fn(raw)
        except json.JSONDecodeError:
            return None

    return wrapped


def _dict_or_none(fn):
    def wrapped(raw):
        value = _or_none(fn)(raw)
        return value if isinstance(value, dict) else None

    return wrapped


def _filings(raw):
    from gotham.harness.loop.filings_loop import parse_json_object

    return parse_json_object(raw)


def _identity_check(raw):
    try:
        return parse_llm_json(raw, fences="regex", object_slice="outer_strict")
    except NoJSONObjectError:
        return "<not parsed>"


NEW = {
    "filings_loop": _filings,
    "earnings_loop": _or_none(parse_llm_json),
    "earnings_period": _dict_or_none(parse_llm_json),
    "earnings_indexer": _dict_or_none(lambda raw: parse_llm_json(raw or "")),
    "earnings_derive": lambda raw: parse_llm_json(
        raw, fences="kb15", object_slice="outer"
    ),
    "earnings_identity_check": _identity_check,
    "restatement_evidence": lambda raw: parse_llm_json(
        raw, fences="regex", object_slice="none"
    ),
    "company_profile_fences": lambda raw: strip_json_fences(
        str(raw or ""), style="regex"
    ),
}


def test_every_caller_parses_as_before():
    assert_golden_json(
        "harness/llm_json.json",
        {name: [_outcome(fn, raw) for raw in INPUTS] for name, fn in NEW.items()},
    )


@pytest.mark.parametrize("style", ["prefix", "regex", "kb15"])
def test_unknown_options_are_rejected(style):
    with pytest.raises(ValueError, match="fences"):
        strip_json_fences("x", style="nope")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="object_slice"):
        parse_llm_json("{}", fences=style, object_slice="nope")  # type: ignore[arg-type]
