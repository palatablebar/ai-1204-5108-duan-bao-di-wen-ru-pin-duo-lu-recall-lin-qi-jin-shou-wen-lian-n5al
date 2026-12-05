"""Unit tests for M6 truck_temp_monitor covering  and ."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cold_dairy_recall.core import DairyWalStore
from cold_dairy_recall.truck_temp_monitor import (
    OptimisticLockConflictError,
    PolicyUpdateRequest,
    TruckTelemetryEvent,
    TruckTempMonitorService,
)
from cold_dairy_recall.truck_temp_monitor.thermal_guard import compute_coldchain_digest


class TestTruckTempMonitor(unittest.TestCase):
    """Covers SQLite WAL mode, optimistic locking, and canonical digest drift."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cold_dairy_m6_")
        self.db_path = Path(self._tmp.name) / "state.db"
        self.store = DairyWalStore(self.db_path)
        self.service = TruckTempMonitorService(store=self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sqlite_wal_journal_mode_is_active(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        state = self.service.get_current_state()
        self.assertEqual(state.version, 1)
        self.assertEqual(state.breached_trucks, ())

    def test_optimistic_lock_rejects_stale_version_on_policy_update(self) -> None:
        """concurrent/stale expected_version raises OptimisticLockConflictError without overwrite."""
        v1 = self.service.get_current_state()
        v2 = self.service.update_policy_optimistic(
            PolicyUpdateRequest(
                expected_version=v1.version,
                cutoff_hours_overrides={"pasteurized_milk": 42.0},
            )
        )
        self.assertEqual(v2.version, 2)
        self.assertEqual(v2.min_remaining_hours_for("pasteurized_milk"), 42.0)

        with self.assertRaises(OptimisticLockConflictError) as ctx:
            self.service.update_policy_optimistic(
                PolicyUpdateRequest(
                    expected_version=v1.version,
                    cutoff_hours_overrides={"pasteurized_milk": 12.0},
                )
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        # Ensure committed value remained 42.0
        latest = self.service.get_current_state()
        self.assertEqual(latest.min_remaining_hours_for("pasteurized_milk"), 42.0)

    def test_optimistic_lock_enforced_on_telemetry_breach_reporting(self) -> None:
        """reporting a thermal breach with stale expected_version fails cleanly."""
        event = TruckTelemetryEvent(
            truck_id="TRK-SH-09",
            route_code="R-09",
            measured_temp_c=9.8,
            excursion_minutes=30,
            recorded_at="2026-12-04T07:30:00Z",
        )
        assessment, state_v2 = self.service.record_telemetry_event(event, expected_version=1)
        self.assertTrue(assessment.is_breach)
        self.assertEqual(state_v2.version, 2)
        self.assertIn("TRK-SH-09", state_v2.breached_trucks)

        with self.assertRaises(OptimisticLockConflictError):
            self.service.record_telemetry_event(
                TruckTelemetryEvent("TRK-SH-10", "R-10", 10.2, 25, "2026-12-04T07:40:00Z"),
                expected_version=1,
            )

    def test_canonical_digest_is_order_independent_and_sensitive_to_changes(self) -> None:
        """policy digest ignores dict/list order but changes immediately on breach or cutoff shift."""
        d_a = compute_coldchain_digest(
            policy_key="p",
            max_safe_temp_c=6.0,
            min_safe_temp_c=1.0,
            max_excursion_minutes=15,
            severe_breach_temp_c=8.0,
            cutoff_hours_by_category={"chilled_yogurt": 48.0, "pasteurized_milk": 36.0},
            breached_trucks=["TRK-B", "TRK-A"],
        )
        d_b = compute_coldchain_digest(
            policy_key="p",
            max_safe_temp_c=6.0,
            min_safe_temp_c=1.0,
            max_excursion_minutes=15,
            severe_breach_temp_c=8.0,
            cutoff_hours_by_category={"pasteurized_milk": 36.0, "chilled_yogurt": 48.0},
            breached_trucks=["TRK-A", "TRK-B", "TRK-A"],
        )
        self.assertEqual(d_a, d_b)

        d_c = compute_coldchain_digest(
            policy_key="p",
            max_safe_temp_c=6.0,
            min_safe_temp_c=1.0,
            max_excursion_minutes=15,
            severe_breach_temp_c=8.0,
            cutoff_hours_by_category={"pasteurized_milk": 40.0, "chilled_yogurt": 48.0},
            breached_trucks=["TRK-A", "TRK-B"],
        )
        self.assertNotEqual(d_a, d_c)

    def test_thermal_breach_mutates_committed_policy_digest(self) -> None:
        """committing a broken-chain truck event updates version and SHA-256 digest in WAL."""
        before = self.service.get_current_state()
        _, after = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-BREACH-1", "R-1", 8.9, 20, "2026-12-04T07:00:00Z")
        )
        self.assertEqual(after.version, before.version + 1)
        self.assertNotEqual(after.policy_digest, before.policy_digest)

    def test_transient_minor_temp_rise_records_heat_penalty_without_breach(self) -> None:
        """sub-breach micro excursion stays non-breach but commits a heat shelf-life reduction."""
        before = self.service.get_current_state()
        assessment, after = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-WARN-1", "R-W", 6.5, 5, "2026-12-04T07:15:00Z")
        )
        self.assertFalse(assessment.is_breach)
        self.assertEqual(assessment.severity, "TRANSIENT_WARN")
        self.assertAlmostEqual(assessment.heat_penalty_hours, 5.0 / 60.0)
        # Heat reduction is committed as a new version snapshot so downstream
        # fusion caches invalidate and the filter recomputes remaining shelf life.
        self.assertEqual(after.version, before.version + 1)
        self.assertNotEqual(after.policy_digest, before.policy_digest)
        self.assertEqual(after.breached_trucks, ())
        self.assertAlmostEqual(after.heat_penalty_hours_for("TRK-WARN-1"), 5.0 / 60.0)

    def test_same_truck_retry_report_never_double_counts(self) -> None:
        """re-reporting the identical micro excursion keeps version and penalty unchanged."""
        event = TruckTelemetryEvent("TRK-WARN-2", "R-W2", 6.5, 6, "2026-12-04T07:15:00Z")
        _, first = self.service.record_telemetry_event(event)
        self.assertEqual(first.version, 2)
        retry_assessment, second = self.service.record_telemetry_event(event)
        self.assertFalse(retry_assessment.is_breach)
        self.assertEqual(second.version, 2)
        self.assertEqual(second.policy_digest, first.policy_digest)
        self.assertAlmostEqual(second.heat_penalty_hours_for("TRK-WARN-2"), 6.0 / 60.0)

    def test_same_truck_micro_excursions_take_max_not_sum(self) -> None:
        """multiple slight over-temp readings on one truck never accumulate; worst single wins."""
        self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-WARN-3", "R-W3", 6.5, 4, "2026-12-04T07:00:00Z")
        )
        _, after_larger = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-WARN-3", "R-W3", 6.9, 10, "2026-12-04T07:20:00Z")
        )
        # 4 min then 10 min must NOT accumulate to 14 min; the max single reading stands.
        self.assertAlmostEqual(after_larger.heat_penalty_hours_for("TRK-WARN-3"), 10.0 / 60.0)
        self.assertEqual(after_larger.version, 3)
        # A smaller later reading does not lower or re-accumulate the penalty.
        _, after_smaller = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-WARN-3", "R-W3", 6.4, 3, "2026-12-04T07:40:00Z")
        )
        self.assertEqual(after_smaller.version, 3)
        self.assertAlmostEqual(after_smaller.heat_penalty_hours_for("TRK-WARN-3"), 10.0 / 60.0)

    def test_repeat_breach_report_on_same_truck_is_idempotent(self) -> None:
        """a breached truck reported again stays breached without re-advancing the version."""
        _, after_first = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-B-1", "R-1", 9.1, 20, "2026-12-04T07:00:00Z")
        )
        self.assertEqual(after_first.version, 2)
        self.assertIn("TRK-B-1", after_first.breached_trucks)

        retry_assessment, after_retry = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-B-1", "R-1", 9.4, 25, "2026-12-04T07:05:00Z")
        )
        self.assertTrue(retry_assessment.is_breach)
        self.assertEqual(after_retry.version, 2)
        self.assertEqual(after_retry.policy_digest, after_first.policy_digest)
        self.assertEqual(after_retry.breached_trucks, ("TRK-B-1",))

        # A different truck breaching still escalates the chain-break version.
        _, after_other = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-B-2", "R-2", 8.7, 18, "2026-12-04T07:10:00Z")
        )
        self.assertEqual(after_other.version, 3)
        self.assertEqual(after_other.breached_trucks, ("TRK-B-1", "TRK-B-2"))

    def test_heat_penalty_feeds_order_independent_policy_digest(self) -> None:
        """policy digest changes when heat reductions appear, independent of dict order."""
        base = dict(
            policy_key="p",
            max_safe_temp_c=6.0,
            min_safe_temp_c=1.0,
            max_excursion_minutes=15,
            severe_breach_temp_c=8.0,
            cutoff_hours_by_category={"pasteurized_milk": 36.0},
            breached_trucks=(),
        )
        d_no_heat = compute_coldchain_digest(**base)
        d_heat = compute_coldchain_digest(
            **base, heat_penalty_hours_by_truck={"TRK-B": 0.25, "TRK-A": 0.1}
        )
        d_heat_reordered = compute_coldchain_digest(
            **base, heat_penalty_hours_by_truck={"TRK-A": 0.1, "TRK-B": 0.25}
        )
        self.assertNotEqual(d_no_heat, d_heat)
        self.assertEqual(d_heat, d_heat_reordered)

    def test_cleared_trucks_also_clear_heat_penalty(self) -> None:
        """operator clear of a truck removes both its breach flag and heat reduction."""
        self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-CLR-1", "R-C", 6.8, 9, "2026-12-04T07:00:00Z")
        )
        v2 = self.service.get_current_state()
        self.assertAlmostEqual(v2.heat_penalty_hours_for("TRK-CLR-1"), 9.0 / 60.0)

        v3 = self.service.update_policy_optimistic(
            PolicyUpdateRequest(expected_version=v2.version, cleared_trucks=("TRK-CLR-1",))
        )
        self.assertEqual(v3.version, 3)
        self.assertEqual(v3.heat_penalty_hours_for("TRK-CLR-1"), 0.0)
        self.assertEqual(v3.heat_penalty_hours_by_truck, {})

    def test_non_finite_sensor_reading_fails_closed_as_breach(self) -> None:
        assessment, after = self.service.record_telemetry_event(
            TruckTelemetryEvent("TRK-SENSOR-NAN", "R-ERR", float("nan"), 0, "2026-12-04T07:20:00Z")
        )
        self.assertTrue(assessment.is_breach)
        self.assertEqual(assessment.severity, "CRITICAL_SENSOR_INVALID")
        self.assertIn("TRK-SENSOR-NAN", after.breached_trucks)


if __name__ == "__main__":
    unittest.main()
