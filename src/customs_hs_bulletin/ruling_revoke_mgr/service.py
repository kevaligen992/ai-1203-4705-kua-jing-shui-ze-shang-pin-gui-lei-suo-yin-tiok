"""M4 作废裁定撤单回滚服务：范围感知缺口合并、工单幂等与世代单调递增。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.ruling_revoke_mgr.contracts import (
    RevocationOutcome,
    RevocationRecord,
    RevocationRequest,
    ScopeMergePlan,
)
from customs_hs_bulletin.ruling_revoke_mgr.scope_reconcile import reconcile_scope_merge
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway, utc_now_iso


class RulingRevocationManager:
    """管理作废裁定撤单、范围感知回滚与新世代签发。

    关键保证：

    * 同一 ``ticket_id`` 的超时重试返回首次原回执，不新增撤单记录、不重复换版；
    * 已作废裁定写入持久墓碑，增量包重传不能令其复活或参与候选排序；
    * 回滚采用“保留当前正式世代的后来裁定 + 有效旧裁定补缺口”的范围合并，
      不全量恢复旧版挤掉后来裁定；
    * 整个撤单序列在网关 ``version_lock`` 内完成，与并发发布/归类共享同一版本点。
    """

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
        merge_raw = row["scope_merge_json"] if "scope_merge_json" in row.keys() else None
        try:
            scope_merge = json.loads(str(merge_raw)) if merge_raw else {}
        except (TypeError, json.JSONDecodeError):
            scope_merge = {}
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
            scope_merge=scope_merge if isinstance(scope_merge, dict) else {},
        )

    def get_revocation_by_ticket(self, ticket_id: str) -> RevocationRecord | None:
        """按撤单工单号读取首次落盘的撤单回执（幂等重试依据）。"""
        row = self.gateway.fetch_one(
            "SELECT * FROM ruling_revocations WHERE ticket_id = ?",
            (ticket_id.strip(),),
        )
        return self._row_to_record(row) if row is not None else None

    def _build_replay_outcome(self, record: RevocationRecord) -> RevocationOutcome:
        """用历史回执与原新世代元数据重建幂等重放结果（不触发任何换版）。"""
        meta = self.publisher.get_generation_meta(record.new_generation)
        active_ids = tuple(meta.ruling_ids) if meta is not None else ()
        return RevocationOutcome(
            record=record,
            active_ruling_ids=active_ids,
            cleared_cache_entries=0,
            revoked_rows_updated=0,
            idempotent_replay=True,
            scope_merge=record.scope_merge,
        )

    def revoke_and_rollback(
        self,
        request: RevocationRequest,
        config: dict[str, Any],
    ) -> RevocationOutcome:
        """执行作废裁定撤单与范围合并回滚，签发严格更大的新正式世代。"""
        ticket_id = request.ticket_id.strip()
        if not ticket_id:
            raise ValueError("REVOCATION_TICKET_ID_REQUIRED")
        if not request.reason.strip():
            raise ValueError("REVOCATION_REASON_REQUIRED")
        if not request.revoked_ruling_ids:
            raise ValueError("REVOKED_RULING_IDS_EMPTY")

        # 进程内串行化撤单/发布/归类的版本选择，幂等查重也在锁内完成
        with self.gateway.version_lock:
            existing = self.get_revocation_by_ticket(ticket_id)
            if existing is not None:
                # 同一工单超时重试：原样返回首次回执，绝不重复换版
                return self._build_replay_outcome(existing)

            current_active = self.publisher.get_current_meta("active")
            if current_active is None:
                raise ValueError("NO_ACTIVE_GENERATION_TO_ROLLBACK")

            target_meta = self.publisher.get_generation_meta(request.rollback_to_generation)
            if target_meta is None:
                raise ValueError(f"TARGET_GENERATION_NOT_FOUND:{request.rollback_to_generation}")
            if target_meta.generation_id > current_active.generation_id:
                raise ValueError("ROLLBACK_TARGET_CANNOT_EXCEED_CURRENT_GENERATION")

            requested_ids = tuple(dict.fromkeys(rid.strip() for rid in request.revoked_ruling_ids if rid.strip()))
            tombstone_ids = self.vault.list_revoked_tombstone_ids()
            cumulative_revoked = (
                set(current_active.revoked_ids)
                | set(target_meta.revoked_ids)
                | set(tombstone_ids)
                | set(requested_ids)
            )

            # ---- 范围对账：保留后来裁定 + 有效旧裁定补缺口（不全量恢复旧版）----
            current_rows = {
                r.ruling_id: r for r in self.vault.list_rulings(ruling_ids=current_active.ruling_ids)
            }
            target_rows = {
                r.ruling_id: r for r in self.vault.list_rulings(ruling_ids=target_meta.ruling_ids)
            }
            revoked_rows = {r.ruling_id: r for r in self.vault.list_rulings(ruling_ids=requested_ids)}
            plan: ScopeMergePlan = reconcile_scope_merge(
                ticket_id=ticket_id,
                as_of_date=current_active.as_of_date,
                current_meta=current_active,
                target_meta=target_meta,
                revoked_request_ids=requested_ids,
                current_rows=current_rows,
                target_rows=target_rows,
                revoked_rows=revoked_rows,
                tombstone_ids=tombstone_ids,
            )

            # ---- 持久化作废墓碑与裁定状态 ----
            self.vault.add_revoked_tombstones(
                requested_ids,
                ticket_id=ticket_id,
                reason=request.reason.strip(),
            )
            updated_count = self.vault.update_ruling_statuses(requested_ids, "revoked")
            if plan.gap_fill_ids:
                # 仅把判定为“补缺口”的有效旧裁定从 superseded/其他状态恢复为 active；
                # 属于其他后来谱系的旧裁定保持原状态，绝不整批复活。
                self.vault.update_ruling_statuses(plan.gap_fill_ids, "active")

            # ---- 清理内存陈旧缓存并发布范围合并后的全新正式世代 ----
            cleared_cache = self.publisher.invalidate_cache(reason=f"revoke:{ticket_id}")
            note = (
                f"scope-merge ticket={ticket_id} target_gen={target_meta.generation_id} "
                f"current_gen={current_active.generation_id} "
                f"gap_fills={','.join(plan.gap_fill_ids) or '-'} "
                f"withheld={','.join(plan.withheld_ids) or '-'} reason={request.reason.strip()}"
            )
            new_snapshot = self.publisher.publish_generation(
                as_of_date=current_active.as_of_date,
                config=config,
                role="active",
                note=note,
                explicit_ruling_ids=plan.merged_ruling_ids,
                revoked_ids=sorted(cumulative_revoked),
                parent_generation=current_active.generation_id,
            )
            new_gen_id = new_snapshot.meta.generation_id
            if new_gen_id <= current_active.generation_id:
                raise RuntimeError("GENERATION_MONOTONICITY_VIOLATED")

            now_ts = utc_now_iso()
            record: RevocationRecord | None = None
            try:
                with self.gateway.transaction() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO ruling_revocations
                        (ticket_id, operator, reason, revoked_ids_json, from_generation,
                         rollback_target_generation, new_generation, scope_merge_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ticket_id,
                            request.operator.strip() or "system",
                            request.reason.strip(),
                            json.dumps(list(requested_ids), ensure_ascii=False),
                            current_active.generation_id,
                            target_meta.generation_id,
                            new_gen_id,
                            json.dumps(plan.to_dict(), ensure_ascii=False, sort_keys=True),
                            now_ts,
                        ),
                    )
                    rev_id = int(cur.lastrowid)
                    # 把新世代的撤单版本戳与本次撤单主键对齐：归类回执据此核验“同版”
                    conn.execute(
                        "UPDATE index_generations SET revocation_version = ? WHERE generation_id = ?",
                        (rev_id, new_gen_id),
                    )
                    conn.execute(
                        """
                        UPDATE revoked_ruling_tombstones
                        SET revocation_id = ?
                        WHERE ruling_id IN ({placeholders}) AND revocation_id IS NULL
                        """.format(placeholders=",".join("?" for _ in requested_ids)),
                        tuple([rev_id, *requested_ids]),
                    )
            except sqlite3.IntegrityError:
                # 跨进程/极端并发下工单唯一索引兜底：返回首次原回执
                existing = self.get_revocation_by_ticket(ticket_id)
                if existing is not None:
                    return self._build_replay_outcome(existing)
                raise

            record = RevocationRecord(
                revocation_id=rev_id,
                ticket_id=ticket_id,
                operator=request.operator.strip() or "system",
                reason=request.reason.strip(),
                revoked_ruling_ids=tuple(requested_ids),
                from_generation=current_active.generation_id,
                rollback_target_generation=target_meta.generation_id,
                new_generation=new_gen_id,
                created_at=now_ts,
                scope_merge=plan.to_dict(),
            )
            # 世代戳在发布后才回写，清掉刚物化的缓存，保证后续加载读到带版本戳的元数据
            self.publisher.invalidate_cache(reason=f"revoke-stamp:{ticket_id}")
            return RevocationOutcome(
                record=record,
                active_ruling_ids=new_snapshot.meta.ruling_ids,
                cleared_cache_entries=cleared_cache,
                revoked_rows_updated=updated_count,
                idempotent_replay=False,
                scope_merge=plan.to_dict(),
            )

    def latest_revocation_version(self) -> int:
        """返回最新撤单版本号（尚无撤单时返回 0）。"""
        return self.gateway.max_revocation_id()

    def list_revocations(self) -> list[RevocationRecord]:
        """按时间顺序列出所有撤单与回滚记录，保留完整原因链与范围合并裁决。"""
        rows = self.gateway.fetch_all("SELECT * FROM ruling_revocations ORDER BY revocation_id ASC")
        return [self._row_to_record(row) for row in rows]

    def verify_monotonic_generations(self) -> bool:
        """核验历史上每次回滚产生的新世代号均严格大于回滚前世代号。"""
        for rec in self.list_revocations():
            if rec.new_generation <= rec.from_generation:
                return False
        return True
