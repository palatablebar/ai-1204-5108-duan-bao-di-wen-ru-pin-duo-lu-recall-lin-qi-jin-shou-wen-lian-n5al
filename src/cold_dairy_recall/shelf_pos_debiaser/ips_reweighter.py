"""Inverse Propensity Scoring (IPS) & Self-Normalized IPS (SNIPS) shelf debiasing engine."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from cold_dairy_recall.shelf_pos_debiaser.contracts import (
    ShelfDebiasConfig,
    ShelfExposureContext,
)

# Open-front dairy cooler shelf visibility decay across vertical tiers (tier 1 = eye level)
_TIER_VISIBILITY_FACTOR: dict[int, float] = {
    1: 1.00,
    2: 0.84,
    3: 0.68,
    4: 0.52,
}


@dataclass(frozen=True)
class RawDebiasProjection:
    """Intermediate pre-SNIPS debiasing projection for a single surviving candidate."""

    sku_id: str
    lot_id: str
    fused_score: float
    examination_propensity: float
    clipped_ips_weight: float
    smoothed_ctr: float
    shelf_tier: int
    slot_position: int
    remaining_hours: float
    stock_units: int


def estimate_examination_propensity(
    shelf_tier: int,
    slot_position: int,
    eta: float,
) -> float:
    """Estimate shopper examination probability for a chilled cooler tier and horizontal slot."""
    safe_slot = max(1, int(slot_position))
    safe_tier = max(1, int(shelf_tier))
    tier_factor = _TIER_VISIBILITY_FACTOR.get(safe_tier, max(0.35, 1.0 - 0.16 * (safe_tier - 1)))
    position_decay = math.pow(1.0 / float(safe_slot), eta)
    return min(1.0, max(1e-6, tier_factor * position_decay))


def compute_clipped_ips_weight(
    propensity: float,
    config: ShelfDebiasConfig,
) -> float:
    """Compute variance-bounded IPS weight with lower propensity clip and upper weight cap."""
    bounded_propensity = max(config.min_propensity_clip, min(1.0, float(propensity)))
    raw_ips = 1.0 / bounded_propensity
    return min(config.max_weight_clip, raw_ips)


def compute_smoothed_ctr(
    exposure: ShelfExposureContext,
    config: ShelfDebiasConfig,
) -> float:
    """Compute Beta-prior smoothed conversion rate safe against zero impressions."""
    impressions = max(0, exposure.historical_impressions)
    clicks = min(impressions, max(0, exposure.historical_clicks))
    denom = float(impressions) + config.ctr_prior_alpha + config.ctr_prior_beta
    if denom <= 0.0:
        return 0.0
    return (float(clicks) + config.ctr_prior_alpha) / denom


def compute_snips_scores(
    projections: Sequence[RawDebiasProjection],
    config: ShelfDebiasConfig,
) -> tuple[list[tuple[RawDebiasProjection, float, float]], float]:
    """Apply optional SNIPS normalization and compute final position-debiased utility scores."""
    if not projections:
        return [], 0.0

    ips_weights = [p.clipped_ips_weight for p in projections]
    mean_ips = math.fsum(ips_weights) / float(len(ips_weights))
    safe_mean_ips = mean_ips if mean_ips > 1e-12 else 1.0

    scored: list[tuple[RawDebiasProjection, float, float]] = []
    blend = config.ips_utility_blend
    for proj in projections:
        snips_w = (proj.clipped_ips_weight / safe_mean_ips) if config.self_normalize else proj.clipped_ips_weight
        # Combine scale-invariant fused rank score with debiased engagement lift
        debiased_lift = 1.0 + blend * (proj.smoothed_ctr * snips_w)
        final_score = proj.fused_score * debiased_lift
        scored.append((proj, snips_w, final_score))

    scored.sort(key=lambda row: (-row[2], -row[0].remaining_hours, row[0].sku_id, row[0].lot_id))
    return scored, mean_ips


def compute_top_tier_share(shelf_tiers: Sequence[int], window: int = 3) -> float:
    """Measure the fraction of top-N items originating from shelf tier 1 (eye-level slot)."""
    if not shelf_tiers or window <= 0:
        return 0.0
    sample = shelf_tiers[: min(window, len(shelf_tiers))]
    top_tier_count = sum(1 for tier in sample if tier == 1)
    return float(top_tier_count) / float(len(sample))
