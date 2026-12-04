"""M4 撤单范围对账（scope gap reconciliation）。

业务背景
--------
撤单入口作废一条裁定 ``R`` 并指定回滚目标世代 ``G0``（旧版）。朴素实现会把
``G0`` 的全部裁定原样恢复，于是 ``G0`` 之后发布的“后续有效裁定” ``L`` 被整批
挤出正式索引；当 ``L`` 只覆盖 ``R`` 适用范围的一部分时，仍受 ``L`` 管辖的品名会
退回旧税率归类。

本模块把回滚重定义为**范围感知的缺口合并**：

1. ``current_meta``（撤单前正式世代）中的裁定默认全部保留——后续有效裁定的适用
   范围绝不因撤单而丢失；
2. 本工单作废的裁定（以及历史墓碑）从合并集中剔除；
3. 仅从 ``target_meta``（安全旧版）中挑选“能补上本次撤单所打开缺口”的有效旧
   裁定恢复：缺口按 HS 编码 + 品名/规格文本谱系对齐到被撤裁定；
4. 若某条旧裁定与保留的后来裁定构成近重复的同一 scope 换版（文本高度一致），
   则不再恢复，避免旧版重复条目挤占后来裁定；仅同 HS 大类、品名各有侧重的
   部分覆盖关系予以共存，由检索排序按查询品名精确路由。

所有裁决产出 :class:`ScopeDecision` 留痕，随撤单记录持久化，供关务复核与审计。
"""

from __future__ import annotations

from collections import Counter
from typing import Mapping, Sequence

from customs_hs_bulletin.hs_revision_vault.contracts import StoredTariffRuling
from customs_hs_bulletin.hs_revision_vault.service import intervals_overlap, is_effective_on
from customs_hs_bulletin.ruling_revoke_mgr.contracts import (
    DECISION_GAP_FILL,
    DECISION_OUT_OF_SCOPE,
    DECISION_RETAINED,
    DECISION_REVOKED,
    DECISION_UNAVAILABLE,
    DECISION_WITHHELD_DUPLICATE,
    ScopeDecision,
    ScopeMergePlan,
)
from customs_hs_bulletin.shadow_index_pub.contracts import IndexGenerationMeta

# 近重复“同一 scope 换版”判据：全文 trigram 余弦 + 旧品名二元组被新品名覆盖比例
DUP_FULLTEXT_SIM_THRESHOLD = 0.70
DUP_TITLE_BIGRAM_COVERAGE = 0.90
# 跨 HS 的文本谱系匹配（税则子目修订可能改 HS）：旧品名二元组大部分落入被撤/后来文本
LINEAGE_TITLE_COVERAGE = 0.80
LINEAGE_NAME_SIM = 0.50


def _char_ngrams(text: str) -> Counter[str]:
    """紧凑文本的字符二元/三元组计数（与 M5 语义余弦同一套轻量特征）。"""
    compact = "".join(ch for ch in str(text).lower() if not ch.isspace())
    if not compact:
        return Counter()
    grams: list[str] = []
    if len(compact) == 1:
        return Counter([compact])
    for i in range(len(compact) - 1):
        grams.append(compact[i : i + 2])
    for i in range(len(compact) - 2):
        grams.append(compact[i : i + 3])
    return Counter(grams)


def _cosine(left: Counter[str], right: Counter[str]) -> float:
    if not left or not right:
        return 0.0
    common = set(left) & set(right)
    if not common:
        return 0.0
    dot = sum(left[k] * right[k] for k in common)
    norm_l = sum(v * v for v in left.values()) ** 0.5
    norm_r = sum(v * v for v in right.values()) ** 0.5
    if norm_l <= 1e-12 or norm_r <= 1e-12:
        return 0.0
    return dot / (norm_l * norm_r)


def _scope_full_text(ruling: StoredTariffRuling) -> str:
    return f"{ruling.goods_name} {ruling.spec_notes}"


def scope_text_similarity(left: StoredTariffRuling, right: StoredTariffRuling) -> float:
    """品名+规格全文的字符 n-gram 余弦相似度。"""
    return _cosine(_char_ngrams(_scope_full_text(left)), _char_ngrams(_scope_full_text(right)))


