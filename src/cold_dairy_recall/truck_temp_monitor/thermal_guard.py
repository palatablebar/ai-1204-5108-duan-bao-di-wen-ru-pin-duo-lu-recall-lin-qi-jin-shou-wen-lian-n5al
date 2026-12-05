"""Thermal breach classification and canonical policy digest computation."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from cold_dairy_recall.core.dairy_wal_store import canonical_policy_digest
from cold_dairy_recall.truck_temp_monitor.contracts import (
    MINUTES_PER_HOUR,
    ThermalBreachAssessment,
    TruckTelemetryEvent,
)

DEFAULT_CUTOFF_HOURS: dict[str, float] = {
    "pasteurized_milk": 36.0,
    "chilled_yogurt": 48.0,
    "fermented_drink": 42.0,
    "default": 36.0,
}


def extract_cutoff_hours(policy_cfg: Mapping[str, Any]) -> dict[str, float]:
    """Normalize category shelf-life cutoff hours from policy JSON."""
    expiry_section = policy_cfg.get("expiry_redline", {})
    if not isinstance(expiry_section, Mapping):
        return dict(DEFAULT_CUTOFF_HOURS)
    return {
        "pasteurized_milk": float(
            expiry_section.get(
                "pasteurized_milk_min_remaining_hours",
                DEFAULT_CUTOFF_HOURS["pasteurized_milk"],
            )
        ),
        "chilled_yogurt": float(
            expiry_section.get(
                "chilled_yogurt_min_remaining_hours",
                DEFAULT_CUTOFF_HOURS["chilled_yogurt"],
            )
        ),
        "fermented_drink": float(
            expiry_section.get(
                "fermented_drink_min_remaining_hours",
                DEFAULT_CUTOFF_HOURS["fermented_drink"],
            )
        ),
        "default": float(
            expiry_section.get(
                "default_min_remaining_hours",
                DEFAULT_CUTOFF_HOURS["default"],
            )
        ),
    }


def compute_coldchain_digest(
    *,
    policy_key: str,
    max_safe_temp_c: float,
    min_safe_temp_c: float,
    max_excursion_minutes: int,
    severe_breach_temp_c: float,
    cutoff_hours_by_category: Mapping[str, float],
    breached_trucks: Sequence[str],
    heat_penalty_hours_by_truck: Mapping[str, float] | None = None,
) -> str:
    """Compute canonical order-independent SHA-256 digest for cache invalidation."""
    canonical_payload = {
        "policy_key": str(policy_key),
        "max_safe_temp_c": round(float(max_safe_temp_c), 4),
        "min_safe_temp_c": round(float(min_safe_temp_c), 4),
        "max_excursion_minutes": int(max_excursion_minutes),
        "severe_breach_temp_c": round(float(severe_breach_temp_c), 4),
        "cutoff_hours_by_category": {
            str(k): round(float(v), 4) for k, v in sorted(cutoff_hours_by_category.items())
        },
        "breached_trucks": sorted({str(t).strip() for t in breached_trucks if str(t).strip()}),
        "heat_penalty_hours_by_truck": {
            str(k): round(float(v), 4)
            for k, v in sorted((heat_penalty_hours_by_truck or {}).items())
            if float(v) > 0.0
        },
    }
    return canonical_policy_digest(canonical_payload)


def assess_truck_telemetry(
    event: TruckTelemetryEvent,
    *,
    max_safe_temp_c: float,
    min_safe_temp_c: float,
    max_excursion_minutes: int,
    severe_breach_temp_c: float,
) -> ThermalBreachAssessment:
    """Classify whether a refrigerated truck reading constitutes a cold-chain breach."""
    temp = event.measured_temp_c
    duration = max(0, int(event.excursion_minutes))

    if not math.isfinite(temp):
        return ThermalBreachAssessment(
            truck_id=event.truck_id,
            measured_temp_c=99.0,
            excursion_minutes=duration,
            is_breach=True,
            severity="CRITICAL_SENSOR_INVALID",
            reason="Non-finite temperature sensor reading triggers fail-closed breach",
        )
    if temp >= severe_breach_temp_c:
        return ThermalBreachAssessment(
            truck_id=event.truck_id,
            measured_temp_c=temp,
            excursion_minutes=duration,
            is_breach=True,
            severity="CRITICAL_OVER_TEMP",
            reason=(
                f"Compartment temp {temp:.1f}C reached severe limit "
                f"{severe_breach_temp_c:.1f}C"
            ),
        )
    if temp > max_safe_temp_c and duration >= max_excursion_minutes:
        return ThermalBreachAssessment(
            truck_id=event.truck_id,
            measured_temp_c=temp,
            excursion_minutes=duration,
            is_breach=True,
            severity="SUSTAINED_EXCURSION",
            reason=(
                f"Compartment temp {temp:.1f}C exceeded {max_safe_temp_c:.1f}C "
                f"for {duration} min (limit {max_excursion_minutes} min)"
            ),
        )
    if temp < min_safe_temp_c:
        return ThermalBreachAssessment(
            truck_id=event.truck_id,
            measured_temp_c=temp,
            excursion_minutes=duration,
            is_breach=True,
            severity="FREEZE_DAMAGE_RISK",
            reason=(
                f"Compartment temp {temp:.1f}C dropped below {min_safe_temp_c:.1f}C "
                "causing dairy emulsion freeze risk"
            ),
        )
    if temp > max_safe_temp_c:
        # Sub-breach heat exposure: each single reading is assessed on its own
        # observation window; shelf-life reduction equals its own over-temp
        # duration (1 min exposed = 1 min deducted) and never accumulates
        # across repeated reports of the same truck.
        return ThermalBreachAssessment(
            truck_id=event.truck_id,
            measured_temp_c=temp,
            excursion_minutes=duration,
            is_breach=False,
            severity="TRANSIENT_WARN",
            reason=(
                f"Brief temp rise {temp:.1f}C for {duration} min remained below "
                f"{max_excursion_minutes} min breach cutoff"
            ),
            heat_penalty_hours=duration / MINUTES_PER_HOUR,
        )
    return ThermalBreachAssessment(
        truck_id=event.truck_id,
        measured_temp_c=temp,
        excursion_minutes=duration,
        is_breach=False,
        severity="NORMAL",
        reason=f"Compartment temp {temp:.1f}C within [{min_safe_temp_c:.1f}C, {max_safe_temp_c:.1f}C]",
    )
