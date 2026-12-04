"""M7 归类审计回执与原子 JSON 快照单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.chapter_bm25_engine.service import ChapterBm25Engine
from customs_hs_bulletin.customs_replay_audit.service import CustomsReplayAuditService
from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestCustomsReplayAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "audit_test.sqlite3"
        self.snap_dir = Path(self._tmp.name) / "snapshots"
        self.gateway = TariffSqliteGateway(self.db_path)
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault)
        self.engine = ChapterBm25Engine(self.publisher)
        self.audit = CustomsReplayAuditService(self.gateway, self.snap_dir)
        self.cfg = {"k1": 1.35, "b": 0.72, "title_boost": 2.0, "fusion_method": "zscore_calibrated", "top_k": 5}

        rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-A1",
                    "hs_code": "01012100",
                    "chapter": "01",
                    "goods_name": "改良种用纯种马",
                    "spec_notes": "活马 纯种繁育",
                    "mfn_rate": 0.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B-A1", "base", rep.accepted)
        self.publisher.publish_generation("2026-06-30", self.cfg, role="active")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_receipt_writes_sqlite_and_atomic_json(self) -> None:
        resp = self.engine.classify("改良种用纯种马", self.cfg, role="active")
        receipt = self.audit.record_classification_receipt(resp, revocation_version=2)
        self.assertEqual(receipt.top_hs_code, "01012100")
        self.assertEqual(receipt.revocation_version, 2)

        snap_file = Path(receipt.snapshot_path)
        self.assertTrue(snap_file.is_file())
        parsed = json.loads(snap_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["receipt_id"], receipt.receipt_id)
        self.assertIn("payload_sha256", parsed)
        # 确认无残留临时文件
        tmp_leftovers = list(self.snap_dir.glob("*.tmp"))
        self.assertEqual(tmp_leftovers, [])

    def test_receipt_survives_database_reopen(self) -> None:
        resp = self.engine.classify("纯种马", self.cfg, role="active")
        receipt = self.audit.record_classification_receipt(resp, revocation_version=0)
        reopened = CustomsReplayAuditService(TariffSqliteGateway(self.db_path), self.snap_dir)
        loaded = reopened.get_receipt(receipt.receipt_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.top_hs_code, "01012100")  # type: ignore[union-attr]

    def test_replay_verification_consistent_for_same_generation(self) -> None:
        resp = self.engine.classify("纯种繁育马", self.cfg, role="active")
        receipt = self.audit.record_classification_receipt(resp, revocation_version=0)
        replayed = self.engine.classify("纯种繁育马", self.cfg, generation_id=receipt.active_generation)
        ver = self.audit.verify_replay(receipt, replayed)
        self.assertTrue(ver.consistent)
        self.assertTrue(ver.generation_matched)
        self.assertTrue(ver.fingerprint_matched)

    def test_replay_verification_detects_config_drift(self) -> None:
        resp = self.engine.classify("纯种繁育马", self.cfg, role="active")
        receipt = self.audit.record_classification_receipt(resp, revocation_version=0)
        drifted_cfg = dict(self.cfg, k1=2.2)
        replayed = self.engine.classify("纯种繁育马", drifted_cfg, generation_id=receipt.active_generation)
        ver = self.audit.verify_replay(receipt, replayed)
        self.assertFalse(ver.fingerprint_matched)
        self.assertFalse(ver.consistent)

    def test_empty_match_receipt_recorded_safely(self) -> None:
        resp = self.engine.classify("完全不匹配的商品", self.cfg, role="active")
        receipt = self.audit.record_classification_receipt(resp, revocation_version=0)
        self.assertIsNone(receipt.top_hs_code)
        self.assertEqual(receipt.status_code, "EMPTY_MATCH")

    def test_export_state_snapshot_and_list_receipts(self) -> None:
        resp = self.engine.classify("纯种马", self.cfg, role="active")
        self.audit.record_classification_receipt(resp, revocation_version=1)
        out_path = self.audit.export_state_snapshot("state_snapshot.json", {"active_gen": 1})
        self.assertTrue(out_path.is_file())
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["receipt_count"], 1)
        self.assertEqual(len(self.audit.list_receipts(limit=5)), 1)


if __name__ == "__main__":
    unittest.main()
