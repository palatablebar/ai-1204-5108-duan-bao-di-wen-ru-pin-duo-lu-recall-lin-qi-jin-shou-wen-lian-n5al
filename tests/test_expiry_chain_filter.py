"""Unit tests for M4 expiry_chain_filter covering  and ."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from cold_dairy_recall.expiry_chain_filter import (
    DairyLotComplianceRecord,
    ExpiryChainFilterService,
    ExpiryFilterRequest,
)
from cold_dairy_recall.expiry_chain_filter.cutoff_gate import (
    is_within_half_open_window,
    resolve_rule_conflict,
)
from cold_dairy_recall.truck_temp_monitor import ColdChainStateSnapshot


def _state(
    breached: tuple[str, ...] = ("TRK-BAD-99",),
    heat: dict[str, float] | None = None,
) -> ColdChainStateSnapshot:
    return ColdChainStateSnapshot(
        policy_key="policy_m4",
        version=3,
        max_safe_temp_c=6.0,
        min_safe_temp_c=1.0,
        max_excursion_minutes=15,
        severe_breach_temp_c=8.0,
        cutoff_hours_by_category={
            "pasteurized_milk": 36.0,
            "chilled_yogurt": 48.0,
            "default": 36.0,
        },
        breached_trucks=breached,
        policy_digest="digest_m4_v3",
        updated_at="2026-12-04T08:00:00Z",
        heat_penalty_hours_by_truck=dict(heat or {}),
    )


class TestExpiryChainFilter(unittest.TestCase):
    """Covers half-open [start, end) redline boundary and rule priority conflicts."""

    def setUp(self) -> None:
        self.service = ExpiryChainFilterService()

    def test_exact_cutoff_boundary_is_blocked_half_open(self) -> None:
        """[produced_at, hard_cutoff_at) strictly blocks when remaining_hours == cutoff (36.0h)."""
        # Evaluation at 2026-12-04T08:00:00Z; milk cutoff is 36h -> hard_cutoff = 2026-12-04T08:00:00Z
        exact_boundary_lot = DairyLotComplianceRecord(
            sku_id="SKU-BOUNDARY",
            lot_id="LOT-EXACT-36H",
            category="pasteurized_milk",
            truck_id="TRK-OK-01",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-05T20:00:00Z",
            stock_units=10,
        )
        one_second_before_lot = DairyLotComplianceRecord(
            sku_id="SKU-SAFE-1S",
            lot_id="LOT-36H-PLUS-1S",
            category="pasteurized_milk",
            truck_id="TRK-OK-01",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-05T20:00:01Z",
            stock_units=10,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(exact_boundary_lot, one_second_before_lot),
                cold_chain_state=_state(),
            )
        )
        self.assertEqual([s.sku_id for s in res.surviving_lots], ["SKU-SAFE-1S"])
        self.assertEqual([b.sku_id for b in res.blocked_lots], ["SKU-BOUNDARY"])
        self.assertEqual(res.blocked_lots[0].primary_block_reason, "EXPIRY_REDLINE_EXPIRED")

    def test_adjacent_half_open_windows_never_double_count(self) -> None:
        """adjacent [t0, t1) and [t1, t2) partitions assign boundary t1 exclusively to second window."""
        t0 = datetime(2026, 12, 4, 8, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(is_within_half_open_window(t0, t0, t1))
        self.assertFalse(is_within_half_open_window(t1, t0, t1))
        self.assertTrue(is_within_half_open_window(t1, t1, t2))
        self.assertFalse(is_within_half_open_window(t2, t1, t2))

    def test_multi_rule_conflict_priority_is_order_independent(self) -> None:
        """simultaneous thermal breach + recall + expiry + seal fail resolves identically regardless of order."""
        multi_fail_lot = DairyLotComplianceRecord(
            sku_id="SKU-ALL-FAIL",
            lot_id="LOT-MULTI",
            category="pasteurized_milk",
            truck_id="TRK-BAD-99",
            produced_at="2026-11-30T08:00:00Z",
            expires_at="2026-12-04T12:00:00Z",
            recalled=True,
            seal_intact=False,
            stock_units=5,
        )
        forward_order = (
            "CHAIN_THERMAL_BREACH",
            "LOT_RECALL_HOLD",
            "EXPIRY_REDLINE_EXPIRED",
            "SEAL_INTEGRITY_FAIL",
        )
        reverse_order = tuple(reversed(forward_order))

        res_fwd = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(multi_fail_lot,),
                cold_chain_state=_state(),
                rule_eval_order=forward_order,
            )
        )
        res_rev = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(multi_fail_lot,),
                cold_chain_state=_state(),
                rule_eval_order=reverse_order,
            )
        )

        b_fwd = res_fwd.blocked_lots[0]
        b_rev = res_rev.blocked_lots[0]
        self.assertEqual(b_fwd.primary_block_reason, "CHAIN_THERMAL_BREACH")
        self.assertEqual(b_rev.primary_block_reason, "CHAIN_THERMAL_BREACH")
        self.assertEqual(b_fwd.triggered_rules, b_rev.triggered_rules)
        self.assertEqual(
            b_fwd.triggered_rules,
            (
                "CHAIN_THERMAL_BREACH",
                "LOT_RECALL_HOLD",
                "EXPIRY_REDLINE_EXPIRED",
                "SEAL_INTEGRITY_FAIL",
            ),
        )

    def test_recall_beats_expiry_and_seal_when_truck_is_healthy(self) -> None:
        """when truck is healthy, LOT_RECALL_HOLD (P1) dominates EXPIRY_REDLINE_EXPIRED (P2)."""
        primary, prio, ordered = resolve_rule_conflict(
            ["SEAL_INTEGRITY_FAIL", "EXPIRY_REDLINE_EXPIRED", "LOT_RECALL_HOLD"]
        )
        self.assertEqual(primary, "LOT_RECALL_HOLD")
        self.assertEqual(prio, 1)
        self.assertEqual(
            ordered,
            ("LOT_RECALL_HOLD", "EXPIRY_REDLINE_EXPIRED", "SEAL_INTEGRITY_FAIL"),
        )

    def test_future_production_lot_blocked(self) -> None:
        future_lot = DairyLotComplianceRecord(
            sku_id="SKU-FUTURE",
            lot_id="LOT-F1",
            category="pasteurized_milk",
            truck_id="TRK-OK-01",
            produced_at="2026-12-04T12:00:00Z",
            expires_at="2026-12-12T12:00:00Z",
            stock_units=8,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(future_lot,),
                cold_chain_state=_state(),
            )
        )
        self.assertEqual(len(res.surviving_lots), 0)
        self.assertEqual(res.blocked_lots[0].primary_block_reason, "FUTURE_PRODUCTION_LOT")

    def test_category_specific_yogurt_redline_is_enforced(self) -> None:
        # Yogurt requires 48h remaining; 40h remaining passes milk (36h) but fails yogurt (48h)
        yogurt_lot = DairyLotComplianceRecord(
            sku_id="SKU-YG-40H",
            lot_id="LOT-Y40",
            category="chilled_yogurt",
            truck_id="TRK-OK-01",
            produced_at="2026-11-26T00:00:00Z",
            expires_at="2026-12-06T00:00:00Z",
            stock_units=12,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(yogurt_lot,),
                cold_chain_state=_state(),
            )
        )
        self.assertEqual(len(res.surviving_lots), 0)
        self.assertEqual(res.blocked_lots[0].primary_block_reason, "EXPIRY_REDLINE_EXPIRED")

    def test_zero_stock_lot_blocked_with_lowest_priority_reason(self) -> None:
        zero_stock = DairyLotComplianceRecord(
            sku_id="SKU-OOS",
            lot_id="LOT-OOS",
            category="pasteurized_milk",
            truck_id="TRK-OK-01",
            produced_at="2026-12-03T08:00:00Z",
            expires_at="2026-12-10T08:00:00Z",
            stock_units=0,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(zero_stock,),
                cold_chain_state=_state(),
            )
        )
        self.assertEqual(res.blocked_lots[0].primary_block_reason, "ZERO_STOCK_UNAVAILABLE")

    def test_heat_exposure_reduction_drops_lot_below_category_redline(self) -> None:
        """heated-but-unbreached lot keeps original expiry anchor but is judged on reduced life."""
        # Remaining 37.0h at eval; milk redline is 36h -> survives without heat.
        heated_lot = DairyLotComplianceRecord(
            sku_id="SKU-HEAT-37H",
            lot_id="LOT-HEAT-37H",
            category="pasteurized_milk",
            truck_id="TRK-WARM-7",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-05T21:00:00Z",
            stock_units=10,
        )
        res_no_heat = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(heated_lot,),
                cold_chain_state=_state(),
            )
        )
        self.assertEqual([s.sku_id for s in res_no_heat.surviving_lots], ["SKU-HEAT-37H"])

        # 2h heat reduction -> effective 35.0h < 36h redline -> exits the restock order.
        res_heat = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(heated_lot,),
                cold_chain_state=_state(heat={"TRK-WARM-7": 2.0}),
            )
        )
        self.assertEqual(len(res_heat.surviving_lots), 0)
        blocked = res_heat.blocked_lots[0]
        self.assertEqual(blocked.primary_block_reason, "EXPIRY_REDLINE_EXPIRED")
        self.assertAlmostEqual(blocked.heat_penalty_hours, 2.0)
        self.assertAlmostEqual(blocked.effective_remaining_hours, 35.0)
        # Gate still anchors on the ORIGINAL expiry date: cutoff instant is unchanged.
        self.assertEqual(blocked.hard_cutoff_at, "2026-12-04T09:00:00Z")
        self.assertIn("heat", blocked.detail)

    def test_heat_exposed_lot_above_redline_survives_with_reduced_effective_hours(self) -> None:
        """heat reduction is reported on survivors without blocking when redline is not crossed."""
        lot = DairyLotComplianceRecord(
            sku_id="SKU-HEAT-OK",
            lot_id="LOT-HEAT-OK",
            category="pasteurized_milk",
            truck_id="TRK-WARM-8",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-06T00:00:00Z",
            stock_units=6,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(lot,),
                cold_chain_state=_state(heat={"TRK-WARM-8": 1.5}),
            )
        )
        self.assertEqual(len(res.blocked_lots), 0)
        survivor = res.surviving_lots[0]
        self.assertAlmostEqual(survivor.remaining_hours, 40.0)
        self.assertAlmostEqual(survivor.heat_penalty_hours, 1.5)
        self.assertAlmostEqual(survivor.effective_remaining_hours, 38.5)

    def test_heat_reduction_only_applies_to_the_heated_truck_lots(self) -> None:
        """only lots carried by the heated truck are reduced; other trucks are untouched."""
        heated = DairyLotComplianceRecord(
            sku_id="SKU-ON-WARM",
            lot_id="LOT-ON-WARM",
            category="pasteurized_milk",
            truck_id="TRK-WARM-9",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-05T21:00:00Z",
            stock_units=4,
        )
        healthy = DairyLotComplianceRecord(
            sku_id="SKU-ON-COOL",
            lot_id="LOT-ON-COOL",
            category="pasteurized_milk",
            truck_id="TRK-OK-01",
            produced_at="2026-12-01T08:00:00Z",
            expires_at="2026-12-05T21:00:00Z",
            stock_units=4,
        )
        res = self.service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time="2026-12-04T08:00:00Z",
                lots=(heated, healthy),
                cold_chain_state=_state(heat={"TRK-WARM-9": 2.0}),
            )
        )
        self.assertEqual([s.sku_id for s in res.surviving_lots], ["SKU-ON-COOL"])
        self.assertEqual([b.sku_id for b in res.blocked_lots], ["SKU-ON-WARM"])


if __name__ == "__main__":
    unittest.main()
