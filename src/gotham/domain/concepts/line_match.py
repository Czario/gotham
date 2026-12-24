"""Which stored row each line of a filing belongs to, decided for all lines together (D-236).

A filing repeats earlier years next to its own, and those repeated figures say which
stored row a line is, whatever the filer calls it now. The order:

1. same tag, and the repeated figures agree with the row;
2. the figures agree with exactly one other free row, and the name agrees too;
   once the tags have had their rows, the place in the statement will do for the name;
3. same tag, but the figures changed and no better row took it: a restatement;
   then another spelling of the same thing (an equivalent tag, or the same label)
   where the figures do not speak against it;
4. otherwise a new row. When a row came close, it is named for a person to review.

One row takes one line of a filing, and one line takes one row. Pure: no I/O.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Iterable, Mapping, Optional

from gotham.domain.concepts.canonical import (
    are_distinct_net_income,
    equivalence_class,
)
from gotham.domain.concepts.labels import (
    CATCH_ALL_LABELS,
    clean_label,
    line_label_key,
)

__all__ = [
    "FiledLine",
    "LineMatch",
    "StoredLine",
    "BY_FIGURES",
    "are_incompatible_concepts",
    "compare_figures",
    "figures_contradict",
    "is_distinct_official_tags",
    "match_lines",
    "tag_key",
]

Figures = Mapping[Any, float]

#: reasons of a match that the repeated figures prove
BY_FIGURES = frozenset({"same_tag_same_figures", "same_figures"})

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_IGNORED = frozenset({"and", "of", "the", "in", "to", "for", "on", "from", "by", "a"})
# Two labels or XBRL tags alike except for one of these pairs are distinct financial lines
# and must NEVER be auto-merged by figures, labels, or LLM alias suggestions.
_OPPOSITES = (
    # Accounting direction, timing, and scope
    ("basic", "diluted"),
    ("current", "noncurrent"),
    ("gross", "net"),
    ("purchase", "sale"),
    ("purchases", "sales"),
    ("increase", "decrease"),
    ("issuance", "repurchase"),
    ("issued", "outstanding"),
    ("proceeds", "payments"),
    ("proceeds", "repayments"),
    ("borrowings", "repayments"),
    ("asset", "liability"),
    ("assets", "liabilities"),
    ("receivable", "payable"),
    ("receivables", "payables"),
    ("income", "expense"),
    ("inflows", "outflows"),
    ("short", "long"),
    ("beginning", "ending"),
    ("authorized", "remaining"),
    ("continuing", "discontinued"),
    ("realized", "unrealized"),
    ("restricted", "unrestricted"),
    ("tangible", "intangible"),
    ("cash", "noncash"),
    ("domestic", "foreign"),
    ("federal", "state"),
    ("convertible", "nonconvertible"),
    # Distinct financial instruments, leases, and cash-flow / income categories
    ("debt", "stock"),
    ("debt", "equity"),
    ("debt", "shares"),
    ("debt", "warrant"),
    ("debt", "warrants"),
    ("debt", "option"),
    ("debt", "options"),
    ("debt", "dividend"),
    ("debt", "dividends"),
    ("common", "preferred"),
    ("warrant", "option"),
    ("warrants", "options"),
    ("operating", "financing"),
    ("operating", "investing"),
    ("financing", "investing"),
    ("operating", "finance"),
    ("interest", "dividend"),
    ("interest", "dividends"),
    ("interest", "tax"),
    ("interest", "taxes"),
    ("dividend", "tax"),
    ("dividend", "taxes"),
    ("product", "service"),
    ("products", "services"),
)


@dataclass(frozen=True)
class FiledLine:
    """One line of the filing. ``figures`` are all its columns, by period."""

    concept: str
    figures: Figures
    label: Optional[str] = None
    #: another line of this filing has the same label, so the label names neither
    label_shared: bool = False
    parent: Optional[str] = None
    #: the line of this filing that a note proves it to be a part of
    part_of: Optional[str] = None


@dataclass(frozen=True)
class StoredLine:
    """One stored row, with every tag it was reported under."""

    row_id: Any
    concept: str
    figures: Figures
    aliases: tuple[str, ...] = ()
    label: Optional[str] = None
    parent: Optional[str] = None


@dataclass(frozen=True)
class LineMatch:
    """``row_id`` is the row to write to, or None for a new row."""

    row_id: Any
    reason: str
    #: rows that came close when none was chosen
    review: tuple[Any, ...] = field(default_factory=tuple)


def tag_key(concept: Any) -> str:
    """A tag without its prefix: a filer may rename its prefix, or restate its own
    tag as a standard one (D-191). Our own ``custom:`` names stay whole, and so does the
    old name of a margin row (``net-margin-us-gaap:NetIncomeLoss``): it is no net income."""
    text = str(concept or "")
    if text.startswith("custom:") or "margin-" in text.split(":")[0]:
        return text.lower()
    return _local(text).lower()


def compare_figures(a: Figures, b: Figures) -> Optional[bool]:
    """Do two lines report the same figures? None when no shared period says so.

    One line may be stored with the other sign throughout (D-218). A period where
    both are zero says nothing: many lines are zero.
    """
    shared = [(a[p], b[p]) for p in a if p in b and (a[p] or b[p])]
    if not shared:
        return None
    return any(all(_same(x, factor * y) for x, y in shared) for factor in (1, -1))


_OFFICIAL_PREFIXES = frozenset({"us-gaap", "ifrs-full", "dei", "srt"})


def is_distinct_official_tags(concept_a: str, concept_b: str) -> bool:
    """True when both tags are official taxonomy tags (e.g. ``us-gaap:``) with
    different local names that are NOT in FASB's known equivalence table."""
    if not concept_a or not concept_b:
        return False
    pa, sep_a, _ = concept_a.partition(":")
    pb, sep_b, _ = concept_b.partition(":")
    if not (sep_a and sep_b):
        return False
    if pa.lower() not in _OFFICIAL_PREFIXES or pb.lower() not in _OFFICIAL_PREFIXES:
        return False
    if tag_key(concept_a) == tag_key(concept_b):
        return False
    family = {tag_key(c) for c in equivalence_class(concept_a)}
    return tag_key(concept_b) not in family


