"""Service facade for M6 SQLite WAL cold-chain state, thermal alerts, and optimistic locking."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from cold_dairy_recall.core.dairy_wal_store import DairyWalStore
from cold_dairy_recall.truck_temp_monitor.contracts import (
    ColdChainStateSnapshot,
    OptimisticLockConflictError,
    PolicyUpdateRequest,
    ThermalBreachAssessment,
    TruckTelemetryEvent,
)
from cold_dairy_recall.truck_temp_monitor.thermal_guard import (
    assess_truck_telemetry,
    compute_coldchain_digest,
    extract_cutoff_hours,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TruckTempMonitorService:
    """Manages versioned cold-chain breach state and shelf-life cutoffs in SQLite WAL."""

    def __init__(
        self,
        store: DairyWalStore,
        policy_config: Mapping[str, Any] | None = None,
        policy_key: str | None = None,
    ) -> None:
        self.store = store
        cfg = dict(policy_config or {})
        self.policy_key = policy_key or str(cfg.get("policy_key", "default_chilled_dairy_policy"))
        self._bootstrap_state(cfg)

    def _bootstrap_state(self, cfg: Mapping[str, Any]) -> None:
        cold = cfg.get("cold_chain", {}) if isinstance(cfg.get("cold_chain"), Mapping) else {}
        max_safe = float(cold.get("max_safe_temp_c", 6.0))
        min_safe = float(cold.get("min_safe_temp_c", 1.0))
        max_exc = int(cold.get("max_excursion_minutes", 15))
        severe = float(cold.get("severe_breach_temp_c", 8.0))
        cutoffs = extract_cutoff_hours(cfg)
        digest = compute_coldchain_digest(
            policy_key=self.policy_key,
            max_safe_temp_c=max_safe,
            min_safe_temp_c=min_safe,
            max_excursion_minutes=max_exc,
            severe_breach_temp_c=severe,
            cutoff_hours_by_category=cutoffs,
            breached_trucks=(),
            heat_penalty_hours_by_truck={},
        )
        now_iso = _utc_now_iso()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO coldchain_policy_state (
                    policy_key, version, max_safe_temp_c, min_safe_temp_c,
                    max_excursion_minutes, severe_breach_temp_c,
                    cutoff_hours_json, breached_trucks_json, heated_trucks_json,
                    policy_digest, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.policy_key,
                    1,
                    max_safe,
                    min_safe,
                    max_exc,
                    severe,
                    json.dumps(cutoffs, sort_keys=True),
                    json.dumps([]),
                    json.dumps({}),
                    digest,
                    now_iso,
                ),
            )

    def _row_to_snapshot(self, row: sqlite3.Row) -> ColdChainStateSnapshot:
        cutoffs = {str(k): float(v) for k, v in json.loads(row["cutoff_hours_json"]).items()}
        breached = tuple(sorted(set(str(t) for t in json.loads(row["breached_trucks_json"]))))
        heat_raw = json.loads(row["heated_trucks_json"]) if row["heated_trucks_json"] else {}
        heat = {
            str(k): float(v)
            for k, v in sorted(heat_raw.items())
            if float(v) > 0.0
        }
        return ColdChainStateSnapshot(
            policy_key=str(row["policy_key"]),
            version=int(row["version"]),
            max_safe_temp_c=float(row["max_safe_temp_c"]),
            min_safe_temp_c=float(row["min_safe_temp_c"]),
            max_excursion_minutes=int(row["max_excursion_minutes"]),
            severe_breach_temp_c=float(row["severe_breach_temp_c"]),
            cutoff_hours_by_category=cutoffs,
            breached_trucks=breached,
            policy_digest=str(row["policy_digest"]),
            updated_at=str(row["updated_at"]),
            heat_penalty_hours_by_truck=heat,
        )

    def get_current_state(self) -> ColdChainStateSnapshot:
        """Read the latest committed cold-chain policy and breached truck list from WAL."""
        with self.store.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM coldchain_policy_state WHERE policy_key = ?",
                (self.policy_key,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Policy state not initialized for {self.policy_key}")
            return self._row_to_snapshot(row)

    def record_telemetry_event(
        self,
        event: TruckTelemetryEvent,
        *,
        expected_version: int | None = None,
    ) -> tuple[ThermalBreachAssessment, ColdChainStateSnapshot]:
        """Record a truck telemetry reading and atomically advance version on breach."""
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM coldchain_policy_state WHERE policy_key = ?",
                (self.policy_key,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Policy state missing for {self.policy_key}")
            current = self._row_to_snapshot(row)
            if expected_version is not None and current.version != expected_version:
                raise OptimisticLockConflictError(self.policy_key, expected_version, current.version)

            assessment = assess_truck_telemetry(
                event,
                max_safe_temp_c=current.max_safe_temp_c,
                min_safe_temp_c=current.min_safe_temp_c,
                max_excursion_minutes=current.max_excursion_minutes,
                severe_breach_temp_c=current.severe_breach_temp_c,
            )

            # Idempotent state transition: a retry of an already-committed breach
            # or heat report for the same truck never re-advances the version, and
            # repeated micro excursions keep the single worst reading (max), never
            # the sum, so same-truck reports are not double-counted.
            updated_breached = set(current.breached_trucks)
            updated_heat = dict(current.heat_penalty_hours_by_truck)
            truck_already_breached = event.truck_id in updated_breached
            state_changed = False
            if assessment.is_breach:
                if not truck_already_breached:
                    updated_breached.add(event.truck_id)
                    state_changed = True
            elif not truck_already_breached and assessment.heat_penalty_hours > 0.0:
                previous_penalty = float(updated_heat.get(event.truck_id, 0.0))
                if assessment.heat_penalty_hours > previous_penalty:
                    updated_heat[event.truck_id] = float(assessment.heat_penalty_hours)
                    state_changed = True

            next_version = current.version
            if state_changed:
                next_version = current.version + 1
                sorted_breached = tuple(sorted(updated_breached))
                sorted_heat = dict(sorted(updated_heat.items()))
                next_digest = compute_coldchain_digest(
                    policy_key=self.policy_key,
                    max_safe_temp_c=current.max_safe_temp_c,
                    min_safe_temp_c=current.min_safe_temp_c,
                    max_excursion_minutes=current.max_excursion_minutes,
                    severe_breach_temp_c=current.severe_breach_temp_c,
                    cutoff_hours_by_category=current.cutoff_hours_by_category,
                    breached_trucks=sorted_breached,
                    heat_penalty_hours_by_truck=sorted_heat,
                )
                now_iso = _utc_now_iso()
                cursor = conn.execute(
                    """
                    UPDATE coldchain_policy_state
                    SET version = ?, breached_trucks_json = ?, heated_trucks_json = ?,
                        policy_digest = ?, updated_at = ?
                    WHERE policy_key = ? AND version = ?
                    """,
                    (
                        next_version,
                        json.dumps(list(sorted_breached)),
                        json.dumps(sorted_heat),
                        next_digest,
                        now_iso,
                        self.policy_key,
                        current.version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise OptimisticLockConflictError(self.policy_key, current.version, current.version)
                next_snapshot = ColdChainStateSnapshot(
                    policy_key=current.policy_key,
                    version=next_version,
                    max_safe_temp_c=current.max_safe_temp_c,
                    min_safe_temp_c=current.min_safe_temp_c,
                    max_excursion_minutes=current.max_excursion_minutes,
                    severe_breach_temp_c=current.severe_breach_temp_c,
                    cutoff_hours_by_category=current.cutoff_hours_by_category,
                    breached_trucks=sorted_breached,
                    policy_digest=next_digest,
                    updated_at=now_iso,
                    heat_penalty_hours_by_truck=sorted_heat,
                )
            else:
                next_snapshot = current

            conn.execute(
                """
                INSERT INTO truck_thermal_events (
                    policy_key, truck_id, route_code, measured_temp_c,
                    excursion_minutes, is_breach, severity, recorded_at, policy_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.policy_key,
                    event.truck_id,
                    event.route_code,
                    assessment.measured_temp_c,
                    assessment.excursion_minutes,
                    1 if assessment.is_breach else 0,
                    assessment.severity,
                    event.recorded_at,
                    next_version,
                ),
            )
            return assessment, next_snapshot

    def ingest_telemetry_batch(
        self,
        events: Sequence[TruckTelemetryEvent],
    ) -> tuple[tuple[ThermalBreachAssessment, ...], ColdChainStateSnapshot]:
        """Ingest a sequence of cold-truck telemetry events and return final committed state."""
        assessments: list[ThermalBreachAssessment] = []
        snapshot = self.get_current_state()
        for event in events:
            assessment, snapshot = self.record_telemetry_event(event)
            assessments.append(assessment)
        return tuple(assessments), snapshot

    def update_policy_optimistic(self, request: PolicyUpdateRequest) -> ColdChainStateSnapshot:
        """Update cold-chain thresholds or cutoff hours using strict optimistic locking."""
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM coldchain_policy_state WHERE policy_key = ?",
                (self.policy_key,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Policy state missing for {self.policy_key}")
            current = self._row_to_snapshot(row)
            if current.version != request.expected_version:
                raise OptimisticLockConflictError(
                    self.policy_key,
                    request.expected_version,
                    current.version,
                )

            max_safe = (
                float(request.max_safe_temp_c)
                if request.max_safe_temp_c is not None
                else current.max_safe_temp_c
            )
            min_safe = (
                float(request.min_safe_temp_c)
                if request.min_safe_temp_c is not None
                else current.min_safe_temp_c
            )
            if min_safe >= max_safe:
                raise ValueError("min_safe_temp_c must be strictly lower than max_safe_temp_c")
            max_exc = (
                int(request.max_excursion_minutes)
                if request.max_excursion_minutes is not None
                else current.max_excursion_minutes
            )
            severe = (
                float(request.severe_breach_temp_c)
                if request.severe_breach_temp_c is not None
                else current.severe_breach_temp_c
            )
            next_cutoffs = dict(current.cutoff_hours_by_category)
            for cat, hrs in request.cutoff_hours_overrides.items():
                if float(hrs) < 0.0:
                    raise ValueError(f"Cutoff hours must be non-negative for {cat}")
                next_cutoffs[str(cat)] = float(hrs)

            remaining_breached = tuple(
                sorted(set(current.breached_trucks) - set(request.cleared_trucks))
            )
            cleared_set = set(request.cleared_trucks)
            remaining_heat = {
                truck: hours
                for truck, hours in current.heat_penalty_hours_by_truck.items()
                if truck not in cleared_set
            }
            next_version = current.version + 1
            next_digest = compute_coldchain_digest(
                policy_key=self.policy_key,
                max_safe_temp_c=max_safe,
                min_safe_temp_c=min_safe,
                max_excursion_minutes=max_exc,
                severe_breach_temp_c=severe,
                cutoff_hours_by_category=next_cutoffs,
                breached_trucks=remaining_breached,
                heat_penalty_hours_by_truck=remaining_heat,
            )
            now_iso = _utc_now_iso()
            cursor = conn.execute(
                """
                UPDATE coldchain_policy_state
                SET version = ?, max_safe_temp_c = ?, min_safe_temp_c = ?,
                    max_excursion_minutes = ?, severe_breach_temp_c = ?,
                    cutoff_hours_json = ?, breached_trucks_json = ?,
                    heated_trucks_json = ?, policy_digest = ?, updated_at = ?
                WHERE policy_key = ? AND version = ?
                """,
                (
                    next_version,
                    max_safe,
                    min_safe,
                    max_exc,
                    severe,
                    json.dumps(next_cutoffs, sort_keys=True),
                    json.dumps(list(remaining_breached)),
                    json.dumps(remaining_heat, sort_keys=True),
                    next_digest,
                    now_iso,
                    self.policy_key,
                    request.expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockConflictError(
                    self.policy_key,
                    request.expected_version,
                    current.version,
                )
            return ColdChainStateSnapshot(
                policy_key=self.policy_key,
                version=next_version,
                max_safe_temp_c=max_safe,
                min_safe_temp_c=min_safe,
                max_excursion_minutes=max_exc,
                severe_breach_temp_c=severe,
                cutoff_hours_by_category=next_cutoffs,
                breached_trucks=remaining_breached,
                policy_digest=next_digest,
                updated_at=now_iso,
                heat_penalty_hours_by_truck=dict(sorted(remaining_heat.items())),
            )

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        """Query recent cold-truck telemetry alerts stored in SQLite WAL."""
        with self.store.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT event_id, truck_id, route_code, measured_temp_c,
                       excursion_minutes, is_breach, severity, recorded_at, policy_version
                FROM truck_thermal_events
                WHERE policy_key = ?
                ORDER BY event_id DESC
                LIMIT ?
                """,
                (self.policy_key, max(1, int(limit))),
            ).fetchall()
            return [dict(row) for row in rows]
