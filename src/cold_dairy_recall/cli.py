"""Command-line interface and pipeline orchestrator for cold_dairy_recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from cold_dairy_recall.core import DairyWalStore, load_policy_json
from cold_dairy_recall.dairy_rrf_calibrator import (
    DairyRrfCalibratorService,
    RrfCalibratorConfig,
    RrfFusionRequest,
)
from cold_dairy_recall.expiry_chain_filter import (
    DairyLotComplianceRecord,
    ExpiryChainFilterService,
    ExpiryFilterRequest,
)
from cold_dairy_recall.flavor_graph_recall import (
    FlavorEdge,
    FlavorGraphConfig,
    FlavorGraphRecallRequest,
    FlavorGraphRecallService,
)
from cold_dairy_recall.restock_audit_trail import (
    RestockAuditRequest,
    RestockAuditTrailService,
)
from cold_dairy_recall.shelf_pos_debiaser import (
    ShelfDebiasConfig,
    ShelfDebiasRequest,
    ShelfExposureContext,
    ShelfPosDebiaserService,
)
from cold_dairy_recall.sku_bm25_retriever import (
    Bm25Config,
    Bm25RecallRequest,
    DairySkuDocument,
    SkuBm25RetrieverService,
)
from cold_dairy_recall.truck_temp_monitor import (
    OptimisticLockConflictError,
    TruckTelemetryEvent,
    TruckTempMonitorService,
)


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class DairyRecallOrchestrator:
    """Coordinates M1..M7 modules with version and policy-digest propagation."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        resolved_policy = (
            Path(policy_path)
            if policy_path
            else _default_project_root() / "configs" / "dairy_coldchain_policy.json"
        )
        self.policy_cfg = load_policy_json(resolved_policy) if resolved_policy.is_file() else {}
        self.store = DairyWalStore(db_path)

        bm25_cfg = self.policy_cfg.get("bm25", {})
        graph_cfg = self.policy_cfg.get("flavor_graph", {})
        rrf_cfg = self.policy_cfg.get("rrf", {})
        debias_cfg = self.policy_cfg.get("shelf_debias", {})

        self.bm25_service = SkuBm25RetrieverService(
            Bm25Config(
                k1=float(bm25_cfg.get("k1", 1.5)),
                b=float(bm25_cfg.get("b", 0.75)),
                temperature=float(bm25_cfg.get("temperature", 1.0)),
            )
        )
        self.flavor_service = FlavorGraphRecallService(
            FlavorGraphConfig(
                damping_alpha=float(graph_cfg.get("damping_alpha", 0.65)),
                min_edge_weight=float(graph_cfg.get("min_edge_weight", 0.05)),
                variance_epsilon=float(graph_cfg.get("variance_epsilon", 1e-12)),
            )
        )
        self.monitor_service = TruckTempMonitorService(
            store=self.store,
            policy_config=self.policy_cfg,
        )
        self.rrf_service = DairyRrfCalibratorService(
            RrfCalibratorConfig(
                k_constant=float(rrf_cfg.get("k_constant", 60.0)),
                bm25_weight=float(rrf_cfg.get("bm25_weight", 0.55)),
                graph_weight=float(rrf_cfg.get("graph_weight", 0.45)),
                quantile_blend_ratio=float(rrf_cfg.get("quantile_blend_ratio", 0.30)),
            )
        )
        self.filter_service = ExpiryChainFilterService(monitor_service=self.monitor_service)
        self.debias_service = ShelfPosDebiaserService(
            ShelfDebiasConfig(
                eta=float(debias_cfg.get("eta", 0.82)),
                min_propensity_clip=float(debias_cfg.get("min_propensity_clip", 0.20)),
                max_weight_clip=float(debias_cfg.get("max_weight_clip", 4.0)),
                self_normalize=bool(debias_cfg.get("self_normalize", True)),
            )
        )
        self.audit_service = RestockAuditTrailService(
            store=self.store,
            default_export_dir=export_dir,
        )

    def execute_batch(
        self,
        batch_payload: Mapping[str, Any],
        *,
        query_override: str | None = None,
        seed_flavors_override: Sequence[str] | None = None,
        top_k_override: int | None = None,
        eval_time_override: str | None = None,
        export_path: str | None = None,
        ingest_telemetry: bool = True,
    ) -> dict[str, Any]:
        """Run full M6 -> M1/M2 -> M3 -> M4 -> M5 -> M7 pipeline and return JSON dict."""
        telemetry_assessments: list[dict[str, Any]] = []
        if ingest_telemetry:
            raw_events = batch_payload.get("truck_telemetry", [])
            events = [TruckTelemetryEvent.from_dict(item) for item in raw_events]
            if events:
                assessments, state = self.monitor_service.ingest_telemetry_batch(events)
                telemetry_assessments = [a.to_dict() for a in assessments]
            else:
                state = self.monitor_service.get_current_state()
        else:
            state = self.monitor_service.get_current_state()

        raw_lots = batch_payload.get("catalog_lots", [])
        documents = tuple(DairySkuDocument.from_dict(item) for item in raw_lots)
        compliance_lots = tuple(DairyLotComplianceRecord.from_dict(item) for item in raw_lots)
        exposure_by_sku = {
            str(item["sku_id"]): ShelfExposureContext.from_dict(item) for item in raw_lots
        }
        sku_to_lot = {doc.sku_id: doc.lot_id for doc in documents}
        edges = tuple(
            FlavorEdge.from_dict(item) for item in batch_payload.get("cooccurrence_edges", [])
        )

        query = query_override if query_override is not None else str(batch_payload.get("query", ""))
        seeds = (
            tuple(seed_flavors_override)
            if seed_flavors_override is not None
            else tuple(str(s) for s in batch_payload.get("seed_flavors", ()))
        )
        top_k = int(top_k_override if top_k_override is not None else batch_payload.get("top_k", 6))
        eval_time = str(
            eval_time_override or batch_payload.get("evaluation_time", "2026-12-04T08:00:00Z")
        )
        store_id = str(batch_payload.get("store_id", "CVS-DEFAULT"))
        batch_id = str(batch_payload.get("batch_id", "BATCH-ADHOC"))

        pool_k = max(top_k * 2, len(documents), 10)
        bm25_res = self.bm25_service.retrieve(
            Bm25RecallRequest(query=query, documents=documents, top_k=pool_k)
        )
        graph_res = self.flavor_service.recall(
            FlavorGraphRecallRequest(
                seed_flavors=seeds,
                edges=edges,
                sku_to_lot=sku_to_lot,
                top_k=pool_k,
            )
        )
        fusion_res = self.rrf_service.fuse(
            RrfFusionRequest(
                query_signature=f"{store_id}:{query}:{'|'.join(sorted(seeds))}",
                bm25_candidates=bm25_res.candidates,
                flavor_candidates=graph_res.candidates,
                cold_chain_state=state,
                top_k=pool_k,
            )
        )
        filter_res = self.filter_service.filter_lots(
            ExpiryFilterRequest(
                evaluation_time=eval_time,
                lots=compliance_lots,
                cold_chain_state=state,
            )
        )
        debias_res = self.debias_service.debias(
            ShelfDebiasRequest(
                fused_candidates=fusion_res.candidates,
                surviving_lots=filter_res.surviving_lots,
                exposure_by_sku=exposure_by_sku,
                policy_version=state.version,
                policy_digest=state.policy_digest,
                top_k=top_k,
            )
        )

        run_id = f"RUN-{batch_id}-{uuid.uuid4().hex[:8].upper()}"
        audit_record = self.audit_service.record_audit(
            RestockAuditRequest(
                run_id=run_id,
                store_id=store_id,
                batch_id=batch_id,
                query=query,
                cold_chain_state=state,
                fusion_result=fusion_res,
                filter_result=filter_res,
                debias_result=debias_res,
                export_path=export_path,
            ),
            strict_conservation=True,
        )

        return {
            "run_id": run_id,
            "store_id": store_id,
            "batch_id": batch_id,
            "cold_chain_state": state.to_dict(),
            "telemetry_assessments": telemetry_assessments,
            "bm25_recall": bm25_res.to_dict(),
            "flavor_graph_recall": graph_res.to_dict(),
            "rrf_fusion": fusion_res.to_dict(),
            "expiry_chain_filter": filter_res.to_dict(),
            "shelf_debias": debias_res.to_dict(),
            "audit_record": audit_record.to_dict(),
        }


