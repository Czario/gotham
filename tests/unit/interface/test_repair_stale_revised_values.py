"""repair_stale_revised_values: value follows the newest revision (D-183)."""

from __future__ import annotations

import mongomock
import pytest

from gotham.interface.scripts.normalization import repair_stale_revised_values as fix

CIK = "0001326801"


@pytest.fixture
def db():
    return mongomock.MongoClient()["normalize_data"]


def _cell(db, value, *, revised=True, newest=2627.0, role="comparative_revision"):
    return db.concept_values_quarterly.insert_one(
        {
            "cik": CIK,
            "statement_type": "income",
            "value": value,
            "is_revised": revised,
            "as_reported": {"value": 2379.0, "accession_number": "A1"},
            "revised_info": {"previous_value": 2379.0, "delta": 0.0},
            "revisions": [
                {"value": 2379.0, "role": "original_primary", "accession_number": "A1"},
                {
                    "value": newest,
                    "role": role,
                    "accession_number": "A2",
                    "form_type": "10-Q",
                    "filing_date": "2017-11-02",
                },
            ],
        }
    ).inserted_id


def test_dry_run_lists_the_stale_cell_and_writes_nothing(db, capsys):
    _id = _cell(db, 2379.0)
    stats = fix.repair(db)
    assert stats["stale_cells"] == 1 and "cells_fixed" not in stats
    assert db.concept_values_quarterly.find_one({"_id": _id})["value"] == 2379.0
    assert "2,379 -> 2,627" in capsys.readouterr().out


def test_apply_moves_the_value_and_refreshes_the_delta(db):
    _id = _cell(db, 2379.0)
    assert fix.repair(db, apply=True)["cells_fixed"] == 1
    doc = db.concept_values_quarterly.find_one({"_id": _id})
    assert doc["value"] == 2627.0
    assert doc["revised_info"]["delta"] == 248.0
    assert doc["revised_info"]["revised_by_accession"] == "A2"
    assert doc["as_reported"]["value"] == 2379.0  # untouched
    assert len(doc["revisions"]) == 2


def test_a_cell_already_at_its_newest_revision_is_left_alone(db):
    _cell(db, 2627.0)
    assert fix.repair(db, apply=True).get("stale_cells", 0) == 0


def test_a_preliminary_revision_is_not_the_newest(db):
    _id = _cell(db, 2379.0, role="preliminary_earnings")
    # only formal revision is the original, which equals the stored value
    assert fix.repair(db, apply=True).get("stale_cells", 0) == 0
    assert db.concept_values_quarterly.find_one({"_id": _id})["value"] == 2379.0


def test_unrevised_cells_and_other_ciks_are_skipped(db):
    _cell(db, 2379.0, revised=False)
    assert fix.repair(db).get("revised_cells_checked", 0) == 0
    _cell(db, 2379.0)
    assert fix.repair(db, cik="0000000002").get("revised_cells_checked", 0) == 0
