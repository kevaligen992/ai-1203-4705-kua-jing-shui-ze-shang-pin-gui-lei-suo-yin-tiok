"""撤单硬化验收测试：范围感知缺口合并、作废裁定墓碑、工单幂等与并发同版回执。

对应业务要求：

1. 从现有撤单入口作废裁定后，仍可用正式索引继续检索归类；
2. 先前作废的裁定即使随增量包重传，也不参与候选排序；
3. 同一工单超时重试返回原回执，不重复换版；
4. 撤单与新版发布并发时，归类结果与审计回执依据同版；
5. 后续有效裁定只覆盖待撤裁定一部分时，不全量恢复旧版；
6. 系统判清哪些缺口由有效旧裁定补上，且不挤掉后来裁定的适用范围。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from customs_hs_bulletin.bulletin_pipeline import CustomsBulletinPipeline
from customs_hs_bulletin.http_gateway import BulletinRequestDispatcher, build_http_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POLICY = PROJECT_ROOT / "configs" / "tariff_policy.json"
WEIGHTS = PROJECT_ROOT / "configs" / "bm25_weights.json"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def ruling(
    ruling_id: str,
    hs_code: str,
    goods_name: str,
    mfn_rate: float,
    *,
    chapter: str | None = None,
    spec_notes: str = "",
    effective_from: str = "2026-01-01",
    effective_to: str = "2026-12-31",
    priority: int = 10,
) -> dict:
    return {
        "ruling_id": ruling_id,
        "hs_code": hs_code,
        "chapter": chapter or hs_code[:2],
        "goods_name": goods_name,
        "spec_notes": spec_notes,
        "mfn_rate": mfn_rate,
        "effective_from": effective_from,
        "effective_to": effective_to,
        "priority": priority,
    }


# 部分覆盖场景的标准夹具：
# O=G0 旧版通用蓄电池裁定(10%)；R=待撤宽泛固态裁定(6%)；L=后续仅覆盖车用子集的有效裁定(5%)
OLD_BAT = ruling(
    "RUL-OLD-BAT", "85076000", "锂离子蓄电池组", 10.0,
    spec_notes="储能模组 动力电芯 磷酸铁锂", priority=10,
)
OLD_HORSE = ruling(
    "RUL-OLD-HORSE", "01012100", "改良种用纯种马", 0.0,
    spec_notes="活马 纯种繁育 检疫合格", priority=10,
)
BAD_SOLID = ruling(
    "RUL-BAD-SOLID", "85076000", "固态电解质锂离子蓄电池模组", 6.0,
    spec_notes="储能电芯 高能量密度 固态电池 全系列",
    effective_from="2026-05-01", priority=20,
)
LATER_AUTO = ruling(
    "RUL-LATER-AUTO", "85076000", "车用固态锂离子蓄电池模组", 5.0,
    spec_notes="乘用车专用 高能量密度 车用电池",
    effective_from="2026-07-01", priority=30,
)
AUTO_QUERY = "车用固态锂离子蓄电池模组"
OLD_BAT_QUERY = "锂离子蓄电池组"
BAD_QUERY = "固态电解质锂离子蓄电池模组"


class RevocationHardeningTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "hardening.sqlite3"
        self.snap_dir = self.tmp / "snapshots"
        self.pipe = self._make_pipeline()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_pipeline(self) -> CustomsBulletinPipeline:
        return CustomsBulletinPipeline(
            db_path=self.db_path,
            snapshot_dir=self.snap_dir,
            policy_path=POLICY,
            weights_path=WEIGHTS,
        )

    def _build_partial_scope_world(self) -> int:
        """构建 G0(旧版) -> G1(待撤R) -> G2(后续部分覆盖L) 的正式世代链，返回 G0 世代号。"""
        self.pipe.ingest_rows("B0-BASE", "base", [OLD_BAT, OLD_HORSE])
        g0 = self.pipe.publish_index(as_of_date="2026-06-30", role="active", note="G0 baseline")["generation_id"]
        self.pipe.ingest_rows("B1-BAD", "bad-solid", [BAD_SOLID], supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-06-30", role="active", note="G1 bad ruling")
        self.pipe.ingest_rows("B2-LATER", "later-partial", [LATER_AUTO], supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-08-01", role="active", note="G2 later partial coverage")
        return g0

    def _revoke_partial(self, ticket: str = "REV-PARTIAL-1") -> dict:
        return self.pipe.revoke_rulings(
            ticket_id=ticket,
            operator="compliance_reviewer_01",
            reason="撤回宽泛固态暂定税率裁定，保留后续车用裁定并恢复旧补位",
            revoked_ruling_ids=["RUL-BAD-SOLID"],
            rollback_to_generation=self._g0,
        )

    def test_01_revoke_keeps_formal_index_classifiable(self) -> None:
        """需求1：撤单后默认正式索引仍可检索并写回执，不抛 NO_ACTIVE_GENERATION。"""
        self._g0 = self._build_partial_scope_world()
        rev = self._revoke_partial()
        self.assertGreater(rev["record"]["new_generation"], rev["record"]["from_generation"])

        result = self.pipe.classify_and_audit(AUTO_QUERY)
        self.assertEqual(result["classification"]["status_code"], "OK")
        self.assertTrue(result["classification"]["candidates"])
        self.assertEqual(result["version_basis"]["same_version"], True)
        self.assertIn("audit_receipt", result)
        self.assertEqual(result["audit_receipt"]["version_basis_same"], True)

    def test_02_partial_later_scope_is_preserved_and_old_gap_filled(self) -> None:
        """需求5/6：合并计划保留后来裁定 L，并用有效旧裁定 O 补缺口，而非全量恢复旧版。"""
        self._g0 = self._build_partial_scope_world()
        rev = self._revoke_partial()
        plan = rev["scope_merge"]

        self.assertFalse(rev["idempotent_replay"])
        self.assertIn("RUL-LATER-AUTO", plan["retained_ids"])
        self.assertIn("RUL-OLD-HORSE", plan["retained_ids"])
        self.assertIn("RUL-OLD-BAT", plan["gap_fill_ids"])
        self.assertEqual(plan["withheld_ids"], [])
        self.assertIn("RUL-LATER-AUTO", plan["merged_ruling_ids"])
        self.assertIn("RUL-OLD-BAT", plan["merged_ruling_ids"])
        self.assertNotIn("RUL-BAD-SOLID", plan["merged_ruling_ids"])

        decisions = {d["ruling_id"]: d for d in plan["decisions"]}
        self.assertEqual(decisions["RUL-LATER-AUTO"]["action"], "retained")
        self.assertEqual(decisions["RUL-OLD-BAT"]["action"], "gap_fill")
        self.assertIn("RUL-BAD-SOLID", decisions["RUL-OLD-BAT"]["related_ruling_ids"])
        self.assertIn("RUL-LATER-AUTO", decisions["RUL-OLD-BAT"]["related_ruling_ids"])
        self.assertEqual(decisions["RUL-BAD-SOLID"]["action"], "revoked")

        # 归类结果：后来裁定专属品名仍按新税率 5% 命中 L，不被旧版 10% 挤掉
        auto = self.pipe.classify_and_audit(AUTO_QUERY)["classification"]["candidates"][0]
        self.assertEqual(auto["ruling_id"], "RUL-LATER-AUTO")
        self.assertAlmostEqual(auto["mfn_rate"], 5.0)

        # 缺口品名（旧裁定自有品名）由有效旧裁定 O 以 10% 补上
        old = self.pipe.classify_and_audit(OLD_BAT_QUERY)["classification"]["candidates"][0]
        self.assertEqual(old["ruling_id"], "RUL-OLD-BAT")
        self.assertAlmostEqual(old["mfn_rate"], 10.0)

        # 被撤裁定任何情况下都不出现在候选中
        bad_resp = self.pipe.classify_and_audit(BAD_QUERY)["classification"]
        self.assertNotIn("RUL-BAD-SOLID", [c["ruling_id"] for c in bad_resp["candidates"]])

        # 修订库状态：R=revoked，补位 O 恢复 active，后来 L 保持 active
        statuses = {r.ruling_id: r.status for r in self.pipe.vault_service.list_rulings()}
        self.assertEqual(statuses["RUL-BAD-SOLID"], "revoked")
        self.assertEqual(statuses["RUL-OLD-BAT"], "active")
        self.assertEqual(statuses["RUL-LATER-AUTO"], "active")

        # 回执依据与世代戳一致
        receipt_id = self.pipe.classify_and_audit(AUTO_QUERY)["audit_receipt"]["receipt_id"]
        basis = self.pipe.verify_receipt_version_basis(receipt_id)
        self.assertTrue(basis["consistent"], basis)

    def test_03_restart_preserves_merge_and_tombstone_and_idempotency(self) -> None:
        """重启回读：合并结果、墓碑与工单幂等均持久化。"""
        self._g0 = self._build_partial_scope_world()
        rev = self._revoke_partial()
        original_rev_id = rev["record"]["revocation_id"]
        original_gen = rev["record"]["new_generation"]

        restarted = self._make_pipeline()
        status = restarted.system_status()
        self.assertEqual(status["journal_mode"], "wal")
        self.assertEqual(status["revocation_count"], 1)
        self.assertEqual(status["latest_revocation_version"], 1)
        self.assertEqual(status["revoked_tombstone_count"], 1)
        self.assertTrue(status["monotonic_generations_ok"])
        self.assertEqual(status["active_generation"]["generation_id"], original_gen)
        self.assertEqual(status["active_generation"]["revocation_version"], original_rev_id)

        # 重启后归类结论不变
        auto = restarted.classify_and_audit(AUTO_QUERY)["classification"]["candidates"][0]
        self.assertEqual(auto["ruling_id"], "RUL-LATER-AUTO")
        old = restarted.classify_and_audit(OLD_BAT_QUERY)["classification"]["candidates"][0]
        self.assertEqual(old["ruling_id"], "RUL-OLD-BAT")

        # 同一工单重试仍返回原回执，不新增记录/世代
        retry = restarted.revoke_rulings(
            ticket_id="REV-PARTIAL-1",
            operator="compliance_reviewer_01",
            reason="超时重试",
            revoked_ruling_ids=["RUL-BAD-SOLID"],
            rollback_to_generation=self._g0,
        )
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["record"]["revocation_id"], original_rev_id)
        self.assertEqual(retry["record"]["new_generation"], original_gen)
        self.assertEqual(len(restarted.revoke_mgr.list_revocations()), 1)
        self.assertEqual(len(restarted.publisher.list_generations()), len(self.pipe.publisher.list_generations()))

    def test_04_retransmitted_revoked_ruling_never_ranks(self) -> None:
        """需求2：作废裁定随增量包（含 supersede）重传后仍被墓碑钉死，新世代与检索均排除。"""
        self._g0 = self._build_partial_scope_world()
        self._revoke_partial()

        # 关务侧把先前作废的 R 随 Q4 增量包原样重传（带取代标志，最危险路径）
        retransmit = dict(BAD_SOLID)
        retransmit["spec_notes"] = "储能电芯 高能量密度 固态电池 全系列 增量包重传"
        commit = self.pipe.ingest_rows(
            batch_id="B4-RETRANSMIT",
            source_label="hs_delta_retransmit.jsonl",
            raw_rows=[retransmit],
            supersede_previous=True,
        )
        vault_commit = commit["vault_commit"]
        self.assertEqual(vault_commit["suppressed_revoked_ids"], ["RUL-BAD-SOLID"])
        self.assertEqual(vault_commit["suppressed_revoked_count"], 1)
        self.assertEqual(vault_commit["overlap_count"], 0)

        row = self.pipe.vault_service.list_rulings(ruling_ids=["RUL-BAD-SOLID"])[0]
        self.assertEqual(row.status, "revoked")
        self.assertIn("RUL-BAD-SOLID", self.pipe.vault_service.list_revoked_tombstone_ids())

        # 墓碑拦截未触发同 HS 取代副作用：补位 O 与后来 L 仍为 active
        statuses = {r.ruling_id: r.status for r in self.pipe.vault_service.list_rulings()}
        self.assertEqual(statuses["RUL-OLD-BAT"], "active")
        self.assertEqual(statuses["RUL-LATER-AUTO"], "active")

        # 重传后发布的新版正式世代不得包含 R
        new_summary = self.pipe.publish_index(as_of_date="2026-08-01", role="active", note="Q4 after retransmit")
        meta = self.pipe.publisher.get_generation_meta(new_summary["generation_id"])
        self.assertNotIn("RUL-BAD-SOLID", meta.ruling_ids)
        snapshot = self.pipe.publisher.load_snapshot(config=self.pipe.weights_config, role="active")
        self.assertNotIn("RUL-BAD-SOLID", {d.ruling_id for d in snapshot.documents})

        resp = self.pipe.classify_and_audit(BAD_QUERY, record_audit=False)["classification"]
        self.assertNotIn("RUL-BAD-SOLID", [c["ruling_id"] for c in resp["candidates"]])

        # 跨重启后重传再发布，墓碑依然生效
        restarted = self._make_pipeline()
        self.assertIn("RUL-BAD-SOLID", restarted.vault_service.list_revoked_tombstone_ids())
        restarted.publish_index(as_of_date="2026-08-01", role="active", note="post-restart publish")
        resp2 = restarted.classify_and_audit(BAD_QUERY, record_audit=False)["classification"]
        self.assertNotIn("RUL-BAD-SOLID", [c["ruling_id"] for c in resp2["candidates"]])

    def test_05_near_duplicate_old_ruling_is_withheld_to_protect_later_scope(self) -> None:
        """需求6 反面边界：旧裁定与保留的后来裁定近乎同 scope 换版时不恢复，避免旧税率竞争。"""
        # G0 旧 O（与后来 L 同一品名、规格近乎一致，仅税率/版本不同）
        old_same = ruling(
            "RUL-SAME-OLD", "85076000", "锂离子蓄电池组", 10.0,
            spec_notes="储能模组 动力电芯 磷酸铁锂 原税则", priority=10,
        )
        bad_bridge = ruling(
            "RUL-BRIDGE-BAD", "85076000", "固态锂离子蓄电池组", 6.0,
            spec_notes="桥接待撤裁定", effective_from="2026-05-01", priority=20,
        )
        later_same = ruling(
            "RUL-SAME-LATER", "85076000", "锂离子蓄电池组", 8.0,
            spec_notes="储能模组 动力电芯 磷酸铁锂 新版税则",
            effective_from="2026-07-01", priority=30,
        )
        self.pipe.ingest_rows("B0", "base", [old_same])
        g0 = self.pipe.publish_index(as_of_date="2026-06-30", role="active")["generation_id"]
        self.pipe.ingest_rows("B1", "bridge", [bad_bridge], supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-06-30", role="active")
        self.pipe.ingest_rows("B2", "later-same", [later_same], supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-08-01", role="active")

        rev = self.pipe.revoke_rulings(
            ticket_id="REV-DUP-1", operator="t", reason="撤桥接裁定",
            revoked_ruling_ids=["RUL-BRIDGE-BAD"], rollback_to_generation=g0,
        )
        plan = rev["scope_merge"]
        self.assertIn("RUL-SAME-LATER", plan["retained_ids"])
        self.assertIn("RUL-SAME-OLD", plan["withheld_ids"])
        self.assertEqual(plan["gap_fill_ids"], [])
        decision = {d["ruling_id"]: d for d in plan["decisions"]}["RUL-SAME-OLD"]
        self.assertEqual(decision["action"], "withhold_duplicate_later")
        self.assertEqual(decision["related_ruling_ids"], ["RUL-SAME-LATER"])

        top = self.pipe.classify_and_audit(OLD_BAT_QUERY, record_audit=False)["classification"]["candidates"][0]
        self.assertEqual(top["ruling_id"], "RUL-SAME-LATER")
        self.assertAlmostEqual(top["mfn_rate"], 8.0)

    def test_06_shipped_sample_partial_flow_keeps_all_later_lineages(self) -> None:
        """用仓库样例数据验证：撤 RUL-2026-013 后，Q2 鲑鱼/茶与 Q3 车用裁定均保留，007 补位。"""
        self.pipe.ingest_jsonl_file("B-Q1", SAMPLE_DIR / "hs_bulletin_2026q1.jsonl")
        g1 = self.pipe.publish_index(as_of_date="2026-03-31", role="active", note="Q1")["generation_id"]
        self.pipe.ingest_jsonl_file(
            "B-Q2", SAMPLE_DIR / "hs_revision_delta_2026q2.jsonl", supersede_previous=True
        )
        shadow_gen = self.pipe.publish_index(as_of_date="2026-06-30", role="shadow", note="Q2 shadow")["generation_id"]
        self.pipe.promote_shadow(shadow_gen)

        q3 = [ruling(
            "RUL-2026-014", "85076000", "车用固态电解质锂离子蓄电池模组", 5.0,
            spec_notes="乘用车专用 后续部分覆盖裁定", effective_from="2026-07-01", priority=30,
        )]
        self.pipe.ingest_rows("B-Q3", "q3-partial", q3, supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-08-01", role="active", note="Q3")

        rev = self.pipe.revoke_rulings(
            ticket_id="REV-SAMPLE-HARDEN", operator="reviewer_a",
            reason="撤回固态电池暂定税率裁定", revoked_ruling_ids=["RUL-2026-013"],
            rollback_to_generation=g1,
        )
        plan = rev["scope_merge"]
        self.assertIn("RUL-2026-014", plan["retained_ids"])
        self.assertIn("RUL-2026-011", plan["retained_ids"])
        self.assertIn("RUL-2026-012", plan["retained_ids"])
        self.assertIn("RUL-2026-007", plan["gap_fill_ids"])
        # 鲑鱼旧版 002 属于 011 后来谱系，不应被本电池工单顺手恢复
        self.assertIn("RUL-2026-002", plan["withheld_ids"] + [
            d["ruling_id"] for d in plan["decisions"] if d["action"] == "out_of_revocation_scope"
        ])

        def top_ruling(query: str) -> tuple[str, float]:
            resp = self.pipe.classify_and_audit(query, record_audit=False)["classification"]
            self.assertNotIn("RUL-2026-013", [c["ruling_id"] for c in resp["candidates"]])
            first = resp["candidates"][0]
            return first["ruling_id"], first["mfn_rate"]

        self.assertEqual(top_ruling("车用固态电解质锂离子蓄电池模组"), ("RUL-2026-014", 5.0))
        self.assertEqual(top_ruling("锂离子蓄电池组"), ("RUL-2026-007", 10.0))
        self.assertEqual(top_ruling("冰鲜大西洋鲑鱼三文鱼"), ("RUL-2026-011", 5.0))
        self.assertEqual(top_ruling("小包装红茶茶包"), ("RUL-2026-012", 15.0))


class TicketIdempotencyHttpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = CustomsBulletinPipeline(
            db_path=self.tmp / "idem.sqlite3",
            snapshot_dir=self.tmp / "snap",
            policy_path=POLICY,
            weights_path=WEIGHTS,
        )
        self.pipe.ingest_rows("B0", "base", [
            ruling("RUL-O", "85076000", "锂离子蓄电池组", 10.0),
        ])
        self.g1 = self.pipe.publish_index(as_of_date="2026-06-30", role="active")["generation_id"]
        self.pipe.ingest_rows("B1", "bad", [
            ruling("RUL-X", "85076000", "待撤固态电池模组", 6.0, effective_from="2026-05-01"),
        ], supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-06-30", role="active")
        self.dispatcher = BulletinRequestDispatcher(self.pipe)
        self.body = {
            "ticket_id": "REV-HTTP-DUP",
            "operator": "api_reviewer",
            "reason": "超时重试幂等核验",
            "revoked_ruling_ids": ["RUL-X"],
            "rollback_to_generation": self.g1,
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dispatcher_same_ticket_retry_returns_original_receipt(self) -> None:
        code1, out1 = self.dispatcher.dispatch("POST", "/api/v1/rulings/revoke", self.body)
        code2, out2 = self.dispatcher.dispatch("POST", "/api/v1/rulings/revoke", self.body)
        self.assertEqual(code1, 200)
        self.assertEqual(code2, 200)
        self.assertFalse(out1["idempotent_replay"])
        self.assertTrue(out2["idempotent_replay"])
        self.assertEqual(out2["record"]["revocation_id"], out1["record"]["revocation_id"])
        self.assertEqual(out2["record"]["new_generation"], out1["record"]["new_generation"])
        self.assertEqual(out2["record"]["created_at"], out1["record"]["created_at"])
        self.assertEqual(len(self.pipe.revoke_mgr.list_revocations()), 1)
        gen_count = len(self.pipe.publisher.list_generations())

        # 第三次并发式重试（多线程同时打同一工单）仍只产生一条回执
        results: list[tuple[int, dict]] = []
        lock = threading.Lock()

        def call() -> None:
            code, payload = self.dispatcher.dispatch("POST", "/api/v1/rulings/revoke", dict(self.body))
            with lock:
                results.append((code, payload))

        threads = [threading.Thread(target=call) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(code == 200 for code, _ in results))
        self.assertTrue(all(p["record"]["revocation_id"] == out1["record"]["revocation_id"] for _, p in results))
        self.assertEqual(len(self.pipe.revoke_mgr.list_revocations()), 1)
        self.assertEqual(len(self.pipe.publisher.list_generations()), gen_count)

    def test_http_server_retry_and_revocations_route(self) -> None:
        server = build_http_server(self.pipe, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def post_revoke() -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/rulings/revoke",
                    data=json.dumps(self.body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            first = post_revoke()
            retry = post_revoke()
            self.assertFalse(first["idempotent_replay"])
            self.assertTrue(retry["idempotent_replay"])
            self.assertEqual(retry["record"]["revocation_id"], first["record"]["revocation_id"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/v1/rulings/revocations", timeout=5
            ) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(listing["count"], 1)
            self.assertEqual(listing["revocations"][0]["ticket_id"], "REV-HTTP-DUP")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=5) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
            self.assertIn(
                ("GET", "/api/v1/rulings/revocations"),
                {(r["method"], r["path"]) for r in routes},
            )
        finally:
            server.shutdown()
            server.server_close()


class ConcurrentVersionBasisTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pipe = CustomsBulletinPipeline(
            db_path=self.tmp / "conc.sqlite3",
            snapshot_dir=self.tmp / "snap",
            policy_path=POLICY,
            weights_path=WEIGHTS,
        )
        victims = [
            ruling(f"RUL-V{i}", f"850760{i:02d}", f"蓄电池模组型号{i}", 10.0 + i, spec_notes=f"储能 {i}")
            for i in range(4)
        ]
        self.pipe.ingest_rows("B0", "base", victims)
        self.g0 = self.pipe.publish_index(as_of_date="2026-06-30", role="active")["generation_id"]
        bads = [
            ruling(f"RUL-BAD{i}", f"850760{i:02d}", f"待撤固态电池型号{i}", 6.0,
                   spec_notes="暂定税率", effective_from="2026-05-01", priority=20)
            for i in range(4)
        ]
        self.pipe.ingest_rows("B1", "bad", bads, supersede_previous=True)
        self.pipe.publish_index(as_of_date="2026-06-30", role="active")
        self.errors: list[tuple[str, int, str]] = []
        self.receipt_ids: list[str] = []
        self._receipt_lock = threading.Lock()
        self.barrier = threading.Barrier(13)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_concurrent_revoke_publish_classify_receipts_share_version(self) -> None:
        def revoke_worker(i: int) -> None:
            try:
                self.barrier.wait()
                out = self.pipe.revoke_rulings(
                    ticket_id=f"REV-CONC-{i}", operator="conc", reason=f"并发撤单 {i}",
                    revoked_ruling_ids=[f"RUL-BAD{i}"], rollback_to_generation=self.g0,
                )
                # 同一工单超时重试必须返回原回执且不换版
                retry = self.pipe.revoke_rulings(
                    ticket_id=f"REV-CONC-{i}", operator="conc", reason=f"并发撤单 {i}",
                    revoked_ruling_ids=[f"RUL-BAD{i}"], rollback_to_generation=self.g0,
                )
                self.assertTrue(out["record"]["new_generation"] > out["record"]["from_generation"])
                self.assertTrue(retry["idempotent_replay"])
                self.assertEqual(retry["record"]["revocation_id"], out["record"]["revocation_id"])
            except Exception as exc:  # pragma: no cover - 并发失败时收集
                self.errors.append(("revoke", i, repr(exc)))

        def publish_worker(j: int) -> None:
            try:
                self.barrier.wait()
                for _ in range(4):
                    self.pipe.publish_index(as_of_date="2026-06-30", role="active", note=f"conc-publish-{j}")
            except Exception as exc:  # pragma: no cover
                self.errors.append(("publish", j, repr(exc)))

        queries = ["蓄电池模组型号0", "待撤固态电池型号1", "蓄电池模组型号2", "储能", "蓄电池模组型号3"]

        def classify_worker(k: int) -> None:
            try:
                self.barrier.wait()
                for n in range(12):
                    result = self.pipe.classify_and_audit(queries[(k + n) % len(queries)])
                    self.assertTrue(result["audit_receipt"]["version_basis_same"])
                    with self._receipt_lock:
                        self.receipt_ids.append(result["audit_receipt"]["receipt_id"])
            except Exception as exc:  # pragma: no cover
                self.errors.append(("classify", k, repr(exc)))

        threads: list[threading.Thread] = []
        for i in range(4):
            threads.append(threading.Thread(target=revoke_worker, args=(i,)))
        for j in range(3):
            threads.append(threading.Thread(target=publish_worker, args=(j,)))
        for k in range(6):
            threads.append(threading.Thread(target=classify_worker, args=(k,)))
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(self.errors, [], msg=f"并发工作线程异常: {self.errors}")
        self.assertEqual(len(self.receipt_ids), 72)

        # 每张回执的归类世代与撤单版本戳都指向同一一致版本点
        for receipt_id in self.receipt_ids:
            basis = self.pipe.verify_receipt_version_basis(receipt_id)
            self.assertTrue(basis["consistent"], msg=f"回执版本依据不一致: {basis}")

        # 4 个工单各一条撤单记录（每线程内部重试未产生重复），世代严格单调
        records = self.pipe.revoke_mgr.list_revocations()
        self.assertEqual(len(records), 4)
        self.assertEqual(len({r.ticket_id for r in records}), 4)
        self.assertTrue(self.pipe.revoke_mgr.verify_monotonic_generations())
        gen_ids = [g.generation_id for g in self.pipe.publisher.list_generations()]
        self.assertEqual(gen_ids, sorted(set(gen_ids)))

        # 终态正式索引：所有并发作废裁定缺席，旧补位裁定在位
        docs = {d.ruling_id for d in self.pipe.publisher.load_snapshot(
            config=self.pipe.weights_config, role="active"
        ).documents}
        for i in range(4):
            self.assertNotIn(f"RUL-BAD{i}", docs)
            self.assertIn(f"RUL-V{i}", docs)


if __name__ == "__main__":
    unittest.main()
