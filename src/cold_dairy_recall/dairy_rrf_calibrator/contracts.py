"""Public data contracts for the M3 heterogeneous dairy RRF calibrator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cold_dairy_recall.flavor_graph_recall.contracts import FlavorRecallCandidate
from cold_dairy_recall.sku_bm25_retriever.contracts import Bm25RecallCandidate
from cold_dairy_recall.truck_temp_monitor.contracts import ColdChainStateSnapshot


@dataclass(frozen=True)
class RrfCalibratorConfig:
    """Parameters governing rank fusion and quantile rank blending."""

    k_constant: float = 60.0
    bm25_weight: float = 0.55
    graph_weight: float = 0.45
    quantile_blend_ratio: float = 0.30

    def validate(self) -> None:
        if self.k_constant <= 0.0:
            raise ValueError(f"k_constant must be positive, got {self.k_constant}")
        if self.bm25_weight < 0.0 or self.graph_weight < 0.0:
            raise ValueError("channel weights must be non-negative")
        if self.bm25_weight + self.graph_weight <= 0.0:
            raise ValueError("sum of channel weights must be positive")
        if not 0.0 <= self.quantile_blend_ratio <= 1.0:
            raise ValueError(
                f"quantile_blend_ratio must be within [0, 1], got {self.quantile_blend_ratio}"
            )


@dataclass(frozen=True)
class RrfFusionRequest:
    """Inputs to M3 multi-channel RRF calibration."""

    query_signature: str
    bm25_candidates: tuple[Bm25RecallCandidate, ...]
    flavor_candidates: tuple[FlavorRecallCandidate, ...]
    cold_chain_state: ColdChainStateSnapshot
    top_k: int = 20
    config: RrfCalibratorConfig = field(default_factory=RrfCalibratorConfig)


@dataclass(frozen=True)
class FusedDairyCandidate:
    """Calibrated candidate after scale-invariant multi-channel rank fusion."""

    sku_id: str
    lot_id: str
    fused_rank: int
    fused_score: float
    rrf_component: float
    quantile_component: float
    channel_ranks: dict[str, int]
    contributing_channels: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "fused_rank": self.fused_rank,
            "fused_score": round(self.fused_score, 6),
            "rrf_component": round(self.rrf_component, 6),
            "quantile_component": round(self.quantile_component, 6),
            "channel_ranks": dict(sorted(self.channel_ranks.items())),
            "contributing_channels": list(self.contributing_channels),
        }


@dataclass(frozen=True)
class RrfFusionResult:
    """Output of M3 multi-channel calibration with degradation and cache metadata."""

    candidates: tuple[FusedDairyCandidate, ...]
    policy_version: int
    policy_digest: str
    degraded: bool
    degraded_reason: str
    cache_hit: bool
    dropped_non_finite: int
    active_channels: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": [item.to_dict() for item in self.candidates],
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "cache_hit": self.cache_hit,
            "dropped_non_finite": self.dropped_non_finite,
            "active_channels": list(self.active_channels),
        }
