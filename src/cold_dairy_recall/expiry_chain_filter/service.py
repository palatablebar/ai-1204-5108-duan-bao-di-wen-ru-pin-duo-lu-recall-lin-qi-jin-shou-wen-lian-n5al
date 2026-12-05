"""Service facade for M4 expiry redline and cold-chain compliance gating."""

from __future__ import annotations

from typing import Sequence

from cold_dairy_recall.core.dairy_wal_store import parse_utc_timestamp
from cold_dairy_recall.expiry_chain_filter.contracts import (
    BlockedLotRecord,
    DairyLotComplianceRecord,
    ExpiryFilterRequest,
    ExpiryFilterResult,
    SurvivingLotRecord,
)
from cold_dairy_recall.expiry_chain_filter.cutoff_gate import evaluate_lot_compliance
from cold_dairy_recall.truck_temp_monitor.service import TruckTempMonitorService


class ExpiryChainFilterService:
    """Applies half-open shelf-life redline and cold-chain breach blocking to dairy lots."""

    def __init__(self, monitor_service: TruckTempMonitorService | None = None) -> None:
        self._monitor_service = monitor_service

    def filter_lots(self, request: ExpiryFilterRequest) -> ExpiryFilterResult:
        """Evaluate every candidate lot against the passed committed cold-chain state."""
        eval_dt = parse_utc_timestamp(request.evaluation_time)
        eval_iso = eval_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        surviving: list[SurvivingLotRecord] = []
        blocked: list[BlockedLotRecord] = []

        for lot in request.lots:
            ok_lot, rejected_lot = evaluate_lot_compliance(
                lot,
                eval_dt=eval_dt,
                cold_chain_state=request.cold_chain_state,
                rule_eval_order=request.rule_eval_order,
            )
            if ok_lot is not None:
                surviving.append(ok_lot)
            if rejected_lot is not None:
                blocked.append(rejected_lot)

        return ExpiryFilterResult(
            evaluation_time=eval_iso,
            policy_version=request.cold_chain_state.version,
            policy_digest=request.cold_chain_state.policy_digest,
            surviving_lots=tuple(surviving),
            blocked_lots=tuple(blocked),
        )

    def filter_with_live_state(
        self,
        *,
        evaluation_time: str,
        lots: Sequence[DairyLotComplianceRecord],
    ) -> ExpiryFilterResult:
        """Pull the latest committed state from M6 SQLite WAL and filter lots."""
        if self._monitor_service is None:
            raise RuntimeError("TruckTempMonitorService is required for live state filtering")
        live_state = self._monitor_service.get_current_state()
        return self.filter_lots(
            ExpiryFilterRequest(
                evaluation_time=evaluation_time,
                lots=tuple(lots),
                cold_chain_state=live_state,
            )
        )
