"""Service facade for M2 flavor and probiotic culture collaborative graph recall."""

from __future__ import annotations

from cold_dairy_recall.flavor_graph_recall.contracts import (
    FlavorGraphConfig,
    FlavorGraphRecallRequest,
    FlavorGraphRecallResult,
    FlavorRecallCandidate,
    WelfordStats,
)
from cold_dairy_recall.flavor_graph_recall.culture_graph import (
    DairyCultureGraph,
    standardize_welford_scores,
)


class FlavorGraphRecallService:
    """Executes flavor/culture graph propagation and Welford zero-variance guarded scaling."""

    def __init__(self, default_config: FlavorGraphConfig | None = None) -> None:
        self.default_config = default_config or FlavorGraphConfig()
        self.default_config.validate()

    def recall(self, request: FlavorGraphRecallRequest) -> FlavorGraphRecallResult:
        """Retrieve and standardize candidate dairy SKUs from flavor/culture co-occurrence graph."""
        config = request.config or self.default_config
        config.validate()
        graph = DairyCultureGraph(request.edges, config=config)

        if not request.seed_flavors or request.top_k <= 0:
            return FlavorGraphRecallResult(
                active_seeds=(),
                candidates=(),
                stats=WelfordStats(
                    count=0,
                    mean=0.0,
                    variance=0.0,
                    std_dev=0.0,
                    zero_variance_guarded=True,
                ),
                dropped_invalid_edges=graph.dropped_invalid_edges,
            )

        active_seeds, sku_scores, sku_seeds = graph.propagate(request.seed_flavors)
        if not sku_scores:
            return FlavorGraphRecallResult(
                active_seeds=tuple(active_seeds),
                candidates=(),
                stats=WelfordStats(
                    count=0,
                    mean=0.0,
                    variance=0.0,
                    std_dev=0.0,
                    zero_variance_guarded=True,
                ),
                dropped_invalid_edges=graph.dropped_invalid_edges,
            )

        ordered_skus = sorted(sku_scores.items(), key=lambda item: (-item[1], item[0]))
        raw_values = [score for _, score in ordered_skus]
        z_scores, stats = standardize_welford_scores(
            raw_values,
            variance_epsilon=config.variance_epsilon,
        )

        top_items = list(zip(ordered_skus, z_scores))[: request.top_k]
        candidates = tuple(
            FlavorRecallCandidate(
                sku_id=sku_id,
                lot_id=request.sku_to_lot.get(sku_id, sku_id),
                rank=rank_idx,
                raw_affinity=raw_affinity,
                standardized_zscore=z_val,
                supporting_seeds=tuple(sorted(sku_seeds.get(sku_id, set()))),
            )
            for rank_idx, ((sku_id, raw_affinity), z_val) in enumerate(top_items, start=1)
        )
        return FlavorGraphRecallResult(
            active_seeds=tuple(active_seeds),
            candidates=candidates,
            stats=stats,
            dropped_invalid_edges=graph.dropped_invalid_edges,
        )
