"""M3 双版本影子索引的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class IndexedTariffDoc:
    """单条已入索引的税则裁定文档及其词频向量。"""

    ruling_id: str
    hs_code: str
    chapter: str
    goods_name: str
    spec_notes: str
    mfn_rate: float
    effective_from: str
    effective_to: str
    term_freqs: dict[str, int]
    title_terms: tuple[str, ...]
    doc_length: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "hs_code": self.hs_code,
            "chapter": self.chapter,
            "goods_name": self.goods_name,
            "spec_notes": self.spec_notes,
            "mfn_rate": self.mfn_rate,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "doc_length": self.doc_length,
        }


@dataclass(frozen=True)
class IndexGenerationMeta:
    """持久化在 SQLite 中的索引世代元数据。"""

    generation_id: int
    role: str
    parent_generation: int | None
    as_of_date: str
    config_fingerprint: str
    ruling_ids: tuple[str, ...]
    revoked_ids: tuple[str, ...]
    status: str
    note: str
    created_at: str
    revocation_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "role": self.role,
            "parent_generation": self.parent_generation,
            "as_of_date": self.as_of_date,
            "config_fingerprint": self.config_fingerprint,
            "ruling_count": len(self.ruling_ids),
            "ruling_ids": list(self.ruling_ids),
            "revoked_ids": list(self.revoked_ids),
            "revocation_version": self.revocation_version,
            "status": self.status,
            "note": self.note,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ShadowIndexSnapshot:
    """绑定世代与配置指纹的内存倒排快照（严格只含历史已生效裁定统计量）。"""

    meta: IndexGenerationMeta
    cache_key: str
    documents: tuple[IndexedTariffDoc, ...]
    postings: dict[str, tuple[tuple[str, int], ...]]
    idf_table: dict[str, float]
    avg_doc_length: float
    excluded_future_ids: tuple[str, ...]
    cache_hit: bool

    def to_summary(self) -> dict[str, Any]:
        return {
            "generation_id": self.meta.generation_id,
            "role": self.meta.role,
            "as_of_date": self.meta.as_of_date,
            "config_fingerprint": self.meta.config_fingerprint,
            "cache_key": self.cache_key,
            "doc_count": len(self.documents),
            "vocab_size": len(self.idf_table),
            "avg_doc_length": round(self.avg_doc_length, 4),
            "excluded_future_ids": list(self.excluded_future_ids),
            "cache_hit": self.cache_hit,
        }
