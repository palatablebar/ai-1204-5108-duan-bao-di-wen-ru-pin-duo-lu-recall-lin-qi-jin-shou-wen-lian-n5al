"""Standard-library ThreadingHTTPServer API for cold_dairy_recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from cold_dairy_recall.cli import DairyRecallOrchestrator
from cold_dairy_recall.flavor_graph_recall import FlavorEdge, FlavorGraphRecallRequest
from cold_dairy_recall.sku_bm25_retriever import Bm25RecallRequest, DairySkuDocument
from cold_dairy_recall.truck_temp_monitor import (
    OptimisticLockConflictError,
    PolicyUpdateRequest,
    TruckTelemetryEvent,
)

ROUTE_DIRECTORY: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness check and active cold-chain version"},
    {"method": "GET", "path": "/routes", "summary": "List available diagnostic and recall endpoints"},
    {"method": "GET", "path": "/api/coldchain/state", "summary": "Read committed M6 WAL cold-chain state"},
    {"method": "POST", "path": "/api/coldchain/breach", "summary": "Report refrigerated truck thermal event"},
    {"method": "POST", "path": "/api/coldchain/policy", "summary": "Update cold-chain policy with optimistic lock"},
    {"method": "POST", "path": "/api/recall/bm25", "summary": "Invoke M1 dairy SKU BM25 recall"},
    {"method": "POST", "path": "/api/recall/flavor-graph", "summary": "Invoke M2 flavor/culture graph recall"},
    {"method": "POST", "path": "/api/recall/pipeline", "summary": "Run full M1-M7 chilled dairy recall pipeline"},
    {"method": "GET", "path": "/api/audit/runs", "summary": "List recent M7 persisted restock audit trails"},
]


class ColdDairyHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a DairyRecallOrchestrator instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        orchestrator: DairyRecallOrchestrator,
    ) -> None:
        self.orchestrator = orchestrator
        super().__init__(server_address, ColdDairyRequestHandler)


class ColdDairyRequestHandler(BaseHTTPRequestHandler):
    """JSON request dispatcher for chilled dairy recall and cold-chain endpoints."""

    server: ColdDairyHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("COLD_DAIRY_QUIET_HTTP", "0") == "1":
            return
        super().log_message(format, *args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > 5 * 1024 * 1024:
            raise ValueError("Request body size out of bounds")
        raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed JSON body: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Request JSON payload must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query_params = parse_qs(parsed.query)
        orch = self.server.orchestrator

        if path == "/healthz":
            state = orch.monitor_service.get_current_state()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "cold_dairy_recall",
                    "journal_mode": orch.store.journal_mode(),
                    "policy_version": state.version,
                    "policy_digest": state.policy_digest,
                    "breached_trucks": list(state.breached_trucks),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_DIRECTORY})
            return

        if path == "/api/coldchain/state":
            state = orch.monitor_service.get_current_state()
            limit = int(query_params.get("events_limit", ["15"])[0])
            self._send_json(
                HTTPStatus.OK,
                {
                    "state": state.to_dict(),
                    "recent_events": orch.monitor_service.recent_events(limit=limit),
                },
            )
            return

        if path == "/api/audit/runs":
            limit = int(query_params.get("limit", ["20"])[0])
            runs = orch.audit_service.list_recent_runs(limit=limit)
            self._send_json(HTTPStatus.OK, {"runs": runs, "count": len(runs)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        orch = self.server.orchestrator

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "message": str(exc)})
            return

        try:
            if path == "/api/coldchain/breach":
                event = TruckTelemetryEvent.from_dict(body)
                expected_version = body.get("expected_version")
                exp_v = int(expected_version) if expected_version is not None else None
                assessment, state = orch.monitor_service.record_telemetry_event(
                    event,
                    expected_version=exp_v,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "assessment": assessment.to_dict(),
                        "state": state.to_dict(),
                    },
                )
                return

            if path == "/api/coldchain/policy":
                if "expected_version" not in body:
                    raise ValueError("expected_version is required for policy updates")
                req = PolicyUpdateRequest(
                    expected_version=int(body["expected_version"]),
                    max_safe_temp_c=(
                        float(body["max_safe_temp_c"]) if "max_safe_temp_c" in body else None
                    ),
                    min_safe_temp_c=(
                        float(body["min_safe_temp_c"]) if "min_safe_temp_c" in body else None
                    ),
                    max_excursion_minutes=(
                        int(body["max_excursion_minutes"])
                        if "max_excursion_minutes" in body
                        else None
                    ),
                    severe_breach_temp_c=(
                        float(body["severe_breach_temp_c"])
                        if "severe_breach_temp_c" in body
                        else None
                    ),
                    cutoff_hours_overrides={
                        str(k): float(v)
                        for k, v in dict(body.get("cutoff_hours_overrides", {})).items()
                    },
                    cleared_trucks=tuple(str(t) for t in body.get("cleared_trucks", ())),
                )
                state = orch.monitor_service.update_policy_optimistic(req)
                self._send_json(HTTPStatus.OK, {"state": state.to_dict()})
                return

            if path == "/api/recall/bm25":
                docs = tuple(DairySkuDocument.from_dict(item) for item in body.get("documents", []))
                res = orch.bm25_service.retrieve(
                    Bm25RecallRequest(
                        query=str(body.get("query", "")),
                        documents=docs,
                        top_k=int(body.get("top_k", 10)),
                    )
                )
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if path == "/api/recall/flavor-graph":
                edges = tuple(FlavorEdge.from_dict(item) for item in body.get("edges", []))
                res = orch.flavor_service.recall(
                    FlavorGraphRecallRequest(
                        seed_flavors=tuple(str(s) for s in body.get("seed_flavors", ())),
                        edges=edges,
                        sku_to_lot={
                            str(k): str(v) for k, v in dict(body.get("sku_to_lot", {})).items()
                        },
                        top_k=int(body.get("top_k", 10)),
                    )
                )
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if path == "/api/recall/pipeline":
                ingest_flag = bool(body.get("ingest_telemetry", False))
                result = orch.execute_batch(body, ingest_telemetry=ingest_flag)
                self._send_json(HTTPStatus.OK, result)
                return

        except OptimisticLockConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "OPTIMISTIC_LOCK_CONFLICT",
                    "message": str(exc),
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
            return
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_INPUT", "message": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path = "data/cold_dairy_state.db",
    policy_path: str | Path | None = None,
    export_dir: str | Path | None = None,
) -> ColdDairyHttpServer:
    """Instantiate a configured ColdDairyHttpServer (supports port=0 for tests)."""
    orchestrator = DairyRecallOrchestrator(
        db_path=db_path,
        policy_path=policy_path,
        export_dir=export_dir,
    )
    return ColdDairyHttpServer((host, port), orchestrator)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run cold_dairy_recall HTTP API server")
    parser.add_argument("--host", default=os.environ.get("COLD_DAIRY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COLD_DAIRY_PORT", "8000")))
    parser.add_argument(
        "--db-path",
        default=os.environ.get("COLD_DAIRY_DB_PATH", "data/cold_dairy_state.db"),
    )
    parser.add_argument(
        "--policy-path",
        default=os.environ.get("COLD_DAIRY_POLICY_PATH"),
    )
    parser.add_argument(
        "--export-dir",
        default=os.environ.get("COLD_DAIRY_EXPORT_DIR", "data/exports"),
    )
    args = parser.parse_args(argv)

    server = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db_path,
        policy_path=args.policy_path,
        export_dir=args.export_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
