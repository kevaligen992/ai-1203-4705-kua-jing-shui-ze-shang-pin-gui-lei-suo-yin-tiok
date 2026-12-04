"""M2 税则修订库服务：SQLite WAL 持久化、生效区间重叠检测与按日过滤查询。"""

from __future__ import annotations

import json
from typing import Iterable

from customs_hs_bulletin.hs_revision_vault.contracts import (
    BatchCommitResult,
    OverlapAlert,
    StoredTariffRuling,
)
from customs_hs_bulletin.tariff_db import TariffSqliteGateway, utc_now_iso
from customs_hs_bulletin.tariff_entry_ingest.contracts import TariffEntryRecord


def format_window(start: str, end: str, mode: str) -> str:
    """以显式开闭括号标记生效区间。"""
    closing = ")" if mode == "half_open" else "]"
    return f"[{start}, {end}{closing}"


def intervals_overlap(
    left_start: str,
    left_end: str,
    right_start: str,
    right_end: str,
    left_mode: str = "half_open",
    right_mode: str = "half_open",
) -> tuple[bool, str, str]:
    """根据开闭区间声明判定两个生效时间窗是否重叠。

    半开区间 [a, b) 与 [b, c) 相接不重叠；若两端均为闭区间 [a, b] 与 [b, c] 则端点 b 重叠。
    """
    overlap_start = max(left_start, right_start)
    overlap_end = min(left_end, right_end)
    if overlap_start < overlap_end:
        return True, overlap_start, overlap_end
    if overlap_start == overlap_end:
        # 仅当两个区间在重合点处均包含该端点时才构成重叠
        left_contains = (left_start == overlap_start) or (left_end == overlap_end and left_mode == "closed")
        right_contains = (right_start == overlap_start) or (right_end == overlap_end and right_mode == "closed")
        if left_contains and right_contains:
            return True, overlap_start, overlap_end
    return False, "", ""


def is_effective_on(
    effective_from: str,
    effective_to: str,
    as_of_date: str,
    interval_mode: str = "half_open",
) -> bool:
    """判定指定裁定在查询截止日 as_of_date 是否已生效（防未来裁定提前生效）。"""
    if interval_mode == "closed":
        return effective_from <= as_of_date <= effective_to
    return effective_from <= as_of_date < effective_to


