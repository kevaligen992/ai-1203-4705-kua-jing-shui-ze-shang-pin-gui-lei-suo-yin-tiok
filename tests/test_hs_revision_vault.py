"""M2 税则修订库持久化与生效区间重叠检测单元测试（覆盖 TRAP-25）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.hs_revision_vault.service import (
    HsRevisionVaultService,
    intervals_overlap,
    is_effective_on,
)
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestHsRevisionVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "vault_test.sqlite3"
        self.gateway = TariffSqliteGateway(self.db_path)
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap25_effective_window_overlap_detection(self) -> None:
        """TRAP-25: 显式区分半开/闭区间，检测同 HS 编码生效期重叠并阻断放行。"""
        # 半开区间相接 [2026-01-01, 2026-04-01) 与 [2026-04-01, 2026-12-31) 不重叠
        hit_adj, _, _ = intervals_overlap("2026-01-01", "2026-04-01", "2026-04-01", "2026-12-31", "half_open", "half_open")
        self.assertFalse(hit_adj)

        # 闭区间相接在边界点 2026-04-01 构成重叠
        hit_closed, ov_s, ov_e = intervals_overlap("2026-01-01", "2026-04-01", "2026-04-01", "2026-12-31", "closed", "closed")
        self.assertTrue(hit_closed)
        self.assertEqual((ov_s, ov_e), ("2026-04-01", "2026-04-01"))

        base = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-OV-1",
                    "hs_code": "03021400",
                    "chapter": "03",
                    "goods_name": "鲜大西洋鲑鱼",
                    "spec_notes": "原裁定",
                    "mfn_rate": 7.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B1", "base", base.accepted)

        incoming = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-OV-2",
                    "hs_code": "03021400",
                    "chapter": "03",
                    "goods_name": "重叠鲑鱼裁定",
                    "spec_notes": "重叠测试",
                    "mfn_rate": 12.0,
                    "effective_from": "2026-05-01",
                    "effective_to": "2026-10-01",
                }
            ]
        )
        res = self.vault.commit_revision_batch("B2", "overlap", incoming.accepted, supersede_previous=False)
        self.assertTrue(res.blocked_for_promotion)
        self.assertEqual(len(res.overlap_alerts), 1)
        self.assertEqual(res.overlap_alerts[0].overlap_start, "2026-05-01")
        self.assertEqual(res.overlap_alerts[0].overlap_end, "2026-10-01")

    def test_supersede_previous_transitions_old_ruling_status(self) -> None:
        r1 = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-S1",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "锂电池旧版",
                    "mfn_rate": 10.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B1", "s1", r1.accepted)
        r2 = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-S2",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "锂电池新版",
                    "mfn_rate": 6.0,
                    "effective_from": "2026-04-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        res = self.vault.commit_revision_batch("B2", "s2", r2.accepted, supersede_previous=True)
        self.assertFalse(res.blocked_for_promotion)
        superseded = self.vault.list_rulings(status="superseded")
        self.assertEqual([r.ruling_id for r in superseded], ["RUL-S1"])

    def test_sqlite_wal_mode_enabled_and_reopen_readable(self) -> None:
        self.assertEqual(self.gateway.journal_mode(), "wal")
        rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-WAL-1",
                    "hs_code": "01012100",
                    "chapter": "01",
                    "goods_name": "纯种繁育马",
                    "mfn_rate": 0.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B-WAL", "wal", rep.accepted)
        # 重新打开新连接读取持久化内容
        reopened = HsRevisionVaultService(TariffSqliteGateway(self.db_path))
        loaded = reopened.list_rulings(status="active")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].hs_code, "01012100")

    def test_intra_batch_overlap_detected(self) -> None:
        rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-IN-1",
                    "hs_code": "09012100",
                    "chapter": "09",
                    "goods_name": "咖啡豆A",
                    "mfn_rate": 8.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-08-01",
                },
                {
                    "ruling_id": "RUL-IN-2",
                    "hs_code": "09012100",
                    "chapter": "09",
                    "goods_name": "咖啡豆B",
                    "mfn_rate": 6.0,
                    "effective_from": "2026-06-01",
                    "effective_to": "2026-12-31",
                },
            ]
        )
        res = self.vault.commit_revision_batch("B-INTRA", "intra", rep.accepted)
        self.assertEqual(len(res.overlap_alerts), 1)
        self.assertTrue(res.blocked_for_promotion)

    def test_is_effective_on_respects_half_open_and_closed(self) -> None:
        self.assertTrue(is_effective_on("2026-01-01", "2026-06-01", "2026-01-01", "half_open"))
        self.assertFalse(is_effective_on("2026-01-01", "2026-06-01", "2026-06-01", "half_open"))
        self.assertTrue(is_effective_on("2026-01-01", "2026-06-01", "2026-06-01", "closed"))

    def test_update_ruling_statuses_and_list_batches(self) -> None:
        rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-ST-1",
                    "hs_code": "08051000",
                    "chapter": "08",
                    "goods_name": "鲜甜橙",
                    "mfn_rate": 11.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B-ST", "st", rep.accepted)
        changed = self.vault.update_ruling_statuses(["RUL-ST-1"], "revoked")
        self.assertEqual(changed, 1)
        self.assertEqual(len(self.vault.list_rulings(status="revoked")), 1)
        self.assertEqual(len(self.vault.list_batches()), 1)


if __name__ == "__main__":
    unittest.main()
