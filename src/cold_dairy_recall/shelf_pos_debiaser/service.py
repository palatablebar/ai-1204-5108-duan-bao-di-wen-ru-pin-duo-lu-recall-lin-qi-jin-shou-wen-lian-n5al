"""Service facade for M5 chilled shelf exposure position IPS/SNIPS debiasing."""

from __future__ import annotations

from cold_dairy_recall.shelf_pos_debiaser.contracts import (
    DebiasedRestockItem,
    ShelfDebiasConfig,
    ShelfDebiasRequest,
    ShelfDebiasResult,
    ShelfExposureContext,
)
from cold_dairy_recall.shelf_pos_debiaser.ips_reweighter import (
    RawDebiasProjection,
    compute_clipped_ips_weight,
    compute_smoothed_ctr,
    compute_snips_scores,
    compute_top_tier_share,
    estimate_examination_propensity,
)


class ShelfPosDebiaserService:
    """Re-ranks compliant chilled dairy candidates by removing top-shelf position exposure bias."""

    def __init__(self, default_config: ShelfDebiasConfig | None = None) -> None:
        self.default_config = default_config or ShelfDebiasConfig()
        self.default_config.validate()

    def debias(self, request: ShelfDebiasRequest) -> ShelfDebiasResult:
        """Apply clipped IPS/SNIPS reweighting to surviving lots and partition top-k vs overflow."""
        config = request.config or self.default_config
        config.validate()

        surviving_by_sku = {lot.sku_id: lot for lot in request.surviving_lots}
        if not request.fused_candidates or not surviving_by_sku:
            return ShelfDebiasResult(
                policy_version=request.policy_version,
                policy_digest=request.policy_digest,
                recommended_items=(),
                truncated_items=(),
                mean_ips_weight=0.0,
                top_tier_exposure_share_before=0.0,
                top_tier_exposure_share_after=0.0,
            )

        projections: list[RawDebiasProjection] = []
        tiers_before: list[int] = []
        for cand in request.fused_candidates:
            lot = surviving_by_sku.get(cand.sku_id)
            if lot is None:
                continue
            exposure = request.exposure_by_sku.get(
                cand.sku_id,
                ShelfExposureContext(
                    sku_id=cand.sku_id,
                    shelf_tier=2,
                    slot_position=max(1, cand.fused_rank),
                    historical_impressions=0,
                    historical_clicks=0,
                ),
            )
            tiers_before.append(exposure.shelf_tier)
            propensity = estimate_examination_propensity(
                shelf_tier=exposure.shelf_tier,
                slot_position=exposure.slot_position,
                eta=config.eta,
            )
            ips_weight = compute_clipped_ips_weight(propensity, config)
            smoothed_ctr = compute_smoothed_ctr(exposure, config)
            projections.append(
                RawDebiasProjection(
                    sku_id=cand.sku_id,
                    lot_id=lot.lot_id,
                    fused_score=cand.fused_score,
                    examination_propensity=propensity,
                    clipped_ips_weight=ips_weight,
                    smoothed_ctr=smoothed_ctr,
                    shelf_tier=exposure.shelf_tier,
                    slot_position=exposure.slot_position,
                    remaining_hours=lot.remaining_hours,
                    stock_units=lot.stock_units,
                )
            )

        scored, mean_ips = compute_snips_scores(projections, config)
        all_items = tuple(
            DebiasedRestockItem(
                sku_id=proj.sku_id,
                lot_id=proj.lot_id,
                final_rank=rank_idx,
                fused_score=proj.fused_score,
                debiased_score=final_score,
                examination_propensity=proj.examination_propensity,
                clipped_ips_weight=proj.clipped_ips_weight,
                snips_weight=snips_w,
                smoothed_ctr=proj.smoothed_ctr,
                shelf_tier=proj.shelf_tier,
                slot_position=proj.slot_position,
                remaining_hours=proj.remaining_hours,
                stock_units=proj.stock_units,
            )
            for rank_idx, (proj, snips_w, final_score) in enumerate(scored, start=1)
        )

        safe_top_k = max(0, int(request.top_k))
        recommended = all_items[:safe_top_k]
        truncated = all_items[safe_top_k:]
        tiers_after = [item.shelf_tier for item in all_items]

        return ShelfDebiasResult(
            policy_version=request.policy_version,
            policy_digest=request.policy_digest,
            recommended_items=recommended,
            truncated_items=truncated,
            mean_ips_weight=mean_ips,
            top_tier_exposure_share_before=compute_top_tier_share(tiers_before),
            top_tier_exposure_share_after=compute_top_tier_share(tiers_after),
        )
