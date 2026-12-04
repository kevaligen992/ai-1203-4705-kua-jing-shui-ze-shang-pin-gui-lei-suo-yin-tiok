"""跨境税则商品归类索引端到端工作流、HTTP 网关与 CLI 验收测试。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from customs_hs_bulletin.bulletin_pipeline import CustomsBulletinPipeline
from customs_hs_bulletin.cli_runner import main as cli_main
from customs_hs_bulletin.http_gateway import build_http_server


class TestCustomsBulletinE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e_tariff.sqlite3"
        self.snap_dir = self.tmp_dir / "snapshots"
        self.project_root = Path(__file__).resolve().parent.parent
        self.sample_dir = self.project_root / "sample_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_publish_shadow_compare_revoke_and_restart(self) -> None:
        pipe = CustomsBulletinPipeline(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            policy_path=self.project_root / "configs/tariff_policy.json",
            weights_path=self.project_root / "configs/bm25_weights.json",
        )
        pipe.ingest_jsonl_file("B-Q1", self.sample_dir / "hs_bulletin_2026q1.jsonl")
        gen1 = pipe.publish_index(as_of_date="2026-03-31", role="active", note="Q1 active")
        self.assertEqual(gen1["generation_id"], 1)

        pipe.ingest_jsonl_file("B-Q2", self.sample_dir / "hs_revision_delta_2026q2.jsonl", supersede_previous=True)
        gen2_shadow = pipe.publish_index(as_of_date="2026-06-30", role="shadow", note="Q2 shadow")
        # 未来生效裁定 RUL-2026-099 必须被隔离
        self.assertIn("RUL-2026-099", gen2_shadow["excluded_future_ids"])

        diff = pipe.compare_active_and_shadow(["冰鲜大西洋鲑鱼", "锂离子蓄电池组", "小包装红茶茶包"])
        self.assertEqual(diff["total_queries"], 3)

        promoted = pipe.promote_shadow(gen2_shadow["generation_id"])
        self.assertEqual(promoted["generation_id"], 3)

        cls_before_revoke = pipe.classify_and_audit("固态电解质锂离子蓄电池模组")
        self.assertEqual(cls_before_revoke["classification"]["candidates"][0]["mfn_rate"], 6.0)

        rev = pipe.revoke_rulings(
            ticket_id="REV-E2E-1",
            operator="reviewer_a",
            reason="撤回固态电池暂定税率裁定",
            revoked_ruling_ids=["RUL-2026-013"],
            rollback_to_generation=gen1["generation_id"],
        )
        self.assertGreater(rev["record"]["new_generation"], promoted["generation_id"])

        # 模拟重启：重新实例化管道回读 SQLite 状态与归类结果
        restarted = CustomsBulletinPipeline(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            policy_path=self.project_root / "configs/tariff_policy.json",
            weights_path=self.project_root / "configs/bm25_weights.json",
        )
        status = restarted.system_status()
        self.assertEqual(status["journal_mode"], "wal")
        self.assertEqual(status["latest_revocation_version"], 1)
        self.assertTrue(status["monotonic_generations_ok"])

        cls_after_restart = restarted.classify_and_audit("锂离子蓄电池组")
        self.assertEqual(cls_after_restart["classification"]["candidates"][0]["hs_code"], "85076000")
        self.assertEqual(cls_after_restart["classification"]["candidates"][0]["mfn_rate"], 10.0)

    def test_http_gateway_endpoints_end_to_end(self) -> None:
        pipe = CustomsBulletinPipeline(db_path=self.db_path, snapshot_dir=self.snap_dir)
        server = build_http_server(pipe, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["journal_mode"], "wal")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            ingest_payload = {
                "batch_id": "HTTP-B1",
                "rows": [
                    {
                        "ruling_id": "RUL-HTTP-1",
                        "hs_code": "03021400",
                        "chapter": "03",
                        "goods_name": "鲜大西洋鲑鱼",
                        "spec_notes": "三文鱼",
                        "mfn_rate": 7.0,
                        "effective_from": "2026-01-01",
                        "effective_to": "2026-12-31",
                    }
                ],
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/ingest",
                data=json.dumps(ingest_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(res["vault_commit"]["stored_count"], 1)

            pub_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/shadow/publish",
                data=json.dumps({"as_of_date": "2026-06-30", "role": "active"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(pub_req, timeout=3) as resp:
                pub = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(pub["generation_id"], 1)

            cls_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/classify",
                data=json.dumps({"query": "三文鱼"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(cls_req, timeout=3) as resp:
                cls_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(cls_data["classification"]["candidates"][0]["hs_code"], "03021400")
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_init_demo_and_classify(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db", str(self.db_path),
                    "--snapshots", str(self.snap_dir),
                    "init-demo",
                    "--sample-dir", str(self.sample_dir),
                ]
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["active_generation"]["role"], "active")
        self.assertEqual(out["shadow_generation"]["role"], "shadow")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "--db", str(self.db_path),
                    "--snapshots", str(self.snap_dir),
                    "classify",
                    "--query", "冰鲜大西洋鲑鱼",
                ]
            )
        self.assertEqual(rc2, 0)
        cls_out = json.loads(buf2.getvalue())
        self.assertEqual(cls_out["classification"]["candidates"][0]["hs_code"], "03021400")

    def test_cli_dirty_demo_and_status(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db", str(self.db_path),
                    "--snapshots", str(self.snap_dir),
                    "dirty-demo",
                    "--sample-dir", str(self.sample_dir),
                ]
            )
        self.assertEqual(rc, 0)
        dirty_out = json.loads(buf.getvalue())
        self.assertTrue(dirty_out["blocked_for_promotion"])
        self.assertEqual(len(dirty_out["dirty_ingest_conflicts"]), 1)
        self.assertEqual(len(dirty_out["dirty_ingest_rejected"]), 1)
        self.assertEqual(dirty_out["empty_match_response"]["classification"]["status_code"], "EMPTY_MATCH")

    def test_cli_revoke_via_sample_file(self) -> None:
        with redirect_stdout(io.StringIO()):
            cli_main(
                [
                    "--db", str(self.db_path),
                    "--snapshots", str(self.snap_dir),
                    "init-demo",
                    "--sample-dir", str(self.sample_dir),
                ]
            )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db", str(self.db_path),
                    "--snapshots", str(self.snap_dir),
                    "revoke",
                    "--file", str(self.sample_dir / "ruling_revocations.json"),
                ]
            )
        self.assertEqual(rc, 0)
        rev_out = json.loads(buf.getvalue())
        self.assertGreater(rev_out["record"]["new_generation"], rev_out["record"]["from_generation"])


if __name__ == "__main__":
    unittest.main()
