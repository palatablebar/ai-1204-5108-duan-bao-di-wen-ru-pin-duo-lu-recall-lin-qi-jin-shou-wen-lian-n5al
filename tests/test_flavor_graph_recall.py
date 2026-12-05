"""Unit tests for M2 flavor_graph_recall including  Welford zero-variance guard."""

from __future__ import annotations

import math
import unittest

from cold_dairy_recall.flavor_graph_recall import (
    FlavorEdge,
    FlavorGraphConfig,
    FlavorGraphRecallRequest,
    FlavorGraphRecallService,
)
from cold_dairy_recall.flavor_graph_recall.culture_graph import (
    WelfordAccumulator,
    standardize_welford_scores,
)


class TestFlavorGraphRecall(unittest.TestCase):
    """Covers bipartite culture/flavor graph recall and  Welford variance safety."""

    def setUp(self) -> None:
        self.service = FlavorGraphRecallService()

    def test_one_hop_and_two_hop_culture_propagation(self) -> None:
        edges = (
            FlavorEdge("动物双歧杆菌", "SKU-Y1", 0.90),
            FlavorEdge("无蔗糖希腊酸奶", "SKU-Y1", 0.85),
            FlavorEdge("无蔗糖希腊酸奶", "SKU-Y2", 0.80),
            FlavorEdge("原味鲜乳", "SKU-M1", 0.95),
        )
        res = self.service.recall(
            FlavorGraphRecallRequest(
                seed_flavors=("动物双歧杆菌",),
                edges=edges,
                sku_to_lot={"SKU-Y1": "LOT-1", "SKU-Y2": "LOT-2"},
                top_k=5,
            )
        )
        sku_ids = [c.sku_id for c in res.candidates]
        self.assertEqual(sku_ids[0], "SKU-Y1")
        self.assertIn("SKU-Y2", sku_ids)
        self.assertNotIn("SKU-M1", sku_ids)

    def test_zero_variance_guard_prevents_divide_by_zero(self) -> None:
        """identical edge weights yield variance=0 and safe neutral z-score 0.0."""
        constant_edges = (
            FlavorEdge("零方差菌种", "SKU-1", 5.0),
            FlavorEdge("零方差菌种", "SKU-2", 5.0),
            FlavorEdge("零方差菌种", "SKU-3", 5.0),
        )
        res = self.service.recall(
            FlavorGraphRecallRequest(
                seed_flavors=("零方差菌种",),
                edges=constant_edges,
                top_k=5,
                config=FlavorGraphConfig(enable_two_hop=False),
            )
        )
        self.assertTrue(res.stats.zero_variance_guarded)
        self.assertEqual(res.stats.variance, 0.0)
        self.assertEqual(len(res.candidates), 3)
        for cand in res.candidates:
            self.assertTrue(math.isfinite(cand.standardized_zscore))
            self.assertEqual(cand.standardized_zscore, 0.0)

    def test_welford_avoids_catastrophic_cancellation_vs_naive(self) -> None:
        """Welford stays accurate at 1e9 offset where naive E[X^2]-E[X]^2 loses precision."""
        shifted = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0]
        # Naive textbook formula suffers severe floating-point cancellation at 1e9 scale
        naive_mean = sum(shifted) / len(shifted)
        naive_var = (sum(x * x for x in shifted) / len(shifted)) - (naive_mean * naive_mean)
        true_var = 2.0 / 3.0

        z_scores, stats = standardize_welford_scores(shifted)
        self.assertFalse(stats.zero_variance_guarded)
        self.assertAlmostEqual(stats.variance, true_var, places=9)
        self.assertGreater(abs(naive_var - true_var), 1e-2)
        self.assertAlmostEqual(z_scores[1], 0.0, places=9)
        self.assertAlmostEqual(z_scores[0], -z_scores[2], places=9)

    def test_single_candidate_triggers_zero_variance_guard(self) -> None:
        z_scores, stats = standardize_welford_scores([42.5])
        self.assertTrue(stats.zero_variance_guarded)
        self.assertEqual(z_scores, [0.0])

    def test_invalid_and_below_threshold_edges_are_dropped(self) -> None:
        edges = (
            FlavorEdge("原味鲜乳", "SKU-OK", 0.75),
            FlavorEdge("原味鲜乳", "SKU-TINY", 0.01),
            FlavorEdge("原味鲜乳", "SKU-NAN", float("nan")),
            FlavorEdge("", "SKU-EMPTY", 0.90),
        )
        res = self.service.recall(
            FlavorGraphRecallRequest(
                seed_flavors=("原味鲜乳",),
                edges=edges,
                top_k=5,
            )
        )
        self.assertEqual(res.dropped_invalid_edges, 3)
        self.assertEqual([c.sku_id for c in res.candidates], ["SKU-OK"])

    def test_unseen_seed_flavors_return_clean_empty_result(self) -> None:
        edges = (FlavorEdge("原味鲜乳", "SKU-1", 0.8),)
        res = self.service.recall(
            FlavorGraphRecallRequest(seed_flavors=("未知风味",), edges=edges, top_k=5)
        )
        self.assertEqual(res.candidates, ())
        self.assertEqual(res.active_seeds, ())
        self.assertTrue(res.stats.zero_variance_guarded)

    def test_welford_accumulator_ignores_non_finite_values(self) -> None:
        acc = WelfordAccumulator()
        acc.update_many([1.0, float("nan"), 3.0, float("inf"), 5.0])
        stats = acc.summarize()
        self.assertEqual(stats.count, 3)
        self.assertAlmostEqual(stats.mean, 3.0, places=9)
        self.assertAlmostEqual(stats.variance, 8.0 / 3.0, places=9)


if __name__ == "__main__":
    unittest.main()
