"""M4 作废裁定撤单与世代递增回滚模块。"""

from customs_hs_bulletin.ruling_revoke_mgr.contracts import (
    RevocationOutcome,
    RevocationRecord,
    RevocationRequest,
)
from customs_hs_bulletin.ruling_revoke_mgr.service import RulingRevocationManager

__all__ = [
    "RevocationOutcome",
    "RevocationRecord",
    "RevocationRequest",
    "RulingRevocationManager",
]
