"""Tests for --fix-hierarchy / --fix-hi in-place ADK hierarchy repair."""

import json
from bson import ObjectId
from gotham.harness.models.messages import AIMessage

from gotham.application.filings.agents.fix_hierarchy.agent import (
    fix_company_statement_hierarchy,
    restore_hierarchy_backup,
    validate_fix_proposal,
)


class _FakeColl:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def _matches(self, doc, q):
        for k, v in q.items():
            cur = doc
            for part in k.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            if isinstance(v, dict):
                if "$exists" in v and ((cur is not None) != v["$exists"]):
                    return False
                if "$ne" in v and cur == v["$ne"]:
                    return False
            elif cur != v:
                return False
        return True

    def find(self, q=None, sort=None, projection=None):
        return [d for d in self.docs if self._matches(d, q or {})]

    def find_one(self, q=None, sort=None, projection=None):
        for d in self.docs:
            if self._matches(d, q or {}):
                return d
        return None

    def update_one(self, q, upd):
        doc = self.find_one(q)
        if doc and "$set" in upd:
            doc.update(upd["$set"])

    def update_many(self, q, upd):
        for doc in self.find(q):
            if "$set" in upd:
                doc.update(upd["$set"])

    def insert_one(self, doc):
        self.docs.append(doc)

    def delete_one(self, q):
        for i, d in enumerate(self.docs):
            if self._matches(d, q):
                self.docs.pop(i)
                return


class _ScriptedFixChat:
    def __init__(self):
        self.step = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.step += 1
        if self.step == 1:
            rows = [
                {"concept": "us-gaap:Revenues", "parent": None, "position": 1},
                {"concept": "us-gaap:CostsAndExpenses", "parent": None, "position": 2},
                {
                    "concept": "us-gaap:OperatingIncomeLoss",
                    "parent": None,
                    "position": 3,
                },
            ]
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "t1",
                        "name": "propose_hierarchy",
                        "args": {"rows_json": json.dumps(rows), "dims_json": "[]"},
                    },
                ],
            )
        return AIMessage(
            content="",
            tool_calls=[
                {"id": "t2", "name": "finalize_hierarchy", "args": {"status": "done"}},
            ],
        )


def test_fix_company_statement_hierarchy_updates_in_place():
    cik = "0000745732"
    id_rev, id_op, id_ce = ObjectId(), ObjectId(), ObjectId()
    ccol = _FakeColl(
        [
            {
                "_id": id_rev,
                "cik": cik,
                "statement_type": "income",
                "concept": "us-gaap:Revenues",
                "path": "001",
                "order_key": "a",
            },
            {
                "_id": id_op,
                "cik": cik,
                "statement_type": "income",
                "concept": "us-gaap:OperatingIncomeLoss",
                "path": "002",
                "order_key": "b",
            },
            {
                "_id": id_ce,
                "cik": cik,
                "statement_type": "income",
                "concept": "us-gaap:CostsAndExpenses",
                "path": "014",
                "order_key": "gn",
            },
        ]
    )
    vcol = _FakeColl(
        [
            {
                "_id": ObjectId(),
                "cik": cik,
                "statement_type": "income",
                "concept_id": id_ce,
                "value": 12000.0,
                "accession_number": "0000745732-26-000006",
                "reporting_period": {"fiscal_year": 2025},
            },
        ]
    )
    db = {
        "normalized_concepts_annual": ccol,
        "concept_values_annual": vcol,
        "hierarchy_fix_backups": _FakeColl(),
    }

    res = fix_company_statement_hierarchy(
        db, cik, "ROST", "annual", "income", chat_llm=_ScriptedFixChat(), apply=True
    )
    assert res["updated"] == 3
    by_c = {d["concept"]: d for d in ccol.docs}
    assert by_c["us-gaap:CostsAndExpenses"]["_id"] == id_ce
    assert by_c["us-gaap:CostsAndExpenses"]["order_key"] == "b"
    assert by_c["us-gaap:OperatingIncomeLoss"]["order_key"] == "c"
    assert vcol.docs[0]["concept_id"] == id_ce


