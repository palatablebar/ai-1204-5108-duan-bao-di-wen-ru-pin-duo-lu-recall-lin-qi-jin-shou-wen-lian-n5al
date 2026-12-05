"""M3: Heterogeneous multi-channel RRF & quantile rank fusion with digest-keyed cache invalidation."""

from cold_dairy_recall.dairy_rrf_calibrator.contracts import (
    FusedDairyCandidate,
    RrfCalibratorConfig,
    RrfFusionRequest,
    RrfFusionResult,
)
from cold_dairy_recall.dairy_rrf_calibrator.service import DairyRrfCalibratorService

__all__ = [
    "DairyRrfCalibratorService",
    "FusedDairyCandidate",
    "RrfCalibratorConfig",
    "RrfFusionRequest",
    "RrfFusionResult",
]
