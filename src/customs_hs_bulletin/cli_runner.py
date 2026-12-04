"""跨境税则商品归类索引 CLI 工具：支持增量发布、影子比对、撤单回滚、脏数据演示与服务启动。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from customs_hs_bulletin.bulletin_pipeline import CustomsBulletinPipeline
from customs_hs_bulletin.http_gateway import build_http_server


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _make_pipeline(args: argparse.Namespace) -> CustomsBulletinPipeline:
    return CustomsBulletinPipeline(
        db_path=args.db,
        snapshot_dir=args.snapshots,
        policy_path=args.policy,
        weights_path=args.weights,
    )


def cmd_init_demo(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    sample_dir = Path(args.sample_dir)
    base_res = pipeline.ingest_jsonl_file("BATCH-Q1-BASE", sample_dir / "hs_bulletin_2026q1.jsonl")
    active_snap = pipeline.publish_index(as_of_date="2026-03-31", role="active", note="Q1 baseline release")
    delta_res = pipeline.ingest_jsonl_file(
        "BATCH-Q2-DELTA",
        sample_dir / "hs_revision_delta_2026q2.jsonl",
        supersede_previous=True,
    )
    shadow_snap = pipeline.publish_index(as_of_date="2026-06-30", role="shadow", note="Q2 delta shadow build")
    diff_report = pipeline.compare_active_and_shadow(
        ["冰鲜大西洋鲑鱼三文鱼", "锂离子蓄电池储能模组", "改良种用纯种马", "红茶茶包"]
    )
    _emit_json(
        {
            "baseline_ingest": base_res["vault_commit"],
            "active_generation": active_snap,
            "delta_ingest": delta_res["vault_commit"],
            "shadow_generation": shadow_snap,
            "shadow_comparison": diff_report,
        }
    )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    res = pipeline.ingest_jsonl_file(
        batch_id=args.batch_id,
        jsonl_path=args.file,
        supersede_previous=args.supersede,
    )
    _emit_json(res)
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    res = pipeline.publish_index(as_of_date=args.as_of, role=args.role, note=args.note)
    _emit_json(res)
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    if args.file:
        payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        outcome = pipeline.revoke_rulings(
            ticket_id=str(payload["revocation_ticket"]),
            operator=str(payload.get("operator", "cli_reviewer")),
            reason=str(payload["reason"]),
            revoked_ruling_ids=list(payload["revoked_ruling_ids"]),
            rollback_to_generation=int(payload["rollback_to_generation"]),
        )
    else:
        outcome = pipeline.revoke_rulings(
            ticket_id=args.ticket,
            operator=args.operator,
            reason=args.reason,
            revoked_ruling_ids=args.ruling_ids,
            rollback_to_generation=args.rollback_to,
        )
    _emit_json(outcome)
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    res = pipeline.classify_and_audit(
        query_text=args.query,
        role=args.role,
        chapter_hint=args.chapter,
        top_k=args.top_k,
        record_audit=not args.no_audit,
    )
    _emit_json(res)
    return 0


def cmd_dirty_demo(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    sample_dir = Path(args.sample_dir)
    base_res = pipeline.ingest_jsonl_file("BATCH-BASE-DIRTY", sample_dir / "hs_bulletin_2026q1.jsonl")
    pipeline.publish_index(as_of_date="2026-06-30", role="active", note="baseline before dirty batch")
    dirty_res = pipeline.ingest_jsonl_file(
        "BATCH-DIRTY-CONFLICT",
        sample_dir / "hs_dirty_conflicts.jsonl",
        supersede_previous=False,
    )
    empty_query = pipeline.classify_and_audit(
        query_text="火星玄武岩陨石标本",
        role="active",
        record_audit=True,
    )
    _emit_json(
        {
            "baseline_stored": base_res["vault_commit"]["stored_count"],
            "dirty_ingest_conflicts": dirty_res["ingest"]["conflicts"],
            "dirty_ingest_rejected": dirty_res["ingest"]["rejected"],
            "dirty_overlap_alerts": dirty_res["vault_commit"]["overlap_alerts"],
            "blocked_for_promotion": dirty_res["vault_commit"]["blocked_for_promotion"],
            "empty_match_response": empty_query,
        }
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    _emit_json(pipeline.system_status())
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    pipeline = _make_pipeline(args)
    server = build_http_server(pipeline, host=args.host, port=args.port)
    print(f"customs_hs_bulletin HTTP gateway listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="customs-hs-bulletin",
        description="跨境税则商品归类索引：增量发布、双版本影子比对与作废裁定撤单回滚工具",
    )
    parser.add_argument("--db", default=None, help="SQLite WAL 数据库路径")
    parser.add_argument("--snapshots", default=None, help="审计回执原子 JSON 快照目录")
    parser.add_argument("--policy", default=None, help="税则策略 JSON 配置路径")
    parser.add_argument("--weights", default=None, help="BM25 与融合权重 JSON 配置路径")

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_demo = subparsers.add_parser("init-demo", help="载入基线与增量包并执行双版本影子比对")
    p_demo.add_argument("--sample-dir", default="sample_data", help="样例数据目录")
    p_demo.set_defaults(func=cmd_init_demo)

    p_ingest = subparsers.add_parser("ingest", help="导入 JSONL 税则增量包")
    p_ingest.add_argument("--batch-id", required=True, help="修订批次号")
    p_ingest.add_argument("--file", required=True, help="JSONL 文件路径")
    p_ingest.add_argument("--supersede", action="store_true", help="是否取代同税号旧活跃裁定")
    p_ingest.set_defaults(func=cmd_ingest)

    p_pub = subparsers.add_parser("publish", help="按生效日期发布正式或影子世代")
    p_pub.add_argument("--as-of", default="2026-06-30", help="生效截止日期 YYYY-MM-DD")
    p_pub.add_argument("--role", choices=["active", "shadow"], default="active", help="发布角色")
    p_pub.add_argument("--note", default="", help="发布备注")
    p_pub.set_defaults(func=cmd_publish)

    p_rev = subparsers.add_parser("revoke", help="执行作废裁定撤单并回滚世代")
    p_rev.add_argument("--file", default=None, help="撤单指令 JSON 文件")
    p_rev.add_argument("--ticket", default="REV-MANUAL", help="撤单工单号")
    p_rev.add_argument("--operator", default="cli_reviewer", help="操作复核员")
    p_rev.add_argument("--reason", default="compliance revocation", help="撤单原因")
    p_rev.add_argument("--ruling-ids", nargs="*", default=[], help="作废裁定编号列表")
    p_rev.add_argument("--rollback-to", type=int, default=1, help="回滚目标安全世代编号")
    p_rev.set_defaults(func=cmd_revoke)

    p_cls = subparsers.add_parser("classify", help="执行商品税则归类检索")
    p_cls.add_argument("--query", required=True, help="商品申报品名或规格描述")
    p_cls.add_argument("--role", choices=["active", "shadow"], default="active", help="检索世代角色")
    p_cls.add_argument("--chapter", default=None, help="可选章目提示（两位数字）")
    p_cls.add_argument("--top-k", type=int, default=5, help="返回候选条数")
    p_cls.add_argument("--no-audit", action="store_true", help="跳过写入审计回执")
    p_cls.set_defaults(func=cmd_classify)

    p_dirty = subparsers.add_parser("dirty-demo", help="演示重复键冲突、区间重叠与空命中安全退化")
    p_dirty.add_argument("--sample-dir", default="sample_data", help="样例数据目录")
    p_dirty.set_defaults(func=cmd_dirty_demo)

    p_status = subparsers.add_parser("status", help="回读 SQLite 持久化世代与撤单审计状态")
    p_status.set_defaults(func=cmd_status)

    p_serve = subparsers.add_parser("serve", help="启动纯标准库 ThreadingHTTPServer HTTP 网关")
    p_serve.add_argument("--host", default="0.0.0.0", help="监听地址")
    p_serve.add_argument("--port", type=int, default=18324, help="监听端口")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
