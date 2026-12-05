"""End-to-end integration tests covering CLI, HTTP server, WAL propagation, and all TRAPs."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from cold_dairy_recall.cli import DairyRecallOrchestrator, main as cli_main
from cold_dairy_recall.server import create_server
from cold_dairy_recall.truck_temp_monitor import TruckTelemetryEvent

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NORMAL_CATALOG = PROJECT_ROOT / "sample_data" / "chilled_dairy_catalog.json"
DEGRADED_CATALOG = PROJECT_ROOT / "sample_data" / "degraded_coldchain_batch.json"
POLICY_FILE = PROJECT_ROOT / "configs" / "dairy_coldchain_policy.json"


class TestEndToEndColdDairyRecall(unittest.TestCase):
    """Verifies M1..M7 state propagation, CLI subcommands, HTTP API on port 0, and degraded flows."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cold_dairy_e2e_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_pipeline_blocks_breached_truck_and_near_expiry_and_conserves_candidates(self) -> None:
        db_path = self.tmp_dir / "e2e_normal.db"
        export_path = self.tmp_dir / "e2e_normal_audit.json"
        orch = DairyRecallOrchestrator(db_path=db_path, policy_path=POLICY_FILE)
        payload = json.loads(NORMAL_CATALOG.read_text(encoding="utf-8"))

        out = orch.execute_batch(payload, export_path=str(export_path))

        # TRK-SH-09 exceeded 9.3C for 28 min -> DAIRY-PM-BRK must be hard-blocked with CHAIN_THERMAL_BREACH
        blocked_map = {
            item["sku_id"]: item for item in out["expiry_chain_filter"]["blocked_lots"]
        }
        self.assertIn("DAIRY-PM-BRK", blocked_map)
        self.assertEqual(blocked_map["DAIRY-PM-BRK"]["primary_block_reason"], "CHAIN_THERMAL_BREACH")
        # DAIRY-YG-BLB expires in exactly 48.0h (yogurt redline == 48h, half-open  blocks it)
        self.assertIn("DAIRY-YG-BLB", blocked_map)
        self.assertEqual(blocked_map["DAIRY-YG-BLB"]["primary_block_reason"], "EXPIRY_REDLINE_EXPIRED")

        approved_skus = {item["sku_id"] for item in out["shelf_debias"]["recommended_items"]}
        self.assertNotIn("DAIRY-PM-BRK", approved_skus)
        self.assertNotIn("DAIRY-YG-BLB", approved_skus)
        self.assertGreaterEqual(len(approved_skus), 4)
        self.assertTrue(out["audit_record"]["conservation"]["conservation_ok"])
        self.assertTrue(export_path.is_file())

    def test_cross_module_wal_version_propagation_invalidates_rrf_cache_and_blocks_new_truck(self) -> None:
        """Verifies M6 WAL commit -> M3 cache invalidation -> M4 blocking -> M5/M7 lineage."""
        db_path = self.tmp_dir / "e2e_prop.db"
        orch = DairyRecallOrchestrator(db_path=db_path, policy_path=POLICY_FILE)
        payload = json.loads(NORMAL_CATALOG.read_text(encoding="utf-8"))

        # Run 1 without ingesting telemetry (only TRK-SH-01/02/09 clean at v1)
        r1 = orch.execute_batch(payload, ingest_telemetry=False)
        r1_repeat = orch.execute_batch(payload, ingest_telemetry=False)
        self.assertFalse(r1["rrf_fusion"]["cache_hit"])
        self.assertTrue(r1_repeat["rrf_fusion"]["cache_hit"])
        v1_digest = r1["cold_chain_state"]["policy_digest"]
        self.assertIn(
            "DAIRY-PM-400",
            {x["sku_id"] for x in r1["shelf_debias"]["recommended_items"]},
        )

        # Now commit a thermal breach on TRK-SH-01 in M6 SQLite WAL
        _, state_v2 = orch.monitor_service.record_telemetry_event(
            TruckTelemetryEvent("TRK-SH-01", "R-PUDONG-N", 9.6, 22, "2026-12-04T08:02:00Z"),
            expected_version=1,
        )
        self.assertEqual(state_v2.version, 2)
        self.assertNotEqual(state_v2.policy_digest, v1_digest)

        # Run 2 reads v2 state: M3 cache must be invalidated, and TRK-SH-01 lots blocked in M4
        r2 = orch.execute_batch(payload, ingest_telemetry=False)
        self.assertFalse(r2["rrf_fusion"]["cache_hit"])
        self.assertEqual(orch.rrf_service.cache_invalidations, 1)
        self.assertEqual(r2["rrf_fusion"]["policy_version"], 2)
        self.assertEqual(r2["expiry_chain_filter"]["policy_version"], 2)
        self.assertEqual(r2["shelf_debias"]["policy_version"], 2)
        self.assertEqual(r2["audit_record"]["policy_version"], 2)

        approved_v2 = {x["sku_id"] for x in r2["shelf_debias"]["recommended_items"]}
        self.assertNotIn("DAIRY-PM-400", approved_v2)
        self.assertNotIn("DAIRY-YG-GRK", approved_v2)
        self.assertTrue(r2["audit_record"]["conservation"]["conservation_ok"])

    def test_heat_exposure_pipeline_reduces_shelf_life_and_invalidates_cache_on_new_snapshot(self) -> None:
        """M6 heat commit -> new version snapshot -> M3 cache invalidation -> M4 heat-aware gate."""
        db_path = self.tmp_dir / "e2e_heat.db"
        orch = DairyRecallOrchestrator(db_path=db_path, policy_path=POLICY_FILE)
        payload = json.loads(NORMAL_CATALOG.read_text(encoding="utf-8"))
        # Tighten DAIRY-PM-360 (TRK-SH-02) to 36.1h remaining: survives without heat,
        # but a 12 min micro excursion (0.2h reduction) pushes it below the 36h redline.
        for lot in payload["catalog_lots"]:
            if lot["sku_id"] == "DAIRY-PM-360":
                lot["expires_at"] = "2026-12-05T20:06:00Z"
        payload["truck_telemetry"] = [
            {
                "truck_id": "TRK-SH-02",
                "route_code": "R-XUHUI-W",
                "measured_temp_c": 6.9,
                "excursion_minutes": 12,
                "recorded_at": "2026-12-04T07:40:00Z",
            }
        ]

        r1 = orch.execute_batch(payload)
        self.assertEqual(r1["cold_chain_state"]["version"], 2)
        self.assertEqual(
            r1["cold_chain_state"]["heat_penalty_hours_by_truck"], {"TRK-SH-02": 0.2}
        )
        self.assertFalse(r1["rrf_fusion"]["cache_hit"])
        blocked = {b["sku_id"]: b for b in r1["expiry_chain_filter"]["blocked_lots"]}
        self.assertEqual(blocked["DAIRY-PM-360"]["primary_block_reason"], "EXPIRY_REDLINE_EXPIRED")
        self.assertAlmostEqual(blocked["DAIRY-PM-360"]["heat_penalty_hours"], 0.2)
        self.assertAlmostEqual(blocked["DAIRY-PM-360"]["effective_remaining_hours"], 35.9)
        approved = {x["sku_id"] for x in r1["shelf_debias"]["recommended_items"]}
        self.assertNotIn("DAIRY-PM-360", approved)
        self.assertTrue(r1["audit_record"]["conservation"]["conservation_ok"])

        # Re-ingesting the identical batch is idempotent: no extra version advance.
        r_retry = orch.execute_batch(payload)
        self.assertEqual(r_retry["cold_chain_state"]["version"], 2)
        self.assertTrue(r_retry["rrf_fusion"]["cache_hit"])

        # A stronger heat reading on the same truck commits a new snapshot and
        # invalidates the M3 fused-pool cache, forcing recomputation downstream.
        _, state_v3 = orch.monitor_service.record_telemetry_event(
            TruckTelemetryEvent("TRK-SH-02", "R-XUHUI-W", 6.95, 14, "2026-12-04T07:55:00Z")
        )
        self.assertEqual(state_v3.version, 3)
        invalidations_before = orch.rrf_service.cache_invalidations
        r3 = orch.execute_batch(payload, ingest_telemetry=False)
        self.assertFalse(r3["rrf_fusion"]["cache_hit"])
        self.assertEqual(orch.rrf_service.cache_invalidations, invalidations_before + 1)
        self.assertEqual(r3["rrf_fusion"]["policy_version"], 3)
        self.assertEqual(r3["expiry_chain_filter"]["policy_version"], 3)
        self.assertEqual(r3["shelf_debias"]["policy_version"], 3)
        self.assertEqual(r3["audit_record"]["policy_version"], 3)
        self.assertTrue(r3["audit_record"]["conservation"]["conservation_ok"])

    def test_degraded_batch_handles_zero_variance_multi_rule_and_boundary_lots(self) -> None:
        db_path = self.tmp_dir / "e2e_degraded.db"
        orch = DairyRecallOrchestrator(db_path=db_path, policy_path=POLICY_FILE)
        payload = json.loads(DEGRADED_CATALOG.read_text(encoding="utf-8"))

        out = orch.execute_batch(payload)
        self.assertTrue(out["flavor_graph_recall"]["stats"]["zero_variance_guarded"])
        blocked = {b["sku_id"]: b for b in out["expiry_chain_filter"]["blocked_lots"]}
        self.assertEqual(blocked["DAIRY-DEG-01"]["primary_block_reason"], "CHAIN_THERMAL_BREACH")
        self.assertEqual(blocked["DAIRY-DEG-02"]["primary_block_reason"], "EXPIRY_REDLINE_EXPIRED")
        self.assertEqual(blocked["DAIRY-DEG-04"]["primary_block_reason"], "FUTURE_PRODUCTION_LOT")
        self.assertEqual(
            [x["sku_id"] for x in out["shelf_debias"]["recommended_items"]],
            ["DAIRY-DEG-03"],
        )
        self.assertTrue(out["audit_record"]["conservation"]["conservation_ok"])

    def test_cli_demo_and_degraded_subcommands_emit_valid_json(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_json = json.loads(buf_demo.getvalue())
        self.assertTrue(demo_json["audit_record"]["conservation"]["conservation_ok"])

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_json = json.loads(buf_deg.getvalue())
        self.assertTrue(deg_json["empty_recall_probe"]["degraded"])
        self.assertEqual(deg_json["empty_recall_probe"]["approved_count"], 0)

    def test_cli_report_temp_breach_and_optimistic_lock_conflict_exit_code(self) -> None:
        db_path = str(self.tmp_dir / "cli_breach.db")
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli_main(
                [
                    "report-temp-breach",
                    "--truck-id",
                    "TRK-CLI-77",
                    "--temp-c",
                    "9.5",
                    "--duration-min",
                    "25",
                    "--expected-version",
                    "1",
                    "--db-path",
                    db_path,
                ]
            )
        self.assertEqual(rc1, 0)
        res1 = json.loads(buf1.getvalue())
        self.assertEqual(res1["cold_chain_state"]["version"], 2)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "report-temp-breach",
                    "--truck-id",
                    "TRK-CLI-88",
                    "--temp-c",
                    "10.1",
                    "--duration-min",
                    "30",
                    "--expected-version",
                    "1",
                    "--db-path",
                    db_path,
                ]
            )
        self.assertEqual(rc2, 2)
        res2 = json.loads(buf2.getvalue())
        self.assertEqual(res2["error"], "OPTIMISTIC_LOCK_CONFLICT")

    def test_http_server_on_ephemeral_port_serves_all_core_endpoints(self) -> None:
        os.environ["COLD_DAIRY_QUIET_HTTP"] = "1"
        db_path = self.tmp_dir / "http_e2e.db"
        export_dir = self.tmp_dir / "http_exports"
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=db_path,
            policy_path=POLICY_FILE,
            export_dir=export_dir,
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["journal_mode"], "wal")

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            # Commit a thermal breach via POST /api/coldchain/breach
            breach_body = json.dumps(
                {
                    "truck_id": "TRK-SH-09",
                    "route_code": "R-HTTP",
                    "measured_temp_c": 9.4,
                    "excursion_minutes": 25,
                    "expected_version": 1,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/coldchain/breach",
                data=breach_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                breach_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(breach_res["state"]["version"], 2)

            # Stale expected_version must return HTTP 409 Conflict
            stale_req = urllib.request.Request(
                f"{base}/api/coldchain/breach",
                data=breach_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)

            # Execute full pipeline via POST /api/recall/pipeline
            catalog_bytes = NORMAL_CATALOG.read_bytes()
            pipe_req = urllib.request.Request(
                f"{base}/api/recall/pipeline",
                data=catalog_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(pipe_req, timeout=5) as resp:
                pipe_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(pipe_res["cold_chain_state"]["version"], 2)
                self.assertTrue(pipe_res["audit_record"]["conservation"]["conservation_ok"])

            with urllib.request.urlopen(f"{base}/api/audit/runs?limit=5", timeout=3) as resp:
                audit_list = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(audit_list["count"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_recall_subcommand_supports_custom_query_and_export(self) -> None:
        export_file = self.tmp_dir / "custom_recall_export.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "recall",
                    "--catalog",
                    str(NORMAL_CATALOG),
                    "--query",
                    "希腊 低温酸奶 双歧杆菌",
                    "--seed-flavors",
                    "无蔗糖希腊酸奶,动物双歧杆菌",
                    "--top-k",
                    "3",
                    "--export-path",
                    str(export_file),
                ]
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertLessEqual(len(out["shelf_debias"]["recommended_items"]), 3)
        self.assertEqual(out["shelf_debias"]["recommended_items"][0]["sku_id"], "DAIRY-YG-GRK")
        self.assertTrue(export_file.is_file())


if __name__ == "__main__":
    unittest.main()
