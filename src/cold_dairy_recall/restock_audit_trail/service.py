"""Service facade for M7 restock recall audit trail persistence and atomic JSON export."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cold_dairy_recall.core.dairy_wal_store import DairyWalStore
from cold_dairy_recall.restock_audit_trail.contracts import (
    RestockAuditRecord,
    RestockAuditRequest,
)
from cold_dairy_recall.restock_audit_trail.ledger_writer import (
    export_audit_snapshot,
    fetch_recent_audit_runs,
    persist_audit_to_wal,
    verify_restock_conservation,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class RestockAuditTrailService:
    """Verifies candidate conservation, persists audit trails in WAL, and exports atomic JSON."""

    def __init__(self, store: DairyWalStore, default_export_dir: str | Path | None = None) -> None:
        self.store = store
        self.default_export_dir = Path(default_export_dir) if default_export_dir else None

    def record_audit(
        self,
        request: RestockAuditRequest,
        *,
        strict_conservation: bool = False,
    ) -> RestockAuditRecord:
        """Verify conservation invariants, save to WAL, and optionally export atomic JSON."""
        conservation = verify_restock_conservation(request)
        if strict_conservation and not conservation.conservation_ok:
            raise ValueError(
                "Audit conservation violation detected: " + "; ".join(conservation.anomalies)
            )

        export_target: Path | None = None
        if request.export_path:
            export_target = Path(request.export_path)
        elif self.default_export_dir is not None:
            export_target = self.default_export_dir / f"{request.run_id}.json"

        record = RestockAuditRecord(
            run_id=request.run_id,
            store_id=request.store_id,
            batch_id=request.batch_id,
            query=request.query,
            policy_version=request.cold_chain_state.version,
            policy_digest=request.cold_chain_state.policy_digest,
            degraded=request.fusion_result.degraded,
            degraded_reason=request.fusion_result.degraded_reason,
            conservation=conservation,
            approved_restock_list=tuple(
                item.to_dict() for item in request.debias_result.recommended_items
            ),
            rejected_lot_records=tuple(
                item.to_dict() for item in request.filter_result.blocked_lots
            ),
            truncated_overflow=tuple(
                item.to_dict() for item in request.debias_result.truncated_items
            ),
            export_file=str(export_target) if export_target is not None else None,
            created_at=_utc_now_iso(),
        )

        persist_audit_to_wal(self.store, record)
        if export_target is not None:
            export_audit_snapshot(export_target, record)
        return record

    def list_recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent audit runs stored in SQLite WAL."""
        return fetch_recent_audit_runs(self.store, limit=limit)
