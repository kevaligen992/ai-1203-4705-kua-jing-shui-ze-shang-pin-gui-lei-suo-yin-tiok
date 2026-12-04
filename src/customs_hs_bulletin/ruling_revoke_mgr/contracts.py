"""M4 作废裁定撤单回滚的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RevocationRequest:
    """作废裁定撤单与回滚指令。"""

    ticket_id: str
    operator: str
    reason: str
    revoked_ruling_ids: tuple[str, ...]
    rollback_to_generation: int
    merge_strategy: str = "scope_gap_fill"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "operator": self.operator,
            "reason": self.reason,
            "revoked_ruling_ids": list(self.revoked_ruling_ids),
            "rollback_to_generation": self.rollback_to_generation,
            "merge_strategy": self.merge_strategy,
        }


# 范围对账动作码
DECISION_RETAINED = "retained"              # 当前正式世代中的后续有效裁定，原样保留
DECISION_REVOKED = "revoked"                # 本工单作废（或历史墓碑）裁定，排除
DECISION_GAP_FILL = "gap_fill"              # 回滚目标旧裁定可补上本次撤单打开的缺口
DECISION_WITHHELD_DUPLICATE = "withhold_duplicate_later"  # 与后来裁定同 scope 的近重复旧裁定，不恢复
DECISION_OUT_OF_SCOPE = "out_of_revocation_scope"        # 属于其他裁定谱系，本工单不触碰
DECISION_UNAVAILABLE = "unavailable"        # 世代引用的裁定在修订库中缺失或已失效


@dataclass(frozen=True)
class ScopeDecision:
    """单条裁定在“撤单-发布”范围对账中的裁决明细。"""

    ruling_id: str
    action: str
    hs_code: str | None
    reason_code: str
    related_ruling_ids: tuple[str, ...] = ()
    scope_similarity: float = 0.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "action": self.action,
            "hs_code": self.hs_code,
            "reason_code": self.reason_code,
            "related_ruling_ids": list(self.related_ruling_ids),
            "scope_similarity": round(self.scope_similarity, 6),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ScopeMergePlan:
    """撤单后的正式世代范围合并计划：保留后来裁定、用有效旧裁定补缺口且不挤掉后来范围。"""

    ticket_id: str
    as_of_date: str
    current_generation: int
    target_generation: int
    revoked_ruling_ids: tuple[str, ...]
    retained_ids: tuple[str, ...]
    gap_fill_ids: tuple[str, ...]
    withheld_ids: tuple[str, ...]
    merged_ruling_ids: tuple[str, ...]
    decisions: tuple[ScopeDecision, ...]
    tombstone_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "as_of_date": self.as_of_date,
            "current_generation": self.current_generation,
            "target_generation": self.target_generation,
            "revoked_ruling_ids": list(self.revoked_ruling_ids),
            "retained_ids": list(self.retained_ids),
            "gap_fill_ids": list(self.gap_fill_ids),
            "withheld_ids": list(self.withheld_ids),
            "merged_ruling_ids": list(self.merged_ruling_ids),
            "tombstone_ids": list(self.tombstone_ids),
            "decisions": [decision.to_dict() for decision in self.decisions],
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
    scope_merge: dict[str, Any] = field(default_factory=dict)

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
            "scope_merge": self.scope_merge,
        }


@dataclass(frozen=True)
class RevocationOutcome:
    """撤单回滚执行结果：包含新递增世代、保留的撤单原因与缓存清理计数。"""

    record: RevocationRecord
    active_ruling_ids: tuple[str, ...]
    cleared_cache_entries: int
    revoked_rows_updated: int
    idempotent_replay: bool = False
    scope_merge: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "active_ruling_count": len(self.active_ruling_ids),
            "active_ruling_ids": list(self.active_ruling_ids),
            "cleared_cache_entries": self.cleared_cache_entries,
            "revoked_rows_updated": self.revoked_rows_updated,
            "idempotent_replay": self.idempotent_replay,
            "idempotent": self.idempotent_replay,
            "replayed": self.idempotent_replay,
            "scope_merge": self.scope_merge,
            "merge_plan": self.scope_merge,
            "plan": self.scope_merge,
        }