def _load_json_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _run_with_ephemeral_or_explicit_db(
    db_path: str | None,
    policy_path: str | None,
    catalog_path: Path,
    *,
    query_override: str | None = None,
    seed_flavors_override: Sequence[str] | None = None,
    top_k_override: int | None = None,
    eval_time_override: str | None = None,
    export_path: str | None = None,
) -> dict[str, Any]:
    payload = _load_json_file(catalog_path)
    if db_path:
        orch = DairyRecallOrchestrator(db_path=db_path, policy_path=policy_path)
        return orch.execute_batch(
            payload,
            query_override=query_override,
            seed_flavors_override=seed_flavors_override,
            top_k_override=top_k_override,
            eval_time_override=eval_time_override,
            export_path=export_path,
        )
    with tempfile.TemporaryDirectory(prefix="cold_dairy_cli_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "cold_dairy.db"
        orch = DairyRecallOrchestrator(db_path=tmp_db, policy_path=policy_path)
        return orch.execute_batch(
            payload,
            query_override=query_override,
            seed_flavors_override=seed_flavors_override,
            top_k_override=top_k_override,
            eval_time_override=eval_time_override,
            export_path=export_path,
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cold_dairy_recall",
        description="Short-shelf-life chilled dairy multi-channel recall and cold-chain CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run standard chilled dairy recall and cold-chain demo")
    p_demo.add_argument("--db-path", default=None, help="Optional SQLite WAL database path")
    p_demo.add_argument("--policy-path", default=None, help="Optional policy JSON path")
    p_demo.add_argument("--export-path", default=None, help="Optional atomic JSON export path")

    p_deg = sub.add_parser("degraded", help="Run degraded dirty-batch and empty-recall safety demo")
    p_deg.add_argument("--db-path", default=None, help="Optional SQLite WAL database path")
    p_deg.add_argument("--policy-path", default=None, help="Optional policy JSON path")
    p_deg.add_argument("--export-path", default=None, help="Optional atomic JSON export path")

    p_rec = sub.add_parser("recall", help="Run custom chilled dairy recall against a catalog JSON")
    p_rec.add_argument("--catalog", required=True, help="Path to catalog batch JSON file")
    p_rec.add_argument("--query", default=None, help="Override search query string")
    p_rec.add_argument(
        "--seed-flavors",
        default=None,
        help="Comma-separated seed flavors/probiotic cultures",
    )
    p_rec.add_argument("--top-k", type=int, default=None, help="Maximum approved restock items")
    p_rec.add_argument("--eval-time", default=None, help="Evaluation UTC ISO-8601 timestamp")
    p_rec.add_argument("--db-path", default=None, help="Optional SQLite WAL database path")
    p_rec.add_argument("--policy-path", default=None, help="Optional policy JSON path")
    p_rec.add_argument("--export-path", default=None, help="Optional atomic JSON export path")

    p_breach = sub.add_parser(
        "report-temp-breach",
        help="Record a refrigerated truck thermal event with optimistic locking",
    )
    p_breach.add_argument("--truck-id", required=True, help="Refrigerated delivery truck identifier")
    p_breach.add_argument("--temp-c", type=float, required=True, help="Measured compartment temp (C)")
    p_breach.add_argument("--duration-min", type=int, default=20, help="Excursion duration (minutes)")
    p_breach.add_argument("--route-code", default="R-CLI-ADHOC", help="Delivery route code")
    p_breach.add_argument("--recorded-at", default="2026-12-04T08:05:00Z", help="UTC event timestamp")
    p_breach.add_argument("--expected-version", type=int, default=None, help="Optimistic lock version")
    p_breach.add_argument("--db-path", default=None, help="SQLite WAL database path")
    p_breach.add_argument("--policy-path", default=None, help="Optional policy JSON path")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    root = _default_project_root()

    if args.command == "demo":
        catalog = root / "sample_data" / "chilled_dairy_catalog.json"
        output = _run_with_ephemeral_or_explicit_db(
            args.db_path,
            args.policy_path,
            catalog,
            export_path=args.export_path,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        catalog = root / "sample_data" / "degraded_coldchain_batch.json"
        primary_output = _run_with_ephemeral_or_explicit_db(
            args.db_path,
            args.policy_path,
            catalog,
            export_path=args.export_path,
        )
        empty_probe = _run_with_ephemeral_or_explicit_db(
            None,
            args.policy_path,
            catalog,
            query_override="完全不存在的冷饮关键词",
            seed_flavors_override=("不存在菌种",),
            top_k_override=5,
        )
        combined = {
            "degraded_batch": primary_output,
            "empty_recall_probe": {
                "degraded": empty_probe["rrf_fusion"]["degraded"],
                "degraded_reason": empty_probe["rrf_fusion"]["degraded_reason"],
                "approved_count": len(empty_probe["shelf_debias"]["recommended_items"]),
                "conservation_ok": empty_probe["audit_record"]["conservation"]["conservation_ok"],
            },
        }
        print(json.dumps(combined, ensure_ascii=False, indent=2))
        return 0

    if args.command == "recall":
        seeds = (
            [s.strip() for s in args.seed_flavors.split(",") if s.strip()]
            if args.seed_flavors
            else None
        )
        output = _run_with_ephemeral_or_explicit_db(
            args.db_path,
            args.policy_path,
            Path(args.catalog),
            query_override=args.query,
            seed_flavors_override=seeds,
            top_k_override=args.top_k,
            eval_time_override=args.eval_time,
            export_path=args.export_path,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "report-temp-breach":
        event = TruckTelemetryEvent(
            truck_id=args.truck_id,
            route_code=args.route_code,
            measured_temp_c=args.temp_c,
            excursion_minutes=args.duration_min,
            recorded_at=args.recorded_at,
        )
        db_target = args.db_path or os.environ.get("COLD_DAIRY_DB_PATH")
        try:
            if db_target:
                orch = DairyRecallOrchestrator(db_path=db_target, policy_path=args.policy_path)
                assessment, state = orch.monitor_service.record_telemetry_event(
                    event,
                    expected_version=args.expected_version,
                )
            else:
                with tempfile.TemporaryDirectory(prefix="cold_dairy_breach_") as tmp_dir:
                    orch = DairyRecallOrchestrator(
                        db_path=Path(tmp_dir) / "cold_dairy.db",
                        policy_path=args.policy_path,
                    )
                    assessment, state = orch.monitor_service.record_telemetry_event(
                        event,
                        expected_version=args.expected_version,
                    )
        except OptimisticLockConflictError as exc:
            print(
                json.dumps(
                    {
                        "error": "OPTIMISTIC_LOCK_CONFLICT",
                        "message": str(exc),
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        print(
            json.dumps(
                {
                    "assessment": assessment.to_dict(),
                    "cold_chain_state": state.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
