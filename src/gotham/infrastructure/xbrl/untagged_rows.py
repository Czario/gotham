"""Statement rows the filing shows with a number but did not tag (D-171).

SEC rules require every number on the face of a statement to be tagged, but
filers sometimes leave a line (a subtotal, an "other" line) untagged. Such a
row never reaches the XBRL extraction, so the stored statement misses it.

This reader finds them in the filing's inline-XBRL HTML. It uses the tagged
cells of the same table for everything it cannot read from the row itself:

* the statement table is the one holding most of the statement's own facts
  (concept + context of the current period);
* the current-period column is the column those facts sit in;
* the scale is the ``scale`` of the nearest tagged cell in that column, so a
  per-share or share-count section keeps its own scale.

A row is returned only when its current-period cell holds a number; rows
without a value are left out. Each row also gets the context of its column,
so it is dated like the tagged values beside it.
"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from bs4 import BeautifulSoup

_NUMBER = re.compile(r"^(\()?([-−–])?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(\))?$")
_MIN_TABLE_FACTS = 3


def _is_fact(tag: Any) -> bool:
    return bool(getattr(tag, "name", None)) and tag.name.lower() == "ix:nonfraction"


def _grid(tr: Any) -> list[tuple[int, int, Any]]:
    """(first column, column span, cell) for each cell of a row."""
    out: list[tuple[int, int, Any]] = []
    col = 0
    for cell in tr.find_all(["td", "th"], recursive=False):
        try:
            span = max(1, int(cell.get("colspan") or 1))
        except (TypeError, ValueError):
            span = 1
        out.append((col, span, cell))
        col += span
    return out


def _cell_at(grid: list[tuple[int, int, Any]], column: int) -> Optional[int]:
    for idx, (start, span, _cell) in enumerate(grid):
        if start <= column < start + span:
            return idx
    return None


def _text(cell: Any) -> str:
    return re.sub(r"\s+", "", cell.get_text("", strip=True).replace("\xa0", ""))


def _row_value(grid: list[tuple[int, int, Any]], column: int) -> Optional[Decimal]:
    """The number shown in *column*, with a parenthesis split into side cells."""
    idx = _cell_at(grid, column)
    if idx is None:
        return None
    text = _text(grid[idx][2]).replace("$", "")
    if not text:
        return None
    if idx > 0 and _text(grid[idx - 1][2]).replace("$", "") == "(":
        text = "(" + text
    if idx + 1 < len(grid) and _text(grid[idx + 1][2]).startswith(")"):
        text += ")"
    match = _NUMBER.match(text)
    if not match:
        return None
    open_p, minus, digits, decimals, close_p = match.groups()
    if bool(open_p) != bool(close_p):
        return None
    try:
        number = Decimal(digits.replace(",", "") + (decimals or ""))
    except InvalidOperation:
        return None
    return -number if (open_p or minus) else number


def find_untagged_statement_rows(
    html: str, tagged: Iterable[tuple[str, str]]
) -> list[dict[str, Any]]:
    """Untagged rows with a current-period number in the statement's table.

    *tagged* is the statement's own current-period facts as
    ``(concept, context_id)``. Each result has ``label``, ``value`` (scaled,
    signed as shown), ``scale``, ``context_id`` (of its column), ``row``
    (index in the table) and
    ``after_concept`` / ``before_concept`` (the nearest tagged rows).
    """
    wanted = {(str(c), str(x)) for c, x in tagged if c and x}
    if not html or not wanted:
        return []
    soup = BeautifulSoup(html, "html.parser")

    best: tuple[int, Any] | None = None
    tables: list[Any] = list(soup.find_all("table"))
    for table in tables:
        hits = sum(
            1
            for fact in table.find_all(_is_fact)
            if (str(fact.get("name") or ""), str(fact.get("contextref") or ""))
            in wanted
        )
        if hits >= _MIN_TABLE_FACTS and (best is None or hits > best[0]):
            best = (hits, table)
    if best is None:
        return []
    table = best[1]

    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    grids = [_grid(tr) for tr in rows]

    # the current-period column: where the statement's own facts sit
    columns: Counter[int] = Counter()
    for grid in grids:
        for start, _span, cell in grid:
            for fact in cell.find_all(_is_fact):
                key = (str(fact.get("name") or ""), str(fact.get("contextref") or ""))
                if key in wanted:
                    columns[start] += 1
    if not columns:
        return []
    column = columns.most_common(1)[0][0]
    contexts: Counter[str] = Counter()
    for grid in grids:
        idx = _cell_at(grid, column)
        if idx is None:
            continue
        for fact in grid[idx][2].find_all(_is_fact):
            key = (str(fact.get("name") or ""), str(fact.get("contextref") or ""))
            if key in wanted:
                contexts[key[1]] += 1
    context_id = contexts.most_common(1)[0][0] if contexts else None

    # tagged cells of that column: row index -> (concept, scale)
    tagged_rows: dict[int, tuple[str, int]] = {}
    for r, grid in enumerate(grids):
        idx = _cell_at(grid, column)
        fact = grid[idx][2].find(_is_fact) if idx is not None else None
        if fact is None:
            continue
        try:
            scale = int(fact.get("scale") or 0)
        except (TypeError, ValueError):
            scale = 0
        tagged_rows[r] = (str(fact.get("name") or ""), scale)
    if not tagged_rows:
        return []

    found: list[dict[str, Any]] = []
    for r, (tr, grid) in enumerate(zip(rows, grids, strict=True)):
        if tr.find(_is_fact) is not None or not grid:
            continue
        label = grid[0][2].get_text(" ", strip=True).replace("\xa0", " ").strip()
        if not label or len(label) > 140 or label.endswith(":"):
            continue
        number = _row_value(grid, column)
        if number is None:
            continue
        nearest = min(tagged_rows, key=lambda t: (abs(t - r), t))
        scale = tagged_rows[nearest][1]
        above = [t for t in tagged_rows if t < r]
        below = [t for t in tagged_rows if t > r]
        found.append(
            {
                "label": label,
                "value": float(number * (Decimal(10) ** scale)),
                "scale": scale,
                "context_id": context_id,
                "row": r,
                "after_concept": tagged_rows[max(above)][0] if above else None,
                "before_concept": tagged_rows[min(below)][0] if below else None,
            }
        )
    return found
