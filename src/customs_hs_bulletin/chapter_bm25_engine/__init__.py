"""M5 章目 BM25 与品名语义多路检索、分数校准与空命中安全模块。"""

from customs_hs_bulletin.chapter_bm25_engine.contracts import (
    ClassificationCandidate,
    ClassificationResponse,
    RetrievalEvalSummary,
)
from customs_hs_bulletin.chapter_bm25_engine.service import (
    ChapterBm25Engine,
    calibrate_and_fuse_scores,
    evaluate_retrieval_metrics,
)

__all__ = [
    "ChapterBm25Engine",
    "ClassificationCandidate",
    "ClassificationResponse",
    "RetrievalEvalSummary",
    "calibrate_and_fuse_scores",
    "evaluate_retrieval_metrics",
]