def figures_contradict(
    filed_figures: Figures,
    stored_figures: Figures,
    filing_periods: Optional[Iterable[Hashable]] = None,
) -> Optional[str]:
    """Return a contradiction message if comparative figures rule out a rename, else None.

    Two ways figures prove two lines are distinct:
    1. Both lines report a shared period with different non-zero values.
    2. The filing covers a comparative period ``p`` where the stored line had a
       non-zero value, yet the incoming line reports zero or is absent in ``p``
       (and does not agree with the stored line in any other shared period).
    """
    if not stored_figures:
        return None
    cmp_res = compare_figures(filed_figures, stored_figures)
    if cmp_res is False:
        return "conflicting non-zero figures in shared period(s)"
    if cmp_res is True:
        return None
    if filing_periods:
        covered = set(filing_periods)
        for p, s_val in stored_figures.items():
            if p in covered and s_val:
                f_val = filed_figures.get(p)
                if not f_val:
                    return (
                        f"stored line reported {s_val} in {p}, while incoming line "
                        f"reported {f_val or 0} in a filing covering {p}"
                    )
    return None


def _same(x: float, y: float) -> bool:
    size = max(abs(x), abs(y))
    return abs(x - y) <= (1e-4 if size < 100 else max(size * 1e-6, 1.0))


def _local(concept: str) -> str:
    return str(concept or "").rpartition(":")[2]


def _words(text: str) -> set[str]:
    spaced = re.sub(r"non[\s-]*current", "noncurrent", text, flags=re.IGNORECASE)
    return {w.lower() for w in _WORD.findall(spaced)} - _IGNORED


