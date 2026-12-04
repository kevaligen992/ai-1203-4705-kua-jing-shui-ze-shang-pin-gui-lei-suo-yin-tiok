"""基于 Python 标准库 ThreadingHTTPServer 的表驱动 HTTP JSON 网关。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from customs_hs_bulletin.bulletin_pipeline import CustomsBulletinPipeline


@dataclass(frozen=True)
class RouteSpec:
    """表驱动路由定义。"""

    method: str
    path: str
    summary: str
    handler_name: str


ROUTE_TABLE: tuple[RouteSpec, ...] = (
    RouteSpec("GET", "/healthz", "服务健康与 SQLite WAL 状态检查", "handle_healthz"),
    RouteSpec("GET", "/routes", "列出所有已注册 HTTP JSON 路由", "handle_routes"),
    RouteSpec("GET", "/api/v1/status", "读取当前生效世代、撤单版本与批次状态", "handle_status"),
    RouteSpec("POST", "/api/v1/ingest", "接入税则子目增量包并执行前导零与冲突校验", "handle_ingest"),
    RouteSpec("POST", "/api/v1/shadow/publish", "按生效日期构建并发布正式或影子索引世代", "handle_publish"),
    RouteSpec("POST", "/api/v1/shadow/compare", "双版本影子归类比对与税率跳变裁决", "handle_compare"),
    RouteSpec("POST", "/api/v1/rulings/revoke", "作废裁定撤单并执行范围合并回滚与世代单调递增", "handle_revoke"),
    RouteSpec("GET", "/api/v1/rulings/revocations", "列出全部撤单工单原回执与范围合并裁决", "handle_revocations_list"),
    RouteSpec("POST", "/api/v1/classify", "多路税则归类检索并生成绑定世代审计回执", "handle_classify"),
    RouteSpec("GET", "/api/v1/audit", "列出最近落盘的税则归类审计回执", "handle_audit_list"),
)


class BulletinRequestDispatcher:
    """封装路由处理逻辑，便于服务端与单元测试直接复用。"""

    def __init__(self, pipeline: CustomsBulletinPipeline) -> None:
        self.pipeline = pipeline
        self._lookup: dict[tuple[str, str], RouteSpec] = {
            (spec.method, spec.path): spec for spec in ROUTE_TABLE
        }

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urlparse(raw_path)
        query_params = parse_qs(parsed.query)
        spec = self._lookup.get((method.upper(), parsed.path))
        if spec is None:
            return int(HTTPStatus.NOT_FOUND), {
                "error": "ROUTE_NOT_FOUND",
                "method": method.upper(),
                "path": parsed.path,
            }
        fn: Callable[[dict[str, Any], dict[str, list[str]]], tuple[int, dict[str, Any]]] = getattr(
            self, spec.handler_name
        )
        try:
            return fn(body or {}, query_params)
        except ValueError as exc:
            return int(HTTPStatus.BAD_REQUEST), {"error": "INVALID_REQUEST", "detail": str(exc)}
        except Exception as exc:
            return int(HTTPStatus.INTERNAL_SERVER_ERROR), {"error": "INTERNAL_ERROR", "detail": str(exc)}

    def handle_healthz(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return int(HTTPStatus.OK), {
            "status": "ok",
            "service": "customs_hs_bulletin",
            "journal_mode": self.pipeline.gateway.journal_mode(),
        }

    def handle_routes(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return int(HTTPStatus.OK), {
            "routes": [
                {"method": spec.method, "path": spec.path, "summary": spec.summary}
                for spec in ROUTE_TABLE
            ]
        }

    def handle_status(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return int(HTTPStatus.OK), self.pipeline.system_status()

    def handle_ingest(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        batch_id = str(body.get("batch_id") or "").strip()
        if not batch_id:
            raise ValueError("batch_id is required")
        rows = body.get("rows")
        if not isinstance(rows, list):
            raise ValueError("rows must be a JSON array")
        source_label = str(body.get("source_label") or "http_ingest")
        supersede = bool(body.get("supersede_previous", False))
        result = self.pipeline.ingest_rows(
            batch_id=batch_id,
            source_label=source_label,
            raw_rows=rows,
            supersede_previous=supersede,
        )
        return int(HTTPStatus.OK), result

    def handle_publish(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        as_of_date = body.get("as_of_date")
        role = str(body.get("role") or "active")
        note = str(body.get("note") or "")
        weights_override = body.get("weights_override")
        summary = self.pipeline.publish_index(
            as_of_date=as_of_date,
            role=role,
            note=note,
            weights_override=weights_override if isinstance(weights_override, dict) else None,
        )
        return int(HTTPStatus.OK), summary

    def handle_compare(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        queries = body.get("queries")
        if not isinstance(queries, list):
            raise ValueError("queries must be a list of strings")
        report = self.pipeline.compare_active_and_shadow(queries=queries)
        return int(HTTPStatus.OK), report

    def handle_revoke(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        # ticket_id 是撤单工单幂等键；兼容超时重试方使用的 work_order_id / idempotency_key 别名
        ticket_id = str(
            body.get("ticket_id")
            or body.get("work_order_id")
            or body.get("idempotency_key")
            or ""
        ).strip()
        operator = str(body.get("operator") or "api_reviewer")
        reason = str(body.get("reason") or "").strip()
        ruling_ids = body.get("revoked_ruling_ids")
        rollback_gen = body.get("rollback_to_generation")
        merge_strategy = str(body.get("merge_strategy") or "scope_gap_fill")
        if not isinstance(ruling_ids, list) or rollback_gen is None:
            raise ValueError("revoked_ruling_ids and rollback_to_generation are required")
        outcome = self.pipeline.revoke_rulings(
            ticket_id=ticket_id,
            operator=operator,
            reason=reason,
            revoked_ruling_ids=ruling_ids,
            rollback_to_generation=int(rollback_gen),
            merge_strategy=merge_strategy,
        )
        # 同一工单重试返回 200 与首次原回执（负载中 idempotent_replay=true），不换版
        return int(HTTPStatus.OK), outcome

    def handle_revocations_list(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        records = self.pipeline.list_revocations()
        return int(HTTPStatus.OK), {"count": len(records), "revocations": records}

    def handle_classify(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        query_text = str(body.get("query") or "")
        role = str(body.get("role") or "active")
        chapter_hint = body.get("chapter_hint")
        top_k = body.get("top_k")
        record_audit = bool(body.get("record_audit", True))
        weights_override = body.get("weights_override")
        result = self.pipeline.classify_and_audit(
            query_text=query_text,
            role=role,
            chapter_hint=str(chapter_hint) if chapter_hint is not None else None,
            top_k=int(top_k) if top_k is not None else None,
            weights_override=weights_override if isinstance(weights_override, dict) else None,
            record_audit=record_audit,
        )
        return int(HTTPStatus.OK), result

    def handle_audit_list(self, body: dict[str, Any], params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        limit_raw = params.get("limit", ["20"])[0]
        receipts = self.pipeline.audit_service.list_receipts(limit=int(limit_raw))
        return int(HTTPStatus.OK), {
            "count": len(receipts),
            "receipts": [r.to_dict() for r in receipts],
        }


def build_http_server(
    pipeline: CustomsBulletinPipeline,
    host: str = "127.0.0.1",
    port: int = 18324,
) -> ThreadingHTTPServer:
    """构造绑定表驱动分发器的标准库多线程 HTTP 服务。"""
    dispatcher = BulletinRequestDispatcher(pipeline)

    class GatewayHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            code, payload = dispatcher.dispatch("GET", self.path)
            self._send_json(code, payload)

        def do_POST(self) -> None:
            content_len = int(self.headers.get("Content-Length", "0"))
            raw_bytes = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                body = json.loads(raw_bytes.decode("utf-8")) if raw_bytes.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "MALFORMED_JSON", "detail": str(exc)})
                return
            if not isinstance(body, dict):
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "JSON_OBJECT_REQUIRED"})
                return
            code, payload = dispatcher.dispatch("POST", self.path, body)
            self._send_json(code, payload)

        def log_message(self, format_str: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), GatewayHandler)
