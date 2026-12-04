"""税则归类索引 SQLite WAL 持久化网关与原子快照工具。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS revision_batches (
        batch_id TEXT PRIMARY KEY,
        source_label TEXT NOT NULL,
        ingested_at TEXT NOT NULL,
        accepted_count INTEGER NOT NULL,
        conflict_count INTEGER NOT NULL,
        rejected_count INTEGER NOT NULL,
        overlap_count INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tariff_rulings (
        ruling_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        hs_code TEXT NOT NULL,
        chapter TEXT NOT NULL,
        goods_name TEXT NOT NULL,
        spec_notes TEXT NOT NULL,
        mfn_rate REAL NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT NOT NULL,
        interval_mode TEXT NOT NULL,
        priority INTEGER NOT NULL,
        status TEXT NOT NULL,
        raw_payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tariff_rulings_hs
    ON tariff_rulings(hs_code, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS index_generations (
        generation_id INTEGER PRIMARY KEY AUTOINCREMENT,
        role TEXT NOT NULL,
        parent_generation INTEGER,
        as_of_date TEXT NOT NULL,
        config_fingerprint TEXT NOT NULL,
        ruling_ids_json TEXT NOT NULL,
        revoked_ids_json TEXT NOT NULL,
        status TEXT NOT NULL,
        note TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ruling_revocations (
        revocation_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id TEXT NOT NULL,
        operator TEXT NOT NULL,
        reason TEXT NOT NULL,
        revoked_ids_json TEXT NOT NULL,
        from_generation INTEGER NOT NULL,
        rollback_target_generation INTEGER NOT NULL,
        new_generation INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_receipts (
        receipt_id TEXT PRIMARY KEY,
        query_text TEXT NOT NULL,
        as_of_date TEXT NOT NULL,
        active_generation INTEGER NOT NULL,
        shadow_generation INTEGER,
        revocation_version INTEGER NOT NULL,
        config_fingerprint TEXT NOT NULL,
        top_hs_code TEXT,
        status_code TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        snapshot_path TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """通过同目录临时文件 + fsync + os.replace 实现原子 JSON 落盘。"""
    destination = Path(target_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, destination)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return destination


class TariffSqliteGateway:
    """线程安全的 SQLite WAL 持久化网关。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _initialize_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                for ddl in SCHEMA_STATEMENTS:
                    conn.execute(ddl)
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """提供原子事务上下文，异常自动回滚。"""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """执行只读查询并返回字典列表。"""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(sql, params).fetchall()
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        """执行只读查询并返回单行字典。"""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(sql, params).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()

    def journal_mode(self) -> str:
        """返回当前数据库日志模式，用于核验 WAL 持久化状态。"""
        row = self.fetch_one("PRAGMA journal_mode;")
        if not row:
            return "unknown"
        return str(next(iter(row.values()))).lower()