def _title_bigrams(name: str) -> set[str]:
    """中文连续品名的字符二元组集合（拉丁/数字段不参与，避免跨语言噪声）。"""
    bigrams: set[str] = set()
    run: list[str] = []

    def flush() -> None:
        for i in range(len(run) - 1):
            bigrams.add(run[i] + run[i + 1])

    for ch in str(name):
        code = ord(ch)
        is_cjk = 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0xF900 <= code <= 0xFAFF
        if is_cjk:
            run.append(ch)
        else:
            flush()
            run = []
    flush()
    return bigrams


def title_bigram_coverage(old: StoredTariffRuling, new: StoredTariffRuling) -> float:
    """旧品名的中文二元组有多少比例出现在新品名中（方向性包含度）。"""
    old_grams = _title_bigrams(old.goods_name)
    if not old_grams:
        return 0.0
    new_grams = _title_bigrams(new.goods_name)
    return sum(1 for gram in old_grams if gram in new_grams) / len(old_grams)


def _windows_overlap_at(left: StoredTariffRuling, right: StoredTariffRuling, as_of_date: str) -> bool:
    """两条裁定在对账截止日当天均有效，且显式区间相互重叠。"""
    if left.hs_code != right.hs_code:
        return False
    if not is_effective_on(left.effective_from, left.effective_to, as_of_date, left.interval_mode):
        return False
    if not is_effective_on(right.effective_from, right.effective_to, as_of_date, right.interval_mode):
        return False
    hit, _, _ = intervals_overlap(
        left.effective_from,
        left.effective_to,
        right.effective_from,
        right.effective_to,
        left.interval_mode,
        right.interval_mode,
    )
    return hit


def is_same_scope_revision(old: StoredTariffRuling, later: StoredTariffRuling) -> bool:
    """判定 later 是否为 old 的同 scope 换版（近乎同一品名/规格）。

    仅同 HS 大类但品名各有侧重（如“锂离子蓄电池组” vs “车用固态锂离子蓄电池模组”）
    不判为同 scope 换版——那是部分覆盖，旧裁定仍需补位共存。
    """
    sim = scope_text_similarity(old, later)
    coverage = title_bigram_coverage(old, later)
    return sim >= DUP_FULLTEXT_SIM_THRESHOLD and coverage >= DUP_TITLE_BIGRAM_COVERAGE


def lineage_scope_match(old: StoredTariffRuling, revoked: StoredTariffRuling) -> tuple[bool, float]:
    """旧裁定与被撤裁定是否属于同一适用范围谱系（同 HS，或品名谱系强对齐）。"""
    if old.hs_code == revoked.hs_code:
        return True, scope_text_similarity(old, revoked)
    coverage = title_bigram_coverage(old, revoked)
    name_sim = _cosine(_char_ngrams(old.goods_name), _char_ngrams(revoked.goods_name))
    matched = coverage >= LINEAGE_TITLE_COVERAGE and name_sim >= LINEAGE_NAME_SIM
    return matched, max(scope_text_similarity(old, revoked), coverage)


