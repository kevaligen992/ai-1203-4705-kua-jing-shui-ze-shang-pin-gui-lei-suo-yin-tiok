"""M4 作废裁定撤单回滚单元测试（覆盖世代单调递增、撤单原因保留与 TRAP-54 缓存失效）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from customs_hs_bulletin.hs_revision_vault.service import HsRevisionVaultService
from customs_hs_bulletin.ruling_revoke_mgr.contracts import RevocationRequest
from customs_hs_bulletin.ruling_revoke_mgr.service import RulingRevocationManager
from customs_hs_bulletin.shadow_index_pub.service import ShadowIndexPublisher
from customs_hs_bulletin.tariff_db import TariffSqliteGateway
from customs_hs_bulletin.tariff_entry_ingest.service import TariffEntryIngestService


class TestRulingRevokeMgr(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.gateway = TariffSqliteGateway(Path(self._tmp.name) / "revoke_test.sqlite3")
        self.ingest = TariffEntryIngestService()
        self.vault = HsRevisionVaultService(self.gateway)
        self.publisher = ShadowIndexPublisher(self.gateway, self.vault)
        self.manager = RulingRevocationManager(self.gateway, self.vault, self.publisher)
        self.cfg = {"k1": 1.35, "b": 0.72, "title_boost": 2.0}

        base_rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-BASE-1",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "磷酸铁锂蓄电池组",
                    "spec_notes": "原税率 10%",
                    "mfn_rate": 10.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                },
                {
                    "ruling_id": "RUL-BASE-2",
                    "hs_code": "01012100",
                    "chapter": "01",
                    "goods_name": "纯种繁育马",
                    "mfn_rate": 0.0,
                    "effective_from": "2026-01-01",
                    "effective_to": "2026-12-31",
                },
            ]
        )
        self.vault.commit_revision_batch("B1", "base", base_rep.accepted)
        self.gen1 = self.publisher.publish_generation("2026-06-30", self.cfg, role="active", note="gen1")

        delta_rep = self.ingest.ingest_rows(
            [
                {
                    "ruling_id": "RUL-DELTA-BAD",
                    "hs_code": "85076000",
                    "chapter": "85",
                    "goods_name": "待撤回固态锂电池暂定裁定",
                    "spec_notes": "暂定税率 6%",
                    "mfn_rate": 6.0,
                    "effective_from": "2026-05-01",
                    "effective_to": "2026-12-31",
                }
            ]
        )
        self.vault.commit_revision_batch("B2", "delta", delta_rep.accepted, supersede_previous=True)
        self.gen2 = self.publisher.publish_generation("2026-06-30", self.cfg, role="active", note="gen2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rollback_increases_generation_monotonically_and_preserves_reason(self) -> None:
        req = RevocationRequest(
            ticket_id="REV-001",
            operator="auditor_li",
            reason="总署公告作废暂定税率并回退基线",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=self.gen1.meta.generation_id,
        )
        outcome = self.manager.revoke_and_rollback(req, self.cfg)
        self.assertGreater(outcome.record.new_generation, self.gen2.meta.generation_id)
        self.assertEqual(outcome.record.from_generation, self.gen2.meta.generation_id)
        self.assertEqual(outcome.record.rollback_target_generation, self.gen1.meta.generation_id)
        self.assertEqual(outcome.record.reason, "总署公告作废暂定税率并回退基线")
        self.assertIn("RUL-BASE-1", outcome.active_ruling_ids)
        self.assertNotIn("RUL-DELTA-BAD", outcome.active_ruling_ids)
        self.assertTrue(self.manager.verify_monotonic_generations())

    def test_trap54_revocation_invalidates_stale_snapshot_cache(self) -> None:
        """TRAP-54: 撤单回滚后立即清理旧缓存，后续加载反映恢复后的基线裁定。"""
        pre_snap = self.publisher.load_snapshot(self.cfg, role="active")
        self.assertTrue(pre_snap.cache_hit)
        req = RevocationRequest(
            ticket_id="REV-002",
            operator="auditor_li",
            reason="缓存失效核验",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=self.gen1.meta.generation_id,
        )
        outcome = self.manager.revoke_and_rollback(req, self.cfg)
        self.assertGreaterEqual(outcome.cleared_cache_entries, 1)
        post_snap = self.publisher.load_snapshot(self.cfg, role="active")
        post_ids = {d.ruling_id for d in post_snap.documents}
        self.assertNotIn("RUL-DELTA-BAD", post_ids)
        self.assertIn("RUL-BASE-1", post_ids)

    def test_revoked_ruling_marked_in_vault(self) -> None:
        req = RevocationRequest(
            ticket_id="REV-003",
            operator="auditor_wu",
            reason="归类裁定撤回",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=self.gen1.meta.generation_id,
        )
        self.manager.revoke_and_rollback(req, self.cfg)
        revoked = self.vault.list_rulings(status="revoked")
        self.assertEqual([r.ruling_id for r in revoked], ["RUL-DELTA-BAD"])

    def test_empty_reason_rejected(self) -> None:
        req = RevocationRequest(
            ticket_id="REV-004",
            operator="auditor",
            reason="   ",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=self.gen1.meta.generation_id,
        )
        with self.assertRaises(ValueError):
            self.manager.revoke_and_rollback(req, self.cfg)

    def test_invalid_target_generation_rejected(self) -> None:
        req = RevocationRequest(
            ticket_id="REV-005",
            operator="auditor",
            reason="无效目标世代",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=999,
        )
        with self.assertRaises(ValueError):
            self.manager.revoke_and_rollback(req, self.cfg)

    def test_latest_revocation_version_increments(self) -> None:
        self.assertEqual(self.manager.latest_revocation_version(), 0)
        req = RevocationRequest(
            ticket_id="REV-006",
            operator="auditor",
            reason="版本递增检查",
            revoked_ruling_ids=("RUL-DELTA-BAD",),
            rollback_to_generation=self.gen1.meta.generation_id,
        )
        self.manager.revoke_and_rollback(req, self.cfg)
        self.assertEqual(self.manager.latest_revocation_version(), 1)
        self.assertEqual(len(self.manager.list_revocations()), 1)


if __name__ == "__main__":
    unittest.main()
