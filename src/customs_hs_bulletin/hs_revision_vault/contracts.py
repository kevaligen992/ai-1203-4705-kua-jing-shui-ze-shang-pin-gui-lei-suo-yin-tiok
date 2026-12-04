"""M2 税则修订库的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OverlapAlert:
    """同一 HS 编码下两个裁定生效时间重叠的诊断告警。"""

    hs_code: str
    incoming_ruling_id: str
    existing_ruling_id: str
    incoming_window: str
    existing_window: str
    interval_mode: str
    overlap_start: str
    overlap_end: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "hs_code": self.hs_code,
            "incoming_ruling_id": self.incoming_ruling_id,
            "existing_ruling_id": self.existing_ruling_id,
            "incoming_window": self.incoming_window,
            "existing_window": self.existing_window,
            "interval_mode": self.interval_mode,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
        }


@dataclass(frozen=True)
class StoredTariffRuling:
    """落库后的税则裁定记录快照。"""

    ruling_id: str
    batch_id: str
    hs_code: str
    chapter: str
    goods_name: str
    spec_notes: str
    mfn_rate: float
    effective_from: str
    effective_to: str
    interval_mode: str
    priority: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "batch_id": self.batch_id,
            "hs_code": self.hs_code,
            "chapter": self.chapter,
            "goods_name": self.goods_name,
            "spec_notes": self.spec_notes,
            "mfn_rate": self.mfn_rate,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "interval_mode": self.interval_mode,
            "priority": self.priority,
            "status": self.status,
        }


@dataclass(frozen=True)
class BatchCommitResult:
    """修订增量包写入修订库的回执。"""

    batch_id: str
    source_label: str
    stored_count: int
    overlap_alerts: tuple[OverlapAlert, ...]
    blocked_for_promotion: bool
    suppressed_revoked_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "source_label": self.source_label,
            "stored_count": self.stored_count,
            "overlap_count": len(self.overlap_alerts),
            "overlap_alerts": [alert.to_dict() for alert in self.overlap_alerts],
            "blocked_for_promotion": self.blocked_for_promotion,
            "suppressed_revoked_ids": list(self.suppressed_revoked_ids),
            "suppressed_revoked_count": len(self.suppressed_revoked_ids),
        }
