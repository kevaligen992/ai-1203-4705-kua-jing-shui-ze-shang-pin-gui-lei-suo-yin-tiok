"""M4 作废裁定撤单回滚的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RevocationRequest:
    """作废裁定撤单与回滚指令。"""

    ticket_id: str
    operator: str
    reason: str
    revoked_ruling_ids: tuple[str, ...]
    rollback_to_generation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "operator": self.operator,
            "reason": self.reason,
            "revoked_ruling_ids": list(self.revoked_ruling_ids),
            "rollback_to_generation": self.rollback_to_generation,
        }


@dataclass(frozen=True)
class RevocationRecord:
    """持久化的撤单回滚历史记录。"""

    revocation_id: int
    ticket_id: str
    operator: str
    reason: str
    revoked_ruling_ids: tuple[str, ...]
    from_generation: int
    rollback_target_generation: int
    new_generation: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revocation_id": self.revocation_id,
            "ticket_id": self.ticket_id,
            "operator": self.operator,
            "reason": self.reason,
            "revoked_ruling_ids": list(self.revoked_ruling_ids),
            "from_generation": self.from_generation,
            "rollback_target_generation": self.rollback_target_generation,
            "new_generation": self.new_generation,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RevocationOutcome:
    """撤单回滚执行结果：包含新递增世代、保留的撤单原因与缓存清理计数。"""

    record: RevocationRecord
    active_ruling_ids: tuple[str, ...]
    cleared_cache_entries: int
    revoked_rows_updated: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "active_ruling_count": len(self.active_ruling_ids),
            "active_ruling_ids": list(self.active_ruling_ids),
            "cleared_cache_entries": self.cleared_cache_entries,
            "revoked_rows_updated": self.revoked_rows_updated,
        }
