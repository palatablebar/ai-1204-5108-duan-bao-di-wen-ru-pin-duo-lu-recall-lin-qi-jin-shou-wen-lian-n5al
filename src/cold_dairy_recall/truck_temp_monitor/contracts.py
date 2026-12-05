"""Public data contracts for the SQLite WAL cold-chain truck temperature monitor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MINUTES_PER_HOUR = 60.0


class OptimisticLockConflictError(RuntimeError):
    """Raised when an optimistic-locked policy update encounters a stale version."""

    def __init__(self, policy_key: str, expected_version: int, actual_version: int) -> None:
        self.policy_key = policy_key
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Optimistic lock conflict on '{policy_key}': expected version {expected_version}, "
            f"current version is {actual_version}"
        )


@dataclass(frozen=True)
class TruckTelemetryEvent:
    """Single cold-chain delivery truck temperature telemetry observation."""

    truck_id: str
    route_code: str
    measured_temp_c: float
    excursion_minutes: int
    recorded_at: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TruckTelemetryEvent":
        return cls(
            truck_id=str(raw["truck_id"]).strip(),
            route_code=str(raw.get("route_code", "UNKNOWN-ROUTE")).strip(),
            measured_temp_c=float(raw["measured_temp_c"]),
            excursion_minutes=int(raw.get("excursion_minutes", 0)),
            recorded_at=str(raw.get("recorded_at", "2026-12-04T08:00:00Z")),
        )


@dataclass(frozen=True)
class ThermalBreachAssessment:
    """Result of evaluating a truck telemetry event against cold-chain thermal limits."""

    truck_id: str
    measured_temp_c: float
    excursion_minutes: int
    is_breach: bool
    severity: str
    reason: str
    heat_penalty_hours: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "truck_id": self.truck_id,
            "measured_temp_c": round(self.measured_temp_c, 3),
            "excursion_minutes": self.excursion_minutes,
            "is_breach": self.is_breach,
            "severity": self.severity,
            "reason": self.reason,
            "heat_penalty_hours": round(self.heat_penalty_hours, 4),
        }


@dataclass(frozen=True)
class ColdChainStateSnapshot:
    """Versioned snapshot of committed cold-chain thresholds, cutoff hours, and breached trucks."""

    policy_key: str
    version: int
    max_safe_temp_c: float
    min_safe_temp_c: float
    max_excursion_minutes: int
    severe_breach_temp_c: float
    cutoff_hours_by_category: dict[str, float]
    breached_trucks: tuple[str, ...]
    policy_digest: str
    updated_at: str
    heat_penalty_hours_by_truck: dict[str, float] = field(default_factory=dict)

    def min_remaining_hours_for(self, category: str) -> float:
        if category in self.cutoff_hours_by_category:
            return float(self.cutoff_hours_by_category[category])
        return float(self.cutoff_hours_by_category.get("default", 36.0))

    def heat_penalty_hours_for(self, truck_id: str) -> float:
        """Shelf-life reduction (hours) owed by lots on a heated-but-unbreached truck."""
        return float(self.heat_penalty_hours_by_truck.get(truck_id, 0.0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_key": self.policy_key,
            "version": self.version,
            "max_safe_temp_c": self.max_safe_temp_c,
            "min_safe_temp_c": self.min_safe_temp_c,
            "max_excursion_minutes": self.max_excursion_minutes,
            "severe_breach_temp_c": self.severe_breach_temp_c,
            "cutoff_hours_by_category": dict(sorted(self.cutoff_hours_by_category.items())),
            "breached_trucks": list(self.breached_trucks),
            "heat_penalty_hours_by_truck": dict(sorted(self.heat_penalty_hours_by_truck.items())),
            "policy_digest": self.policy_digest,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PolicyUpdateRequest:
    """Explicit version-checked mutation to cold-chain thermal or shelf-life cutoff parameters."""

    expected_version: int
    max_safe_temp_c: float | None = None
    min_safe_temp_c: float | None = None
    max_excursion_minutes: int | None = None
    severe_breach_temp_c: float | None = None
    cutoff_hours_overrides: dict[str, float] = field(default_factory=dict)
    cleared_trucks: tuple[str, ...] = ()
