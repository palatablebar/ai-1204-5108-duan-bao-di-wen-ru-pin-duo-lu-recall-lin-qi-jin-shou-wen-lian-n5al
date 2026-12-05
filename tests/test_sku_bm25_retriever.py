"""Unit tests for M1 sku_bm25_retriever including  numerical stability."""

from __future__ import annotations

import math
import unittest

from cold_dairy_recall.sku_bm25_retriever import (
    Bm25Config,
    Bm25RecallRequest,
    DairySkuDocument,
    SkuBm25RetrieverService,
)
from cold_dairy_recall.sku_bm25_retriever.bm25_scorer import (
    log_sum_exp,
    normalize_scores_logsumexp,
    tokenize_dairy_text,
)


def _sample_docs() -> tuple[DairySkuDocument, ...]:
    return (
        DairySkuDocument(
            sku_id="SKU-A",
            lot_id="LOT-A1",
            title="娟姗高蛋白巴氏杀菌鲜奶 4.0g乳蛋白 250ml",
            category="pasteurized_milk",
            protein_g_per_100ml=4.0,
            volume_ml=250,
            flavors=("原味鲜乳",),
            cultures=("巴氏杀菌原生乳",),
        ),
        DairySkuDocument(
            sku_id="SKU-B",
            lot_id="LOT-B1",
            title="零蔗糖希腊低温酸奶 4.2g乳蛋白 150g",
            category="chilled_yogurt",
            protein_g_per_100ml=4.2,
            volume_ml=150,
            flavors=("无蔗糖希腊酸奶",),
            cultures=("保加利亚乳杆菌", "动物双歧杆菌"),
        ),
        DairySkuDocument(
            sku_id="SKU-C",
            lot_id="LOT-C1",
            title="燕麦风味发酵乳饮 3.2g乳蛋白 250ml",
            category="fermented_drink",
            protein_g_per_100ml=3.2,
            volume_ml=250,
            flavors=("烘焙燕麦",),
            cultures=("嗜热链球菌",),
        ),
    )


class TestSkuBm25Retriever(unittest.TestCase):
    """Covers BM25 dairy tokenization, ranking, and  extreme score stability."""

    def setUp(self) -> None:
        self.service = SkuBm25RetrieverService()

    def test_mixed_cjk_and_spec_tokenization(self) -> None:
        tokens = tokenize_dairy_text("高蛋白 巴氏鲜奶 4.0g 250ml")
        self.assertIn("4.0g", tokens)
        self.assertIn("250ml", tokens)
        self.assertIn("高蛋白", tokens)
        self.assertIn("巴氏", tokens)
        self.assertIn("鲜奶", tokens)

    def test_bm25_ranks_matching_high_protein_milk_first(self) -> None:
        result = self.service.retrieve(
            Bm25RecallRequest(
                query="高蛋白 巴氏杀菌鲜奶 4.0g 250ml",
                documents=_sample_docs(),
                top_k=3,
            )
        )
        self.assertGreaterEqual(len(result.candidates), 2)
        self.assertEqual(result.candidates[0].sku_id, "SKU-A")
        self.assertAlmostEqual(
            sum(c.normalized_prob for c in result.candidates),
            1.0,
            places=6,
        )

    def test_extreme_positive_and_negative_scores_stability(self) -> None:
        """shifted Log-Sum-Exp prevents exp overflow at +1000 and 0/0 underflow at -1000."""
        extreme_pos = [1000.0, 999.0, 995.0]
        with self.assertRaises(OverflowError):
            _ = [math.exp(x) for x in extreme_pos]

        pos_probs, pos_sanitized = normalize_scores_logsumexp(extreme_pos, temperature=1.0)
        self.assertEqual(pos_sanitized, 0)
        self.assertTrue(all(math.isfinite(p) and p >= 0.0 for p in pos_probs))
        self.assertAlmostEqual(sum(pos_probs), 1.0, places=9)
        self.assertGreater(pos_probs[0], pos_probs[1])

        extreme_neg = [-1000.0, -1001.5, -1005.0]
        self.assertEqual(sum(math.exp(x) for x in extreme_neg), 0.0)
        neg_probs, neg_sanitized = normalize_scores_logsumexp(extreme_neg, temperature=1.0)
        self.assertEqual(neg_sanitized, 0)
        self.assertTrue(all(math.isfinite(p) and p >= 0.0 for p in neg_probs))
        self.assertAlmostEqual(sum(neg_probs), 1.0, places=9)
        self.assertGreater(neg_probs[0], neg_probs[1])

    def test_sanitizes_nan_and_inf_scores(self) -> None:
        """NaN and Inf document boosts are sanitized rather than poisoning softmax."""
        dirty_docs = (
            DairySkuDocument(
                sku_id="SKU-NAN",
                lot_id="LOT-N1",
                title="高蛋白 巴氏鲜奶 4.0g",
                category="pasteurized_milk",
                protein_g_per_100ml=4.0,
                volume_ml=250,
                extra_boost=float("nan"),
            ),
            DairySkuDocument(
                sku_id="SKU-INF",
                lot_id="LOT-I1",
                title="高蛋白 巴氏鲜奶 4.0g",
                category="pasteurized_milk",
                protein_g_per_100ml=4.0,
                volume_ml=250,
                extra_boost=float("inf"),
            ),
            DairySkuDocument(
                sku_id="SKU-EXTREME-OK",
                lot_id="LOT-OK",
                title="高蛋白 巴氏鲜奶 4.0g",
                category="pasteurized_milk",
                protein_g_per_100ml=4.0,
                volume_ml=250,
                extra_boost=950.0,
            ),
        )
        res = self.service.retrieve(
            Bm25RecallRequest(query="高蛋白 巴氏鲜奶", documents=dirty_docs, top_k=5)
        )
        self.assertEqual(res.sanitized_non_finite_count, 2)
        self.assertEqual([c.sku_id for c in res.candidates], ["SKU-EXTREME-OK"])
        self.assertAlmostEqual(res.candidates[0].normalized_prob, 1.0, places=6)

    def test_log_sum_exp_precision_matches_reference(self) -> None:
        lse = log_sum_exp([1000.0, 1000.0])
        self.assertAlmostEqual(lse, 1000.0 + math.log(2.0), places=9)

    def test_empty_query_or_empty_corpus_returns_safe_empty(self) -> None:
        res_empty_q = self.service.retrieve(
            Bm25RecallRequest(query="   ", documents=_sample_docs(), top_k=5)
        )
        self.assertEqual(res_empty_q.candidates, ())
        res_empty_docs = self.service.retrieve(
            Bm25RecallRequest(query="巴氏鲜奶", documents=(), top_k=5)
        )
        self.assertEqual(res_empty_docs.candidates, ())

    def test_invalid_config_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Bm25Config(temperature=0.0).validate()
        with self.assertRaises(ValueError):
            Bm25Config(b=1.5).validate()


if __name__ == "__main__":
    unittest.main()
