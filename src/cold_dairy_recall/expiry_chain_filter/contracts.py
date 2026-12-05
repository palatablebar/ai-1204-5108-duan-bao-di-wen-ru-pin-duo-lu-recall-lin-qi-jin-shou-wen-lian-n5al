"""Public data contracts for the M4 expiry redline and cold-chain compliance filter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cold_dairy_recall.truck_temp_monitor.contracts import ColdChainStateSnapshot

RULE_PRIORITY_RANK: dict[str, int] = {
    "CHAIN_THERMAL_BREACH": 0,
    "LOT_RECALL_HOLD": 1,
    "EXPIRY_REDLINE_EXPIRED": 2,
    "FUTURE_PRODUCTION_LOT": 3,
    "SEAL_INTEGRITY_FAIL": 4,
    "ZERO_STOCK_UNAVAILABLE": 5,
}


@dataclass(frozen=True)
class DairyLotComplianceRecord:
    """Lot-level freshness, cold-truck, recall, and packaging integrity attributes."""

    sku_id: str
    lot_id: str
    category: str
    truck_id: str
    produced_at: str
    expires_at: str
    recalled: bool = False
    seal_intact: bool = True
    stock_units: int = 1

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DairyLotComplianceRecord":
        return cls(
            sku_id=str(raw["sku_id"]),
            lot_id=str(raw["lot_id"]),
            category=str(raw.get("category", "pasteurized_milk")),
            truck_id=str(raw.get("truck_id", "")),
            produced_at=str(raw["produced_at"]),
            expires_at=str(raw["expires_at"]),
            recalled=bool(raw.get("recalled", False)),
            seal_intact=bool(raw.get("seal_intact", True)),
            stock_units=int(raw.get("stock_units", 0)),
        )


@dataclass(frozen=True)
class ExpiryFilterRequest:
    """Batch request to screen candidate dairy lots against expiry redline and cold-chain state."""

    evaluation_time: str
    lots: tuple[DairyLotComplianceRecord, ...]
    cold_chain_state: ColdChainStateSnapshot
    rule_eval_order: tuple[str, ...] = tuple(RULE_PRIORITY_RANK.keys())


@dataclass(frozen=True)
class SurvivingLotRecord:
    """Compliant dairy lot cleared for shelf debiasing and store restocking."""

    sku_id: str
    lot_id: str
    category: str
    truck_id: str
    remaining_hours: float
    min_required_hours: float
    hard_cutoff_at: str
    stock_units: int
    heat_penalty_hours: float = 0.0

    @property
    def effective_remaining_hours(self) -> float:
        """Remaining shelf life after subtracting the truck heat-exposure reduction."""
        return self.remaining_hours - self.heat_penalty_hours

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "category": self.category,
            "truck_id": self.truck_id,
            "remaining_hours": round(self.remaining_hours, 4),
            "heat_penalty_hours": round(self.heat_penalty_hours, 4),
            "effective_remaining_hours": round(self.effective_remaining_hours, 4),
            "min_required_hours": round(self.min_required_hours, 4),
            "hard_cutoff_at": self.hard_cutoff_at,
            "stock_units": self.stock_units,
        }


@dataclass(frozen=True)
class BlockedLotRecord:
    """Hard-blocked near-expiry or broken-chain lot with priority-resolved root cause."""

    sku_id: str
    lot_id: str
    truck_id: str
    primary_block_reason: str
    primary_priority: int
    triggered_rules: tuple[str, ...]
    remaining_hours: float
    hard_cutoff_at: str
    detail: str
    heat_penalty_hours: float = 0.0

    @property
    def effective_remaining_hours(self) -> float:
        """Remaining shelf life after subtracting the truck heat-exposure reduction."""
        return self.remaining_hours - self.heat_penalty_hours

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "truck_id": self.truck_id,
            "primary_block_reason": self.primary_block_reason,
            "primary_priority": self.primary_priority,
            "triggered_rules": list(self.triggered_rules),
            "remaining_hours": round(self.remaining_hours, 4),
            "heat_penalty_hours": round(self.heat_penalty_hours, 4),
            "effective_remaining_hours": round(self.effective_remaining_hours, 4),
            "hard_cutoff_at": self.hard_cutoff_at,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ExpiryFilterResult:
    """Complete screening output separating cleared lots and hard-blocked lots."""

    evaluation_time: str
    policy_version: int
    policy_digest: str
    surviving_lots: tuple[SurvivingLotRecord, ...]
    blocked_lots: tuple[BlockedLotRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluation_time": self.evaluation_time,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "surviving_lots": [item.to_dict() for item in self.surviving_lots],
            "blocked_lots": [item.to_dict() for item in self.blocked_lots],
        }