# ── FA-1 (D-73): dry run by default, validated proposal, backup before apply ──

import mongomock  # noqa: E402
import pytest  # noqa: E402

CIK = "0000745732"
REV, COGS, GP, OPEX = (
    "us-gaap:Revenues",
    "us-gaap:CostOfRevenue",
    "us-gaap:GrossProfit",
    "us-gaap:OperatingExpenses",
)


class _Chat:
    """Proposes *rows* (and *merges*) then finalizes, repeating on rejection."""

    def __init__(self, rows, merges=None):
        self.rows, self.merges, self.step, self.seen = rows, merges or [], 0, []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.step += 1
        self.seen.append(getattr(messages[-1], "content", ""))
        calls = []
        if self.step == 1:
            calls = [
                {
                    "id": f"m{i}",
                    "name": "decide_mapping",
                    "args": {"concept_json": json.dumps(m)},
                }
                for i, m in enumerate(self.merges)
            ]
            calls.append(
                {
                    "id": "p",
                    "name": "propose_hierarchy",
                    "args": {"rows_json": json.dumps(self.rows), "dims_json": "[]"},
                }
            )
        else:
            calls = [
                {
                    "id": f"f{self.step}",
                    "name": "finalize_hierarchy",
                    "args": {"result_json": json.dumps({"status": "done"})},
                }
            ]
        return AIMessage(content="", tool_calls=calls)


def _db():
    db = mongomock.MongoClient()["normalize_data"]
    ids = {}
    for i, c in enumerate([REV, COGS, GP, OPEX]):
        ids[c] = (
            db["normalized_concepts_annual"]
            .insert_one(
                {
                    "cik": CIK,
                    "statement_type": "income",
                    "concept": c,
                    "path": f"00{i}",
                    "order_key": "abcd"[i],
                }
            )
            .inserted_id
        )
    db["concept_values_annual"].insert_many(
        [
            {
                "cik": CIK,
                "statement_type": "income",
                "concept_id": ids[c],
                "value": v,
                "reporting_period": {"fiscal_year": 2025},
            }
            for c, v in [(REV, 100.0), (COGS, 60.0), (GP, 40.0), (OPEX, 10.0)]
        ]
    )
    return db, ids


def _rows(*pairs):
    return [
        {"concept": c, "parent": p, "position": i + 1} for i, (c, p) in enumerate(pairs)
    ]


GOOD = _rows((REV, None), (COGS, None), (GP, None), (OPEX, GP))
MERGED = _rows((REV, None), (GP, None), (OPEX, GP))  # COGS merged into REV


def _snapshot(db):
    return {
        name: sorted((str(sorted(d.items())) for d in db[name].find({}, {"_id": 0})))
        for name in ("normalized_concepts_annual", "concept_values_annual")
    }


def test_fa1_dry_run_by_default_writes_nothing():
    db, _ = _db()
    before = _snapshot(db)
    res = fix_company_statement_hierarchy(
        db, CIK, "ROST", "annual", "income", chat_llm=_Chat(GOOD)
    )
    assert _snapshot(db) == before
    assert res["dry_run"] is True and res["applied"] is False
    assert res["updated"] == 4 and res["merged"] == 0
    changed = {c["concept"]: c for c in res["changes"]}
    assert changed[OPEX]["before"]["path"] == "003"
    assert changed[OPEX]["after"]["path"].startswith(changed[GP]["after"]["path"] + ".")
    assert "parent_concept" not in changed[OPEX]["after"]
    assert "parent_concept_id" not in changed[OPEX]["after"]
    assert "hierarchy_fix_backups" not in db.list_collection_names()


