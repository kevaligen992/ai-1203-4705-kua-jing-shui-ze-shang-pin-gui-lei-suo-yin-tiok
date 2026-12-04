"""M7 税则归类审计回执服务：SQLite WAL 持久化与原子临时文件 JSON 导出。"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from customs_hs_bulletin.chapter_bm25_engine.contracts import ClassificationResponse
from customs_hs_bulletin.customs_replay_audit.contracts import (
    AuditReceipt,
    ReplayVerification,
)
from customs_hs_bulletin.duty_conflict_check.contracts import ShadowComparisonReport
from customs_hs_bulletin.tariff_db import (
    TariffSqliteGateway,
    atomic_write_json,
    utc_now_iso,
)


class CustomsReplayAuditService:
    """记录绑定税则世代与撤单版本的归类审计回执，并支持原子 JSON 快照导出与重放验证。"""

    def __init__(self, gateway: TariffSqliteGateway, snapshot_dir: str | Path) -> None:
        self.gateway = gateway
        self.snapshot_dir = Path(snapshot_dir)
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)

    def _row_to_receipt(self, row: dict[str, Any]) -> AuditReceipt:
        return AuditReceipt(
            receipt_id=str(row["receipt_id"]),
            query_text=str(row["query_text"]),
            as_of_date=str(row["as_of_date"]),
            active_generation=int(row["active_generation"]),
            shadow_generation=int(row["shadow_generation"]) if row["shadow_generation"] is not None else None,
            revocation_version=int(row["revocation_version"]),
            config_fingerprint=str(row["config_fingerprint"]),
            top_hs_code=str(row["top_hs_code"]) if row["top_hs_code"] is not None else None,
            status_code=str(row["status_code"]),
            snapshot_path=str(row["snapshot_path"]),
            created_at=str(row["created_at"]),
            payload=json.loads(str(row["payload_json"])),
        )

    def record_classification_receipt(
        self,
        response: ClassificationResponse,
        revocation_version: int,
        shadow_report: ShadowComparisonReport | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> AuditReceipt:
        """持久化归类审计回执并原子写入带校验摘要的 JSON 快照文件。"""
        receipt_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        top_hs = response.candidates[0].hs_code if response.candidates else None
        shadow_gen = shadow_report.shadow_generation if shadow_report is not None else None

        payload: dict[str, Any] = {
            "receipt_id": receipt_id,
            "created_at": created_at,
            "active_generation": response.generation_id,
            "shadow_generation": shadow_gen,
            "revocation_version": revocation_version,
            "config_fingerprint": response.config_fingerprint,
            "classification": response.to_dict(),
        }
        if shadow_report is not None:
            payload["shadow_comparison"] = shadow_report.to_dict()
        if extra_metadata:
            payload["metadata"] = dict(extra_metadata)

        canonical_bytes = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        payload["payload_sha256"] = hashlib.sha256(canonical_bytes).hexdigest()

        snapshot_file = self.snapshot_dir / f"{receipt_id}.json"
        atomic_write_json(snapshot_file, payload)

        with self.gateway.transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_receipts
                (receipt_id, query_text, as_of_date, active_generation, shadow_generation,
                 revocation_version, config_fingerprint, top_hs_code, status_code,
                 payload_json, snapshot_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    response.query_text,
                    response.as_of_date,
                    response.generation_id,
                    shadow_gen,
                    revocation_version,
                    response.config_fingerprint,
                    top_hs,
                    response.status_code,
                    json.dumps(payload, ensure_ascii=False),
                    str(snapshot_file),
                    created_at,
                ),
            )

        return AuditReceipt(
            receipt_id=receipt_id,
            query_text=response.query_text,
            as_of_date=response.as_of_date,
            active_generation=response.generation_id,
            shadow_generation=shadow_gen,
            revocation_version=revocation_version,
            config_fingerprint=response.config_fingerprint,
            top_hs_code=top_hs,
            status_code=response.status_code,
            snapshot_path=str(snapshot_file),
            created_at=created_at,
            payload=payload,
        )

    def get_receipt(self, receipt_id: str) -> AuditReceipt | None:
        """按回执编号查询持久化审计记录。"""
        row = self.gateway.fetch_one(
            "SELECT * FROM audit_receipts WHERE receipt_id = ?",
            (receipt_id,),
        )
        return self._row_to_receipt(row) if row is not None else None

    def list_receipts(self, limit: int = 50) -> list[AuditReceipt]:
        """按创建时间倒序返回最近的审计回执列表。"""
        rows = self.gateway.fetch_all(
            "SELECT * FROM audit_receipts ORDER BY created_at DESC, receipt_id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [self._row_to_receipt(row) for row in rows]

    def export_state_snapshot(self, file_name: str, summary_payload: dict[str, Any]) -> Path:
        """原子导出全局索引与审计状态快照到指定 JSON 文件。"""
        target = self.snapshot_dir / file_name
        enriched = {
            "exported_at": utc_now_iso(),
            "receipt_count": len(self.list_receipts(limit=500)),
            **summary_payload,
        }
        return atomic_write_json(target, enriched)

    def verify_replay(
        self,
        receipt: AuditReceipt,
        replayed_response: ClassificationResponse,
    ) -> ReplayVerification:
        """核验按审计回执指定世代重放的结果与历史落盘回执是否一致。"""
        replayed_hs = replayed_response.candidates[0].hs_code if replayed_response.candidates else None
        gen_ok = replayed_response.generation_id == receipt.active_generation
        fp_ok = replayed_response.config_fingerprint == receipt.config_fingerprint
        hs_ok = replayed_hs == receipt.top_hs_code
        consistent = gen_ok and fp_ok and hs_ok
        if consistent:
            note = "重放世代、配置指纹与首选 HS 编码均与落盘回执完全一致"
        else:
            note = (
                f"重放存在偏差(gen_ok={gen_ok}, fp_ok={fp_ok}, "
                f"expected={receipt.top_hs_code}, got={replayed_hs})"
            )
        return ReplayVerification(
            receipt_id=receipt.receipt_id,
            expected_hs_code=receipt.top_hs_code,
            replayed_hs_code=replayed_hs,
            generation_matched=gen_ok,
            fingerprint_matched=fp_ok,
            consistent=consistent,
            note=note,
        )
