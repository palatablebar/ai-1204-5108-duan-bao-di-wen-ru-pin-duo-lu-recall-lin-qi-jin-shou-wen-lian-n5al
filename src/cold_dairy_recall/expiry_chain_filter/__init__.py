"""M4: Half-open expiry redline window and priority-ordered cold-chain hard blocker."""

from cold_dairy_recall.expiry_chain_filter.contracts import (
    RULE_PRIORITY_RANK,
    BlockedLotRecord,
    DairyLotComplianceRecord,
    ExpiryFilterRequest,
    ExpiryFilterResult,
    SurvivingLotRecord,
)
from cold_dairy_recall.expiry_chain_filter.service import ExpiryChainFilterService

__all__ = [
    "BlockedLotRecord",
    "DairyLotComplianceRecord",
    "ExpiryChainFilterService",
    "ExpiryFilterRequest",
    "ExpiryFilterResult",
    "RULE_PRIORITY_RANK",
    "SurvivingLotRecord",
]