def reconcile_scope_merge(
    *,
    ticket_id: str,
    as_of_date: str,
    current_meta: IndexGenerationMeta,
    target_meta: IndexGenerationMeta,
    revoked_request_ids: Sequence[str],
    current_rows: Mapping[str, StoredTariffRuling],
    target_rows: Mapping[str, StoredTariffRuling],
    revoked_rows: Mapping[str, StoredTariffRuling],
    tombstone_ids: Sequence[str] | set[str] | frozenset[str] = (),
) -> ScopeMergePlan:
    """计算撤单后的合并世代范围与逐条裁决（纯函数，不触碰持久化）。"""
    request_revoked = tuple(dict.fromkeys(str(rid) for rid in revoked_request_ids if str(rid).strip()))
    tombstone_set = {str(rid) for rid in tombstone_ids}
    cumulative_revoked = (
        set(current_meta.revoked_ids)
        | set(target_meta.revoked_ids)
        | tombstone_set
        | set(request_revoked)
    )

    decisions: list[ScopeDecision] = []
    retained_ids: list[str] = []
    decided: set[str] = set()

    # 1) 当前正式世代 = 后来有效裁定的权威集合，除作废/失效外全部保留
    for rid in current_meta.ruling_ids:
        decided.add(rid)
        row = current_rows.get(rid)
        if rid in cumulative_revoked:
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_REVOKED,
                    hs_code=row.hs_code if row else None,
                    reason_code="REVOKED_OR_TOMBSTONE",
                    detail="撤单作废或历史墓碑裁定，不得进入合并世代",
                )
            )
            continue
        if row is None:
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_UNAVAILABLE,
                    hs_code=None,
                    reason_code="CURRENT_ROW_MISSING",
                    detail="当前世代引用的裁定在修订库中不存在，跳过",
                )
            )
            continue
        if row.status == "revoked":
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_REVOKED,
                    hs_code=row.hs_code,
                    reason_code="VAULT_STATUS_REVOKED",
                    detail="修订库状态为 revoked，强制排除",
                )
            )
            continue
        if not is_effective_on(row.effective_from, row.effective_to, as_of_date, row.interval_mode):
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_UNAVAILABLE,
                    hs_code=row.hs_code,
                    reason_code="NOT_EFFECTIVE_AT_AS_OF",
                    detail=f"在对账截止日 {as_of_date} 不在生效窗内",
                )
            )
            continue
        retained_ids.append(rid)
        decisions.append(
            ScopeDecision(
                ruling_id=rid,
                action=DECISION_RETAINED,
                hs_code=row.hs_code,
                reason_code="LATER_VALID_RULING_PRESERVED",
                detail="当前正式世代中的有效裁定（含撤单后仍适用的后来裁定），原样保留",
            )
        )

    retained_rows = [current_rows[rid] for rid in retained_ids if rid in current_rows]

    # 2) 本工单作废裁定本身也要在裁决链中留痕（可能不在任何世代 ID 列表中）
    for rid in request_revoked:
        if rid in decided:
            continue
        decided.add(rid)
        row = revoked_rows.get(rid)
        decisions.append(
            ScopeDecision(
                ruling_id=rid,
                action=DECISION_REVOKED,
                hs_code=row.hs_code if row else None,
                reason_code="TICKET_REVOKED_RULING",
                detail=f"工单 {ticket_id} 明确作废的裁定",
            )
        )

    # 3) 旧版目标世代：只恢复“能补上本次撤单缺口”且不与后来裁定近重复的条目
    gap_fill_ids: list[str] = []
    withheld_ids: list[str] = []
    for rid in target_meta.ruling_ids:
        if rid in decided:
            # 已在当前世代处理（保留/作废），无需重复裁决
            continue
        decided.add(rid)
        row = target_rows.get(rid)
        if rid in cumulative_revoked:
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_REVOKED,
                    hs_code=row.hs_code if row else None,
                    reason_code="REVOKED_OR_TOMBSTONE",
                    detail="旧版中的作废裁定不恢复",
                )
            )
            continue
        if row is None:
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_UNAVAILABLE,
                    hs_code=None,
                    reason_code="TARGET_ROW_MISSING",
                    detail="回滚目标世代引用的裁定在修订库中不存在",
                )
            )
            continue
        if row.status == "revoked":
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_REVOKED,
                    hs_code=row.hs_code,
                    reason_code="VAULT_STATUS_REVOKED",
                    detail="修订库状态为 revoked，不恢复",
                )
            )
            continue
        if not is_effective_on(row.effective_from, row.effective_to, as_of_date, row.interval_mode):
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_UNAVAILABLE,
                    hs_code=row.hs_code,
                    reason_code="NOT_EFFECTIVE_AT_AS_OF",
                    detail=f"旧裁定在对账截止日 {as_of_date} 不在生效窗内",
                )
            )
            continue

        # 3a. 是否与保留的后来裁定构成同 scope 换版（近重复）→ 不恢复，避免挤掉后来裁定
        duplicate_of: StoredTariffRuling | None = None
        duplicate_sim = 0.0
        overlapping_later: list[tuple[StoredTariffRuling, float]] = []
        for kept in retained_rows:
            if not _windows_overlap_at(row, kept, as_of_date):
                continue
            sim = scope_text_similarity(row, kept)
            overlapping_later.append((kept, sim))
            if duplicate_of is None and is_same_scope_revision(row, kept):
                duplicate_of = kept
                duplicate_sim = sim

        if duplicate_of is not None:
            withheld_ids.append(rid)
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_WITHHELD_DUPLICATE,
                    hs_code=row.hs_code,
                    reason_code="SCOPE_DUPLICATE_OF_LATER_RULING",
                    related_ruling_ids=(duplicate_of.ruling_id,),
                    scope_similarity=duplicate_sim,
                    detail=(
                        f"旧裁定与后来有效裁定 {duplicate_of.ruling_id} 为同一 scope 换版"
                        f"（全文相似度 {duplicate_sim:.3f}），恢复会让旧税率重复候选挤掉后来裁定"
                    ),
                )
            )
            continue

        # 3b. 是否对齐本次被撤裁定打开的缺口（同 HS 或品名谱系强匹配）
        aligned_revoked: list[tuple[StoredTariffRuling, float]] = []
        for rev_id, rev_row in revoked_rows.items():
            if rev_id not in request_revoked and rev_id not in cumulative_revoked:
                continue
            matched, score = lineage_scope_match(row, rev_row)
            if matched:
                aligned_revoked.append((rev_row, score))

        if not aligned_revoked:
            decisions.append(
                ScopeDecision(
                    ruling_id=rid,
                    action=DECISION_OUT_OF_SCOPE,
                    hs_code=row.hs_code,
                    reason_code="NOT_OPENED_BY_THIS_REVOCATION",
                    related_ruling_ids=tuple(k.ruling_id for k, _ in overlapping_later),
                    scope_similarity=max((sim for _, sim in overlapping_later), default=0.0),
                    detail="该旧裁定不属于本次撤单打开的缺口谱系（通常已被其他后来裁定取代），本工单不恢复",
                )
            )
            continue

        # 3c. 可用有效旧裁定补缺口。若与部分覆盖的后来裁定同 HS 共存，记录共存证据，
        #     索引中两者并存，由检索按查询品名精确路由（后来裁定的专属品名不会落到旧税率）。
        gap_fill_ids.append(rid)
        evidence_related = tuple(
            dict.fromkeys(
                [rev.ruling_id for rev, _ in aligned_revoked]
                + [kept.ruling_id for kept, _ in overlapping_later]
            )
        )
        decisions.append(
            ScopeDecision(
                ruling_id=rid,
                action=DECISION_GAP_FILL,
                hs_code=row.hs_code,
                reason_code="VALID_OLD_RULING_FILLS_REVOKED_GAP",
                related_ruling_ids=evidence_related,
                scope_similarity=max(
                    (score for _, score in aligned_revoked),
                    default=0.0,
                ),
                detail=(
                    "旧裁定在截止日仍有效且对齐被撤 scope，恢复以补齐缺口"
                    + (
                        f"；与后来裁定 {[k.ruling_id for k, _ in overlapping_later]} 同 HS 部分覆盖共存，"
                        "排序按品名相关性路由，不删除后来裁定"
                        if overlapping_later
                        else "；该 HS 下无保留的后来裁定覆盖"
                    )
                ),
            )
        )

    merged_ids = tuple(sorted(set(retained_ids) | set(gap_fill_ids)))
    return ScopeMergePlan(
        ticket_id=ticket_id,
        as_of_date=as_of_date,
        current_generation=current_meta.generation_id,
        target_generation=target_meta.generation_id,
        revoked_ruling_ids=request_revoked,
        retained_ids=tuple(retained_ids),
        gap_fill_ids=tuple(sorted(gap_fill_ids)),
        withheld_ids=tuple(sorted(withheld_ids)),
        merged_ruling_ids=merged_ids,
        decisions=tuple(decisions),
        tombstone_ids=tuple(sorted(tombstone_set)),
    )


class ScopeGapReconciler:
    """范围对账器的薄封装，便于上层以服务方式注入与测试替换。"""

    def reconcile(self, **kwargs: object) -> ScopeMergePlan:
        return reconcile_scope_merge(**kwargs)  # type: ignore[arg-type]
