"""M4 作废裁定撤单回滚服务：保证回滚后索引世代严格单调递增并保留撤单原因。"""

from __future__ import annotations

import json
from typing import Any

from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.ruling_revoke_mgr.contracts import (
    RevocationOutcome,
    RevocationRecord,
    RevocationRequest,
)
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway, utc_now_iso


class RulingRevocationManager:
    """管理作废裁定撤单、回滚至安全基线世代并维持世代号单调递增。"""

    def __init__(
        self,
        gateway: TariffSqliteGateway,
        vault: HsRevisionVaultService,
        publisher: ShadowIndexPublisher,
    ) -> None:
        self.gateway = gateway
        self.vault = vault
        self.publisher = publisher

    def _row_to_record(self, row: dict[str, Any]) -> RevocationRecord:
        return RevocationRecord(
            revocation_id=int(row["revocation_id"]),
            ticket_id=str(row["ticket_id"]),
            operator=str(row["operator"]),
            reason=str(row["reason"]),
            revoked_ruling_ids=tuple(json.loads(str(row["revoked_ids_json"]))),
            from_generation=int(row["from_generation"]),
            rollback_target_generation=int(row["rollback_target_generation"]),
            new_generation=int(row["new_generation"]),
            created_at=str(row["created_at"]),
        )

    def revoke_and_rollback(
        self,
        request: RevocationRequest,
        config: dict[str, Any],
    ) -> RevocationOutcome:
        """执行作废裁定撤单并回滚至指定基线世代，同时签发严格更大的新世代编号。"""
        if not request.ticket_id.strip():
            raise ValueError("REVOCATION_TICKET_ID_REQUIRED")
        if not request.reason.strip():
            raise ValueError("REVOCATION_REASON_REQUIRED")
        if not request.revoked_ruling_ids:
            raise ValueError("REVOKED_RULING_IDS_EMPTY")

        current_active = self.publisher.get_current_meta("active")
        if current_active is None:
            raise ValueError("NO_ACTIVE_GENERATION_TO_ROLLBACK")

        target_meta = self.publisher.get_generation_meta(request.rollback_to_generation)
        if target_meta is None:
            raise ValueError(f"TARGET_GENERATION_NOT_FOUND:{request.rollback_to_generation}")
        if target_meta.generation_id > current_active.generation_id:
            raise ValueError("ROLLBACK_TARGET_CANNOT_EXCEED_CURRENT_GENERATION")

        revoked_set = set(current_active.revoked_ids) | set(request.revoked_ruling_ids)
        # 1. 将作废裁定在修订库中置为 revoked
        updated_count = self.vault.update_ruling_statuses(request.revoked_ruling_ids, "revoked")

        # 2. 恢复目标世代中的非作废裁定集合（保证被取代但未作废的旧条目恢复为 active）
        restored_ids = [rid for rid in target_meta.ruling_ids if rid not in revoked_set]
        if restored_ids:
            self.vault.update_ruling_statuses(restored_ids, "active")

        # 3. 清理内存陈旧缓存（防止回滚后命中旧世代缓存）
        cleared_cache = self.publisher.invalidate_cache(reason=f"revoke:{request.ticket_id}")

        # 4. 发布全新且严格单调递增的正式世代（绝不回退或复用旧世代号）
        note = (
            f"rollback ticket={request.ticket_id} target_gen={target_meta.generation_id} "
            f"reason={request.reason}"
        )
        new_snapshot = self.publisher.publish_generation(
            as_of_date=current_active.as_of_date,
            config=config,
            role="active",
            note=note,
            explicit_ruling_ids=restored_ids,
            revoked_ids=sorted(revoked_set),
            parent_generation=current_active.generation_id,
        )
        new_gen_id = new_snapshot.meta.generation_id
        if new_gen_id <= current_active.generation_id:
            raise RuntimeError("GENERATION_MONOTONICITY_VIOLATED")

        now_ts = utc_now_iso()
        with self.gateway.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO ruling_revocations
                (ticket_id, operator, reason, revoked_ids_json, from_generation,
                 rollback_target_generation, new_generation, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.ticket_id.strip(),
                    request.operator.strip() or "system",
                    request.reason.strip(),
                    json.dumps(sorted(request.revoked_ruling_ids), ensure_ascii=False),
                    current_active.generation_id,
                    target_meta.generation_id,
                    new_gen_id,
                    now_ts,
                ),
            )
            rev_id = int(cur.lastrowid)

        record = RevocationRecord(
            revocation_id=rev_id,
            ticket_id=request.ticket_id.strip(),
            operator=request.operator.strip() or "system",
            reason=request.reason.strip(),
            revoked_ruling_ids=tuple(sorted(request.revoked_ruling_ids)),
            from_generation=current_active.generation_id,
            rollback_target_generation=target_meta.generation_id,
            new_generation=new_gen_id,
            created_at=now_ts,
        )
        return RevocationOutcome(
            record=record,
            active_ruling_ids=new_snapshot.meta.ruling_ids,
            cleared_cache_entries=cleared_cache,
            revoked_rows_updated=updated_count,
        )

    def latest_revocation_version(self) -> int:
        """返回最新撤单版本号（尚无撤单时返回 0）。"""
        row = self.gateway.fetch_one("SELECT MAX(revocation_id) AS max_id FROM ruling_revocations")
        if not row or row["max_id"] is None:
            return 0
        return int(row["max_id"])

    def list_revocations(self) -> list[RevocationRecord]:
        """按时间顺序列出所有撤单与回滚记录，保留完整原因链。"""
        rows = self.gateway.fetch_all("SELECT * FROM ruling_revocations ORDER BY revocation_id ASC")
        return [self._row_to_record(row) for row in rows]

    def verify_monotonic_generations(self) -> bool:
        """核验历史上每次回滚产生的新世代号均严格大于回滚前世代号。"""
        for rec in self.list_revocations():
            if rec.new_generation <= rec.from_generation:
                return False
        return True
