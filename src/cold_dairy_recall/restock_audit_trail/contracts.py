"""Public data contracts for the M7 restock recall and near-expiry audit trail."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cold_dairy_recall.dairy_rrf_calibrator.contracts import RrfFusionResult
from cold_dairy_recall.expiry_chain_filter.contracts import ExpiryFilterResult
from cold_dairy_recall.shelf_pos_debiaser.contracts import ShelfDebiasResult
from cold_dairy_recall.truck_temp_monitor.contracts import ColdChainStateSnapshot


@dataclass(frozen=True)
class RestockAuditRequest:
    """Inputs assembled across M3, M4, M5, and M6 for audit verification and WAL persistence."""

    run_id: str
    store_id: str
    batch_id: str
    query: str
    cold_chain_state: ColdChainStateSnapshot
    fusion_result: RrfFusionResult
    filter_result: ExpiryFilterResult
    debias_result: ShelfDebiasResult
    export_path: str | None = None


@dataclass(frozen=True)
class AuditConservationReport:
    """Verification of candidate accounting conservation and cross-module version lineage."""

    unique_fused_candidates: int
    approved_count: int
    blocked_in_fused_count: int
    truncated_count: int
    blocked_outside_fused_count: int
    disjoint_partitions_ok: bool
    count_conservation_ok: bool
    lineage_consistent_ok: bool
    conservation_ok: bool
    anomalies: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "unique_fused_candidates": self.unique_fused_candidates,
            "approved_count": self.approved_count,
            "blocked_in_fused_count": self.blocked_in_fused_count,
            "truncated_count": self.truncated_count,
            "blocked_outside_fused_count": self.blocked_outside_fused_count,
            "disjoint_partitions_ok": self.disjoint_partitions_ok,
            "count_conservation_ok": self.count_conservation_ok,
            "lineage_consistent_ok": self.lineage_consistent_ok,
            "conservation_ok": self.conservation_ok,
            "anomalies": list(self.anomalies),
        }


@dataclass(frozen=True)
class RestockAuditRecord:
    """Immutable persisted restock audit snapshot with debiased picks and rejected lots."""

    run_id: str
    store_id: str
    batch_id: str
    query: str
    policy_version: int
    policy_digest: str
    degraded: bool
    degraded_reason: str
    conservation: AuditConservationReport
    approved_restock_list: tuple[dict[str, Any], ...]
    rejected_lot_records: tuple[dict[str, Any], ...]
    truncated_overflow: tuple[dict[str, Any], ...]
    export_file: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "store_id": self.store_id,
            "batch_id": self.batch_id,
            "query": self.query,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "conservation": self.conservation.to_dict(),
            "approved_restock_list": list(self.approved_restock_list),
            "rejected_lot_records": list(self.rejected_lot_records),
            "truncated_overflow": list(self.truncated_overflow),
            "export_file": self.export_file,
            "created_at": self.created_at,
        }
