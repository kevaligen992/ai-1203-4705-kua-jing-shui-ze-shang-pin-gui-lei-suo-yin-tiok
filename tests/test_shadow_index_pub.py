"""M3 双版本影子索引发布单元测试（覆盖 TRAP-42, TRAP-54）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.shadow_index_pub.service import (
    ShadowIndexPublisher,
    compute_config_fingerprint,
    verify_stage_dag,
)
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestShadowIndexPub(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.gateway = TariffSqliteGateway(Path(self._tmp.name) / "pub_test.sqlite3")
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault)
        self.base_cfg = {"k1": 1.35, "b": 0.72, "title_boost": 2.0, "fusion_method": "zscore_calibrated"}

        base_rows = [
            {
                "ruling_id": "RUL-P1",
                "hs_code": "03021400",
                "chapter": "03",
                "goods_name": "冰鲜大西洋鲑鱼",
                "spec_notes": "三文鱼 整条冷链",
                "mfn_rate": 7.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
            {
                "ruling_id": "RUL-P2",
                "hs_code": "85076000",
                "chapter": "85",
                "goods_name": "锂离子蓄电池组",
                "spec_notes": "储能模组 磷酸铁锂",
                "mfn_rate": 10.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
        ]
        rep = self.ingest.ingest_rows(base_rows)
        self.vault.commit_revision_batch("B-BASE", "base", rep.accepted)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap42_future_ruling_does_not_leak_idf(self) -> None:
        """TRAP-42: 新增或篡改未来生效裁定绝对不改变历史 as_of_date 的 IDF 与词表。"""
        snap_before = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="active")
        idf_before = dict(snap_before.idf_table)
        avg_len_before = snap_before.avg_doc_length

        # 写入两条 2026-10-01 才生效的未来裁定（包含与历史相同的词“三文鱼”和新词“量子”）
        future_rows = [
            {
                "ruling_id": "RUL-FUTURE-1",
                "hs_code": "03021900",
                "chapter": "03",
                "goods_name": "未来修订三文鱼量子切片",
                "spec_notes": "三文鱼 未来税目",
                "mfn_rate": 3.0,
                "effective_from": "2026-10-01",
                "effective_to": "2027-06-01",
            },
            {
                "ruling_id": "RUL-FUTURE-2",
                "hs_code": "03029900",
                "chapter": "03",
                "goods_name": "未来修订三文鱼深冷鱼块",
                "spec_notes": "三文鱼",
                "mfn_rate": 2.0,
                "effective_from": "2026-11-01",
                "effective_to": "2027-06-01",
            },
        ]
        rep = self.ingest.ingest_rows(future_rows)
        self.vault.commit_revision_batch("B-FUT", "future", rep.accepted)

        snap_after = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="shadow")
        self.assertEqual(snap_after.idf_table, idf_before)
        self.assertAlmostEqual(snap_after.avg_doc_length, avg_len_before, places=12)
        self.assertEqual(set(snap_after.excluded_future_ids), {"RUL-FUTURE-1", "RUL-FUTURE-2"})
        self.assertNotIn("量子", snap_after.idf_table)

    def test_trap54_config_change_and_cycle_cache_invalidation(self) -> None:
        """TRAP-54: 配置变更后强制缓存失效并重建；计算阶段存在环依赖时显式报错。"""
        self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="active")
        builds_after_pub = self.publisher.build_counter

        # 相同配置与世代命中缓存，不增加重建计数
        cached = self.publisher.load_snapshot(config=self.base_cfg, role="active")
        self.assertTrue(cached.cache_hit)
        self.assertEqual(self.publisher.build_counter, builds_after_pub)

        # 修改 title_boost 配置后指纹变化，旧缓存立即失效并重新物化文档长度
        changed_cfg = dict(self.base_cfg, title_boost=4.0)
        rebuilt = self.publisher.load_snapshot(config=changed_cfg, role="active")
        self.assertFalse(rebuilt.cache_hit)
        self.assertEqual(self.publisher.build_counter, builds_after_pub + 1)
        self.assertGreater(rebuilt.avg_doc_length, cached.avg_doc_length)

        # DAG 环依赖必须抛错
        with self.assertRaises(ValueError):
            verify_stage_dag({"a": ("b",), "b": ("c",), "c": ("a",)})

    def test_dual_active_and_shadow_generations_coexist(self) -> None:
        active = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="active")
        shadow = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="shadow")
        self.assertEqual(active.meta.role, "active")
        self.assertEqual(shadow.meta.role, "shadow")
        self.assertGreater(shadow.meta.generation_id, active.meta.generation_id)

    def test_promote_shadow_creates_monotonic_active_generation(self) -> None:
        g1 = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="active")
        g2 = self.publisher.publish_generation(as_of_date="2026-06-30", config=self.base_cfg, role="shadow")
        g3 = self.publisher.promote_shadow_to_active(g2.meta.generation_id, config=self.base_cfg)
        self.assertGreater(g3.meta.generation_id, g2.meta.generation_id)
        self.assertEqual(g3.meta.parent_generation, g2.meta.generation_id)
        self.assertEqual(self.publisher.get_current_meta("active").generation_id, g3.meta.generation_id)  # type: ignore[union-attr]

    def test_compute_config_fingerprint_is_key_order_independent(self) -> None:
        fp1 = compute_config_fingerprint({"b": 0.72, "k1": 1.35})
        fp2 = compute_config_fingerprint({"k1": 1.35, "b": 0.72})
        self.assertEqual(fp1, fp2)

    def test_verify_stage_dag_valid_topological_order(self) -> None:
        order = verify_stage_dag(self.publisher.DEFAULT_STAGE_DAG)
        self.assertEqual(order[0], "filter_effective")
        self.assertEqual(order[-1], "build_postings")

    def test_load_snapshot_raises_when_no_generation(self) -> None:
        empty_gw = TariffSqliteGateway(Path(self._tmp.name) / "empty.sqlite3")
        empty_pub = ShadowIndexPublisher(empty_gw, HsRevisionVaultService(empty_gw))
        with self.assertRaises(ValueError):
            empty_pub.load_snapshot(config=self.base_cfg, role="active")


if __name__ == "__main__":
    unittest.main()
