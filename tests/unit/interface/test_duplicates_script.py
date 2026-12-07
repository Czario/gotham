"""Duplicate (path, order_key) check/resolve and its CLI (D-129), on mongomock."""

from __future__ import annotations

from types import SimpleNamespace

import mongomock
import pytest

import gotham.application.normalization.duplicate_prevention as dp
import gotham.infrastructure.storage.mongo.normalization_repos as repos
from gotham.interface.scripts.normalization import duplicates

CIK = "0000000001"


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(
        repos, "DatabaseConnection", lambda *a, **k: SimpleNamespace(close=lambda: None)
    )
    col = mongomock.MongoClient()["d"]["concepts"]
    col.insert_many(
        [
            {
                "cik": CIK,
                "statement_type": "income",
                "concept": "A",
                "path": "001",
                "order_key": "a",
            },
            {
                "cik": CIK,
                "statement_type": "income",
                "concept": "B",
                "path": "001",
                "order_key": "a",
                "label": "B",
            },
            {
                "cik": CIK,
                "statement_type": "income",
                "concept": "C",
                "path": "002",
                "order_key": "b",
            },
            {
                "cik": CIK,
                "statement_type": "income",
                "concept": "D",
                "path": "",
                "order_key": "",
            },
        ]
    )
    return dp.DuplicatePreventionManager(
        SimpleNamespace(database=None), SimpleNamespace(collection=col)
    )


def test_check_finds_the_shared_path_and_order_key(manager):
    result = manager.check_for_duplicates(CIK, "income")
    assert result.has_duplicates and result.total_checked == 4
    (conflict,) = result.conflicts
    assert (conflict["path"], conflict["order_key"]) == ("001", "a")
    assert [c["concept"] for c in conflict["concepts"]] == ["A", "B"]


@pytest.mark.parametrize("strategy,kept", [("keep_first", "A"), ("keep_last", "B")])
def test_resolve_removes_all_but_one(manager, strategy, kept):
    assert manager.resolve_duplicates(CIK, "income", strategy) == 1
    names = {
        d["concept"] for d in manager.concept_repo.collection.find({"path": "001"})
    }
    assert names == {kept}


def test_resolve_with_nothing_to_do_or_unknown_strategy(manager):
    assert manager.resolve_duplicates(CIK, "income", "manual") == 0
    manager.resolve_duplicates(CIK, "income")
    assert manager.resolve_duplicates(CIK, "income") == 0


def test_cli_check_resolve_and_argument_errors(manager, monkeypatch, capsys):
    monkeypatch.setattr(duplicates, "AppConfig", SimpleNamespace(from_env=lambda: None))
    monkeypatch.setattr(
        duplicates, "DuplicatePreventionManager", lambda config: manager
    )
    duplicates.main(["check", "--cik", CIK, "--statement-type", "income"])
    assert "Duplicates found: 1" in capsys.readouterr().out
    duplicates.main(["resolve", "--cik", CIK, "--statement-type", "income"])
    assert "Resolved 1 duplicate" in capsys.readouterr().out
    duplicates.main(["check", "--cik", CIK, "--statement-type", "income"])
    assert "No duplicates found" in capsys.readouterr().out
    duplicates.main(["create-indexes"])
    for cmd in ("check", "resolve"):
        with pytest.raises(SystemExit):
            duplicates.main([cmd])
