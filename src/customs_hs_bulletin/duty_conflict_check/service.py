"""M6 双版本影子归类比对服务：识别 HS 归类漂移、税率跳变与空命中回归。"""

from __future__ import annotations

from typing import Any, Sequence

from customs_hs_bulletin.chapter_bm25_engine.service import ChapterBm25Engine
from customs_hs_bulletin.duty_conflict_check.contracts import (
    QueryDiffItem,
    ShadowComparisonReport,
)
from customs_hs_bulletin.shadow_index_pub.contracts import ShadowIndexSnapshot


class DutyConflictChecker:
    """比对线上正式索引与影子待发布索引的归类差异并给出放行裁决。"""

    def __init__(
        self,
        engine: ChapterBm25Engine,
        max_duty_jump_pct: float = 5.0,
    ) -> None:
        self.engine = engine
        self.max_duty_jump_pct = float(max_duty_jump_pct)

    def compare_snapshots(
        self,
        active_snapshot: ShadowIndexSnapshot,
        shadow_snapshot: ShadowIndexSnapshot,
        queries: Sequence[str],
        config: dict[str, Any],
    ) -> ShadowComparisonReport:
        """对一组合规复核商品查询执行双版本归类对照与税率跳变校验。"""
        query_list = [str(q).strip() for q in queries if str(q).strip()]
        if not query_list:
            return ShadowComparisonReport(
                active_generation=active_snapshot.meta.generation_id,
                shadow_generation=shadow_snapshot.meta.generation_id,
                total_queries=0,
                changed_hs_count=0,
                duty_jump_count=0,
                empty_both_count=0,
                agreement_rate=0.0,
                promotion_recommended=False,
                decision_reason="复核查询集为空，无法给出影子放行结论",
                items=(),
            )

        diff_items: list[QueryDiffItem] = []
        changed_hs = 0
        duty_jumps = 0
        empty_both = 0
        regression_drops = 0
        exact_agreements = 0

        for query_text in query_list:
            active_resp = self.engine.search_snapshot(active_snapshot, query_text, config=config, top_k=3)
            shadow_resp = self.engine.search_snapshot(shadow_snapshot, query_text, config=config, top_k=3)

            active_top = active_resp.candidates[0] if active_resp.candidates else None
            shadow_top = shadow_resp.candidates[0] if shadow_resp.candidates else None

            if active_top is None and shadow_top is None:
                empty_both += 1
                diff_items.append(
                    QueryDiffItem(
                        query_text=query_text,
                        active_hs_code=None,
                        shadow_hs_code=None,
                        active_mfn_rate=None,
                        shadow_mfn_rate=None,
                        duty_rate_delta=0.0,
                        diff_kind="EMPTY_BOTH",
                        severity="info",
                        adjudication="双版本均未命中任何有效裁定，保留空命中状态",
                    )
                )
                continue

            if active_top is not None and shadow_top is None:
                changed_hs += 1
                regression_drops += 1
                diff_items.append(
                    QueryDiffItem(
                        query_text=query_text,
                        active_hs_code=active_top.hs_code,
                        shadow_hs_code=None,
                        active_mfn_rate=active_top.mfn_rate,
                        shadow_mfn_rate=None,
                        duty_rate_delta=-active_top.mfn_rate,
                        diff_kind="SHADOW_DROPPED_HIT",
                        severity="blocker",
                        adjudication="影子版本丢失原有命中，阻断发布并需人工复核",
                    )
                )
                continue

            if active_top is None and shadow_top is not None:
                changed_hs += 1
                diff_items.append(
                    QueryDiffItem(
                        query_text=query_text,
                        active_hs_code=None,
                        shadow_hs_code=shadow_top.hs_code,
                        active_mfn_rate=None,
                        shadow_mfn_rate=shadow_top.mfn_rate,
                        duty_rate_delta=shadow_top.mfn_rate,
                        diff_kind="SHADOW_NEW_COVERAGE",
                        severity="notice",
                        adjudication="影子版本新增税则覆盖，可结合税目公告复核放行",
                    )
                )
                continue

            assert active_top is not None and shadow_top is not None
            delta = shadow_top.mfn_rate - active_top.mfn_rate
            if active_top.hs_code != shadow_top.hs_code:
                changed_hs += 1
                if abs(delta) >= self.max_duty_jump_pct:
                    duty_jumps += 1
                    severity = "blocker"
                    adjudication = (
                        f"HS 编码由 {active_top.hs_code} 变更为 {shadow_top.hs_code} 且税率波动 "
                        f"{delta:+.2f}% 超过阈值 {self.max_duty_jump_pct:.2f}%，需关务复核"
                    )
                else:
                    severity = "warning"
                    adjudication = f"HS 编码发生子目切换({active_top.hs_code} -> {shadow_top.hs_code})，税率波动在可控阈值内"
                diff_kind = "HS_RECLASSIFIED"
            elif abs(delta) >= self.max_duty_jump_pct:
                duty_jumps += 1
                exact_agreements += 1
                diff_kind = "DUTY_RATE_JUMP"
                severity = "warning"
                adjudication = (
                    f"同税号 {active_top.hs_code} 最惠国税率变动 {delta:+.2f}%，"
                    "核对修订公告后决定是否放行"
                )
            elif abs(delta) > 1e-6:
                exact_agreements += 1
                diff_kind = "DUTY_RATE_ADJUSTED"
                severity = "notice"
                adjudication = f"同税号 {active_top.hs_code} 税率微调 {delta:+.2f}%，归类编码一致"
            else:
                exact_agreements += 1
                diff_kind = "UNCHANGED"
                severity = "info"
                adjudication = "双版本税号与税率完全一致"

            diff_items.append(
                QueryDiffItem(
                    query_text=query_text,
                    active_hs_code=active_top.hs_code,
                    shadow_hs_code=shadow_top.hs_code,
                    active_mfn_rate=active_top.mfn_rate,
                    shadow_mfn_rate=shadow_top.mfn_rate,
                    duty_rate_delta=delta,
                    diff_kind=diff_kind,
                    severity=severity,
                    adjudication=adjudication,
                )
            )

        non_empty = len(query_list) - empty_both
        agreement_rate = (exact_agreements / non_empty) if non_empty > 0 else 0.0
        has_blocker = any(item.severity == "blocker" for item in diff_items)
        promotion_ok = (not has_blocker) and (regression_drops == 0)

        if promotion_ok:
            reason = (
                f"比对 {len(query_list)} 条复核查询无阻断冲突（一致率 {agreement_rate:.1%}），"
                "建议放行影子世代"
            )
        else:
            reason = (
                f"检测到阻断级差异（丢失命中={regression_drops}，高幅税率跳变={duty_jumps}），"
                "暂缓放行并等待复核确认"
            )

        return ShadowComparisonReport(
            active_generation=active_snapshot.meta.generation_id,
            shadow_generation=shadow_snapshot.meta.generation_id,
            total_queries=len(query_list),
            changed_hs_count=changed_hs,
            duty_jump_count=duty_jumps,
            empty_both_count=empty_both,
            agreement_rate=agreement_rate,
            promotion_recommended=promotion_ok,
            decision_reason=reason,
            items=tuple(diff_items),
        )
