"""Scale-invariant RRF & quantile rank fusion engine with empty-recall safety."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Sequence

from cold_dairy_recall.dairy_rrf_calibrator.contracts import (
    FusedDairyCandidate,
    RrfCalibratorConfig,
)


@dataclass(frozen=True)
class ChannelEntry:
    """Normalized internal channel hit used purely for rank-based calibration."""

    sku_id: str
    lot_id: str
    raw_score: float


def rank_channel_entries(
    entries: Sequence[ChannelEntry],
) -> tuple[list[tuple[str, str, int]], int]:
    """Sort a channel by descending finite score into 1-based ordinal ranks.

    Any positive monotonic transformation (e.g., s -> 1000*s + 500) preserves exact
    ordinal ranks and guarantees scale invariance.
    """
    valid: list[ChannelEntry] = []
    dropped = 0
    for entry in entries:
        if not math.isfinite(entry.raw_score):
            dropped += 1
            continue
        valid.append(entry)

    # Deduplicate by sku_id keeping highest finite score in the channel
    best_by_sku: dict[str, ChannelEntry] = {}
    for entry in valid:
        existing = best_by_sku.get(entry.sku_id)
        if existing is None or entry.raw_score > existing.raw_score:
            best_by_sku[entry.sku_id] = entry

    ordered = sorted(
        best_by_sku.values(),
        key=lambda item: (-item.raw_score, item.sku_id, item.lot_id),
    )
    ranked = [(item.sku_id, item.lot_id, rank_idx) for rank_idx, item in enumerate(ordered, start=1)]
    return ranked, dropped


def blend_heterogeneous_channels(
    channel_entries: Mapping[str, Sequence[ChannelEntry]],
    channel_weights: Mapping[str, float],
    config: RrfCalibratorConfig,
    top_k: int,
) -> tuple[tuple[FusedDairyCandidate, ...], bool, str, int, tuple[str, ...]]:
    """Fuse arbitrary heterogeneous recall channels via RRF + quantile rank blending.

    Handles  (scale invariance across incommensurable channel scales) and
     (safe empty/degraded recall semantics without ZeroDivisionError).
    """
    config.validate()
    if top_k <= 0:
        return (), True, "NON_POSITIVE_TOP_K", 0, ()

    ranked_by_channel: dict[str, list[tuple[str, str, int]]] = {}
    empty_channels: list[str] = []
    total_dropped = 0

    for channel_name, entries in channel_entries.items():
        ranked, dropped = rank_channel_entries(entries)
        total_dropped += dropped
        if ranked:
            ranked_by_channel[channel_name] = ranked
        else:
            empty_channels.append(channel_name)

    active_channels = tuple(sorted(ranked_by_channel.keys()))
    if not active_channels:
        reason = "ALL_SCORES_NON_FINITE" if total_dropped > 0 else "ALL_CHANNELS_EMPTY"
        return (), True, reason, total_dropped, ()

    active_weight_sum = math.fsum(
        max(0.0, float(channel_weights.get(ch, 0.0))) for ch in active_channels
    )
    if active_weight_sum <= 0.0:
        norm_weights = {ch: 1.0 / len(active_channels) for ch in active_channels}
    else:
        norm_weights = {
            ch: max(0.0, float(channel_weights.get(ch, 0.0))) / active_weight_sum
            for ch in active_channels
        }

    rrf_acc: dict[str, float] = {}
    quantile_acc: dict[str, float] = {}
    lot_by_sku: dict[str, str] = {}
    ranks_by_sku: dict[str, dict[str, int]] = {}

    k_const = config.k_constant
    for ch_name, ranked_list in ranked_by_channel.items():
        ch_w = norm_weights[ch_name]
        ch_len = len(ranked_list)
        for sku_id, lot_id, rank_idx in ranked_list:
            if sku_id not in lot_by_sku or (lot_by_sku[sku_id] == sku_id and lot_id != sku_id):
                lot_by_sku[sku_id] = lot_id
            ranks_by_sku.setdefault(sku_id, {})[ch_name] = rank_idx
            rrf_term = ch_w / (k_const + float(rank_idx))
            # Scale quantile rank to the same magnitude band as RRF for balanced fusion
            quantile_pos = 1.0 - ((rank_idx - 1.0) / float(max(ch_len, 1)))
            quantile_term = ch_w * quantile_pos / k_const
            rrf_acc[sku_id] = rrf_acc.get(sku_id, 0.0) + rrf_term
            quantile_acc[sku_id] = quantile_acc.get(sku_id, 0.0) + quantile_term

    q_ratio = config.quantile_blend_ratio
    scored_skus: list[tuple[str, float, float, float]] = []
    for sku_id in rrf_acc:
        r_comp = rrf_acc[sku_id]
        q_comp = quantile_acc[sku_id]
        fused = (1.0 - q_ratio) * r_comp + q_ratio * q_comp
        scored_skus.append((sku_id, fused, r_comp, q_comp))

    scored_skus.sort(
        key=lambda item: (
            -item[1],
            -len(ranks_by_sku[item[0]]),
            min(ranks_by_sku[item[0]].values()),
            item[0],
        )
    )

    fused_candidates = tuple(
        FusedDairyCandidate(
            sku_id=sku_id,
            lot_id=lot_by_sku[sku_id],
            fused_rank=idx,
            fused_score=fused_score,
            rrf_component=r_comp,
            quantile_component=q_comp,
            channel_ranks=ranks_by_sku[sku_id],
            contributing_channels=tuple(sorted(ranks_by_sku[sku_id].keys())),
        )
        for idx, (sku_id, fused_score, r_comp, q_comp) in enumerate(scored_skus[:top_k], start=1)
    )

    degraded = bool(empty_channels) or total_dropped > 0
    if empty_channels:
        reason = "PARTIAL_CHANNEL_EMPTY:" + ",".join(sorted(empty_channels))
    elif total_dropped > 0:
        reason = f"DROPPED_NON_FINITE_HITS:{total_dropped}"
    else:
        reason = "OK"

    return fused_candidates, degraded, reason, total_dropped, active_channels
