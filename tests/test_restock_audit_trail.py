"""Unit tests for M7 restock_audit_trail (conservation checks, WAL persistence, atomic JSON export)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cold_dairy_recall.core import DairyWalStore
from cold_dairy_recall.dairy_rrf_calibrator import FusedDairyCandidate, RrfFusionResult
from cold_dairy_recall.expiry_chain_filter import (
    BlockedLotRecord,
    ExpiryFilterResult,
    SurvivingLotRecord,
)
from cold_dairy_recall.restock_audit_trail import (
    RestockAuditRequest,
    RestockAuditTrailService,
)
from cold_dairy_recall.shelf_pos_debiaser import DebiasedRestockItem, ShelfDebiasResult
from cold_dairy_recall.truck_temp_monitor import ColdChainStateSnapshot


def _build_consistent_request(
    *,
    run_id: str = "RUN-AUDIT-1",
    policy_version: int = 2,
    policy_digest: str = "digest_v2",
    export_path: str | None = None,
    leak_blocked_into_approved: bool = False,
    mismatch_filter_version: bool = False,
) -> RestockAuditRequest:
    state = ColdChainStateSnapshot(
        policy_key="audit_policy",
        version=policy_version,
        max_safe_temp_c=6.0,
        min_safe_temp_c=1.0,
        max_excursion_minutes=15,
        severe_breach_temp_c=8.0,
        cutoff_hours_by_category={"pasteurized_milk": 36.0},
        breached_trucks=("TRK-BAD",),
        policy_digest=policy_digest,
        updated_at="2026-12-04T08:00:00Z",
    )
    fused = RrfFusionResult(
        candidates=(
            FusedDairyCandidate("SKU-1", "LOT-1", 1, 0.016, 0.011, 0.005, {"bm25": 1}, ("bm25",)),
            FusedDairyCandidate("SKU-2", "LOT-2", 2, 0.015, 0.010, 0.005, {"bm25": 2}, ("bm25",)),
            FusedDairyCandidate("SKU-3", "LOT-3", 3, 0.014, 0.009, 0.005, {"bm25": 3}, ("bm25",)),
        ),
        policy_version=policy_version,
        policy_digest=policy_digest,
        degraded=False,
        degraded_reason="OK",
        cache_hit=False,
        dropped_non_finite=0,
        active_channels=("bm25", "flavor_graph"),
    )
    filter_ver = policy_version + 1 if mismatch_filter_version else policy_version
    filt = ExpiryFilterResult(
        evaluation_time="2026-12-04T08:00:00Z",
        policy_version=filter_ver,
        policy_digest=policy_digest,
        surviving_lots=(
            SurvivingLotRecord("SKU-1", "LOT-1", "pasteurized_milk", "TRK-OK", 100.0, 36.0, "2026-12-07T00:00:00Z", 20),
            SurvivingLotRecord("SKU-2", "LOT-2", "pasteurized_milk", "TRK-OK", 90.0, 36.0, "2026-12-06T14:00:00Z", 15),
        ),
        blocked_lots=(
            BlockedLotRecord(
                "SKU-3",
                "LOT-3",
                "TRK-BAD",
                "CHAIN_THERMAL_BREACH",
                0,
                ("CHAIN_THERMAL_BREACH",),
                80.0,
                "2026-12-06T04:00:00Z",
                "Broken cold chain",
            ),
        ),
    )
    approved = [
        DebiasedRestockItem("SKU-1", "LOT-1", 1, 0.016, 0.018, 0.8, 1.25, 1.0, 0.2, 1, 1, 100.0, 20),
    ]
    if leak_blocked_into_approved:
        approved.append(
            DebiasedRestockItem("SKU-3", "LOT-3", 2, 0.014, 0.015, 0.8, 1.25, 1.0, 0.2, 1, 2, 80.0, 10)
        )
    truncated = (
        DebiasedRestockItem("SKU-2", "LOT-2", 2, 0.015, 0.016, 0.6, 1.6, 1.0, 0.15, 3, 5, 90.0, 15),
    )
    debias = ShelfDebiasResult(
        policy_version=policy_version,
        policy_digest=policy_digest,
        recommended_items=tuple(approved),
        truncated_items=truncated,
        mean_ips_weight=1.4,
        top_tier_exposure_share_before=0.5,
        top_tier_exposure_share_after=0.5,
    )
    return RestockAuditRequest(
        run_id=run_id,
        store_id="CVS-01",
        batch_id="BATCH-1",
        query="巴氏鲜奶",
        cold_chain_state=state,
        fusion_result=fused,
        filter_result=filt,
        debias_result=debias,
        export_path=export_path,
    )


class TestRestockAuditTrail(unittest.TestCase):
    """Covers candidate conservation, lineage validation, WAL persistence, and atomic JSON export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cold_dairy_m7_")
        self.db_path = Path(self._tmp.name) / "audit.db"
        self.export_dir = Path(self._tmp.name) / "exports"
        self.store = DairyWalStore(self.db_path)
        self.service = RestockAuditTrailService(store=self.store, default_export_dir=self.export_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conservation_passes_for_disjoint_balanced_partitions(self) -> None:
        req = _build_consistent_request()
        record = self.service.record_audit(req, strict_conservation=True)
        self.assertTrue(record.conservation.conservation_ok)
        self.assertEqual(record.conservation.unique_fused_candidates, 3)
        self.assertEqual(record.conservation.approved_count, 1)
        self.assertEqual(record.conservation.blocked_in_fused_count, 1)
        self.assertEqual(record.conservation.truncated_count, 1)

    def test_detects_blocked_sku_leaking_into_approved_list(self) -> None:
        req = _build_consistent_request(leak_blocked_into_approved=True)
        record = self.service.record_audit(req, strict_conservation=False)
        self.assertFalse(record.conservation.conservation_ok)
        self.assertFalse(record.conservation.disjoint_partitions_ok)
        self.assertTrue(any("leaked into approved" in msg for msg in record.conservation.anomalies))

    def test_strict_conservation_raises_on_policy_version_lineage_mismatch(self) -> None:
        req = _build_consistent_request(mismatch_filter_version=True)
        with self.assertRaises(ValueError):
            self.service.record_audit(req, strict_conservation=True)

    def test_atomic_json_export_writes_clean_json_without_leftover_tmp_files(self) -> None:
        target = self.export_dir / "snapshot_run1.json"
        req = _build_consistent_request(export_path=str(target))
        record = self.service.record_audit(req, strict_conservation=True)
        self.assertTrue(target.is_file())
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(parsed["run_id"], record.run_id)
        self.assertEqual(parsed["policy_version"], 2)
        self.assertEqual(len(parsed["rejected_lot_records"]), 1)
        leftover_tmps = list(self.export_dir.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_wal_persists_and_lists_multiple_audit_runs(self) -> None:
        self.service.record_audit(_build_consistent_request(run_id="RUN-01"))
        self.service.record_audit(_build_consistent_request(run_id="RUN-02"))
        runs = self.service.list_recent_runs(limit=10)
        self.assertEqual(len(runs), 2)
        run_ids = {r["run_id"] for r in runs}
        self.assertEqual(run_ids, {"RUN-01", "RUN-02"})

    def test_persisted_payload_round_trips_full_rejected_and_approved_records(self) -> None:
        self.service.record_audit(_build_consistent_request(run_id="RUN-ROUNDTRIP"))
        runs = self.service.list_recent_runs(limit=5)
        payload = runs[0]["payload"]
        self.assertEqual(payload["approved_restock_list"][0]["sku_id"], "SKU-1")
        self.assertEqual(payload["rejected_lot_records"][0]["primary_block_reason"], "CHAIN_THERMAL_BREACH")
        self.assertTrue(payload["conservation"]["conservation_ok"])


if __name__ == "__main__":
    unittest.main()
