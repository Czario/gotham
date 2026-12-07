"""Line-document navigation: shared helpers and the MD&A tool set.

The helpers (Stage 4, C6) back every read-only document tool: the MD&A tools
below (guidance pass), the earnings pi tools and the company-profile tools.
Each tool keeps its own name, docstring, limits and messages; only the
mechanics live here.

``build_mda_tools``: ``get_document_info``, ``read_lines`` and ``search`` over
the MD&A text. The terminal ``finalize_guidance`` tool is supplied by the
generic agent loop, so these tools only read — they never write anything.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional, Sequence

from gotham.harness.tools.schema import tool


# ── model-supplied search patterns (SEC-4, D-99) ────────────────────────────

#: Longest pattern kept as a regex; longer ones are searched literally.
MAX_PATTERN_CHARS = 200
#: Only this much of each line is searched with a model-supplied pattern.
MAX_SEARCH_LINE_CHARS = 2_000

_LOOKAROUND_OPENERS = ("(?=", "(?!", "(?<=", "(?<!", "(?P=")


def _quantifier_at(pattern: str, i: int) -> tuple[int, bool]:
    """Length and variability of a quantifier starting at *i* (0 if none)."""
    if i >= len(pattern):
        return 0, False
    ch = pattern[i]
    if ch in "*+":
        return 1, True
    if ch == "?":
        return 1, False  # zero-or-one is bounded
    if ch == "{":
        m = re.match(r"\{(\d*)(,?)(\d*)\}", pattern[i:])
        if m:
            low, comma, high = m.groups()
            return m.end(), bool(comma) and low != high
    return 0, False


def _is_backtracking_risk(pattern: str) -> bool:
    """True for a backreference, a lookaround, or a group holding a variable
    quantifier or an alternation that is itself repeated a variable number of
    times: the shapes that backtrack exponentially (``(a+)+``, ``(a|aa)*``)."""
    stack: list[dict[str, bool]] = [{"var": False, "alt": False}]
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n and pattern[i + 1].isdigit() and pattern[i + 1] != "0":
                return True  # backreference
            i += 2
            size, variable = _quantifier_at(pattern, i)
            stack[-1]["var"] = stack[-1]["var"] or variable
            i += size
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            i = j + 1
            size, variable = _quantifier_at(pattern, i)
            if variable:
                stack[-1]["var"] = True
            i += size
        elif ch == "(":
            if pattern.startswith(_LOOKAROUND_OPENERS, i):
                return True
            stack.append({"var": False, "alt": False})
            i += 1
        elif ch == ")":
            inner = stack.pop() if len(stack) > 1 else {"var": False, "alt": False}
            size, variable = _quantifier_at(pattern, i + 1)
            if variable and (inner["var"] or inner["alt"]):
                return True
            stack[-1]["var"] = stack[-1]["var"] or inner["var"] or variable
            i += 1 + size
        elif ch == "|":
            stack[-1]["alt"] = True
            i += 1
        else:
            i += 1
            size, variable = _quantifier_at(pattern, i)
            if size and ch not in "*+?}":
                stack[-1]["var"] = stack[-1]["var"] or variable
                i += size
    return False


def compile_search_pattern(pattern: str) -> tuple["re.Pattern[str]", bool]:
    """Compile a model-supplied search pattern, case-insensitive.

    Returns ``(compiled, is_regex)``. A pattern that is invalid, longer than
    ``MAX_PATTERN_CHARS`` or shaped for catastrophic backtracking is
    searched as literal text instead.
    """
    if len(pattern) <= MAX_PATTERN_CHARS and not _is_backtracking_risk(pattern):
        try:
            return re.compile(pattern, re.IGNORECASE), True
        except re.error:
            pass
    return re.compile(re.escape(pattern), re.IGNORECASE), False


_WORD = re.compile(r"[a-zA-Z]{4,}")


def build_word_index(lines: Sequence[str]) -> dict[str, list[int]]:
    """Map each lowercase word of 4+ letters to the indexes of its lines."""
    index: dict[str, list[int]] = {}
    for i, line in enumerate(lines):
        for word in _WORD.findall(line.lower()):
            index.setdefault(word, []).append(i)
    return index


def group_blocks(indices: Sequence[int], ctx: int) -> list[list[int]]:
    """Group sorted line indexes: a gap of at most ``2 * ctx`` joins a block."""
    blocks: list[list[int]] = [[indices[0]]]
    for m in indices[1:]:
        if m - blocks[-1][-1] <= ctx * 2:
            blocks[-1].append(m)
        else:
            blocks.append([m])
    return blocks


def read_line_range(
    lines: Sequence[str],
    start: int,
    end: int,
    *,
    width: int,
    invalid: Callable[[int], str],
) -> str:
    """Lines ``start..end`` (1-based, inclusive), each cut to *width* chars."""
    total = len(lines)
    if start < 1 or end > total or start > end:
        return invalid(total)
    out = [f"{i + 1:5d}: {lines[i][:width]}" for i in range(start - 1, min(end, total))]
    return f"Lines {start}-{min(end, total)} of {total:,}:\n" + "\n".join(out)


def search_lines(
    lines: Sequence[str],
    word_index: dict[str, list[int]],
    query: str,
    ctx: int,
    *,
    width: int,
    max_blocks: int = 15,
    block_tag: Optional[Callable[[int], str]] = None,
) -> str:
    """Lines matching *query* (all its words, else any word, or the phrase).

    Matches are grouped into blocks with *ctx* lines of context; at most
    *max_blocks* blocks are shown. ``block_tag(first_match_index)`` may label
    a block (e.g. which exhibit it is in).
    """
    if not query.strip():
        return "Empty query — provide a search term."
    query_lower = query.lower()
    words = _WORD.findall(query_lower)

    candidates: set[int] = set()
    if words:
        candidates = set(word_index.get(words[0], []))
        for w in words[1:]:
            candidates &= set(word_index.get(w, []))
        if not candidates:
            for w in words:
                candidates |= set(word_index.get(w, []))

    direct = {i for i, line in enumerate(lines) if query_lower in line.lower()}
    matches = candidates | direct
    if not matches:
        return f"No lines found matching '{query}'."

    total = len(lines)
    blocks = group_blocks(sorted(matches), ctx)
    out: list[str] = []
    for block in blocks[:max_blocks]:
        lo = max(0, block[0] - ctx)
        hi = min(total, block[-1] + ctx + 1)
        label = block_tag(block[0]) if block_tag else ""
        tag = f" ({label})" if label else ""
        out.append(f"── lines {lo + 1}-{hi}{tag} ──")
        for i in range(lo, hi):
            marker = ">>>" if i in matches else "   "
            out.append(f"{marker} {i + 1:5d}: {lines[i][:width]}")
    if len(blocks) > max_blocks:
        out.append(f"... ({len(blocks) - max_blocks} more blocks)")
    return "\n".join(out)


def build_mda_tools(document_text: str) -> list[Any]:
    """Build the read-only MD&A navigation toolset."""
    lines = (document_text or "").split("\n")
    total_lines = len(lines)
    total_chars = len(document_text or "")

    word_index = build_word_index(lines)

    @tool
    def get_document_info() -> str:
        """Get an overview of the MD&A document (size + opening lines).

        Call this FIRST to orient yourself, then use search()/read_lines().
        """
        preview = []
        for line in lines:
            stripped = line.strip()
            if len(stripped) > 3:
                preview.append(stripped[:140])
            if len(preview) >= 20:
                break
        toc = "\n".join(f"  {i + 1:5d}: {p}" for i, p in enumerate(preview))
        return (
            f"MD&A document: {total_chars:,} characters, {total_lines:,} lines\n"
            f"Opening lines:\n{toc}"
        )

    @tool
    def read_lines(start: int, end: int) -> str:
        """Read a range of lines from the MD&A (1-based, inclusive)."""
        return read_line_range(
            lines,
            start,
            end,
            width=400,
            invalid=lambda total: (
                f"Invalid range. Document has {total:,} lines. "
                f"Use read_lines(1, min(400, {total}))."
            ),
        )

    @tool
    def search(query: str, context_lines: int = 3) -> str:
        """Search the MD&A for a term, returning matches with context.

        Use it to locate forward-looking language quickly: "guidance",
        "outlook", "expect", "forecast", "anticipate", "we plan to".
        """
        if not query.strip():
            return "Empty query — provide a search term."
        ctx = max(0, int(context_lines))
        return search_lines(lines, word_index, query, ctx, width=220)

    return [get_document_info, read_lines, search]
