"""M5 章目多路检索与评估的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClassificationCandidate:
    """单条税则归类候选结果及其多路分数明细。"""

    ruling_id: str
    hs_code: str
    chapter: str
    goods_name: str
    mfn_rate: float
    bm25_raw: float
    semantic_raw: float
    bm25_calibrated: float
    semantic_calibrated: float
    ips_weight: float
    fused_score: float
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "hs_code": self.hs_code,
            "chapter": self.chapter,
            "goods_name": self.goods_name,
            "mfn_rate": self.mfn_rate,
            "bm25_raw": round(self.bm25_raw, 6),
            "semantic_raw": round(self.semantic_raw, 6),
            "bm25_calibrated": round(self.bm25_calibrated, 6),
            "semantic_calibrated": round(self.semantic_calibrated, 6),
            "ips_weight": round(self.ips_weight, 6),
            "fused_score": round(self.fused_score, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class ClassificationResponse:
    """绑定世代与配置指纹的归类查询响应。"""

    query_text: str
    status_code: str
    generation_id: int
    role: str
    as_of_date: str
    config_fingerprint: str
    fusion_method: str
    candidates: tuple[ClassificationCandidate, ...]
    query_token_spans: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_text": self.query_text,
            "status_code": self.status_code,
            "generation_id": self.generation_id,
            "role": self.role,
            "as_of_date": self.as_of_date,
            "config_fingerprint": self.config_fingerprint,
            "fusion_method": self.fusion_method,
            "hit_count": len(self.candidates),
            "candidates": [cand.to_dict() for cand in self.candidates],
            "query_token_spans": list(self.query_token_spans),
        }


@dataclass(frozen=True)
class RetrievalEvalSummary:
    """检索离线评测汇总：显式报告空正样本计数、PR-AUC、NDCG 与宏微 F1。"""

    status_code: str
    total_queries: int
    non_empty_positive_queries: int
    empty_positive_queries: int
    empty_hit_queries: int
    mean_ndcg: float
    mean_pr_auc: float
    macro_f1: float
    micro_f1: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "total_queries": self.total_queries,
            "non_empty_positive_queries": self.non_empty_positive_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "empty_hit_queries": self.empty_hit_queries,
            "mean_ndcg": round(self.mean_ndcg, 6),
            "mean_pr_auc": round(self.mean_pr_auc, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
        }
