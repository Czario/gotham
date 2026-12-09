"""Job progress text for the admin panel (10-K/10-Q worker).

The scraper reports progress in terse terminal style ("PLTR   0/1 filings",
"income: fast-path", "[replace]  deleted 77 existing rows  (...)"). The CLI
keeps that style; the worker turns each line into a plain sentence before it
is published to the panel. A line returns ``None`` when it says nothing to an
operator (e.g. "Processing 1 companies...").
"""

from __future__ import annotations

import re
from typing import Callable, Optional, Union

#: what a rule gives: fixed text, text built from the match, or None (drop)
Out = Union[str, Callable[["re.Match[str]"], str], None]
Rule = tuple["re.Pattern[str]", Out]

_STATEMENTS = {
    "income": "Income statement",
    "income_statement": "Income statement",
    "income_statements": "Income statement",
    "balancesheet": "Balance sheet",
    "balance_sheet": "Balance sheet",
    "cashflow": "Cash flow statement",
    "cash_flow": "Cash flow statement",
}


def statement_name(key: str) -> str:
    return _STATEMENTS.get(
        key.strip().lower(), key.strip().replace("_", " ").capitalize()
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _tidy(text: str) -> str:
    """Generic clean-up: no tags, ellipses or runs of spaces; a capital first."""
    text = re.sub(r"^\[[\w\s/-]+\]\s*", "", text.strip())
    text = re.sub(r"\s{2,}", " ", text).rstrip(".").rstrip("…").strip()
    return text[:1].upper() + text[1:] if text else text


def _counts(parts: str, total: int) -> str:
    """'PLTR   1✓ 1⏭ / 3' -> '2 of 3 filings done: 1 saved, 1 already stored'."""
    found = {sym: int(n) for n, sym in re.findall(r"(\d+)\s*(✓|⏭|❌)", parts)}
    saved, stored, failed = found.get("✓", 0), found.get("⏭", 0), found.get("❌", 0)
    pieces = [f"{saved} saved"]
    if stored:
        pieces.append(f"{stored} already stored")
    if failed:
        pieces.append(f"{failed} failed")
    done = saved + stored + failed
    return f"{done} of {_plural(total, 'filing')} done: {', '.join(pieces)}"


#: (pattern, replacement) for milestone lines (``set_status``). A replacement
#: is a format string over the match groups, a function of the match, or
#: ``None`` to drop the line.
_STEPS: list[Rule] = [
    (re.compile(r"^Processing \d+ compan(y|ies)\.*$"), None),
    (
        re.compile(
            r"^\S+\s+filing (\d+)/(\d+)\s+(\S+(?: Q\d| Annual)?)\s+(\S+)\s+(\S+)$"
        ),
        lambda m: (
            f"Filing {m.group(1)} of {m.group(2)}: "
            f"{_period(m.group(3))}{m.group(4)} ({m.group(5)})"
        ),
    ),
    (
        re.compile(r"^⚠ retrying API connection\.*$"),
        "The AI service did not respond: retrying",
    ),
    (re.compile(r"^⚠ connection timeout\.*$"), "The AI service timed out: retrying"),
    (
        re.compile(r"^parsing XBRL\s+(\S+)$"),
        lambda m: f"Parsing XBRL data ({m.group(1)})",
    ),
    (
        re.compile(r"^extracting guidance\s+(\S+)$"),
        lambda m: f"Extracting guidance ({m.group(1)})",
    ),
    (re.compile(r"^company stage$"), "Updating company-level data"),
    (re.compile(r"^\S+\s+guidance agent\.*$"), "Extracting guidance"),
    (
        re.compile(r"^\S+\s+fetching filings\.*$"),
        "Fetching the filing list from SEC EDGAR",
    ),
    (
        re.compile(r"^fetching company data\.*$", re.I),
        "Fetching company data from SEC EDGAR",
    ),
    (
        re.compile(r"^\S+\s+0/(\d+) filings$"),
        lambda m: f"Found {_plural(int(m.group(1)), 'filing')} to process",
    ),
    (
        re.compile(r"^\S+\s+(.*?)\s*/\s*(\d+)$"),
        lambda m: _counts(m.group(1), int(m.group(2))),
    ),
    (re.compile(r"^downloading / parsing XBRL$"), "Downloading and parsing XBRL data"),
    (
        re.compile(r"^extracting\s+(\w+)$"),
        lambda m: f"Extracting {statement_name(m.group(1)).lower()}",
    ),
    (re.compile(r"^running filing agent\.*$"), "Validating and mapping statements"),
    (
        re.compile(r"^(\w+): fast-path$"),
        lambda m: f"{statement_name(m.group(1))}: matches the stored line items",
    ),
    (
        re.compile(r"^(\w+): running agent\.*$"),
        lambda m: f"{statement_name(m.group(1))}: mapping new line items",
    ),
    (
        re.compile(r"^(\w+): done$"),
        lambda m: f"{statement_name(m.group(1))}: line items mapped",
    ),
    (re.compile(r"^\S+\s+company stage\.*$"), "Updating company-level data"),
    (re.compile(r"^\S+\s+guidance complete$"), "Guidance extraction complete"),
    (re.compile(r"^\S+\s+no new filings$"), "No new filing was saved"),
]


def _period(label: str) -> str:
    """'FY2026 Q3' -> 'FY2026 Q3 '; an unknown period ('FY?') -> ''."""
    label = label.strip()
    return "" if not label or label.startswith("FY?") else f"{label} "


def _period_desc(desc: str) -> str:
    """'latest 10-Q 0001321655-26-000048 [cashflow]' -> '10-Q 0001321655-26-000048, cash flow statement'."""
    desc = desc.strip()
    stmt = re.search(r"\s*\[(\w+)\]$", desc)
    if stmt:
        desc = desc[: stmt.start()]
    desc = re.sub(r"^latest\s+", "", desc).strip()
    if stmt:
        desc = f"{desc}, {statement_name(stmt.group(1)).lower()}"
    return desc


#: Notes (``status``): one-off events inside a step.
_NOTES: list[Rule] = [
    (re.compile(r"^Processing \d+ compan(y|ies)\.*$"), None),
    (
        re.compile(r"^\[skip\]\s+period (\S+) already stored.*$"),
        lambda m: f"Skipped the period ending {m.group(1)}: already stored",
    ),
    (
        re.compile(r"^\[skip\]\s+guidance already stored\s+(\S+)$"),
        lambda m: f"Skipped {m.group(1)}: guidance is already stored",
    ),
    (re.compile(r"^\[company\]\s+(.+)$"), lambda m: f"Company: {m.group(1)}"),
    (
        re.compile(r"^\[result\]\s+✓ processed\s+(\S+)$"),
        lambda m: f"Filing {m.group(1)} processed",
    ),
    (
        re.compile(r"^\[result\]\s+✗ failed\s+(\S+)$"),
        lambda m: f"Filing {m.group(1)} could not be loaded",
    ),
    (
        re.compile(
            r"^\[filing\]\s+(\S+(?: Q\d| Annual)?)\s+(\S+)\s+(\S+)\s+extracting$"
        ),
        lambda m: f"Extracting {_period(m.group(1))}{m.group(2)} ({m.group(3)})",
    ),
    (
        re.compile(
            r"^\[guidance\]\s+(\S+(?: Q\d| Annual)?)\s+(\S+)\s+(\S+)\s+extracting$"
        ),
        lambda m: (
            f"Extracting guidance from {_period(m.group(1))}{m.group(2)} ({m.group(3)})"
        ),
    ),
    (
        re.compile(
            r"^\[xbrl\]\s+(\S+(?: Q\d| Annual)?)\s+(\S+)\s+(\S+)\s+0 statement\(s\) extracted"
            r"(?: for statement '(\w+)')?$"
        ),
        lambda m: (
            f"No {statement_name(m.group(4)).lower() if m.group(4) else 'statements'} "
            f"found in {_period(m.group(1))}{m.group(2)} ({m.group(3)})"
        ),
    ),
    (
        re.compile(r"^⚠️?\s*(\S+) \(\d+\) completed with errors$"),
        lambda m: f"{m.group(1)} finished, but some filings could not be loaded",
    ),
    (
        re.compile(r"^⚠️?\s*CIK (\S+) completed with errors$"),
        lambda m: f"CIK {m.group(1)} finished, but some filings could not be loaded",
    ),
    (
        re.compile(r"^❌\s*CIK (\S+) failed: (.+)$"),
        lambda m: f"Loading CIK {m.group(1)} failed: {m.group(2)}",
    ),
    (
        re.compile(r"^\[replace\]\s+deleted (\d+) existing rows\s+\((.*)\)$"),
        lambda m: (
            f"Replaced stored data for {_period_desc(m.group(2))}: "
            f"removed {_plural(int(m.group(1)), 'value')} before writing"
        ),
    ),
    (
        re.compile(r"^\[replace\]\s+no existing rows to delete\s+\((.*)\)$"),
        lambda m: f"No stored data to replace for {_period_desc(m.group(1))}",
    ),
    (
        re.compile(r"^\[upsert\]\s+upserting existing rows\s+\((.*)\)$"),
        lambda m: f"Updating stored data in place for {_period_desc(m.group(1))}",
    ),
    (
        re.compile(r"^\[reload\]\s+skipped delete: filing identity unavailable$"),
        "Kept stored data: the filing's period could not be identified",
    ),
    (
        re.compile(r"^\[skip\]\s+(\S+(?: \S+)?)\s+(\S+)\s+guidance already stored$"),
        lambda m: f"Skipped {m.group(1)} ({m.group(2)}): guidance is already stored",
    ),
    (
        re.compile(r"^\[skip\]\s+(\S+(?: Q\d| Annual)?)\s+(\S+)\s+already stored$"),
        lambda m: f"Skipped {m.group(1)} ({m.group(2)}): already stored",
    ),
]


def _apply(rules: list[Rule], text: str) -> Optional[str]:
    clean = text.strip()
    for pattern, out in rules:
        m = pattern.match(clean)
        if not m:
            continue
        if out is None:
            return None
        if callable(out):
            return out(m)
        return str(out)
    return _tidy(clean) or None


def step_text(message: str) -> Optional[str]:
    """A milestone line for the panel, or ``None`` to leave it out."""
    return _apply(_STEPS, message)


def note_text(message: str) -> Optional[str]:
    """An event line for the panel, or ``None`` to leave it out."""
    return _apply(_NOTES, message)


# ── 8-K / earnings worker ───────────────────────────────────────────────────

_EARNINGS_NODES = {
    "fetch_filing_node": "Fetching the filing",
    "detect_period_node": "Detecting the reporting period",
    "check_period_node": "Checking for stored data for this period",
    "load_company_concepts_node": "Loading the company's line items",
    "detect_document_type_node": "Detecting the document type",
    "agent_document_pipeline_node": "Extracting metrics from the document",
    "mongodb_save_node": "Saving extracted values",
    "save_guidance_node": "Saving guidance",
    "calculate_q4_node": "Calculating Q4 values",
}


def earnings_node_text(node_name: str) -> str:
    """The step a pipeline node starts, as a sentence."""
    if node_name in _EARNINGS_NODES:
        return _EARNINGS_NODES[node_name]
    words = node_name.removesuffix("_node").replace("_", " ").strip()
    return words[:1].upper() + words[1:]


#: [tag] of a pipeline line -> the label shown before its detail
_EARNINGS_TAGS = {
    "fetch": "Fetch",
    "http": "Fetch",
    "file": "Fetch",
    "curl": "Fetch",
    "playwright": "Fetch",
    "source": "Source",
    "period": "Reporting period",
    "check": "Period check",
    "check period": "Period check",
    "load concepts": "Line items",
    "detect type": "Document type",
    "agent doc": "Extraction",
    "agent pipe": "Extraction",
    "pipeline": "Extraction",
    "llm": "AI",
    "memory": "Learning",
    "save": "Save",
    "db": "Save",
    "q4": "Q4",
    "guidance": "Guidance",
    "backfill": "Backfill",
    "industry": "Industry",
}

_EARNINGS_LINES: list[Rule] = [
    (
        re.compile(
            r"^\[fetch\] ([\d,]+) chars, ([\d,]+) lines \((\d+) exhibit\(s\)\)$"
        ),
        lambda m: (
            f"Fetched the filing: {m.group(1)} characters, {m.group(2)} lines "
            f"from {_plural(int(m.group(3)), 'exhibit')}"
        ),
    ),
    (
        re.compile(r"^\[db\] ✓ upserted (\d+) concept\(s\) → \S+ (.+)$"),
        lambda m: f"Saved {_plural(int(m.group(1)), 'value')} for {m.group(2).strip()}",
    ),
    (
        re.compile(
            r"^\[guidance\] ✓ upserted (\d+)/(\d+) guidance record\(s\)(?: for \S+)?$"
        ),
        lambda m: (
            f"Saved {m.group(1)} of {_plural(int(m.group(2)), 'guidance record')}"
        ),
    ),
    (
        re.compile(r"^\[load concepts\]\s+(\d+) concepts\s+\((\w+)\)$"),
        lambda m: (
            f"Loaded {_plural(int(m.group(1)), 'stored line item')} ({m.group(2)})"
        ),
    ),
    (
        re.compile(r"^\[detect type\]\s+(\S+)$"),
        lambda m: (
            f"Document type: {m.group(1).upper() if len(m.group(1)) <= 4 else m.group(1)}"
        ),
    ),
    (
        re.compile(r"^\[period\]\s+✓\s+(\w+)\s+(.+)$"),
        lambda m: f"Reporting period: {m.group(2).strip()} ({m.group(1)})",
    ),
    (
        re.compile(
            r"^\[check period\]\s+re-extract (.+?) — replace after successful save$"
        ),
        lambda m: (
            f"{m.group(1)} is already stored: it will be replaced once the new data is saved"
        ),
    ),
    (
        re.compile(r"^\[check period\]\s+new period — proceeding$"),
        "New reporting period: nothing stored to replace",
    ),
    (
        re.compile(r"^\[agent pipe\]\s+→\s+(\d+) metrics extracted$"),
        lambda m: f"Extracted {_plural(int(m.group(1)), 'metric')}",
    ),
    (
        re.compile(
            r"^\[agent pipe\]\s+concepts:\s+(\d+) mapped\s+(\d+) derived\s+"
            r"(\d+) not in filing\s+\(of (\d+)\)$"
        ),
        lambda m: (
            f"Line items: {m.group(1)} mapped, {m.group(2)} derived, "
            f"{m.group(3)} not in the filing (of {m.group(4)})"
        ),
    ),
]


def earnings_line_text(message: str) -> Optional[str]:
    """A pipeline line ("  [save]  ✗ upsert failed: x") as "Save error: upsert failed: x"."""
    clean = re.sub(r"\s{2,}", " ", message.strip())
    if not clean:
        return None
    for pattern, out in _EARNINGS_LINES:
        m = pattern.match(re.sub(r"\s+", " ", message.strip()))
        if m:
            return out(m) if callable(out) else str(out)
    tag_match = re.match(r"^\[([\w\s/-]+)\]\s*(.*)$", clean)
    if not tag_match:
        return _tidy(clean) or None
    tag, rest = tag_match.group(1).strip().lower(), tag_match.group(2).strip()
    label = _EARNINGS_TAGS.get(tag, tag.capitalize())
    rest = rest.lstrip("·").strip()
    if rest.startswith("✗"):
        rest = rest[1:].strip()
        rest = re.sub(r"^skipped — ", "", rest)
        return f"{label} error: {rest}" if rest else f"{label} error"
    if rest.startswith("✓"):
        rest = rest[1:].strip()
    skipped = re.match(r"^skipped\s*[—:-]\s*(.*)$", rest)
    if skipped:
        return f"{label} skipped: {skipped.group(1)}"
    failed = re.match(r"^failed\s*[—:-]\s*(.*)$", rest)
    if failed:
        return f"{label} error: {failed.group(1)}"
    return f"{label}: {rest}" if rest else label


def elapsed_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m {seconds % 60:.0f}s"


__all__ = [
    "earnings_line_text",
    "earnings_node_text",
    "elapsed_text",
    "note_text",
    "statement_name",
    "step_text",
]