def _opposed_pair(a: set[str], b: set[str]) -> Optional[tuple[str, str]]:
    for x, y in _OPPOSITES:
        if x in a and y in b and x not in b and y not in a:
            return (x, y)
        if y in a and x in b and y not in b and x not in a:
            return (y, x)
    return None


def _opposed(a: set[str], b: set[str]) -> bool:
    return _opposed_pair(a, b) is not None


def are_incompatible_concepts(
    concept_a: str,
    concept_b: str,
    label_a: Optional[str] = None,
    label_b: Optional[str] = None,
) -> Optional[str]:
    """Return a conflict description if two concepts represent mutually exclusive
    financial lines (e.g. debt vs common stock, operating vs finance lease), else None."""
    if not concept_a or not concept_b:
        return None
    if tag_key(concept_a) == tag_key(concept_b):
        return None
    if are_distinct_net_income(concept_a, concept_b):
        return "distinct net income measures"
    pair = _opposed_pair(_words(_local(concept_a)), _words(_local(concept_b)))
    if pair is not None:
        return f"'{pair[0]}' vs '{pair[1]}'"
    if label_a and label_b:
        lbl_pair = _opposed_pair(
            _words(clean_label(label_a) or ""),
            _words(clean_label(label_b) or ""),
        )
        if lbl_pair is not None:
            return f"'{lbl_pair[0]}' vs '{lbl_pair[1]}'"
    return None


def _alike(a: set[str], b: set[str]) -> bool:
    return bool(a and b) and 2 * len(a & b) >= len(a | b)


def _label(line: FiledLine | StoredLine) -> str:
    key = line_label_key(clean_label(line.label))
    return "" if key in CATCH_ALL_LABELS else key


def _same_label(line: FiledLine, row: StoredLine) -> bool:
    if line.label_shared or _label(line) != _label(row) or not _label(line):
        return False
    mine, theirs = tag_key(line.parent), tag_key(row.parent)
    return not (mine and theirs and mine != theirs)


def _another_label(line: FiledLine, row: StoredLine) -> bool:
    """Is the line printed under another name than the row's?"""
    return bool(_label(line)) and bool(_label(row)) and _label(line) != _label(row)


def _names_agree(line: FiledLine, row: StoredLine) -> bool:
    """Could these be two names of one line? Used only when the figures agree."""
    if _same_label(line, row):
        return True
    labels = _words(clean_label(line.label) or ""), _words(clean_label(row.label) or "")
    tags = _words(_local(line.concept)), _words(_local(row.concept))
    if _opposed(*labels) or _opposed(*tags):
        return False
    return _alike(*labels) or _alike(*tags)


def _takes_its_place(line: FiledLine, row: StoredLine) -> bool:
    """A line gone from the filing, and a new one in the same group that repeats its
    figure (D-277). A figure of one or two digits can be equal by chance."""
    if not (line.parent and row.parent) or tag_key(line.parent) != tag_key(row.parent):
        return False
    if _opposed(_words(_local(line.concept)), _words(_local(row.concept))):
        return False
    return any(
        len(f"{abs(value):.0f}".rstrip("0")) >= 3 and row.figures.get(period)
        for period, value in line.figures.items()
    )


def _distinct(line: FiledLine, row: StoredLine) -> bool:
    return are_distinct_net_income(line.concept, row.concept)


def _same_tag(line: FiledLine, row: StoredLine) -> bool:
    key = tag_key(line.concept)
    return key == tag_key(row.concept) or (
        not _distinct(line, row) and any(key == tag_key(a) for a in row.aliases)
    )


def _equivalent(line: FiledLine, row: StoredLine) -> bool:
    if _distinct(line, row):
        return False
    family = {tag_key(c) for c in equivalence_class(line.concept)}
    return len(family) > 1 and any(
        tag_key(c) in family for c in (row.concept, *row.aliases)
    )


