"""M7 税则归类审计回执的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AuditReceipt:
    """绑定生效税则世代、撤单版本与配置指纹的归类审计回执。"""

    receipt_id: str
    query_text: str
    as_of_date: str
    active_generation: int
    shadow_generation: int | None
    revocation_version: int
    config_fingerprint: str
    top_hs_code: str | None
    status_code: str
    snapshot_path: str
    created_at: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "query_text": self.query_text,
            "as_of_date": self.as_of_date,
            "active_generation": self.active_generation,
            "shadow_generation": self.shadow_generation,
            "revocation_version": self.revocation_version,
            "config_fingerprint": self.config_fingerprint,
            "top_hs_code": self.top_hs_code,
            "status_code": self.status_code,
            "snapshot_path": self.snapshot_path,
            "created_at": self.created_at,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class ReplayVerification:
    """按历史世代重放审计回执的一致性校验结果。"""

    receipt_id: str
    expected_hs_code: str | None
    replayed_hs_code: str | None
    generation_matched: bool
    fingerprint_matched: bool
    consistent: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "expected_hs_code": self.expected_hs_code,
            "replayed_hs_code": self.replayed_hs_code,
            "generation_matched": self.generation_matched,
            "fingerprint_matched": self.fingerprint_matched,
            "consistent": self.consistent,
            "note": self.note,
        }
