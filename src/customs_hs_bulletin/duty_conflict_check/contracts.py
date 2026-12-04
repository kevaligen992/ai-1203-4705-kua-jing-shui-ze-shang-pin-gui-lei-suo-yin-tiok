"""M6 双版本影子归类比对的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class QueryDiffItem:
    """单条商品查询在正式版与影子版之间的归类差异明细。"""

    query_text: str
    active_hs_code: str | None
    shadow_hs_code: str | None
    active_mfn_rate: float | None
    shadow_mfn_rate: float | None
    duty_rate_delta: float
    diff_kind: str
    severity: str
    adjudication: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_text": self.query_text,
            "active_hs_code": self.active_hs_code,
            "shadow_hs_code": self.shadow_hs_code,
            "active_mfn_rate": self.active_mfn_rate,
            "shadow_mfn_rate": self.shadow_mfn_rate,
            "duty_rate_delta": round(self.duty_rate_delta, 4),
            "diff_kind": self.diff_kind,
            "severity": self.severity,
            "adjudication": self.adjudication,
        }


@dataclass(frozen=True)
class ShadowComparisonReport:
    """双版本（正式世代 vs 影子世代）归类冲突汇总裁决报告。"""

    active_generation: int
    shadow_generation: int
    total_queries: int
    changed_hs_count: int
    duty_jump_count: int
    empty_both_count: int
    agreement_rate: float
    promotion_recommended: bool
    decision_reason: str
    items: tuple[QueryDiffItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_generation": self.active_generation,
            "shadow_generation": self.shadow_generation,
            "total_queries": self.total_queries,
            "changed_hs_count": self.changed_hs_count,
            "duty_jump_count": self.duty_jump_count,
            "empty_both_count": self.empty_both_count,
            "agreement_rate": round(self.agreement_rate, 6),
            "promotion_recommended": self.promotion_recommended,
            "decision_reason": self.decision_reason,
            "items": [item.to_dict() for item in self.items],
        }