class HsRevisionVaultService:
    """税则修订增量包 SQLite WAL 持久化与生效窗冲突检测服务。"""

    def __init__(self, gateway: TariffSqliteGateway) -> None:
        self.gateway = gateway

    def _row_to_ruling(self, row: dict) -> StoredTariffRuling:
        return StoredTariffRuling(
            ruling_id=str(row["ruling_id"]),
            batch_id=str(row["batch_id"]),
            hs_code=str(row["hs_code"]),
            chapter=str(row["chapter"]),
            goods_name=str(row["goods_name"]),
            spec_notes=str(row["spec_notes"]),
            mfn_rate=float(row["mfn_rate"]),
            effective_from=str(row["effective_from"]),
            effective_to=str(row["effective_to"]),
            interval_mode=str(row["interval_mode"]),
            priority=int(row["priority"]),
            status=str(row["status"]),
        )

    def detect_overlaps(
        self,
        incoming_entries: Iterable[TariffEntryRecord],
        existing_rulings: Iterable[StoredTariffRuling],
    ) -> tuple[OverlapAlert, ...]:
        """检查新修订包内部以及与库内活跃裁定之间的同 HS 编码生效期重叠。"""
        incoming_list = list(incoming_entries)
        existing_list = [r for r in existing_rulings if r.status == "active"]
        alerts: list[OverlapAlert] = []

        # 1. 与库内已有活跃裁定比对
        for inc in incoming_list:
            for ext in existing_list:
                if ext.hs_code != inc.hs_code or ext.ruling_id == inc.ruling_id:
                    continue
                hit, ov_start, ov_end = intervals_overlap(
                    inc.effective_from,
                    inc.effective_to,
                    ext.effective_from,
                    ext.effective_to,
                    inc.interval_mode,
                    ext.interval_mode,
                )
                if hit:
                    alerts.append(
                        OverlapAlert(
                            hs_code=inc.hs_code,
                            incoming_ruling_id=inc.ruling_id,
                            existing_ruling_id=ext.ruling_id,
                            incoming_window=format_window(inc.effective_from, inc.effective_to, inc.interval_mode),
                            existing_window=format_window(ext.effective_from, ext.effective_to, ext.interval_mode),
                            interval_mode=f"{inc.interval_mode}/{ext.interval_mode}",
                            overlap_start=ov_start,
                            overlap_end=ov_end,
                        )
                    )

        # 2. 新修订包内部两两比对
        for i in range(len(incoming_list)):
            for j in range(i + 1, len(incoming_list)):
                left = incoming_list[i]
                right = incoming_list[j]
                if left.hs_code != right.hs_code:
                    continue
                hit, ov_start, ov_end = intervals_overlap(
                    left.effective_from,
                    left.effective_to,
                    right.effective_from,
                    right.effective_to,
                    left.interval_mode,
                    right.interval_mode,
                )
                if hit:
                    alerts.append(
                        OverlapAlert(
                            hs_code=left.hs_code,
                            incoming_ruling_id=right.ruling_id,
                            existing_ruling_id=left.ruling_id,
                            incoming_window=format_window(right.effective_from, right.effective_to, right.interval_mode),
                            existing_window=format_window(left.effective_from, left.effective_to, left.interval_mode),
                            interval_mode=f"{right.interval_mode}/{left.interval_mode}",
                            overlap_start=ov_start,
                            overlap_end=ov_end,
                        )
                    )

        return tuple(alerts)

    def commit_revision_batch(
        self,
        batch_id: str,
        source_label: str,
        entries: Iterable[TariffEntryRecord],
        conflict_count: int = 0,
        rejected_count: int = 0,
        supersede_previous: bool = False,
    ) -> BatchCommitResult:
        """持久化税则修订增量包并标记任何生效区间重叠。"""
        entry_list = list(entries)
        existing_active = self.list_rulings(status="active")
        overlaps = self.detect_overlaps(entry_list, existing_active)
        overlap_ruling_ids = {alert.incoming_ruling_id for alert in overlaps}
        now_ts = utc_now_iso()

        with self.gateway.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO revision_batches
                (batch_id, source_label, ingested_at, accepted_count, conflict_count, rejected_count, overlap_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    source_label,
                    now_ts,
                    len(entry_list),
                    conflict_count,
                    rejected_count,
                    len(overlaps),
                ),
            )
            for item in entry_list:
                if supersede_previous and item.ruling_id in overlap_ruling_ids:
                    conn.execute(
                        """
                        UPDATE tariff_rulings
                        SET status = 'superseded'
                        WHERE hs_code = ? AND ruling_id != ? AND status = 'active'
                        """,
                        (item.hs_code, item.ruling_id),
                    )
                    item_status = "active"
                else:
                    item_status = "overlap_flagged" if item.ruling_id in overlap_ruling_ids else "active"

                conn.execute(
                    """
                    INSERT OR REPLACE INTO tariff_rulings
                    (ruling_id, batch_id, hs_code, chapter, goods_name, spec_notes, mfn_rate,
                     effective_from, effective_to, interval_mode, priority, status, raw_payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.ruling_id,
                        batch_id,
                        item.hs_code,
                        item.chapter,
                        item.goods_name,
                        item.spec_notes,
                        item.mfn_rate,
                        item.effective_from,
                        item.effective_to,
                        item.interval_mode,
                        item.priority,
                        item_status,
                        json.dumps(item.to_dict(), ensure_ascii=False),
                        now_ts,
                    ),
                )

        blocked = bool(overlaps) and not supersede_previous
        return BatchCommitResult(
            batch_id=batch_id,
            source_label=source_label,
            stored_count=len(entry_list),
            overlap_alerts=overlaps,
            blocked_for_promotion=blocked,
        )

    def list_rulings(
        self,
        status: str | None = None,
        as_of_date: str | None = None,
        ruling_ids: Iterable[str] | None = None,
    ) -> list[StoredTariffRuling]:
        """查询税则裁定列表，支持按状态、指定 ID 集合或查询生效日过滤。"""
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if ruling_ids is not None:
            id_list = list(ruling_ids)
            if not id_list:
                return []
            placeholders = ",".join("?" for _ in id_list)
            clauses.append(f"ruling_id IN ({placeholders})")
            params.extend(id_list)

        sql = "SELECT * FROM tariff_rulings"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY hs_code ASC, priority DESC, ruling_id ASC"
        rows = self.gateway.fetch_all(sql, tuple(params))
        rulings = [self._row_to_ruling(row) for row in rows]
        if as_of_date is not None:
            rulings = [
                r
                for r in rulings
                if is_effective_on(r.effective_from, r.effective_to, as_of_date, r.interval_mode)
            ]
        return rulings

    def update_ruling_statuses(self, ruling_ids: Iterable[str], new_status: str) -> int:
        """批量更新裁定状态（如撤单作废或回滚恢复）。"""
        id_list = list(ruling_ids)
        if not id_list:
            return 0
        placeholders = ",".join("?" for _ in id_list)
        with self.gateway.transaction() as conn:
            cur = conn.execute(
                f"UPDATE tariff_rulings SET status = ? WHERE ruling_id IN ({placeholders})",
                tuple([new_status, *id_list]),
            )
            return int(cur.rowcount)

    def list_batches(self) -> list[dict]:
        """列出已持久化的全部税则修订批次。"""
        return self.gateway.fetch_all("SELECT * FROM revision_batches ORDER BY ingested_at DESC")
