"""Service facade for M1 dairy SKU BM25 retrieval."""

from __future__ import annotations

import math

from cold_dairy_recall.sku_bm25_retriever.bm25_scorer import (
    DairyBm25Index,
    normalize_scores_logsumexp,
    tokenize_dairy_text,
)
from cold_dairy_recall.sku_bm25_retriever.contracts import (
    Bm25Config,
    Bm25RecallCandidate,
    Bm25RecallRequest,
    Bm25RecallResult,
)


class SkuBm25RetrieverService:
    """Orchestrates tokenization, BM25 scoring, and numerically stable score normalization."""

    def __init__(self, default_config: Bm25Config | None = None) -> None:
        self.default_config = default_config or Bm25Config()
        self.default_config.validate()

    def retrieve(self, request: Bm25RecallRequest) -> Bm25RecallResult:
        """Run BM25 recall on chilled dairy documents and return normalized ranked hits."""
        config = request.config or self.default_config
        config.validate()
        query_tokens = tuple(dict.fromkeys(tokenize_dairy_text(request.query)))
        if not query_tokens or not request.documents or request.top_k <= 0:
            return Bm25RecallResult(
                query_tokens=query_tokens,
                candidates=(),
                sanitized_non_finite_count=0,
                max_raw_score=0.0,
                min_raw_score=0.0,
            )

        index = DairyBm25Index(request.documents, config=config)
        scored_rows = index.score_all(query_tokens)
        if not scored_rows:
            return Bm25RecallResult(
                query_tokens=query_tokens,
                candidates=(),
                sanitized_non_finite_count=0,
                max_raw_score=0.0,
                min_raw_score=0.0,
            )

        raw_scores = [row[1] for row in scored_rows]
        probs, sanitized_count = normalize_scores_logsumexp(
            raw_scores,
            temperature=config.temperature,
        )

        combined: list[tuple[int, float, float, tuple[str, ...]]] = []
        for (doc_idx, raw_score, matched_terms), prob in zip(scored_rows, probs):
            if not math.isfinite(raw_score):
                continue
            combined.append((doc_idx, raw_score, prob, matched_terms))

        combined.sort(
            key=lambda item: (-item[1], request.documents[item[0]].sku_id, request.documents[item[0]].lot_id)
        )
        sliced = combined[: request.top_k]

        if not sliced:
            return Bm25RecallResult(
                query_tokens=query_tokens,
                candidates=(),
                sanitized_non_finite_count=sanitized_count,
                max_raw_score=0.0,
                min_raw_score=0.0,
            )

        renorm_probs, _ = normalize_scores_logsumexp(
            [item[1] for item in sliced],
            temperature=config.temperature,
        )

        candidates = tuple(
            Bm25RecallCandidate(
                sku_id=request.documents[doc_idx].sku_id,
                lot_id=request.documents[doc_idx].lot_id,
                rank=rank_idx,
                raw_bm25_score=raw_score,
                normalized_prob=norm_prob,
                matched_terms=matched_terms,
            )
            for rank_idx, ((doc_idx, raw_score, _prob, matched_terms), norm_prob) in enumerate(
                zip(sliced, renorm_probs), start=1
            )
        )
        finite_raws = [item.raw_bm25_score for item in candidates]
        return Bm25RecallResult(
            query_tokens=query_tokens,
            candidates=candidates,
            sanitized_non_finite_count=sanitized_count,
            max_raw_score=max(finite_raws),
            min_raw_score=min(finite_raws),
        )
