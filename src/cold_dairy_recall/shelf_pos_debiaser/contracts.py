"""Public data contracts for the M5 chilled shelf exposure IPS position debiaser."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cold_dairy_recall.dairy_rrf_calibrator.contracts import FusedDairyCandidate
from cold_dairy_recall.expiry_chain_filter.contracts import SurvivingLotRecord


@dataclass(frozen=True)
class ShelfDebiasConfig:
    """Hyperparameters for examination propensity estimation and clipped IPS/SNIPS weighting."""

    eta: float = 0.82
    min_propensity_clip: float = 0.20
    max_weight_clip: float = 4.0
    self_normalize: bool = True
    ctr_prior_alpha: float = 2.0
    ctr_prior_beta: float = 12.0
    ips_utility_blend: float = 0.45

    def validate(self) -> None:
        if self.eta < 0.0:
            raise ValueError(f"eta must be non-negative, got {self.eta}")
        if not 0.0 < self.min_propensity_clip <= 1.0:
            raise ValueError(
                f"min_propensity_clip must be in (0, 1], got {self.min_propensity_clip}"
            )
        if self.max_weight_clip < 1.0:
            raise ValueError(f"max_weight_clip must be >= 1.0, got {self.max_weight_clip}")
        if not 0.0 <= self.ips_utility_blend <= 1.0:
            raise ValueError(
                f"ips_utility_blend must be within [0, 1], got {self.ips_utility_blend}"
            )


@dataclass(frozen=True)
class ShelfExposureContext:
    """Historical shelf tier, slot index, and engagement counts for a dairy SKU."""

    sku_id: str
    shelf_tier: int
    slot_position: int
    historical_impressions: int
    historical_clicks: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ShelfExposureContext":
        return cls(
            sku_id=str(raw["sku_id"]),
            shelf_tier=max(1, int(raw.get("shelf_tier", 1))),
            slot_position=max(1, int(raw.get("slot_position", 1))),
            historical_impressions=max(0, int(raw.get("historical_impressions", 0))),
            historical_clicks=max(0, int(raw.get("historical_clicks", 0))),
        )


@dataclass(frozen=True)
class ShelfDebiasRequest:
    """Inputs combining M3 fused candidates, M4 surviving lots, and shelf slot metadata."""

    fused_candidates: tuple[FusedDairyCandidate, ...]
    surviving_lots: tuple[SurvivingLotRecord, ...]
    exposure_by_sku: dict[str, ShelfExposureContext]
    policy_version: int
    policy_digest: str
    top_k: int = 6
    config: ShelfDebiasConfig = field(default_factory=ShelfDebiasConfig)


@dataclass(frozen=True)
class DebiasedRestockItem:
    """Final position-debiased restock recommendation item."""

    sku_id: str
    lot_id: str
    final_rank: int
    fused_score: float
    debiased_score: float
    examination_propensity: float
    clipped_ips_weight: float
    snips_weight: float
    smoothed_ctr: float
    shelf_tier: int
    slot_position: int
    remaining_hours: float
    stock_units: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lot_id": self.lot_id,
            "final_rank": self.final_rank,
            "fused_score": round(self.fused_score, 6),
            "debiased_score": round(self.debiased_score, 6),
            "examination_propensity": round(self.examination_propensity, 6),
            "clipped_ips_weight": round(self.clipped_ips_weight, 6),
            "snips_weight": round(self.snips_weight, 6),
            "smoothed_ctr": round(self.smoothed_ctr, 6),
            "shelf_tier": self.shelf_tier,
            "slot_position": self.slot_position,
            "remaining_hours": round(self.remaining_hours, 4),
            "stock_units": self.stock_units,
        }


@dataclass(frozen=True)
class ShelfDebiasResult:
    """Output of M5 shelf position debiasing including truncated overflow for audit conservation."""

    policy_version: int
    policy_digest: str
    recommended_items: tuple[DebiasedRestockItem, ...]
    truncated_items: tuple[DebiasedRestockItem, ...]
    mean_ips_weight: float
    top_tier_exposure_share_before: float
    top_tier_exposure_share_after: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "recommended_items": [item.to_dict() for item in self.recommended_items],
            "truncated_items": [item.to_dict() for item in self.truncated_items],
            "mean_ips_weight": round(self.mean_ips_weight, 6),
            "top_tier_exposure_share_before": round(self.top_tier_exposure_share_before, 4),
            "top_tier_exposure_share_after": round(self.top_tier_exposure_share_after, 4),
        }
