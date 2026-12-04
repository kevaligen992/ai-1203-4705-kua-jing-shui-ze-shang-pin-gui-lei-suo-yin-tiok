"""M5 章目 BM25 与品名语义多路检索单元测试（覆盖 TRAP-50, TRAP-43）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.chapter_bm25_engine.service import (
    ChapterBm25Engine,
    calibrate_and_fuse_scores,
    evaluate_retrieval_metrics,
)
from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestChapterBm25Engine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.gateway = TariffSqliteGateway(Path(self._tmp.name) / "search_test.sqlite3")
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault)
        self.engine = ChapterBm25Engine(self.publisher)
        self.cfg = {
            "k1": 1.35,
            "b": 0.72,
            "title_boost": 2.0,
            "chapter_boost": 1.5,
            "fusion_method": "zscore_calibrated",
            "bm25_weight": 0.6,
            "semantic_weight": 0.4,
            "ips_decay": 0.85,
            "rrf_k": 60,
            "top_k": 5,
        }
        rows = [
            {
                "ruling_id": "RUL-1",
                "hs_code": "03021400",
                "chapter": "03",
                "goods_name": "鲜或冷大西洋鲑鱼",
                "spec_notes": "冰鲜三文鱼 整条冷链",
                "mfn_rate": 7.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
            {
                "ruling_id": "RUL-2",
                "hs_code": "08051000",
                "chapter": "08",
                "goods_name": "鲜或干的橙",
                "spec_notes": "脐橙 柑橘鲜果",
                "mfn_rate": 11.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
            {
                "ruling_id": "RUL-3",
                "hs_code": "85076000",
                "chapter": "85",
                "goods_name": "锂离子蓄电池组",
                "spec_notes": "磷酸铁锂 储能电芯",
                "mfn_rate": 10.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
        ]
        rep = self.ingest.ingest_rows(rows)
        self.vault.commit_revision_batch("B1", "base", rep.accepted)
        self.snapshot = self.publisher.publish_generation("2026-06-30", self.cfg, role="active")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap50_heterogeneous_scale_invariance_and_ips(self) -> None:
        """TRAP-50: 异构两路分数校准融合满足正比例尺度不变性，且 IPS 纠偏提升尾部高质项。"""
        bm25 = {"D1": 12.0, "D2": 6.0, "D3": 3.0}
        sem = {"D1": 0.25, "D2": 0.92, "D3": 0.50}
        fused_base = calibrate_and_fuse_scores(bm25, sem, method="zscore_calibrated")
        # 将 BM25 原始分放大 100 倍，校准融合后排序与归一化分数完全不变
        bm25_scaled = {k: v * 100.0 for k, v in bm25.items()}
        fused_scaled = calibrate_and_fuse_scores(bm25_scaled, sem, method="zscore_calibrated")

        order_base = sorted(fused_base, key=lambda k: -fused_base[k][3])
        order_scaled = sorted(fused_scaled, key=lambda k: -fused_scaled[k][3])
        self.assertEqual(order_base, order_scaled)
        for doc_id in bm25:
            self.assertAlmostEqual(fused_base[doc_id][3], fused_scaled[doc_id][3], places=10)

        # IPS 位置纠偏：尾部曝光位 pos=10 获得高于首屏位 pos=1 的逆倾向补偿
        fused_ips = calibrate_and_fuse_scores(
            {"A": 5.0, "B": 5.0},
            {"A": 0.6, "B": 0.6},
            method="rrf",
            exposure_positions={"A": 1, "B": 10},
        )
        self.assertGreater(fused_ips["B"][3], fused_ips["A"][3])

    def test_trap43_empty_positive_and_no_hit_safety(self) -> None:
        """TRAP-43: 无命中查询返回 EMPTY_MATCH；全空正样本与部分空正样本桶不触发除零崩溃。"""
        empty_resp = self.engine.search_snapshot(self.snapshot, "火星超导矿石样品", self.cfg)
        self.assertEqual(empty_resp.status_code, "EMPTY_MATCH")
        self.assertEqual(len(empty_resp.candidates), 0)

        all_empty_eval = evaluate_retrieval_metrics([["RUL-1"], []], [set(), set()], k=5)
        self.assertEqual(all_empty_eval.status_code, "ALL_EMPTY_POSITIVE")
        self.assertEqual(all_empty_eval.empty_positive_queries, 2)
        self.assertEqual(all_empty_eval.mean_ndcg, 0.0)
        self.assertEqual(all_empty_eval.mean_pr_auc, 0.0)

        partial_eval = evaluate_retrieval_metrics(
            [["RUL-1", "RUL-2"], [], ["RUL-3"]],
            [{"RUL-1"}, set(), {"RUL-3"}],
            k=3,
        )
        self.assertEqual(partial_eval.status_code, "PARTIAL_EMPTY_POSITIVE")
        self.assertEqual(partial_eval.non_empty_positive_queries, 2)
        self.assertEqual(partial_eval.empty_positive_queries, 1)
        self.assertGreater(partial_eval.mean_ndcg, 0.9)

    def test_salmon_query_returns_leading_zero_hs_code(self) -> None:
        resp = self.engine.classify("冰鲜大西洋鲑鱼三文鱼", self.cfg, role="active")
        self.assertEqual(resp.status_code, "OK")
        self.assertEqual(resp.candidates[0].hs_code, "03021400")

    def test_rrf_fusion_method_is_scale_invariant_in_engine(self) -> None:
        rrf_cfg = dict(self.cfg, fusion_method="rrf")
        r1 = self.engine.search_snapshot(self.snapshot, "冰鲜三文鱼", rrf_cfg, bm25_scale=1.0)
        r2 = self.engine.search_snapshot(self.snapshot, "冰鲜三文鱼", rrf_cfg, bm25_scale=500.0)
        self.assertEqual([c.ruling_id for c in r1.candidates], [c.ruling_id for c in r2.candidates])

    def test_chapter_hint_boosts_matching_chapter(self) -> None:
        r_no_hint = self.engine.search_snapshot(self.snapshot, "鲜", self.cfg, chapter_hint=None)
        r_ch08 = self.engine.search_snapshot(self.snapshot, "鲜", self.cfg, chapter_hint="08")
        self.assertTrue(len(r_no_hint.candidates) >= 1)
        self.assertEqual(r_ch08.candidates[0].chapter, "08")

    def test_blank_query_returns_empty_match(self) -> None:
        resp = self.engine.search_snapshot(self.snapshot, "   ", self.cfg)
        self.assertEqual(resp.status_code, "EMPTY_MATCH")
        self.assertEqual(resp.candidates, ())

    def test_eval_length_mismatch_raises(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_retrieval_metrics([["RUL-1"]], [])


if __name__ == "__main__":
    unittest.main()
