"""Service facade for M3 heterogeneous RRF calibration with digest-keyed cache invalidation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

from cold_dairy_recall.dairy_rrf_calibrator.contracts import (
    RrfCalibratorConfig,
    RrfFusionRequest,
    RrfFusionResult,
)
from cold_dairy_recall.dairy_rrf_calibrator.rrf_blender import (
    ChannelEntry,
    blend_heterogeneous_channels,
)


class DairyRrfCalibratorService:
    """Calibrates heterogeneous dairy recall channels and invalidates pools on digest drift."""

    def __init__(self, default_config: RrfCalibratorConfig | None = None) -> None:
        self.default_config = default_config or RrfCalibratorConfig()
        self.default_config.validate()
        self._pool_cache: dict[str, RrfFusionResult] = {}
        self._active_policy_digest: str | None = None
        self.cache_invalidations: int = 0
        self.cache_hits: int = 0

    def _build_cache_key(self, request: RrfFusionRequest, config: RrfCalibratorConfig) -> str:
        payload = {
            "query_signature": request.query_signature,
            "policy_version": request.cold_chain_state.version,
            "policy_digest": request.cold_chain_state.policy_digest,
            "top_k": request.top_k,
            "config": {
                "k_constant": config.k_constant,
                "bm25_weight": config.bm25_weight,
                "graph_weight": config.graph_weight,
                "quantile_blend_ratio": config.quantile_blend_ratio,
            },
            "bm25": [(c.sku_id, c.lot_id, c.rank) for c in request.bm25_candidates],
            "graph": [(c.sku_id, c.lot_id, c.rank) for c in request.flavor_candidates],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _evict_if_digest_changed(self, policy_digest: str) -> None:
        """Invalidate all cached fused pools whenever M6 policy_digest changes."""
        if self._active_policy_digest is not None and self._active_policy_digest != policy_digest:
            if self._pool_cache:
                self._pool_cache.clear()
                self.cache_invalidations += 1
        self._active_policy_digest = policy_digest

    def fuse(self, request: RrfFusionRequest) -> RrfFusionResult:
        """Fuse BM25 and flavor-graph recall channels with version/digest-aware caching."""
        config = request.config or self.default_config
        config.validate()

        state = request.cold_chain_state
        self._evict_if_digest_changed(state.policy_digest)
        cache_key = self._build_cache_key(request, config)

        cached = self._pool_cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return replace(cached, cache_hit=True)

        bm25_entries = [
            ChannelEntry(sku_id=c.sku_id, lot_id=c.lot_id, raw_score=c.raw_bm25_score)
            for c in request.bm25_candidates
        ]
        graph_entries = [
            ChannelEntry(sku_id=c.sku_id, lot_id=c.lot_id, raw_score=c.raw_affinity)
            for c in request.flavor_candidates
        ]

        candidates, degraded, reason, dropped, active_channels = blend_heterogeneous_channels(
            channel_entries={
                "bm25": bm25_entries,
                "flavor_graph": graph_entries,
            },
            channel_weights={
                "bm25": config.bm25_weight,
                "flavor_graph": config.graph_weight,
            },
            config=config,
            top_k=request.top_k,
        )

        result = RrfFusionResult(
            candidates=candidates,
            policy_version=state.version,
            policy_digest=state.policy_digest,
            degraded=degraded,
            degraded_reason=reason,
            cache_hit=False,
            dropped_non_finite=dropped,
            active_channels=active_channels,
        )
        self._pool_cache[cache_key] = result
        return result

    def cache_size(self) -> int:
        return len(self._pool_cache)
