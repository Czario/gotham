"""Learned memory: format guards, staging during a run, commit after save
(EA-6, D-96), newest-kept eviction (KB-14) and expiry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from gotham.application.earnings import memory as mem


@pytest.fixture
def db(monkeypatch):
    database = mongomock.MongoClient()["mem"]
    monkeypatch.setattr(mem, "_get_db", lambda: database)
    return database


def _stored(db, cik="1"):
    doc = db[mem._COMPANY_COL].find_one({"cik": cik}) or {}
    return doc.get("learnings") or []


# ── format guards (unchanged) ────────────────────────────────────────────────


def test_alias_is_staged_minimal_and_deduped(db):
    draft = mem.MemoryDraft.for_cik("1")
    out = mem._remember_alias(
        draft,
        "Fair value adjustment of liabilities",
        "Change in fair value of liabilities",
    )
    assert out.startswith("Noted")
    assert [set(i) for i in draft.items] == [{"id", "type", "text"}]
    assert draft.items[0]["type"] == "label_alias"
    again = mem._remember_alias(
        draft,
        "Fair value adjustment of liabilities",
        "Change in fair value of liabilities",
    )
    assert again == "Already remembered" and len(draft.items) == 1
    assert _stored(db) == []  # nothing written while the run is going


@pytest.mark.parametrize(
    ("label", "canonical", "reply"),
    [
        ("United States Revenue", "United States Revenue", "Skipped"),
        ("Revenue [Americas Member]", "Revenue", "Skipped"),
        ("us-gaap:Revenues", "Revenue", "Skipped"),
        ("", "Revenue", "Error"),
    ],
)
def test_alias_format_guards(db, label, canonical, reply):
    draft = mem.MemoryDraft.for_cik("1")
    assert mem._remember_alias(draft, label, canonical).startswith(reply)
    assert draft.items == []


def test_layout_guards_and_near_duplicates(db):
    draft = mem.MemoryDraft.for_cik("1")
    assert mem._remember_layout(
        draft, "Income statement is in Exhibit 99.2"
    ).startswith("Noted")
    assert (
        mem._remember_layout(
            draft, "The income statement is in Exhibit 99.2 (supplemental)"
        )
        == "Already remembered (similar)"
    )
    assert mem._remember_layout(
        draft, "Segment table follows the balance sheet"
    ).startswith("Noted")
    assert "filing-specific" in mem._remember_layout(
        draft, "Income statement at line 120"
    )
    assert "too long" in mem._remember_layout(draft, "x " * 200)
    assert mem._remember_layout(draft, "  ").startswith("Error")
    assert len(draft.items) == 2


def test_stored_learnings_count_as_known(db):
    first = mem.MemoryDraft.for_cik("1")
    mem._remember_currency(first, "usd")
    mem.commit_learnings("1", first.items)
    second = mem.MemoryDraft.for_cik("1")
    assert mem._remember_currency(second, "USD") == "Already remembered"


@pytest.mark.parametrize(
    ("currency", "others", "text"),
    [
        ("USD", "", "Reports in USD."),
        ("usd", "EUR, gbp", "Reports in USD; filing may also contain EUR, GBP."),
        ("USD", "USD,XX,EUR", "Reports in USD; filing may also contain EUR."),
    ],
)
def test_currency_facts(db, currency, others, text):
    draft = mem.MemoryDraft.for_cik("1")
    mem._remember_currency(draft, currency, others)
    assert draft.items[0]["text"] == text


def test_currency_rejects_a_bad_code(db):
    draft = mem.MemoryDraft.for_cik("1")
    assert mem._remember_currency(draft, "dollars").startswith("Error")


def test_tools_stage_into_the_draft(db):
    draft = mem.MemoryDraft.for_cik("1")
    mem.build_remember_alias_tool(draft).invoke(
        {"filing_label": "Net sales", "canonical": "Revenue"}
    )
    mem.build_remember_layout_tool(draft).invoke(
        {"note": "Income statement is in EX-99.1"}
    )
    mem.build_remember_currency_tool(draft).invoke({"currency": "USD"})
    assert [i["type"] for i in draft.items] == ["label_alias", "layout", "currency"]
    assert _stored(db) == []


def test_learning_key_is_short_and_stable():
    key = mem._learning_key({"type": "layout", "text": "A  B"})
    assert key == mem._learning_key({"type": "layout", "text": "a b"})
    assert key.startswith("layout:") and len(key) == len("layout:") + 10


# ── commit after save (EA-6) ────────────────────────────────────────────────


def test_commit_records_provenance_and_expiry(db):
    draft = mem.MemoryDraft.for_cik("1")
    mem._remember_alias(draft, "Net sales", "Revenue")
    source = {"run_id": "r1", "accession_number": "0001-24-000001", "period": "Q1"}
    assert mem.commit_learnings("1", draft.items, source=source) == 1
    (learning,) = _stored(db)
    assert learning["source"] == source
    learned = datetime.fromisoformat(learning["learned_at"])
    expires = datetime.fromisoformat(learning["expires_at"])
    assert expires - learned == mem._LEARNING_TTL
    assert mem.commit_learnings("1", draft.items) == 0  # already there
    assert mem.commit_learnings("1", []) == 0


def test_kb14_full_memory_keeps_the_newest(db):
    items = [
        {"id": f"label_alias:{i:010d}", "type": "label_alias", "text": f"alias {i}"}
        for i in range(mem._MAX_LEARNINGS + 1)
    ]
    assert mem.commit_learnings("1", items) == mem._MAX_LEARNINGS + 1
    texts = [x["text"] for x in _stored(db)]
    assert len(texts) == mem._MAX_LEARNINGS
    assert texts[-1] == f"alias {mem._MAX_LEARNINGS}" and "alias 0" not in texts


# ── recall ───────────────────────────────────────────────────────────────────


def test_recall_block_newest_first_with_warning_and_type_filter(db):
    now = datetime.now(timezone.utc)
    db[mem._COMPANY_COL].insert_one(
        {
            "cik": "1",
            "learnings": [
                {
                    "id": "a",
                    "type": "label_alias",
                    "text": '"Revenue" is labeled "Net sales"',
                },
                {
                    "id": "b",
                    "type": "layout",
                    "text": "Income statement is in Exhibit 99.2.",
                },
                {"id": "c", "type": "currency", "text": "Reports in USD."},
                {
                    "id": "d",
                    "type": "layout",
                    "text": "Expired layout note",
                    "expires_at": (now - timedelta(days=1)).isoformat(),
                },
            ],
        }
    )
    block = mem.recall_memory("1")["local_block"]
    assert (
        "Net sales" in block and "Exhibit 99.2" in block and "Reports in USD" in block
    )
    assert "NEVER skip" in block and "FASTER and MORE ACCURATELY" in block
    assert "Expired" not in block
    assert block.index("Reports in USD") < block.index("Net sales")  # newest first
    only_layout = mem.recall_memory("1", types={"layout"})["local_block"]
    assert "Exhibit 99.2" in only_layout and "Net sales" not in only_layout


def test_empty_block_without_memory(db):
    assert mem.recall_memory("1")["local_block"] == ""
