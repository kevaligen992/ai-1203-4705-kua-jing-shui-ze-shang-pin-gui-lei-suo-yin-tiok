"""跨境税则商品归类索引编排门面：串联解析、修订库、影子发布、撤单回滚、检索比对与审计。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from customs_hs_bulletin.chapter_bm25_engine.service import ChapterBm25Engine
from customs_hs_bulletin.customs_replay_audit.service import CustomsReplayAuditService
from customs_hs_bulletin.duty_conflict_check.service import DutyConflictChecker
from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.ruling_revoke_mgr.contracts import RevocationRequest
from customs_hs_bulletin.ruling_revoke_mgr.service import RulingRevocationManager
from customs_hs_bulletin.shadow_index_pub.service import (
    ShadowIndexPublisher,
    compute_config_fingerprint,
)
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


def _load_json_file(path: str | Path, fallback: dict[str, Any]) -> dict[str, Any]:
    file_path = Path(path)
    if file_path.is_file():
        return json.loads(file_path.read_text(encoding="utf-8"))
    return dict(fallback)


class CustomsBulletinPipeline:
    """统一管理税则增量接入、双版本影子比对、撤单回滚、检索与审计落盘。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        snapshot_dir: str | Path | None = None,
        policy_path: str | Path | None = None,
        weights_path: str | Path | None = None,
    ) -> None:
        base = Path.cwd()
        self.db_path = Path(db_path or os.environ.get("CUSTOMS_DB_PATH") or (base / "runtime" / "tariff_bulletin.sqlite3"))
        self.snapshot_dir = Path(snapshot_dir or os.environ.get("CUSTOMS_SNAPSHOT_DIR") or (base / "runtime" / "snapshots"))
        resolved_policy = policy_path or os.environ.get("CUSTOMS_POLICY_PATH") or (base / "configs" / "tariff_policy.json")
        resolved_weights = weights_path or os.environ.get("CUSTOMS_WEIGHTS_PATH") or (base / "configs" / "bm25_weights.json")

        self.policy_config = _load_json_file(
            resolved_policy,
            {
                "policy_version": "2026.06",
                "default_as_of_date": "2026-06-30",
                "hs_code_lengths": [6, 8, 10],
                "max_duty_jump_pct": 5.0,
            },
        )
        self.weights_config = _load_json_file(
            resolved_weights,
            {
                "config_version": "rank-2026.06",
                "k1": 1.35,
                "b": 0.72,
                "title_boost": 2.1,
                "chapter_boost": 1.4,
                "fusion_method": "zscore_calibrated",
                "bm25_weight": 0.62,
                "semantic_weight": 0.38,
                "ips_decay": 0.85,
                "rrf_k": 60,
                "top_k": 5,
            },
        )

        self.gateway = TariffSqliteGateway(self.db_path)
        allowed_lengths = tuple(int(v) for v in self.policy_config.get("hs_code_lengths", [6, 8, 10]))
        self.ingest_service = TariffEntryIngestService(allowed_hs_lengths=allowed_lengths)
        self.vault_service = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault_service)
        self.revoke_mgr = RulingRevocationManager(self.gateway, self.vault_service, self.publisher)
        self.search_engine = ChapterBm25Engine(self.publisher)
        self.conflict_checker = DutyConflictChecker(
            self.search_engine,
            max_duty_jump_pct=float(self.policy_config.get("max_duty_jump_pct", 5.0)),
        )
        self.audit_service = CustomsReplayAuditService(self.gateway, self.snapshot_dir)

    def ingest_rows(
        self,
        batch_id: str,
        source_label: str,
        raw_rows: Sequence[dict[str, Any]],
        supersede_previous: bool = False,
    ) -> dict[str, Any]:
        """执行税则解析、冲突归因与修订库持久化。"""
        report = self.ingest_service.ingest_rows(raw_rows)
        commit_res = self.vault_service.commit_revision_batch(
            batch_id=batch_id,
            source_label=source_label,
            entries=report.accepted,
            conflict_count=len(report.conflicts),
            rejected_count=len(report.rejected),
            supersede_previous=supersede_previous,
        )
        return {
            "ingest": report.to_dict(),
            "vault_commit": commit_res.to_dict(),
        }

    def ingest_jsonl_file(
        self,
        batch_id: str,
        jsonl_path: str | Path,
        supersede_previous: bool = False,
    ) -> dict[str, Any]:
        """从 JSONL 文件批量导入税则子目修订包。"""
        rows = self.ingest_service.load_jsonl(jsonl_path)
        return self.ingest_rows(
            batch_id=batch_id,
            source_label=Path(jsonl_path).name,
            raw_rows=rows,
            supersede_previous=supersede_previous,
        )

    def publish_index(
        self,
        as_of_date: str | None = None,
        role: str = "active",
        note: str = "",
        weights_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """基于指定生效日期发布正式版或影子版税则索引世代。"""
        effective_date = as_of_date or str(self.policy_config.get("default_as_of_date", "2026-06-30"))
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        snapshot = self.publisher.publish_generation(
            as_of_date=effective_date,
            config=merged_weights,
            role=role,
            note=note,
        )
        return snapshot.to_summary()

    def compare_active_and_shadow(
        self,
        queries: Sequence[str],
        weights_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """对当前正式世代与影子世代做归类差异校验与放行评估。"""
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)
        active_snap = self.publisher.load_snapshot(config=merged_weights, role="active")
        shadow_snap = self.publisher.load_snapshot(config=merged_weights, role="shadow")
        report = self.conflict_checker.compare_snapshots(
            active_snapshot=active_snap,
            shadow_snapshot=shadow_snap,
            queries=queries,
            config=merged_weights,
        )
        return report.to_dict()

    def promote_shadow(self, shadow_generation_id: int, note: str = "promote verified shadow") -> dict[str, Any]:
        """将已通过比对的影子世代提升为正式生效世代。"""
        snap = self.publisher.promote_shadow_to_active(
            shadow_generation_id=shadow_generation_id,
            config=self.weights_config,
            note=note,
        )
        return snap.to_summary()

    def revoke_rulings(
        self,
        ticket_id: str,
        operator: str,
        reason: str,
        revoked_ruling_ids: Sequence[str],
        rollback_to_generation: int,
        merge_strategy: str = "scope_gap_fill",
    ) -> dict[str, Any]:
        """执行作废裁定撤单并回滚至指定安全世代（新世代号严格递增）。

        同一 ``ticket_id`` 的重复/超时重试由撤单管理器幂等返回原回执，
        不会重复插入撤单记录或签发新世代。
        """
        req = RevocationRequest(
            ticket_id=ticket_id,
            operator=operator,
            reason=reason,
            revoked_ruling_ids=tuple(revoked_ruling_ids),
            rollback_to_generation=int(rollback_to_generation),
            merge_strategy=str(merge_strategy or "scope_gap_fill"),
        )
        outcome = self.revoke_mgr.revoke_and_rollback(req, config=self.weights_config)
        return outcome.to_dict()

    def get_revocation_by_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        """按工单号回读首次撤单回执（供超时重试方核对原回执）。"""
        record = self.revoke_mgr.get_revocation_by_ticket(ticket_id)
        return record.to_dict() if record is not None else None

    def list_revocations(self) -> list[dict[str, Any]]:
        """列出全部撤单工单回执及其范围合并裁决。"""
        return [record.to_dict() for record in self.revoke_mgr.list_revocations()]

    def verify_receipt_version_basis(self, receipt_id: str) -> dict[str, Any]:
        """核验审计回执的归类世代与撤单版本是否指向同一版本依据。"""
        receipt = self.audit_service.get_receipt(receipt_id)
        if receipt is None:
            return {"receipt_id": receipt_id, "found": False, "consistent": False}
        meta = self.publisher.get_generation_meta(receipt.active_generation)
        generation_exists = meta is not None
        # 正式世代行上的撤单版本戳由撤单事务原子回写；回执版本号与该戳一致即同版
        stamp_matched = meta is not None and meta.revocation_version == receipt.revocation_version
        return {
            "receipt_id": receipt_id,
            "found": True,
            "active_generation": receipt.active_generation,
            "receipt_revocation_version": receipt.revocation_version,
            "generation_revocation_version": meta.revocation_version if meta else None,
            "generation_role": meta.role if meta else None,
            "generation_exists": generation_exists,
            "stamp_matched": stamp_matched,
            "consistent": generation_exists and (meta.role != "active" or stamp_matched),
        }

    def classify_and_audit(
        self,
        query_text: str,
        role: str = "active",
        chapter_hint: str | None = None,
        top_k: int | None = None,
        weights_override: dict[str, Any] | None = None,
        exposure_positions: dict[str, int] | None = None,
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """执行税则归类检索，可选持久化绑定世代与撤单版本的审计回执。

        世代选择、撤单版本读取、检索与回执落盘在同一进程版本锁内完成，并把检索
        固定到捕获的世代 ID：即使撤单/新版发布并发，归类结果与回执依据也必然同版。
        """
        merged_weights = dict(self.weights_config)
        if weights_override:
            merged_weights.update(weights_override)

        with self.gateway.version_lock:
            basis_meta = self.publisher.get_current_meta(role)
            if basis_meta is None:
                raise ValueError(f"NO_PUBLISHED_GENERATION:{role}")
            # 与归类世代同一一致点采样撤单版本，杜绝“结果属旧世代、回执记新版本”
            basis_rev_version = self.revoke_mgr.latest_revocation_version()
            response = self.search_engine.classify(
                query_text=query_text,
                config=merged_weights,
                role=role,
                generation_id=basis_meta.generation_id,
                chapter_hint=chapter_hint,
                top_k=top_k,
                exposure_positions=exposure_positions,
            )
            receipt = None
            if record_audit:
                receipt = self.audit_service.record_classification_receipt(
                    response=response,
                    revocation_version=basis_rev_version,
                )

        version_basis = {
            "role": role,
            "generation_id": response.generation_id,
            "pinned_generation_id": basis_meta.generation_id,
            "revocation_version": basis_rev_version,
            "generation_revocation_stamp": basis_meta.revocation_version,
            "config_fingerprint": response.config_fingerprint,
            "same_version": response.generation_id == basis_meta.generation_id,
        }
        result: dict[str, Any] = {
            "classification": response.to_dict(),
            "version_basis": version_basis,
        }
        if receipt is not None:
            result["audit_receipt"] = {
                "receipt_id": receipt.receipt_id,
                "active_generation": receipt.active_generation,
                "revocation_version": receipt.revocation_version,
                "config_fingerprint": receipt.config_fingerprint,
                "snapshot_path": receipt.snapshot_path,
                "version_basis_same": (
                    receipt.active_generation == response.generation_id
                    and receipt.revocation_version == basis_rev_version
                ),
            }
        return result

    def system_status(self) -> dict[str, Any]:
        """回读当前持久化状态：WAL 模式、世代历史、撤单记录、审计回执数。"""
        active_meta = self.publisher.get_current_meta("active")
        shadow_meta = self.publisher.get_current_meta("shadow")
        tombstone_count = len(self.vault_service.list_revoked_tombstone_ids())
        return {
            "db_path": str(self.db_path),
            "journal_mode": self.gateway.journal_mode(),
            "config_fingerprint": compute_config_fingerprint(self.weights_config),
            "active_generation": active_meta.to_dict() if active_meta else None,
            "shadow_generation": shadow_meta.to_dict() if shadow_meta else None,
            "total_generations": len(self.publisher.list_generations()),
            "revocation_count": len(self.revoke_mgr.list_revocations()),
            "latest_revocation_version": self.revoke_mgr.latest_revocation_version(),
            "revoked_tombstone_count": tombstone_count,
            "monotonic_generations_ok": self.revoke_mgr.verify_monotonic_generations(),
            "revision_batches": self.vault_service.list_batches(),
            "recent_receipts": [r.receipt_id for r in self.audit_service.list_receipts(limit=10)],
        }
