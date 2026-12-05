"""Unit tests for M3 dairy_rrf_calibrator covering , , and ."""

from __future__ import annotations

import unittest

from cold_dairy_recall.dairy_rrf_calibrator import (
    DairyRrfCalibratorService,
    RrfCalibratorConfig,
    RrfFusionRequest,
)
from cold_dairy_recall.flavor_graph_recall import FlavorRecallCandidate
from cold_dairy_recall.sku_bm25_retriever import Bm25RecallCandidate
from cold_dairy_recall.truck_temp_monitor import ColdChainStateSnapshot


def _make_state(version: int = 1, digest: str = "digest_v1", trucks: tuple[str, ...] = ()) -> ColdChainStateSnapshot:
    return ColdChainStateSnapshot(
        policy_key="test_policy",
        version=version,
        max_safe_temp_c=6.0,
        min_safe_temp_c=1.0,
        max_excursion_minutes=15,
        severe_breach_temp_c=8.0,
        cutoff_hours_by_category={"pasteurized_milk": 36.0, "default": 36.0},
        breached_trucks=trucks,
        policy_digest=digest,
        updated_at="2026-12-04T08:00:00Z",
    )


class TestDairyRrfCalibrator(unittest.TestCase):
    """Covers scale-invariant RRF fusion, empty safety, and digest cache invalidation."""

    def setUp(self) -> None:
        self.service = DairyRrfCalibratorService()

    def test_strict_scale_and_shift_invariance_vs_naive_linear_sum(self) -> None:
        """scaling BM25 by 1000x + 500 preserves RRF ranking, unlike naive linear sum."""
        bm25_base = (
            Bm25RecallCandidate("SKU-1", "LOT-1", 1, 2.0, 0.55, ("鲜奶",)),
            Bm25RecallCandidate("SKU-2", "LOT-2", 2, 1.5, 0.45, ("鲜奶",)),
        )
        graph_base = (
            FlavorRecallCandidate("SKU-2", "LOT-2", 1, 10.0, 1.0, ("希腊酸奶",)),
            FlavorRecallCandidate("SKU-1", "LOT-1", 2, 0.2, -1.0, ("希腊酸奶",)),
        )

        # Anti-naive check: naive linear blend 0.55*bm25 + 0.45*graph flips order under 1000x BM25 scaling
        naive_base_s1 = 0.55 * 2.0 + 0.45 * 0.2
        naive_base_s2 = 0.55 * 1.5 + 0.45 * 10.0
        self.assertGreater(naive_base_s2, naive_base_s1)
        naive_scaled_s1 = 0.55 * (2.0 * 1000.0 + 500.0) + 0.45 * 0.2
        naive_scaled_s2 = 0.55 * (1.5 * 1000.0 + 500.0) + 0.45 * 10.0
        self.assertGreater(naive_scaled_s1, naive_scaled_s2)

        state = _make_state()
        res_base = self.service.fuse(
            RrfFusionRequest("q1", bm25_base, graph_base, state, top_k=5)
        )
        bm25_scaled = tuple(
            Bm25RecallCandidate(
                c.sku_id,
                c.lot_id,
                c.rank,
                c.raw_bm25_score * 1000.0 + 500.0,
                c.normalized_prob,
                c.matched_terms,
            )
            for c in bm25_base
        )
        res_scaled = self.service.fuse(
            RrfFusionRequest("q1_scaled", bm25_scaled, graph_base, state, top_k=5)
        )

        self.assertEqual(
            [c.sku_id for c in res_base.candidates],
            [c.sku_id for c in res_scaled.candidates],
        )
        for c1, c2 in zip(res_base.candidates, res_scaled.candidates):
            self.assertAlmostEqual(c1.fused_score, c2.fused_score, places=12)

    def test_all_channels_empty_returns_degraded_without_error(self) -> None:
        """completely empty multi-channel recall returns degraded=True safely."""
        res = self.service.fuse(
            RrfFusionRequest("empty_q", (), (), _make_state(), top_k=5)
        )
        self.assertTrue(res.degraded)
        self.assertEqual(res.degraded_reason, "ALL_CHANNELS_EMPTY")
        self.assertEqual(res.candidates, ())
        self.assertEqual(res.active_channels, ())

    def test_partial_channel_empty_preserves_surviving_channel(self) -> None:
        """when flavor_graph is empty, BM25 hits survive with explicit partial degradation."""
        bm25 = (
            Bm25RecallCandidate("SKU-A", "LOT-A", 1, 3.2, 0.7, ("鲜奶",)),
            Bm25RecallCandidate("SKU-B", "LOT-B", 2, 1.1, 0.3, ("鲜奶",)),
        )
        res = self.service.fuse(
            RrfFusionRequest("partial_q", bm25, (), _make_state(), top_k=5)
        )
        self.assertTrue(res.degraded)
        self.assertEqual(res.degraded_reason, "PARTIAL_CHANNEL_EMPTY:flavor_graph")
        self.assertEqual([c.sku_id for c in res.candidates], ["SKU-A", "SKU-B"])
        self.assertEqual(res.active_channels, ("bm25",))

    def test_all_non_finite_scores_return_degraded_safely(self) -> None:
        """NaN/Inf scores in all channels are dropped cleanly without crash."""
        dirty_bm25 = (Bm25RecallCandidate("SKU-BAD", "LOT-B", 1, float("nan"), 0.0, ()),)
        dirty_graph = (FlavorRecallCandidate("SKU-BAD2", "LOT-B2", 1, float("inf"), 0.0, ()),)
        res = self.service.fuse(
            RrfFusionRequest("dirty_q", dirty_bm25, dirty_graph, _make_state(), top_k=5)
        )
        self.assertTrue(res.degraded)
        self.assertEqual(res.degraded_reason, "ALL_SCORES_NON_FINITE")
        self.assertEqual(res.dropped_non_finite, 2)
        self.assertEqual(res.candidates, ())

    def test_policy_digest_change_invalidates_cached_fused_pool(self) -> None:
        """M6 policy_digest drift automatically clears M3 cached candidate pools."""
        bm25 = (Bm25RecallCandidate("SKU-1", "LOT-1", 1, 4.0, 1.0, ("高蛋白",)),)
        graph = (FlavorRecallCandidate("SKU-1", "LOT-1", 1, 0.9, 0.0, ("原味",)),)

        state_v1 = _make_state(version=1, digest="sha256_v1")
        r1 = self.service.fuse(RrfFusionRequest("same_q", bm25, graph, state_v1, top_k=5))
        r2 = self.service.fuse(RrfFusionRequest("same_q", bm25, graph, state_v1, top_k=5))
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertEqual(self.service.cache_invalidations, 0)

        state_v2 = _make_state(version=2, digest="sha256_v2", trucks=("TRK-SH-09",))
        r3 = self.service.fuse(RrfFusionRequest("same_q", bm25, graph, state_v2, top_k=5))
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.policy_version, 2)
        self.assertEqual(r3.policy_digest, "sha256_v2")
        self.assertEqual(self.service.cache_invalidations, 1)

    def test_dual_channel_consensus_outranks_single_channel_hit(self) -> None:
        bm25 = (
            Bm25RecallCandidate("SKU-SOLO", "LOT-S", 1, 5.0, 0.6, ("鲜奶",)),
            Bm25RecallCandidate("SKU-BOTH", "LOT-B", 2, 4.5, 0.4, ("鲜奶",)),
        )
        graph = (
            FlavorRecallCandidate("SKU-BOTH", "LOT-B", 1, 0.95, 1.0, ("原味",)),
            FlavorRecallCandidate("SKU-GONLY", "LOT-G", 2, 0.40, -1.0, ("原味",)),
        )
        res = self.service.fuse(
            RrfFusionRequest("consensus_q", bm25, graph, _make_state(), top_k=5)
        )
        self.assertFalse(res.degraded)
        self.assertEqual(res.candidates[0].sku_id, "SKU-BOTH")
        self.assertEqual(res.candidates[0].contributing_channels, ("bm25", "flavor_graph"))

    def test_invalid_calibrator_config_raises(self) -> None:
        with self.assertRaises(ValueError):
            RrfCalibratorConfig(k_constant=0.0).validate()
        with self.assertRaises(ValueError):
            RrfCalibratorConfig(bm25_weight=0.0, graph_weight=0.0).validate()


if __name__ == "__main__":
    unittest.main()