def test_fa1_apply_backs_up_then_writes():
    db, ids = _db()
    res = fix_company_statement_hierarchy(
        db,
        CIK,
        "ROST",
        "annual",
        "income",
        apply=True,
        chat_llm=_Chat(MERGED, merges=[{"concept": COGS, "same_as": REV}]),
    )
    assert res["applied"] is True and res["merged"] == 1
    backup = db["hierarchy_fix_backups"].find_one({"_id": res["backup_id"]})
    assert backup["cik"] == CIK and backup["cadence"] == "annual"
    assert {d["concept"] for d in backup["concepts"]} == {REV, COGS, GP, OPEX}
    assert [v["value"] for v in backup["values"]] == [60.0]  # values a merge touches
    assert db["normalized_concepts_annual"].find_one({"concept": COGS}) is None
    gp_doc = db["normalized_concepts_annual"].find_one({"concept": GP})
    opex_doc = db["normalized_concepts_annual"].find_one({"concept": OPEX})
    assert opex_doc["path"].startswith(gp_doc["path"] + ".")
    for retired in ("parent_concept", "parent_path", "parent_concept_id"):
        assert retired not in opex_doc
    moved = db["concept_values_annual"].find_one({"value": 60.0})
    assert moved is None or moved["concept_id"] == ids[REV]


@pytest.mark.parametrize(
    ("rows", "merges", "problem"),
    [
        (_rows((REV, None), (COGS, None), (GP, None)), [], "not placed"),
        (GOOD + _rows((REV, None)), [], "more than once"),
        (GOOD + _rows(("us-gaap:Invented", None)), [], "not a stored concept"),
        (_rows((REV, None), (COGS, None), (GP, OPEX), (OPEX, GP)), [], "cycle"),
        (
            _rows((REV, None), (COGS, "us-gaap:Nowhere"), (GP, None), (OPEX, None)),
            [],
            "unknown parent",
        ),
        (
            GOOD,
            [{"concept": "us-gaap:NotStored", "same_as": REV}],
            "not a stored concept",
        ),
        (
            _rows((REV, None), (GP, None), (OPEX, COGS)),
            [{"concept": COGS, "same_as": REV}],
            "merged away",
        ),
    ],
    ids=[
        "missing",
        "duplicate",
        "invented",
        "cycle",
        "unknown-parent",
        "merge-unknown",
        "parent-merged",
    ],
)
def test_fa1_invalid_proposal_is_never_applied(rows, merges, problem):
    db, _ = _db()
    before = _snapshot(db)
    chat = _Chat(rows, merges=merges)
    res = fix_company_statement_hierarchy(
        db, CIK, "ROST", "annual", "income", apply=True, chat_llm=chat
    )
    assert _snapshot(db) == before
    assert res["applied"] is False
    assert problem in res["error"]
    assert any(problem in str(m) for m in chat.seen)  # the model was told at finalize


def test_fa1_validator_alone():
    from gotham.application.filings.agents.fix_hierarchy.agent import (
        validate_fix_proposal,
    )

    stored = [REV, COGS, GP, OPEX]
    assert validate_fix_proposal(stored, GOOD, {}) == []
    assert validate_fix_proposal(stored, GOOD[:3], {}) == [f"not placed: {OPEX}"]
    assert (
        validate_fix_proposal(
            stored, [r for r in GOOD if r["concept"] != COGS], {COGS: REV}
        )
        == []
    )


def test_fa1_restore_puts_everything_back():
    from gotham.application.filings.agents.fix_hierarchy.agent import (
        restore_hierarchy_backup,
    )

    db, _ = _db()
    before = _snapshot(db)
    res = fix_company_statement_hierarchy(
        db,
        CIK,
        "ROST",
        "annual",
        "income",
        apply=True,
        chat_llm=_Chat(MERGED, merges=[{"concept": COGS, "same_as": REV}]),
    )
    assert _snapshot(db) != before
    restored = restore_hierarchy_backup(db, res["backup_id"])
    assert restored == {"concepts": 4, "values": 1}
    assert _snapshot(db) == before


