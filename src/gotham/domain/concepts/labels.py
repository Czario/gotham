"""Clean human-readable labels before they are persisted.

XBRL labels are copied verbatim from the taxonomy label linkbase, which appends
a bracketed element-type tag to every standard label, for example::

    "Rest Of World [Member]"
    "Rest of Asia Pacific Segment [Member]"
    "Revenue [Text Block]"

Those tags (and the redundant, generic ``Segment`` word that members often
carry in front of ``[Member]``) are presentation noise for an end user.  Every
label that reaches the target database must therefore pass through
:func:`clean_label` first.

Rules
-----
1. Collapse whitespace and trim.
2. Drop a trailing bracketed XBRL tag when its content is a known label
   role/element type (``Member``, ``Axis``, ``Domain``, ``Text Block`` ...).
   Unknown bracketed suffixes are left untouched so genuine content (e.g. a
   date) is never lost.
3. When a ``[Member]``/``[Domain]`` tag was removed, also drop a redundant
   trailing ``Segment``/``Segments`` word -- ``"Rest of Asia Pacific Segment
   [Member]"`` becomes ``"Rest of Asia Pacific"``.  A single generic descriptor
   is preserved so ``"Operating Segments [Member]"`` never collapses to
   ``"Operating"``.

The function is idempotent: ``clean_label(clean_label(x)) == clean_label(x)``.
"""

from __future__ import annotations

import re
from typing import Optional

# Bracketed suffixes emitted by the XBRL label linkbase.  Compared
# case-insensitively against the content of a trailing ``[...]`` group.
_XBRL_LABEL_TAGS = frozenset(
    {
        "member",
        "axis",
        "domain",
        "line items",
        "line item",
        "table",
        "abstract",
        "text block",
        "policy text block",
        "deprecated",
        "roll up",
        "roll down",
        "roll forward",
        "roll forward rules",
        "details",
        "hierarchy",
        "alternative label",
        "preferred label",
        "documentation",
        "calculation",
        "presentation",
        "definition",
    }
)

# Tags whose removal makes a trailing generic "Segment(s)" redundant.
_MEMBER_TAGS = frozenset({"member", "domain"})

# A single remainder word from this set is too generic to stand on its own, so
# the trailing "Segment(s)" is kept ("Operating Segments [Member]").
_GENERIC_SEGMENT_BASE = frozenset(
    {
        "operating",
        "reportable",
        "all",
        "other",
        "total",
        "combined",
        "business",
        "geographic",
        "geographical",
        "product",
        "products",
        "service",
        "services",
        "customer",
        "customers",
        "industry",
        "consolidated",
        "segment",
    }
)