def match_lines(
    filed: Iterable[FiledLine], stored: Iterable[StoredLine]
) -> dict[str, LineMatch]:
    """The stored row of every line of one statement, by the line's tag."""
    left: dict[str, FiledLine] = {}
    for line in filed:
        left.setdefault(line.concept, line)
    free: dict[Any, StoredLine] = {row.row_id: row for row in stored}
    found: dict[str, LineMatch] = {}

    def take(line: FiledLine, row: StoredLine, reason: str) -> None:
        found[line.concept] = LineMatch(row.row_id, reason)
        left.pop(line.concept)
        free.pop(row.row_id)

    def own_tag_first(line: FiledLine) -> Callable[[StoredLine], tuple]:
        # the row now known by this tag comes before one that once was
        return lambda row: (
            row.concept != line.concept,
            tag_key(row.concept) != tag_key(line.concept),
            str(row.row_id),
        )

    def agrees(line: FiledLine, row: StoredLine) -> Optional[bool]:
        return compare_figures(line.figures, row.figures)

    def one_to_one(test: Callable[[FiledLine, StoredLine], bool], reason: str) -> None:
        wanted = {
            concept: [row for row in free.values() if test(line, row)]
            for concept, line in left.items()
        }
        claims = Counter(row.row_id for rows in wanted.values() for row in rows)
        for concept, rows in wanted.items():
            if len(rows) == 1 and claims[rows[0].row_id] == 1:
                take(left[concept], rows[0], reason)

    # a total got a new tag and its old one stayed with a part of it: as long as both
    # repeat the same figure, the row goes with the total that has its name (D-283)
    for part in list(left.values()):
        whole = left.get(part.part_of or "")
        rows = [r for r in free.values() if _same_tag(part, r) and agrees(part, r)]
        if whole is None or not rows:
            continue
        row = min(rows, key=own_tag_first(part))
        others = [r for r in free.values() if r is not row and _same_tag(whole, r)]
        if not others and agrees(whole, row) is True and _same_label(whole, row):
            take(whole, row, "same_figures")

    for line in list(left.values()):
        rows = [r for r in free.values() if _same_tag(line, r) and agrees(line, r)]
        if rows:
            take(line, min(rows, key=own_tag_first(line)), "same_tag_same_figures")

    one_to_one(
        lambda line, row: (
            agrees(line, row) is True
            and not _distinct(line, row)
            and _names_agree(line, row)
        ),
        "same_figures",
    )

    # the tag of one line was given to another one, and a new tag has the row's label. Where
    # the figures do not speak for the tag, the printed name says which line it is (D-316)
    for line in list(left.values()):
        rows = [r for r in free.values() if _same_tag(line, r)]
        if not rows or not _label(line):
            continue
        row = min(rows, key=own_tag_first(line))
        named = [
            other
            for other in left.values()
            if other is not line
            and _same_label(other, row)
            and not any(_same_tag(other, r) for r in free.values())
            and _another_label(line, row)
        ]
        if len(named) == 1:
            take(named[0], row, "same_label")

    for line in list(left.values()):
        rows = [r for r in free.values() if _same_tag(line, r)]
        if rows:
            row = min(rows, key=own_tag_first(line))
            take(line, row, "same_tag" if agrees(line, row) is None else "restated")

    one_to_one(
        lambda line, row: (
            agrees(line, row) is True
            and not _distinct(line, row)
            and _takes_its_place(line, row)
        ),
        "same_figures",
    )
    one_to_one(_equivalent, "equivalent_tag")
    one_to_one(
        lambda line, row: (
            agrees(line, row) is None
            and not _distinct(line, row)
            and _same_label(line, row)
        ),
        "same_label",
    )

    for concept, line in left.items():
        near = tuple(
            row.row_id
            for row in free.values()
            if not _distinct(line, row)
            and (agrees(line, row) is True or _same_label(line, row))
        )
        found[concept] = LineMatch(None, "review" if near else "new", near)
    return found
