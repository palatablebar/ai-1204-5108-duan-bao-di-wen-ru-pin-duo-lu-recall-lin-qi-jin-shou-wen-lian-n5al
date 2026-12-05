"""Half-open shelf-life window validator and priority-ordered rule engine."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable, Sequence

from cold_dairy_recall.core.dairy_wal_store import parse_utc_timestamp
from cold_dairy_recall.expiry_chain_filter.contracts import (
    RULE_PRIORITY_RANK,
    BlockedLotRecord,
    DairyLotComplianceRecord,
    SurvivingLotRecord,
)
from cold_dairy_recall.truck_temp_monitor.contracts import ColdChainStateSnapshot


def is_within_half_open_window(
    instant: datetime,
    window_start: datetime,
    window_end: datetime,
) -> bool:
    """Return True iff instant falls strictly inside half-open [window_start, window_end)."""
    return window_start <= instant < window_end


def resolve_rule_conflict(triggered_rules: Iterable[str]) -> tuple[str, int, tuple[str, ...]]:
    """Resolve multiple simultaneous compliance violations by canonical priority.

    Guarantees deterministic primary cause regardless of rule evaluation or input order.
    """
    unique_rules = set(triggered_rules)
    if not unique_rules:
        raise ValueError("triggered_rules must not be empty")
    ordered = tuple(
        sorted(
            unique_rules,
            key=lambda code: (RULE_PRIORITY_RANK.get(code, 999), code),
        )
    )
    primary = ordered[0]
    return primary, RULE_PRIORITY_RANK.get(primary, 999), ordered


def evaluate_lot_compliance(
    lot: DairyLotComplianceRecord,
    *,
    eval_dt: datetime,
    cold_chain_state: ColdChainStateSnapshot,
    rule_eval_order: Sequence[str] = tuple(RULE_PRIORITY_RANK.keys()),
) -> tuple[SurvivingLotRecord | None, BlockedLotRecord | None]:
    """Screen a single dairy lot against half-open expiry redline and cold-chain hard rules."""
    produced_dt = parse_utc_timestamp(lot.produced_at)
    expires_dt = parse_utc_timestamp(lot.expires_at)
    min_hours = cold_chain_state.min_remaining_hours_for(lot.category)
    # The gate always anchors on the ORIGINAL expiry timestamp; sub-breach heat
    # exposure only reduces the remaining shelf life compared against the redline.
    hard_cutoff_dt = expires_dt - timedelta(hours=min_hours)
    hard_cutoff_iso = hard_cutoff_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    remaining_hours = (expires_dt - eval_dt).total_seconds() / 3600.0
    heat_penalty_hours = cold_chain_state.heat_penalty_hours_for(lot.truck_id)
    effective_remaining_hours = remaining_hours - heat_penalty_hours
    # Heat reduction pulls the effective redline cutoff earlier by the penalty.
    effective_cutoff_dt = hard_cutoff_dt - timedelta(hours=heat_penalty_hours)

    breached_set = set(cold_chain_state.breached_trucks)
    triggered: list[str] = []
    reasons_by_rule: dict[str, str] = {}

    def _check_rule(rule_code: str) -> None:
        if rule_code == "CHAIN_THERMAL_BREACH":
            if lot.truck_id in breached_set:
                triggered.append(rule_code)
                reasons_by_rule[rule_code] = (
                    f"Truck {lot.truck_id} flagged for cold-chain thermal excursion in "
                    f"policy v{cold_chain_state.version}"
                )
        elif rule_code == "LOT_RECALL_HOLD":
            if lot.recalled:
                triggered.append(rule_code)
                reasons_by_rule[rule_code] = f"Lot {lot.lot_id} is under manufacturer recall hold"
        elif rule_code == "EXPIRY_REDLINE_EXPIRED":
            # Half-open [produced_dt, effective_cutoff_dt): eval_dt >= effective cutoff is
            # strictly blocked; heat-exposed lots are judged on reduced remaining life.
            if effective_cutoff_dt <= produced_dt or eval_dt >= effective_cutoff_dt:
                triggered.append(rule_code)
                if heat_penalty_hours > 0.0:
                    reasons_by_rule[rule_code] = (
                        f"Remaining shelf life {remaining_hours:.2f}h reduced by heat "
                        f"exposure penalty {heat_penalty_hours:.2f}h to "
                        f"{effective_remaining_hours:.2f}h, reached/crossed redline "
                        f"cutoff {min_hours:.2f}h at {hard_cutoff_iso}"
                    )
                else:
                    reasons_by_rule[rule_code] = (
                        f"Remaining shelf life {remaining_hours:.2f}h reached/crossed redline "
                        f"cutoff {min_hours:.2f}h at {hard_cutoff_iso}"
                    )
        elif rule_code == "FUTURE_PRODUCTION_LOT":
            if eval_dt < produced_dt:
                triggered.append(rule_code)
                reasons_by_rule[rule_code] = (
                    f"Evaluation time {eval_dt.isoformat()} precedes production time {lot.produced_at}"
                )
        elif rule_code == "SEAL_INTEGRITY_FAIL":
            if not lot.seal_intact:
                triggered.append(rule_code)
                reasons_by_rule[rule_code] = f"Lot {lot.lot_id} failed chilled package seal inspection"
        elif rule_code == "ZERO_STOCK_UNAVAILABLE":
            if lot.stock_units <= 0:
                triggered.append(rule_code)
                reasons_by_rule[rule_code] = f"Lot {lot.lot_id} has zero available stock units"

    # Evaluate in caller-provided order, plus any standard rule omitted by caller
    seen: set[str] = set()
    for code in list(rule_eval_order) + list(RULE_PRIORITY_RANK.keys()):
        if code in seen:
            continue
        seen.add(code)
        _check_rule(code)

    if triggered:
        primary, priority, ordered_rules = resolve_rule_conflict(triggered)
        blocked = BlockedLotRecord(
            sku_id=lot.sku_id,
            lot_id=lot.lot_id,
            truck_id=lot.truck_id,
            primary_block_reason=primary,
            primary_priority=priority,
            triggered_rules=ordered_rules,
            remaining_hours=remaining_hours,
            hard_cutoff_at=hard_cutoff_iso,
            detail=reasons_by_rule[primary],
            heat_penalty_hours=heat_penalty_hours,
        )
        return None, blocked

    if not is_within_half_open_window(eval_dt, produced_dt, effective_cutoff_dt):
        blocked = BlockedLotRecord(
            sku_id=lot.sku_id,
            lot_id=lot.lot_id,
            truck_id=lot.truck_id,
            primary_block_reason="EXPIRY_REDLINE_EXPIRED",
            primary_priority=RULE_PRIORITY_RANK["EXPIRY_REDLINE_EXPIRED"],
            triggered_rules=("EXPIRY_REDLINE_EXPIRED",),
            remaining_hours=remaining_hours,
            hard_cutoff_at=hard_cutoff_iso,
            detail="Evaluation instant outside half-open sellable window",
            heat_penalty_hours=heat_penalty_hours,
        )
        return None, blocked

    surviving = SurvivingLotRecord(
        sku_id=lot.sku_id,
        lot_id=lot.lot_id,
        category=lot.category,
        truck_id=lot.truck_id,
        remaining_hours=remaining_hours,
        min_required_hours=min_hours,
        hard_cutoff_at=hard_cutoff_iso,
        stock_units=lot.stock_units,
        heat_penalty_hours=heat_penalty_hours,
    )
    return surviving, None
