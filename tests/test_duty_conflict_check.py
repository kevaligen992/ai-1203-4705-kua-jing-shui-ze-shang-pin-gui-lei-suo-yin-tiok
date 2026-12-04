"""M6 双版本影子归类差异校验单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.chapter_bm25_engine.service import ChapterBm25Engine
from customs_hs_bulletin.duty_conflict_check.service import DutyConflictChecker
from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestDutyConflictCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.gateway = TariffSqliteGateway(Path(self._tmp.name) / "diff_test.sqlite3")
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault)
        self.engine = ChapterBm25Engine(self.publisher)
        self.checker = DutyConflictChecker(self.engine, max_duty_jump_pct=5.0)
        self.cfg = {"k1": 1.35, "b": 0.72, "title_boost": 2.0, "fusion_method": "zscore_calibrated", "top_k": 5}

        base = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-D1",
                    "hs_code": "03021400",
                    "chapter": "03",
                    "goods_name": "鲜大西洋鲑鱼",
                    "spec_notes": "三文鱼",
                    "mfn_rate": 7.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                },
                {
                    "ruling_id": "RUL-D2",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "锂离子蓄电池组",
                    "spec_notes": "磷酸铁锂电芯",
                    "mfn_rate": 10.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                },
            ]
        )
        self.vault.commit_revision_batch("B1", "base", base.accepted)
        self.active_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="active")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_identical_snapshots_recommend_promotion(self) -> None:
        shadow_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="shadow")
        report = self.checker.compare_snapshots(
            self.active_snap, shadow_snap, ["大西洋鲑鱼", "锂离子蓄电池"], self.cfg
        )
        self.assertTrue(report.promotion_recommended)
        self.assertEqual(report.changed_hs_count, 0)
        self.assertAlmostEqual(report.agreement_rate, 1.0)

    def test_duty_rate_jump_flagged_as_warning(self) -> None:
        delta = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-D2-NEW",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "锂离子蓄电池组修订",
                    "spec_notes": "磷酸铁锂电芯",
                    "mfn_rate": 2.0,
                    "effective_from": "2026-04-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B2", "delta", delta.accepted, supersede_previous=True)
        shadow_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="shadow")
        report = self.checker.compare_snapshots(self.active_snap, shadow_snap, ["锂离子蓄电池"], self.cfg)
        self.assertEqual(report.duty_jump_count, 1)
        self.assertEqual(report.items[0].diff_kind, "DUTY_RATE_JUMP")
        self.assertAlmostEqual(report.items[0].duty_rate_delta, -8.0)

    def test_shadow_dropped_hit_blocks_promotion(self) -> None:
        shadow_snap = self.publisher.publish_generation(
            "2026-06-30", self.cfg, role="shadow", explicit_ruling_ids=["RUL-D2"]
        )
        report = self.checker.compare_snapshots(self.active_snap, shadow_snap, ["大西洋鲑鱼"], self.cfg)
        self.assertFalse(report.promotion_recommended)
        self.assertEqual(report.items[0].diff_kind, "SHADOW_DROPPED_HIT")
        self.assertEqual(report.items[0].severity, "blocker")

    def test_shadow_new_coverage_detected(self) -> None:
        delta = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-D3",
                    "hs_code": "09023090",
                    "chapter": "09",
                    "goods_name": "小包装红茶茶包",
                    "spec_notes": "红碎茶",
                    "mfn_rate": 15.0,
                    "effective_from": "2026-04-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B-NEW", "tea", delta.accepted)
        shadow_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="shadow")
        report = self.checker.compare_snapshots(self.active_snap, shadow_snap, ["小包装红茶茶包"], self.cfg)
        self.assertEqual(report.items[0].diff_kind, "SHADOW_NEW_COVERAGE")
        self.assertTrue(report.promotion_recommended)

    def test_empty_queries_list_safe_return(self) -> None:
        shadow_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="shadow")
        report = self.checker.compare_snapshots(self.active_snap, shadow_snap, [], self.cfg)
        self.assertEqual(report.total_queries, 0)
        self.assertFalse(report.promotion_recommended)

    def test_both_empty_match_counted_without_zero_division(self) -> None:
        shadow_snap = self.publisher.publish_generation("2026-06-30", self.cfg, role="shadow")
        report = self.checker.compare_snapshots(self.active_snap, shadow_snap, ["完全不存在的词条"], self.cfg)
        self.assertEqual(report.empty_both_count, 1)
        self.assertEqual(report.items[0].diff_kind, "EMPTY_BOTH")
        self.assertEqual(report.agreement_rate, 0.0)


if __name__ == "__main__":
    unittest.main()