@pytest.mark.parametrize("extra", [[], ["--apply"]], ids=["dry-run", "apply"])
def test_fa1_cli_passes_apply_and_prints_the_diff(extra, capsys):
    from unittest.mock import patch

    from gotham.interface.cli import cli_app, sec_scraper as cli

    calls = []

    def fake_fix(db, cik, ticker, cadence, st, *, html_dir=None, apply=False):
        calls.append((cadence, st, apply))
        return {
            "updated": 1,
            "merged": 0,
            "skipped": False,
            "applied": apply,
            "dry_run": not apply,
            "backup_id": "b1" if apply else None,
            "changes": [
                {
                    "concept": OPEX,
                    "before": {"parent_concept": None, "order_key": "d"},
                    "after": {"parent_concept": GP, "order_key": "c"},
                }
            ],
        }

    with (
        patch.object(cli_app, "SECDataScraperApp") as app_cls,
        patch(
            "gotham.application.filings.agents.fix_hierarchy.agent.fix_company_statement_hierarchy",
            fake_fix,
        ),
        patch("pymongo.MongoClient", lambda *a, **k: {"db": None}),
    ):
        app = app_cls.return_value
        app.setup_database.return_value = True
        app._reconciliation_db_uri = "mongodb://x"
        app._reconciliation_db_name = "db"
        app.sec_client.get_ticker_from_cik.return_value = "ROST"
        with pytest.raises(SystemExit):
            cli.main(
                [
                    "--companies",
                    CIK,
                    "--fix-hierarchy",
                    "--statement",
                    "income",
                    "--no-download-html-filings",
                    *extra,
                ]
            )
    applied = bool(extra)
    assert calls == [("quarterly", "income", applied), ("annual", "income", applied)]
    out = capsys.readouterr().out
    assert ("would update" in out) is not applied
    assert (" updated" in out and "backup b1" in out) is applied
    assert f"{OPEX}: parent None → {GP}" in out


def test_new_group_headings_need_a_parent():
    stored = ["us-gaap:Revenues"]
    root = {"concept": "us-gaap:Revenues"}
    heading = {"concept": "custom:RevenueSegments", "parent": "us-gaap:Revenues"}
    assert validate_fix_proposal(stored, [root, heading], {}) == []
    assert validate_fix_proposal(stored, [root, {**heading, "parent": None}], {}) == [
        "new heading without a parent: custom:RevenueSegments"
    ]


def test_apply_adds_group_headings_and_restore_removes_them():
    db, _ = _db()
    concepts = db["normalized_concepts_annual"]
    concepts.update_one({"concept": OPEX}, {"$set": {"default_placement": True}})
    before = _snapshot(db)
    heading = "custom:RevenueSegments"
    rows = _rows((REV, None), (heading, REV), (COGS, None), (GP, None), (OPEX, GP))

    res = fix_company_statement_hierarchy(
        db, CIK, "ROST", "annual", "income", apply=True, chat_llm=_Chat(rows)
    )

    assert res["applied"] is True and res["added"] == 1
    added = concepts.find_one({"concept": heading})
    rev_doc = concepts.find_one({"concept": REV})
    assert added["abstract"] is True and added["path"] and added["order_key"]
    assert added["path"].startswith(rev_doc["path"] + ".")
    for retired in ("parent_concept", "parent_path", "parent_concept_id"):
        assert retired not in added
    assert "default_placement" not in concepts.find_one({"concept": OPEX})

    restore_hierarchy_backup(db, res["backup_id"])
    assert _snapshot(db) == before


def test_a_new_heading_cannot_group_main_lines():
    stored = ["us-gaap:Revenues", "us-gaap:CostOfRevenue"]
    rows = [
        {"concept": "us-gaap:Revenues"},
        {"concept": "custom:Group", "parent": "us-gaap:Revenues"},
        {"concept": "us-gaap:CostOfRevenue", "parent": "custom:Group"},
    ]
    assert validate_fix_proposal(stored, rows, {}) == [
        "new heading custom:Group may only group dimensional members"
    ]


def test_a_member_left_out_never_shares_a_slot():
    db, _ = _db()
    concepts = db["normalized_concepts_annual"]
    concepts.insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "concept": "us-gaap:ProductMember",
            "parent_concept": REV,
            "dimension_concept": True,
            "path": "001",
            "order_key": "a",
        }
    )
    res = fix_company_statement_hierarchy(
        db, CIK, "ROST", "annual", "income", apply=True, chat_llm=_Chat(GOOD)
    )
    assert res["applied"] is True
    slots = [(d["path"], d["order_key"]) for d in concepts.find()]
    assert len({path for path, _ in slots}) == len(slots)


