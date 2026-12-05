"""SQLite WAL storage engine, canonical policy hashing, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def parse_utc_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    raw = str(value).strip()
    if not raw:
        raise ValueError("Empty timestamp string is not allowed")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def canonical_policy_digest(payload: dict[str, Any]) -> str:
    """Compute an order-independent SHA-256 hex digest for policy and cold-chain state."""
    canonical_bytes = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def load_policy_json(policy_path: str | Path) -> dict[str, Any]:
    """Load the cold-chain and recall policy configuration JSON file."""
    path = Path(policy_path)
    if not path.is_file():
        raise FileNotFoundError(f"Policy configuration file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("Policy configuration root must be a JSON object")
    return data


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """Write JSON atomically using temporary file + flush + fsync + os.replace."""
    destination = Path(target_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, destination)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return destination


class DairyWalStore:
    """SQLite WAL connection manager for cold-chain policy state and audit records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection wrapped in an explicit transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only WAL connection."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode (expected 'wal')."""
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def _initialize_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS coldchain_policy_state (
                    policy_key TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    max_safe_temp_c REAL NOT NULL,
                    min_safe_temp_c REAL NOT NULL,
                    max_excursion_minutes INTEGER NOT NULL,
                    severe_breach_temp_c REAL NOT NULL,
                    cutoff_hours_json TEXT NOT NULL,
                    breached_trucks_json TEXT NOT NULL,
                    heated_trucks_json TEXT NOT NULL DEFAULT '{}',
                    policy_digest TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS truck_thermal_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    policy_key TEXT NOT NULL,
                    truck_id TEXT NOT NULL,
                    route_code TEXT NOT NULL,
                    measured_temp_c REAL NOT NULL,
                    excursion_minutes INTEGER NOT NULL,
                    is_breach INTEGER NOT NULL,
                    severity TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    policy_version INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS restock_audit_runs (
                    run_id TEXT PRIMARY KEY,
                    store_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    policy_version INTEGER NOT NULL,
                    policy_digest TEXT NOT NULL,
                    unique_candidates INTEGER NOT NULL,
                    approved_count INTEGER NOT NULL,
                    blocked_count INTEGER NOT NULL,
                    truncated_count INTEGER NOT NULL,
                    conservation_ok INTEGER NOT NULL,
                    degraded INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._migrate_schema(conn)

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        """Backfill columns introduced after the initial schema on legacy databases."""
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(coldchain_policy_state)").fetchall()
        }
        if "heated_trucks_json" not in columns:
            conn.execute(
                "ALTER TABLE coldchain_policy_state "
                "ADD COLUMN heated_trucks_json TEXT NOT NULL DEFAULT '{}'"
            )
