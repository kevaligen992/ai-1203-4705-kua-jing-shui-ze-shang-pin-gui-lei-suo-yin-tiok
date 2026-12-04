"""M5 章目多路检索服务：BM25 + 品名语义余弦校准融合、IPS 纠偏与空命中保护。"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Sequence

from customs_hs_bulletin.chapter_bm25_engine.contracts import (
    ClassificationCandidate,
    ClassificationResponse,
    RetrievalEvalSummary,
)
from customs_hs_bulletin.shadow_index_pub.contracts import (
    IndexedTariffDoc,
    ShadowIndexSnapshot,
)
from customs_hs_bulletin.shadow_index_pub.service import (
    ShadowIndexPublisher,
    compute_config_fingerprint,
)
from customs_hs_bulletin.tariff_entry_ingest.service import tokenize_with_offsets


def _zscore_normalize(values: dict[str, float]) -> dict[str, float]:
    """对单路原始分数执行尺度不变的 Z-Score 标准化；常数向量安全归零。"""
    if not values:
        return {}
    nums = list(values.values())
    mean_val = sum(nums) / len(nums)
    variance = sum((v - mean_val) ** 2 for v in nums) / len(nums)
    std_val = math.sqrt(variance)
    if std_val <= 1e-12:
        return {key: 0.0 for key in values}
    return {key: (val - mean_val) / std_val for key, val in values.items()}


def _rank_positions(values: dict[str, float]) -> dict[str, int]:
    """按分数降序与键名升序稳定排位（1-based），用于 RRF 秩融合。"""
    ordered = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    return {doc_id: rank for rank, (doc_id, _) in enumerate(ordered, 1)}


def calibrate_and_fuse_scores(
    bm25_scores: dict[str, float],
    semantic_scores: dict[str, float],
    method: str = "zscore_calibrated",
    bm25_weight: float = 0.62,
    semantic_weight: float = 0.38,
    rrf_k: int = 60,
    exposure_positions: dict[str, int] | None = None,
    ips_decay: float = 0.85,
) -> dict[str, tuple[float, float, float, float]]:
    """对异构两路原始分数做校准融合并叠加 IPS 逆倾向曝光纠偏。

    返回 {doc_id: (bm25_cal, sem_cal, ips_weight, fused_score)}。
    由于采用 Z-Score 或 RRF 秩融合，将任意一路原始分数乘以常数正倍数不会改变排序。
    """
    doc_ids = sorted(set(bm25_scores) | set(semantic_scores))
    if not doc_ids:
        return {}

    bm25_full = {doc_id: float(bm25_scores.get(doc_id, 0.0)) for doc_id in doc_ids}
    sem_full = {doc_id: float(semantic_scores.get(doc_id, 0.0)) for doc_id in doc_ids}

    if method == "rrf":
        bm25_ranks = _rank_positions(bm25_full)
        sem_ranks = _rank_positions(sem_full)
        bm25_cal = {doc_id: 1.0 / (rrf_k + bm25_ranks[doc_id]) for doc_id in doc_ids}
        sem_cal = {doc_id: 1.0 / (rrf_k + sem_ranks[doc_id]) for doc_id in doc_ids}
    else:
        bm25_cal = _zscore_normalize(bm25_full)
        sem_cal = _zscore_normalize(sem_full)

    results: dict[str, tuple[float, float, float, float]] = {}
    for doc_id in doc_ids:
        base = bm25_weight * bm25_cal[doc_id] + semantic_weight * sem_cal[doc_id]
        # IPS 曝光位置纠偏：历史上曝光位置靠后的高质条目获得适度逆倾向补偿
        ips_weight = 1.0
        if exposure_positions and doc_id in exposure_positions:
            pos = max(1, int(exposure_positions[doc_id]))
            propensity = max(0.15, (1.0 / pos) ** ips_decay)
            ips_weight = min(2.2, 1.0 + 0.25 * (1.0 / propensity - 1.0))
        # 对可能为负的 Z-Score 先移位到正域再施加 IPS，保持单调方向一致
        if method == "rrf":
            fused = base * ips_weight
        else:
            fused = (base + 3.0) * ips_weight - 3.0
        results[doc_id] = (bm25_cal[doc_id], sem_cal[doc_id], ips_weight, fused)
    return results


def _char_trigrams(text: str) -> Counter[str]:
    compact = "".join(ch for ch in text.lower() if not ch.isspace())
    if not compact:
        return Counter()
    if len(compact) <= 2:
        return Counter([compact])
    grams: list[str] = []
    for i in range(len(compact) - 1):
        grams.append(compact[i : i + 2])
    for i in range(len(compact) - 2):
        grams.append(compact[i : i + 3])
    return Counter(grams)


def _cosine_similarity(left: Counter[str], right: Counter[str]) -> float:
    if not left or not right:
        return 0.0
    common = set(left) & set(right)
    if not common:
        return 0.0
    dot = sum(left[k] * right[k] for k in common)
    norm_l = math.sqrt(sum(v * v for v in left.values()))
    norm_r = math.sqrt(sum(v * v for v in right.values()))
    if norm_l <= 1e-12 or norm_r <= 1e-12:
        return 0.0
    return dot / (norm_l * norm_r)


def evaluate_retrieval_metrics(
    ranked_results: Sequence[Sequence[str]],
    relevant_sets: Sequence[set[str]],
    k: int = 5,
) -> RetrievalEvalSummary:
    """在极度失衡或空正样本场景下安全评估 NDCG@K、PR-AUC 与宏/微平均 F1。"""
    total = len(ranked_results)
    if total != len(relevant_sets):
        raise ValueError("EVAL_LENGTH_MISMATCH")
    if total == 0:
        return RetrievalEvalSummary(
            status_code="EMPTY_EVAL_SET",
            total_queries=0,
            non_empty_positive_queries=0,
            empty_positive_queries=0,
            empty_hit_queries=0,
            mean_ndcg=0.0,
            mean_pr_auc=0.0,
            macro_f1=0.0,
            micro_f1=0.0,
        )

    ndcg_scores: list[float] = []
    pr_auc_scores: list[float] = []
    f1_scores: list[float] = []
    empty_pos = 0
    empty_hits = 0
    total_tp = 0
    total_fp = 0
    total_fn = 0

    for preds, rels in zip(ranked_results, relevant_sets):
        top_preds = list(preds[:k])
        if not top_preds:
            empty_hits += 1
        if not rels:
            empty_pos += 1
            total_fp += len(top_preds)
            continue

        hits = 0
        dcg = 0.0
        prec_sum = 0.0
        for rank, doc_id in enumerate(top_preds, 1):
            if doc_id in rels:
                hits += 1
                dcg += 1.0 / math.log2(rank + 1)
                prec_sum += hits / rank

        ideal_hits = min(k, len(rels))
        idcg = sum(1.0 / math.log2(r + 1) for r in range(1, ideal_hits + 1))
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
        pr_auc = prec_sum / len(rels)

        tp = hits
        fp = len(top_preds) - hits
        fn = len(rels) - hits
        total_tp += tp
        total_fp += fp
        total_fn += fn

        denom = 2 * tp + fp + fn
        f1 = (2.0 * tp / denom) if denom > 0 else 0.0
        ndcg_scores.append(ndcg)
        pr_auc_scores.append(pr_auc)
        f1_scores.append(f1)

    valid_n = len(ndcg_scores)
    micro_denom = 2 * total_tp + total_fp + total_fn
    micro_f1 = (2.0 * total_tp / micro_denom) if micro_denom > 0 else 0.0

    if valid_n == 0:
        status = "ALL_EMPTY_POSITIVE"
        mean_ndcg = 0.0
        mean_pr_auc = 0.0
        macro_f1 = 0.0
    elif empty_pos > 0:
        status = "PARTIAL_EMPTY_POSITIVE"
        mean_ndcg = sum(ndcg_scores) / valid_n
        mean_pr_auc = sum(pr_auc_scores) / valid_n
        macro_f1 = sum(f1_scores) / valid_n
    else:
        status = "OK"
        mean_ndcg = sum(ndcg_scores) / valid_n
        mean_pr_auc = sum(pr_auc_scores) / valid_n
        macro_f1 = sum(f1_scores) / valid_n

    return RetrievalEvalSummary(
        status_code=status,
        total_queries=total,
        non_empty_positive_queries=valid_n,
        empty_positive_queries=empty_pos,
        empty_hit_queries=empty_hits,
        mean_ndcg=mean_ndcg,
        mean_pr_auc=mean_pr_auc,
        macro_f1=macro_f1,
        micro_f1=micro_f1,
    )


class ChapterBm25Engine:
    """章目 BM25 + 品名字符语义多路税则归类检索引擎。"""

    def __init__(self, publisher: ShadowIndexPublisher) -> None:
        self.publisher = publisher

    def _compute_bm25(
        self,
        query_terms: Sequence[str],
        doc: IndexedTariffDoc,
        snapshot: ShadowIndexSnapshot,
        k1: float,
        b: float,
        chapter_hint: str | None,
        chapter_boost: float,
    ) -> tuple[float, tuple[str, ...]]:
        if snapshot.avg_doc_length <= 0.0:
            return 0.0, ()
        score = 0.0
        matched: list[str] = []
        for term in dict.fromkeys(query_terms):
            tf = doc.term_freqs.get(term, 0)
            if tf <= 0:
                continue
            idf = snapshot.idf_table.get(term, 0.0)
            denom = tf + k1 * (1.0 - b + b * (doc.doc_length / snapshot.avg_doc_length))
            score += idf * (tf * (k1 + 1.0)) / max(denom, 1e-12)
            matched.append(term)
        if chapter_hint and doc.chapter == chapter_hint.zfill(2) and score > 0.0:
            score *= chapter_boost
        return score, tuple(matched)

    def search_snapshot(
        self,
        snapshot: ShadowIndexSnapshot,
        query_text: str,
        config: dict[str, Any],
        chapter_hint: str | None = None,
        top_k: int | None = None,
        exposure_positions: dict[str, int] | None = None,
        bm25_scale: float = 1.0,
        semantic_scale: float = 1.0,
    ) -> ClassificationResponse:
        """在指定索引快照上执行多路税则归类检索并返回空命中安全语义结果。"""
        spans = tokenize_with_offsets(query_text, "query")
        query_terms = [span.token for span in spans]
        query_spans_dict = tuple(span.to_dict() for span in spans)
        fusion_method = str(config.get("fusion_method", "zscore_calibrated"))
        runtime_fp = compute_config_fingerprint(config)
        limit = int(top_k if top_k is not None else config.get("top_k", 5))

        if not query_terms or not snapshot.documents:
            return ClassificationResponse(
                query_text=query_text,
                status_code="EMPTY_MATCH",
                generation_id=snapshot.meta.generation_id,
                role=snapshot.meta.role,
                as_of_date=snapshot.meta.as_of_date,
                config_fingerprint=runtime_fp,
                fusion_method=fusion_method,
                candidates=(),
                query_token_spans=query_spans_dict,
            )

        k1 = float(config.get("k1", 1.35))
        b = float(config.get("b", 0.72))
        chapter_boost = float(config.get("chapter_boost", 1.4))
        bm25_weight = float(config.get("bm25_weight", 0.62))
        semantic_weight = float(config.get("semantic_weight", 0.38))
        ips_decay = float(config.get("ips_decay", 0.85))
        rrf_k = int(config.get("rrf_k", 60))

        query_grams = _char_trigrams(query_text)
        bm25_raw_map: dict[str, float] = {}
        sem_raw_map: dict[str, float] = {}
        matched_map: dict[str, tuple[str, ...]] = {}
        doc_by_id: dict[str, IndexedTariffDoc] = {}

        for doc in snapshot.documents:
            bm25_val, matched = self._compute_bm25(
                query_terms, doc, snapshot, k1, b, chapter_hint, chapter_boost
            )
            doc_grams = _char_trigrams(f"{doc.goods_name} {doc.spec_notes}")
            sem_val = _cosine_similarity(query_grams, doc_grams)
            if bm25_val <= 0.0 and sem_val <= 0.0:
                continue
            bm25_raw_map[doc.ruling_id] = bm25_val * bm25_scale
            sem_raw_map[doc.ruling_id] = sem_val * semantic_scale
            matched_map[doc.ruling_id] = matched
            doc_by_id[doc.ruling_id] = doc

        if not doc_by_id:
            return ClassificationResponse(
                query_text=query_text,
                status_code="EMPTY_MATCH",
                generation_id=snapshot.meta.generation_id,
                role=snapshot.meta.role,
                as_of_date=snapshot.meta.as_of_date,
                config_fingerprint=runtime_fp,
                fusion_method=fusion_method,
                candidates=(),
                query_token_spans=query_spans_dict,
            )

        fused_map = calibrate_and_fuse_scores(
            bm25_raw_map,
            sem_raw_map,
            method=fusion_method,
            bm25_weight=bm25_weight,
            semantic_weight=semantic_weight,
            rrf_k=rrf_k,
            exposure_positions=exposure_positions,
            ips_decay=ips_decay,
        )

        ordered_ids = sorted(
            fused_map.keys(),
            key=lambda rid: (-fused_map[rid][3], doc_by_id[rid].hs_code, rid),
        )[:limit]

        candidates = tuple(
            ClassificationCandidate(
                ruling_id=rid,
                hs_code=doc_by_id[rid].hs_code,
                chapter=doc_by_id[rid].chapter,
                goods_name=doc_by_id[rid].goods_name,
                mfn_rate=doc_by_id[rid].mfn_rate,
                bm25_raw=bm25_raw_map[rid],
                semantic_raw=sem_raw_map[rid],
                bm25_calibrated=fused_map[rid][0],
                semantic_calibrated=fused_map[rid][1],
                ips_weight=fused_map[rid][2],
                fused_score=fused_map[rid][3],
                matched_terms=matched_map[rid],
            )
            for rid in ordered_ids
        )
        return ClassificationResponse(
            query_text=query_text,
            status_code="OK",
            generation_id=snapshot.meta.generation_id,
            role=snapshot.meta.role,
            as_of_date=snapshot.meta.as_of_date,
            config_fingerprint=runtime_fp,
            fusion_method=fusion_method,
            candidates=candidates,
            query_token_spans=query_spans_dict,
        )

    def classify(
        self,
        query_text: str,
        config: dict[str, Any],
        role: str = "active",
        generation_id: int | None = None,
        chapter_hint: str | None = None,
        top_k: int | None = None,
        exposure_positions: dict[str, int] | None = None,
    ) -> ClassificationResponse:
        """从发布器加载指定角色/世代快照并执行归类检索。"""
        snapshot = self.publisher.load_snapshot(config=config, role=role, generation_id=generation_id)
        return self.search_snapshot(
            snapshot=snapshot,
            query_text=query_text,
            config=config,
            chapter_hint=chapter_hint,
            top_k=top_k,
            exposure_positions=exposure_positions,
        )
