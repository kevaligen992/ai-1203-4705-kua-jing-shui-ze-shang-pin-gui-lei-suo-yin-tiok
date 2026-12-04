"""M4 作废裁定撤单与世代递增回滚模块。"""

from customs_hs_bulletin.ruling_revoke_mgr.contracts import (
    ScopeDecision,
    ScopeMergePlan,
    RevocationOutcome,
    RevocationRecord,
    RevocationRequest,
)
from customs_hs_bulletin.ruling_revoke_mgr.scope_reconcile import (
    ScopeGapReconciler,
    reconcile_scope_merge,
)
from customs_hs_bulletin.ruling_revoke_mgr.service import RulingRevocationManager

__all__ = [
    "RevocationRequest",
    "RevocationRecord",
    "RevocationOutcome",
    "ScopeDecision",
    "ScopeMergePlan",
    "RulingRevocationManager",
    "ScopeGapReconciler",
    "reconcile_scope_merge",
]