@pytest.mark.parametrize(
    ("rows", "merges", "problem"),
    [
        (GOOD, {REV: "us-gaap:Gone"}, "merge target is not a stored concept"),
        (GOOD, {COGS: REV, REV: GP}, "is itself merged away"),
        ({"concept": REV}, {}, "rows must be a list"),
        ([*GOOD, "x", {"parent": REV}], {}, "row without a concept"),
        (GOOD, {COGS: REV}, "is placed but merged away"),
        ([*GOOD, *_rows(("custom:Group", None))], {}, "new heading without a parent"),
    ],
)
def test_the_validator_names_each_problem(rows, merges, problem):
    problems = validate_fix_proposal([REV, COGS, GP, OPEX], rows, merges)
    assert any(problem in p for p in problems)


@pytest.mark.parametrize(
    ("merge", "answer"),
    [
        ({"concept": COGS, "same_as": COGS}, "provide distinct"),
        ({"concept": COGS, "same_as": "us-gaap:Gone"}, "is not in stored main"),
        (
            {
                "concept": "us-gaap:ProceedsFromIssuanceOfCommonStock",
                "same_as": "us-gaap:ProceedsFromIssuanceOfDebt",
            },
            "are incompatible financial concepts",
        ),
    ],
)
def test_a_wrong_merge_is_refused_and_the_model_is_told(merge, answer):
    db, _ = _db()
    for path, name in (
        ("004", "us-gaap:ProceedsFromIssuanceOfDebt"),
        ("005", "us-gaap:ProceedsFromIssuanceOfCommonStock"),
    ):
        db["normalized_concepts_annual"].insert_one(
            {"cik": CIK, "statement_type": "income", "concept": name, "path": path}
        )
    chat = _Recorder(GOOD, merges=[merge])
    res = fix_company_statement_hierarchy(
        db, CIK, "ROST", "annual", "income", chat_llm=chat
    )
    assert res["merged"] == 0
    assert any(answer in m for m in chat.everything)


class _Recorder(_Chat):
    """Also keeps every message, not only the last of each turn."""

    everything: list[str] = []

    def invoke(self, messages):
        self.everything = [str(getattr(m, "content", "")) for m in messages]
        return super().invoke(messages)


@pytest.mark.parametrize("same", [True, False])
def test_two_official_tags_merge_only_when_the_verifier_agrees(same):
    class Verifier:
        def invoke(self, prompt):
            return json.dumps(
                {"same_line": same, "confidence": "high", "reason": "checked"}
            )

    db, _ = _db()
    chat = _Recorder(
        MERGED if same else GOOD, merges=[{"concept": COGS, "same_as": REV}]
    )
    res = fix_company_statement_hierarchy(
        db,
        CIK,
        "ROST",
        "annual",
        "income",
        chat_llm=chat,
        verifier_llm=Verifier(),
    )
    assert res["merged"] == int(same)
    assert any("rejected by equivalence" in m for m in chat.everything) is not same


def test_a_merge_also_joins_the_two_line_ids():
    db, _ = _db()
    for concept, line_id in ((REV, "ln_rev"), (COGS, "ln_cogs")):
        db["normalized_concepts_annual"].update_one(
            {"concept": concept}, {"$set": {"line_id": line_id}}
        )
        db["company_lines"].insert_one(
            {
                "cik": CIK,
                "line_id": line_id,
                "concepts": [concept, f"old:{line_id}"],
                "merged_into": None,
            }
        )
    fix_company_statement_hierarchy(
        db,
        CIK,
        "ROST",
        "annual",
        "income",
        apply=True,
        chat_llm=_Chat(MERGED, merges=[{"concept": COGS, "same_as": REV}]),
    )
    merged = db["company_lines"].find_one({"line_id": "ln_cogs"})
    assert merged["merged_into"]["line_id"] == "ln_rev"
    assert merged["merged_into"]["by"] == "load"
    assert db["company_lines"].find_one({"line_id": "ln_rev"})["merged_into"] is None