_TRAILING_TAG_RE = re.compile(r"\s*\[([^\[\]]*)\]\s*$")
_SEGMENT_SUFFIX_RE = re.compile(r"[\s,]+segments?$", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")


def clean_label(label: Optional[str]) -> Optional[str]:
    """Return ``label`` with XBRL presentation noise removed.

    Args:
        label: Raw label, typically straight from an Arelle ``concept.label()``
            call (e.g. ``"Rest Of World [Member]"``).  ``None`` and non-string
            values are handled gracefully.

    Returns:
        The cleaned label.  ``None`` in, ``None`` out.  When cleaning would
        leave nothing behind (e.g. the label was only ``"[Member]"``) the
        whitespace-normalised original is returned so callers never persist an
        empty string.
    """
    if label is None:
        return None

    original = _WHITESPACE_RE.sub(" ", str(label)).strip()
    if not original:
        return original

    cleaned = original
    member_tag_removed = False

    match = _TRAILING_TAG_RE.search(cleaned)
    if match:
        tag = match.group(1).strip().lower()
        if tag in _XBRL_LABEL_TAGS:
            member_tag_removed = tag in _MEMBER_TAGS
            cleaned = cleaned[: match.start()].strip()

    if member_tag_removed and cleaned:
        segment_match = _SEGMENT_SUFFIX_RE.search(cleaned)
        if segment_match:
            base = cleaned[: segment_match.start()].strip()
            # Only drop "Segment(s)" when a meaningful name remains.
            if base and base.lower() not in _GENERIC_SEGMENT_BASE:
                cleaned = base

    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned or original


def clean_labels_in_item(item: dict) -> dict:
    """Clean the ``label`` on a line-item/dimensional-fact dict in place.

    Also cleans the nested ``fact_label`` and the ``member_label`` values held
    in ``dimension_details`` (the source of dimensional concept labels).
    """
    if not isinstance(item, dict):
        return item

    if item.get("label"):
        item["label"] = clean_label(item["label"])
    if item.get("fact_label"):
        item["fact_label"] = clean_label(item["fact_label"])

    details = item.get("dimension_details")
    if isinstance(details, dict):
        for detail in details.values():
            if isinstance(detail, dict) and detail.get("member_label"):
                detail["member_label"] = clean_label(detail["member_label"])

    return item


def label_match_key(s: str) -> str:
    """Whitespace-collapsed, stripped, lowercase *s*, for matching labels.

    Shared by the earnings concept mapping and the guidance store (C11f,
    D-66). *s* must be a string (``None`` raises ``TypeError``).
    """
    return re.sub(r"\s+", " ", s).strip().lower()


_NOTE_REF_RX = re.compile(r"\((?:see\s+)?notes?\s+[^)]*\)", re.IGNORECASE)


def line_label_key(label: Optional[str]) -> str:
    """Key for matching one statement line across filings by its label.

    Lower case, spaces collapsed, note references dropped and a trailing colon
    removed: "Property, plant, and equipment, net (Note 5)" and "...net (Note 7)"
    are the same line. Empty for no label.
    """
    if not label:
        return ""
    text = _NOTE_REF_RX.sub(" ", str(label))
    return label_match_key(text).rstrip(":").strip()


# ── Raw labels with an appended XBRL member (earnings concept rows) ─────────

_CONCEPT_PREFIX_RX = re.compile(r"(?:us-gaap|system|ifrs-full|dei|srt):", re.IGNORECASE)
_MEMBER_RX = re.compile(
    r"(?:us-gaap|system|ifrs-full|dei|srt):([A-Za-z0-9_]+)", re.IGNORECASE
)
_CAMEL_SPLIT_RX = re.compile(r"(?<!^)(?=[A-Z])")


def split_member_label(raw: str) -> tuple[str, str]:
    """Split a raw concept label into ``(base_label, member_qualifier)``.

    Some upstream rows store ``label`` as a multi-line string with an XBRL
    axis member appended after blank lines, e.g.::

        "Net sales\\n\\n\\n\\nus-gaap:ProductMember"

    Splitting it lets us:
      * use ``base_label`` (``"Net sales"``) so the LLM can match the document
        text directly when the breakdown labels are already unique;
      * fall back to ``"Net sales (Product)"`` only when another row in the
        same statement collapses to the same ``base_label``.

    Returns ``("", "")`` when the raw string is empty or contains nothing but
    a concept reference.
    """
    if not raw:
        return "", ""
    parts = _CONCEPT_PREFIX_RX.split(raw, maxsplit=1)
    head = re.sub(r"\s+", " ", parts[0]).strip()
    if not head:
        return "", ""
    member = ""
    m = _MEMBER_RX.search(raw)
    if m:
        token = re.sub(r"Member$", "", m.group(1))
        member = _CAMEL_SPLIT_RX.sub(" ", token).strip()
    return head, member


# Labels that name no particular line: a statement may use one in every section.
CATCH_ALL_LABELS = frozenset({"other", "other, net", "other net"})


def shared_labels(items: list[dict]) -> set[str]:
    """Lowercased clean labels that more than one concept in ``items`` carries."""
    concepts: dict[str, set[str]] = {}
    for item in items:
        label = (clean_label(item.get("label")) or "").lower()
        if label:
            concepts.setdefault(label, set()).add(str(item.get("concept")))
    return {label for label, names in concepts.items() if len(names) > 1}
