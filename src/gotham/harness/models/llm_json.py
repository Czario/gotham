"""JSON in model replies: one parser with each caller's old rules (C9, DUP-4).

``parse_llm_json(text)`` strips markdown fences, cuts out the JSON object and
parses it; a ``json.JSONDecodeError`` (a ``ValueError``) means the reply had
no valid JSON. The callers had their own copies that differed in two places,
kept as options so every caller parses exactly as before (D-61):

``fences``
    ``"prefix"``: drop a leading `````json`` or ````` and a trailing `````.
    ``"regex"``: only when the text starts with `````: drop `````json``/`````
    plus whitespace at the start and whitespace plus ````` at the end.
    ``"kb15"``: the earnings derive regex, which escapes ``\\s`` twice and so
    only matches a literal backslash: in practice nothing is stripped and the
    object slice does the work (KB-15, kept until Stage 5).

``object_slice``
    ``"lenient"``: from the first ``{`` (when it is not at the start) and up
    to the last ``}`` (when there is one).
    ``"outer"``: first ``{`` to last ``}`` when both exist in that order.
    ``"outer_strict"``: the same with ``}`` strictly after ``{``; otherwise
    ``NoJSONObjectError``.
    ``"none"``: parse the text as it is.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

FenceStyle = Literal["prefix", "regex", "kb15"]
ObjectSlice = Literal["lenient", "outer", "outer_strict", "none"]

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")
_KB15_FENCE_RE = re.compile(r"^```(?:json)?\\s*|\\s*```$")


class NoJSONObjectError(ValueError):
    """The reply contains no ``{...}`` object (``object_slice="outer_strict"``)."""


def strip_json_fences(text: str, *, style: FenceStyle = "prefix") -> str:
    """*text* stripped of a markdown code fence around it."""
    cleaned = text.strip()
    if style == "prefix":
        return (
            cleaned.removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
    if style in ("regex", "kb15"):
        if cleaned.startswith("```"):
            pattern = _FENCE_RE if style == "regex" else _KB15_FENCE_RE
            cleaned = pattern.sub("", cleaned).strip()
        return cleaned
    raise ValueError(f"unknown fences style {style!r}")


def _slice_object(text: str, style: ObjectSlice) -> str:
    start, end = text.find("{"), text.rfind("}")
    if style == "lenient":
        if start > 0:
            text = text[start:]
        end = text.rfind("}")
        return text[: end + 1] if end >= 0 else text
    if style == "outer":
        return text[start : end + 1] if start >= 0 and end >= start else text
    if style == "outer_strict":
        if start >= 0 and end > start:
            return text[start : end + 1]
        raise NoJSONObjectError("no JSON object in the reply")
    if style == "none":
        return text
    raise ValueError(f"unknown object_slice style {style!r}")


def parse_llm_json(
    text: str,
    *,
    fences: FenceStyle = "prefix",
    object_slice: ObjectSlice = "lenient",
) -> Any:
    """Parse the JSON in a model reply; ``json.JSONDecodeError`` if there is none."""
    if object_slice not in ("lenient", "outer", "outer_strict", "none"):
        raise ValueError(f"unknown object_slice style {object_slice!r}")
    cleaned = strip_json_fences(text, style=fences)
    return json.loads(_slice_object(cleaned, object_slice))


__all__ = [
    "NoJSONObjectError",
    "parse_llm_json",
    "strip_json_fences",
]


class LastJsonObject:
    """A ``re.Pattern``-like finder for the last complete JSON object in a
    text, nested objects included (HAR-4, D-85: the earnings default regex
    could not match a result carrying an ``__evidence__`` dict)."""

    class _Match:
        def __init__(self, text: str) -> None:
            self._text = text

        def group(self) -> str:
            return self._text

    def search(self, text: str) -> "LastJsonObject._Match | None":
        import json as _json

        decoder = _json.JSONDecoder()
        found = None
        i = text.find("{")
        while i != -1:
            try:
                _obj, end = decoder.raw_decode(text, i)
            except ValueError:
                i = text.find("{", i + 1)
                continue
            found = text[i:end]  # decoding at "{" always yields an object
            i = text.find("{", end)
        return LastJsonObject._Match(found) if found is not None else None
