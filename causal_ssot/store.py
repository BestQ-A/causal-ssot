"""Normalized 7-table SQLite SSOT storage and atomic JSON snapshot helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Mapping

_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

SCHEMA_VERSION = "causal-ssot.v1"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    fact_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    label TEXT NOT NULL,
    value_json TEXT NOT NULL,
    value_type TEXT NOT NULL,
    unit TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    evidence_date TEXT NOT NULL,
    evidence_tier TEXT NOT NULL,
    bound_lever_id TEXT,
    updated_at TEXT NOT NULL,
    rev INTEGER NOT NULL,
    source_kind TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS causal_snapshot (
    node_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    domain_title TEXT NOT NULL,
    title TEXT NOT NULL,
    role TEXT NOT NULL,
    value_json TEXT NOT NULL,
    is_gate INTEGER NOT NULL,
    gate_passed INTEGER,
    gate_margin REAL,
    gate_limit REAL,
    gate_comparator TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS causal_verdicts (
    verdict_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    status_label TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL,
    watched_nodes_json TEXT NOT NULL,
    upstream_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_slots (
    slot_id TEXT PRIMARY KEY,
    doc_path TEXT NOT NULL,
    slot_kind TEXT NOT NULL,
    verdict_id TEXT NOT NULL REFERENCES causal_verdicts(verdict_id),
    title TEXT NOT NULL,
    watched_nodes_json TEXT NOT NULL,
    last_upstream_hash TEXT NOT NULL,
    last_synced_at TEXT NOT NULL,
    stale_flag INTEGER NOT NULL DEFAULT 0,
    stale_reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS causal_issues (
    issue_id TEXT PRIMARY KEY,
    issue_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    trigger_fact_id TEXT,
    affected_node_id TEXT,
    domain_title TEXT NOT NULL,
    causal_chain TEXT NOT NULL,
    before_value TEXT NOT NULL,
    after_value TEXT NOT NULL,
    threshold_desc TEXT NOT NULL,
    margin_desc TEXT NOT NULL,
    counterfactual_fixes_json TEXT NOT NULL,
    impacted_docs_json TEXT NOT NULL,
    first_detected_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT,
    ack_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS change_log (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    rev INTEGER NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    mode TEXT NOT NULL,
    patch_json TEXT NOT NULL,
    flipped_gates_json TEXT NOT NULL,
    newly_opened_issues_json TEXT NOT NULL,
    newly_resolved_issues_json TEXT NOT NULL,
    impacted_nodes_json TEXT NOT NULL,
    impacted_docs_json TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_obj(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def sha256_file_if_exists(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.replace(str(tmp_path), str(path))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def infer_value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


def coerce_value(raw: Any, value_type: str) -> Any:
    if value_type == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("true", "1", "yes", "on", "y", "开启", "是"):
                return True
            if low in ("false", "0", "no", "off", "n", "关闭", "否"):
                return False
        raise ValueError(f"Cannot coerce {raw!r} to bool")
    if value_type == "int":
        if isinstance(raw, bool):
            raise ValueError(f"Cannot coerce bool {raw!r} to int")
        return int(round(float(raw)))
    if value_type == "float":
        if isinstance(raw, bool):
            raise ValueError(f"Cannot coerce bool {raw!r} to float")
        return float(raw)
    return str(raw)


def parse_iso_date(text: str) -> date:
    return date.fromisoformat(text.strip()[:10])


def connect_sqlite(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_schema_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a DB was created (idempotent, additive only)."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "facts" in tables:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
        if "source_kind" not in cols:
            conn.execute("ALTER TABLE facts ADD COLUMN source_kind TEXT NOT NULL DEFAULT ''")
            conn.commit()


def validate_sql_identifier(name: str) -> str:
    """Validate a bare SQLite table/column identifier strictly (blocks SQL identifier injection)."""
    if not isinstance(name, str) or not _SQL_IDENT_RE.fullmatch(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def canonical_facts_sha256(conn: sqlite3.Connection, table: str = "facts") -> tuple[str, int]:
    """Order-independent SHA-256 over (fact_id, value_json, bound_lever_id) rows of the facts table."""
    safe_table = validate_sql_identifier(table)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if safe_table not in tables:
        raise ValueError(f"Facts table {safe_table!r} does not exist in SQLite DB")
    rows = conn.execute(f'SELECT fact_id, value_json, bound_lever_id FROM "{safe_table}" ORDER BY fact_id ASC').fetchall()
    canonical = sorted(
        [str(r[0]), str(r[1]), None if r[2] is None else str(r[2])] for r in rows
    )
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), len(canonical)


def verify_foreign_keys(conn: sqlite3.Connection) -> None:
    errs = conn.execute("PRAGMA foreign_key_check").fetchall()
    if errs:
        raise RuntimeError(f"SQLite foreign_key_check failed: {[dict(r) for r in errs]}")
