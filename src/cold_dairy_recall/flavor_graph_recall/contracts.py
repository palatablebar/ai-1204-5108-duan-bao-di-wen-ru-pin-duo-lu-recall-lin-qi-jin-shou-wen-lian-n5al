"""Public data contracts for the flavor and probiotic culture graph recall module."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FlavorGraphConfig:
    """Hyperparameters for collaborative graph propagation and Welford standardization."""

    damping_alpha: float = 0.65
    min_edge_weight: float = 0.05
    variance_epsilon: float = 1e-12
    enable_two_hop: bool = True

    def validate(self) -> None:
        if not 0.0 <= self.damping_alpha <= 1.0:
            raise ValueError(f"damping_alpha must be in [0, 1], got {self.damping_alpha}")
        if self.min_edge_weight < 0.0:
            raise ValueError(f"min_edge_weight must be >= 0, got {self.min_edge_weight}")
        if self.variance_epsilon <= 0.0:
            raise ValueError(f"variance_epsilon must be > 0, got {self.variance_epsilon}")


@dataclass(frozen=True)
class FlavorEdge:
    """Weighted bipartite association between a flavor/culture node and a dairy SKU."""

    source: str
    target: str
    weight: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FlavorEdge":
        return cls(
            source=str(raw["source"]),
            target=str(raw["target"]),
            weight=float(raw["weight"]),
        )


@dataclass(frozen=True)
class WelfordStats:
    """Single-pass streaming mean and variance summary."""

    count: int
    mean: float
    variance: float
    std_dev: float
    zero_variance_guarded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": round(self.mean, 6),
            "variance": round(self.variance, 9),
            "std_dev": round(self.std_dev, 6),
            "zero_variance_guarded": self.zero_variance_guarded,
        }


@dataclass(frozen=True)
class FlavorGraphRecallRequest:
    """Input seed flavors/cultures and graph edges for M2 recall."""

    seed_flavors: tuple[str, ...]
    edges: tuple[FlavorEdge, ...]
    sku_to_lot: dict[str, str] = field(default_factory=dict)
    top_k: int = 10
    config: FlavorGraphConfig = field(default_factory=FlavorGraphConfig)


@dataclass(frozen=True)
class FlavorRecallCandidate:
    """Ranked SKU candidate produced by flavor/culture graph traversal."""

    sku_id: str
    lot_id: str
    rank: int
    raw_affinity: float
    standardized_zscore: float
    supporting_seeds: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "rank": self.rank,
            "raw_affinity": round(self.raw_affinity, 6),
            "standardized_zscore": round(self.standardized_zscore, 6),
            "supporting_seeds": list(self.supporting_seeds),
        }


@dataclass(frozen=True)
class FlavorGraphRecallResult:
    """Output payload of M2 flavor and culture graph recall."""

    active_seeds: tuple[str, ...]
    candidates: tuple[FlavorRecallCandidate, ...]
    stats: WelfordStats
    dropped_invalid_edges: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_seeds": list(self.active_seeds),
            "candidates": [item.to_dict() for item in self.candidates],
            "stats": self.stats.to_dict(),
            "dropped_invalid_edges": self.dropped_invalid_edges,
        }
