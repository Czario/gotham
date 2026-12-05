"""Tests for atomic (write-first) concept-value persistence."""

from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from bson import ObjectId

from gotham.application.earnings.agents.period import DetectedPeriod


class _FakeCollection:
    """Records call order: bulk_write must precede the stale sweep."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.ops: list = []

    def find(self, query):
        return []

    def bulk_write(self, ops, ordered=False):  # noqa: ARG002
        self.events.append("bulk_write")
        self.ops = list(ops)
        return MagicMock(acknowledged=True)

    def delete_many(self, filt):
        self.events.append("delete_many")
        self._last_delete_filter = filt
        return MagicMock(deleted_count=1)


class TestAtomicUpsert(unittest.TestCase):
    def test_write_before_stale_sweep(self):
        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        col = _FakeCollection()
        with patch(
            "gotham.infrastructure.storage.mongo.earnings_values._values_collection",
            return_value="concept_values_quarterly",
        ):
            import gotham.infrastructure.storage.mongo.earnings_values as _norm

            upsert_concept_values = _norm.upsert_concept_values

            # _get_client() → client; client[db] → db; db[collection] → col.
            db = MagicMock()
            db.__getitem__.return_value = col
            client = MagicMock()
            client.__getitem__.return_value = db
            self.addCleanup(setattr, _norm, "_get_client", _norm._get_client)
            _norm._get_client = lambda: client  # noqa: SLF001
            n = upsert_concept_values(
                cik="000123",
                company_name="Test Co",
                concept_metrics={
                    "5072e8e0c9d3f4a1b2c3d4e5": 1_000_000.0,
                },
                period=period,
                value_metadata_by_id={
                    "5072e8e0c9d3f4a1b2c3d4e5": {"currency": "USD"},
                },
            )
        # The stale sweep must only run AFTER the write.
        self.assertEqual(col.events, ["bulk_write", "delete_many"])
        # Sweep is scoped by the concept ids written by THIS save (no per-save
        # marker field is stored on the document).
        self.assertNotIn("save_token", col._last_delete_filter)
        swept = col._last_delete_filter["concept_id"]["$nin"]
        self.assertEqual(len(swept), 1)
        self.assertEqual(swept[0], col.ops[0]._doc["$set"]["concept_id"])
        self.assertNotIn("save_token", col.ops[0]._doc["$set"])
        self.assertEqual(n, 1)

    def test_dimensional_filter_is_unique_index_key(self):
        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        col = _FakeCollection()
        with patch(
            "gotham.infrastructure.storage.mongo.earnings_values._values_collection",
            return_value="concept_values_quarterly",
        ):
            import gotham.infrastructure.storage.mongo.earnings_values as _norm

            upsert_concept_values = _norm.upsert_concept_values

            db = MagicMock()
            db.__getitem__.return_value = col
            client = MagicMock()
            client.__getitem__.return_value = db
            self.addCleanup(setattr, _norm, "_get_client", _norm._get_client)
            _norm._get_client = lambda: client  # noqa: SLF001
            upsert_concept_values(
                cik="000123",
                company_name="Test Co",
                concept_metrics={"5072e8e0c9d3f4a1b2c3d4e5": 5.0},
                period=period,
                value_metadata_by_id={
                    "5072e8e0c9d3f4a1b2c3d4e5": {
                        "currency": "USD",
                        "dimension": True,
                        "dimension_member": "us-gaap:ProductMember",
                        "dimension_axis": "us-gaap:BusinessSegmentAxis",
                    },
                },
            )
        op = col.ops[0]
        # The upsert filter is EXACTLY the collection's unique index key
        # (cik, concept_id, fiscal_year, quarter).  concept_id already
        # identifies the row, so dimension_member/axis are metadata only and
        # must NOT be in the filter (they caused E11000 collisions on re-runs).
        self.assertEqual(op._filter["cik"], "000123")
        self.assertEqual(str(op._filter["concept_id"]), "5072e8e0c9d3f4a1b2c3d4e5")
        self.assertEqual(op._filter["reporting_period.fiscal_year"], 2026)
        self.assertEqual(op._filter["reporting_period.quarter"], 2)
        self.assertNotIn("dimension_member", op._filter)
        self.assertNotIn("dimension_axis", op._filter)
        # ...but the stored document still carries the member/axis metadata.
        self.assertEqual(op._doc["$set"]["dimension_member"], "us-gaap:ProductMember")
        self.assertEqual(
            op._doc["$set"]["dimension_axis"], "us-gaap:BusinessSegmentAxis"
        )
        self.assertEqual(op._doc["$set"]["currency"], "USD")

    def test_unconfirmed_currency_value_is_never_written(self):
        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        col = _FakeCollection()
        with patch(
            "gotham.infrastructure.storage.mongo.earnings_values._values_collection",
            return_value="concept_values_quarterly",
        ):
            import gotham.infrastructure.storage.mongo.earnings_values as _norm

            db = MagicMock()
            db.__getitem__.return_value = col
            client = MagicMock()
            client.__getitem__.return_value = db
            self.addCleanup(setattr, _norm, "_get_client", _norm._get_client)
            _norm._get_client = lambda: client  # noqa: SLF001
            n = _norm.upsert_concept_values(
                cik="000123",
                company_name="Test Co",
                concept_metrics={"5072e8e0c9d3f4a1b2c3d4e5": 5.0},
                period=period,
                value_metadata_by_id={
                    "5072e8e0c9d3f4a1b2c3d4e5": {"currency": "unknown"},
                },
            )
        self.assertEqual(n, 0)
        self.assertEqual(col.ops, [])
        self.assertEqual(col.events, [])

    def test_earnings_values_save_without_sec_html_and_keep_extracted_sign(self):
        from gotham.infrastructure.storage.mongo.earnings_values import (
            upsert_concept_values,
        )

        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        for source_form in ("8-K", "6-K", None):
            with self.subTest(source_form=source_form):
                col = _FakeCollection()
                db = MagicMock()
                db.__getitem__.return_value = col
                client = MagicMock()
                client.__getitem__.return_value = db
                with patch(
                    "gotham.infrastructure.storage.mongo.earnings_values._get_client",
                    return_value=client,
                ):
                    written = upsert_concept_values(
                        cik="000123",
                        company_name="Test Co",
                        concept_metrics={"5072e8e0c9d3f4a1b2c3d4e5": -1_000_000.0},
                        period=period,
                        source_form_type=source_form,
                        derived_concept_ids={"5072e8e0c9d3f4a1b2c3d4e5"},
                        value_metadata_by_id={
                            "5072e8e0c9d3f4a1b2c3d4e5": {"currency": "USD"}
                        },
                    )
                self.assertEqual(written, 1)
                self.assertEqual(col.ops[0]._doc["$set"]["value"], -1_000_000.0)
                self.assertTrue(col.ops[0]._doc["$set"]["calculated"])

    def test_prefetch_failure_prevents_writes(self):
        from gotham.infrastructure.storage.mongo.earnings_values import (
            upsert_concept_values,
        )

        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        col = _FakeCollection()
        db = MagicMock()
        db.__getitem__.return_value = col
        client = MagicMock()
        client.__getitem__.return_value = db
        with (
            patch.object(col, "find", side_effect=RuntimeError("read failed")),
            patch(
                "gotham.infrastructure.storage.mongo.earnings_values._get_client",
                return_value=client,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "read failed"):
                upsert_concept_values(
                    cik="000123",
                    company_name="Test Co",
                    period=period,
                    concept_metrics={"5072e8e0c9d3f4a1b2c3d4e5": 1_000_000.0},
                    value_metadata_by_id={
                        "5072e8e0c9d3f4a1b2c3d4e5": {
                            "currency": "USD",
                            "source_concept": "us-gaap:Test",
                        }
                    },
                )
        self.assertEqual(col.events, [])

    def test_formal_winner_keeps_its_own_cell_provenance(self):
        from gotham.infrastructure.storage.mongo.earnings_values import (
            upsert_concept_values,
        )

        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        cid = "5072e8e0c9d3f4a1b2c3d4e5"
        col = _FakeCollection()
        db = MagicMock()
        db.__getitem__.return_value = col
        client = MagicMock()
        client.__getitem__.return_value = db
        prior_sign = {"fact_id": "formal-fact", "context_id": "formal-context"}
        existing = {
            "concept_id": ObjectId(cid),
            "value": 1_000_000.0,
            "accession_number": "0000000001-26-000001",
            "form_type": "10-Q",
            "filing_date": "2026-07-01",
            "earning_data": False,
            "sec_html_sign": prior_sign,
        }
        with (
            patch.object(col, "find", return_value=[existing]),
            patch(
                "gotham.infrastructure.storage.mongo.earnings_values._get_client",
                return_value=client,
            ),
        ):
            upsert_concept_values(
                cik="000123",
                company_name="Test Co",
                period=period,
                accession_number="0000000001-26-000002",
                source_form_type="8-K",
                concept_metrics={cid: 1_000_000.0},
                value_metadata_by_id={cid: {"currency": "USD"}},
            )
        self.assertNotIn("sec_html_sign", col.ops[0]._doc["$unset"])

    def test_new_earnings_winner_clears_old_cell_provenance(self):
        from gotham.infrastructure.storage.mongo.earnings_values import (
            upsert_concept_values,
        )

        period = DetectedPeriod(
            period_type="quarterly",
            period_end=date(2026, 6, 30),
            quarter=2,
            fiscal_year=2026,
            period_label="Three Months Ended June 30, 2026",
        )
        cid = "5072e8e0c9d3f4a1b2c3d4e5"
        col = _FakeCollection()
        db = MagicMock()
        db.__getitem__.return_value = col
        client = MagicMock()
        client.__getitem__.return_value = db
        existing = {
            "concept_id": ObjectId(cid),
            "value": 10.0,
            "accession_number": "0000000001-26-000001",
            "form_type": "8-K",
            "filing_date": "2026-06-01",
            "earning_data": True,
            "sec_html_sign": {"fact_id": "old-fact"},
        }
        with (
            patch.object(col, "find", return_value=[existing]),
            patch(
                "gotham.infrastructure.storage.mongo.earnings_values._get_client",
                return_value=client,
            ),
        ):
            upsert_concept_values(
                cik="000123",
                company_name="Test Co",
                period=period,
                accession_number="0000000001-26-000002",
                source_form_type="8-K",
                concept_metrics={cid: -10.0},
                value_metadata_by_id={cid: {"currency": "USD"}},
            )
        self.assertEqual(col.ops[0]._doc["$set"]["value"], -10.0)
        self.assertIn("sec_html_sign", col.ops[0]._doc["$unset"])


if __name__ == "__main__":
    unittest.main()
