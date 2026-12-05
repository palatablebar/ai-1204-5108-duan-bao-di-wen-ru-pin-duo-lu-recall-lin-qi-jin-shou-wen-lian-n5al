"""Bipartite flavor/culture collaborative graph and Welford single-pass standardizer."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Sequence

from cold_dairy_recall.flavor_graph_recall.contracts import (
    FlavorEdge,
    FlavorGraphConfig,
    WelfordStats,
)


class WelfordAccumulator:
    """Numerically stable single-pass mean/variance estimator.

    Prevents catastrophic cancellation on large-offset streams and protects against
    zero-variance division errors during feature standardization.
    """

    def __init__(self, variance_epsilon: float = 1e-12) -> None:
        if variance_epsilon <= 0.0:
            raise ValueError("variance_epsilon must be positive")
        self.variance_epsilon = variance_epsilon
        self._count: int = 0
        self._mean: float = 0.0
        self._m2: float = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        self._count += 1
        delta = value - self._mean
        self._mean += delta / self._count
        delta2 = value - self._mean
        self._m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    def summarize(self) -> WelfordStats:
        if self._count == 0:
            return WelfordStats(
                count=0,
                mean=0.0,
                variance=0.0,
                std_dev=0.0,
                zero_variance_guarded=True,
            )
        variance = max(0.0, self._m2 / self._count)
        if variance <= self.variance_epsilon:
            return WelfordStats(
                count=self._count,
                mean=self._mean,
                variance=0.0,
                std_dev=0.0,
                zero_variance_guarded=True,
            )
        return WelfordStats(
            count=self._count,
            mean=self._mean,
            variance=variance,
            std_dev=math.sqrt(variance),
            zero_variance_guarded=False,
        )


def standardize_welford_scores(
    values: Sequence[float],
    variance_epsilon: float = 1e-12,
) -> tuple[list[float], WelfordStats]:
    """Standardize raw affinity scores via Welford variance with zero-variance guard."""
    accumulator = WelfordAccumulator(variance_epsilon=variance_epsilon)
    accumulator.update_many(values)
    stats = accumulator.summarize()
    if stats.count == 0 or stats.zero_variance_guarded or stats.std_dev <= 0.0:
        return [0.0 for _ in values], stats
    z_scores: list[float] = []
    for val in values:
        if not math.isfinite(val):
            z_scores.append(0.0)
        else:
            z_scores.append((val - stats.mean) / stats.std_dev)
    return z_scores, stats


class DairyCultureGraph:
    """Bipartite graph connecting flavor/probiotic culture descriptors to dairy SKUs."""

    def __init__(self, edges: Sequence[FlavorEdge], config: FlavorGraphConfig | None = None) -> None:
        self.config = config or FlavorGraphConfig()
        self.config.validate()
        self._flavor_to_skus: dict[str, dict[str, float]] = defaultdict(dict)
        self._sku_to_flavors: dict[str, dict[str, float]] = defaultdict(dict)
        self.dropped_invalid_edges: int = 0
        self._build_graph(edges)

    def _build_graph(self, edges: Sequence[FlavorEdge]) -> None:
        for edge in edges:
            src = edge.source.strip()
            dst = edge.target.strip()
            if not src or not dst or not math.isfinite(edge.weight):
                self.dropped_invalid_edges += 1
                continue
            if edge.weight < self.config.min_edge_weight:
                self.dropped_invalid_edges += 1
                continue
            prev = self._flavor_to_skus[src].get(dst, 0.0)
            merged_w = max(prev, float(edge.weight))
            self._flavor_to_skus[src][dst] = merged_w
            self._sku_to_flavors[dst][src] = merged_w

    def propagate(
        self,
        seed_flavors: Sequence[str],
    ) -> tuple[list[str], dict[str, float], dict[str, set[str]]]:
        """Propagate affinity from seed flavors/cultures over 1-hop and damped 2-hop paths."""
        active_seeds = [s.strip() for s in seed_flavors if s.strip() in self._flavor_to_skus]
        if not active_seeds:
            return [], {}, {}

        sku_scores: dict[str, float] = defaultdict(float)
        sku_seeds: dict[str, set[str]] = defaultdict(set)

        # First hop: seed flavor/culture -> SKU
        for seed in active_seeds:
            neighbors = self._flavor_to_skus[seed]
            degree_norm = math.sqrt(max(len(neighbors), 1))
            for sku_id, weight in neighbors.items():
                sku_scores[sku_id] += weight / degree_norm
                sku_seeds[sku_id].add(seed)

        # Optional damped second hop: seed -> SKU -> related flavor -> sibling SKU
        if self.config.enable_two_hop and self.config.damping_alpha > 0.0:
            hop2_factor = (1.0 - self.config.damping_alpha) * 0.35
            first_hop_items = list(sku_scores.items())
            for sku_id, base_score in first_hop_items:
                linked_flavors = self._sku_to_flavors.get(sku_id, {})
                for flavor_node, f_weight in linked_flavors.items():
                    if flavor_node in active_seeds:
                        continue
                    sib_neighbors = self._flavor_to_skus.get(flavor_node, {})
                    sib_norm = math.sqrt(max(len(sib_neighbors), 1))
                    for sibling_sku, s_weight in sib_neighbors.items():
                        if sibling_sku == sku_id:
                            continue
                        sku_scores[sibling_sku] += hop2_factor * base_score * (f_weight * s_weight) / sib_norm
                        sku_seeds[sibling_sku].update(sku_seeds[sku_id])

        return active_seeds, dict(sku_scores), dict(sku_seeds)
