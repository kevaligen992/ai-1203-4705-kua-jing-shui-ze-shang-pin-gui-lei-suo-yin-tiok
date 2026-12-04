"""M1 税则子目解析模块的数据契约定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TokenSpan:
    """保留原始字符串精确字符区间 [char_start, char_end) 的分词单元。"""

    token: str
    raw_slice: str
    char_start: int
    char_end: int
    field_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "raw_slice": self.raw_slice,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "field_name": self.field_name,
        }


@dataclass(frozen=True)
class TariffEntryRecord:
    """通过格式校验并保留前导零 HS 编码的标准税则条目。"""

    ruling_id: str
    hs_code: str
    leading_zero_count: int
    chapter: str
    goods_name: str
    spec_notes: str
    mfn_rate: float
    effective_from: str
    effective_to: str
    interval_mode: str
    priority: int
    token_spans: tuple[TokenSpan, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "hs_code": self.hs_code,
            "leading_zero_count": self.leading_zero_count,
            "chapter": self.chapter,
            "goods_name": self.goods_name,
            "spec_notes": self.spec_notes,
            "mfn_rate": self.mfn_rate,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "interval_mode": self.interval_mode,
            "priority": self.priority,
            "token_spans": [span.to_dict() for span in self.token_spans],
        }


@dataclass(frozen=True)
class ConflictRecord:
    """重复业务键冲突归因记录，明确保留胜出原因与字段差异。"""

    ruling_id: str
    winner_hs_code: str
    loser_hs_code: str
    winner_priority: int
    loser_priority: int
    diff_fields: tuple[str, ...]
    resolution_reason: str
    loser_snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "winner_hs_code": self.winner_hs_code,
            "loser_hs_code": self.loser_hs_code,
            "winner_priority": self.winner_priority,
            "loser_priority": self.loser_priority,
            "diff_fields": list(self.diff_fields),
            "resolution_reason": self.resolution_reason,
            "loser_snapshot": self.loser_snapshot,
        }


@dataclass(frozen=True)
class RejectedRow:
    """被隔离的非法税则输入行及原因码。"""

    row_index: int
    ruling_id: str
    reason_code: str
    detail: str
    raw_row: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "ruling_id": self.ruling_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "raw_row": self.raw_row,
        }


@dataclass(frozen=True)
class IngestReport:
    """单次税则增量解析汇总报告。"""

    accepted: tuple[TariffEntryRecord, ...]
    conflicts: tuple[ConflictRecord, ...]
    rejected: tuple[RejectedRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_count": len(self.accepted),
            "conflict_count": len(self.conflicts),
            "rejected_count": len(self.rejected),
            "accepted": [entry.to_dict() for entry in self.accepted],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "rejected": [item.to_dict() for item in self.rejected],
        }
