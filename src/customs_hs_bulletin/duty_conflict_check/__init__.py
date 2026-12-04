"""M6 双版本归类差异校验与冲突裁决报告模块。"""

from customs_hs_bulletin.duty_conflict_check.contracts import (
    QueryDiffItem,
    ShadowComparisonReport,
)
from customs_hs_bulletin.duty_conflict_check.service import DutyConflictChecker

__all__ = [
    "DutyConflictChecker",
    "QueryDiffItem",
    "ShadowComparisonReport",
]
