"""Persistent SQLite inventory catalog – system of record for all discovery state.

Default path: output/inventory.db
WAL mode + busy_timeout=10 s for safe concurrent workers.
PostgreSQL is NOT supported; see catalog/migrations/001_initial.sql for guidance.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = Path(__file__).with_name("schema.sql")
DEFAULT_DB = Path("output/inventory.db")
BUSY_TIMEOUT_MS = 10_000
_CONNECTION_SETUP_LOCK = threading.Lock()


# ── Connection ────────────────────────────────────────────────────────────────

def connect(path: str | Path = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    with _CONNECTION_SETUP_LOCK:
        conn.execute("PRAGMA journal_mode=WAL")
        _apply_schema(conn)
    return conn


def initialize(path: str | Path = DEFAULT_DB) -> str:
    conn = connect(path)
    conn.close()
    return str(Path(path))


def _apply_schema(conn: sqlite3.Connection) -> None:
    sql = SCHEMA.read_text(encoding="utf-8")
    conn.executescript(sql)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(database_file)")}
    if "query_business_rule_hits" not in columns:
        conn.execute("ALTER TABLE database_file ADD COLUMN query_business_rule_hits INTEGER")
    conn.commit()


# ── Discovery jobs ────────────────────────────────────────────────────────────

def create_job(conn: sqlite3.Connection, estate_root: str, config_path: str | None = None,
               worker_count: int = 1) -> str:
    job_id = str(uuid.uuid4())
    now = _now()
    conn.execute(
        "INSERT INTO discovery_job(job_id,created_at,updated_at,estate_root,config_path,"
        "status,worker_count) VALUES(?,?,?,?,?,?,?)",
        (job_id, now, now, estate_root, config_path, "running", worker_count),
    )
    conn.commit()
    return job_id


def update_job(conn: sqlite3.Connection, job_id: str, **fields: Any) -> None:
    fields["updated_at"] = _now()
    set_clause = ", ".join(f"{k}=?" for k in fields)
    conn.execute(
        f"UPDATE discovery_job SET {set_clause} WHERE job_id=?",
        (*fields.values(), job_id),
    )
    conn.commit()


def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM discovery_job WHERE job_id=?", (job_id,)
    ).fetchone()


def job_status(conn: sqlite3.Connection, job_id: str) -> dict | None:
    row = get_job(conn, job_id)
    if row is None:
        return None
    d = dict(row)
    d["files"] = conn.execute(
        "SELECT error_category, COUNT(*) AS n FROM database_file WHERE job_id=? GROUP BY error_category",
        (job_id,),
    ).fetchall()
    return d


# ── File upsert with complete facts ──────────────────────────────────────────

def upsert_file(conn: sqlite3.Connection, job_id: str, fact: dict) -> str:
    """Insert or replace a database_file row and its child facts tables.

    Uses the (job_id, path) unique key. Returns file_id.
    Existing owner decisions in the classification table are never touched here.
    """
    with conn:
        return _upsert_file(conn, job_id, fact)


def _upsert_file(conn: sqlite3.Connection, job_id: str, fact: dict) -> str:
    path = fact["path"]
    existing = conn.execute(
        "SELECT file_id FROM database_file WHERE job_id=? AND path=?",
        (job_id, path),
    ).fetchone()
    file_id = existing["file_id"] if existing else str(uuid.uuid4())

    sha = fact.get("sha256") or ""
    now = _now()

    conn.execute(
        """INSERT INTO database_file(
            file_id,job_id,path,absolute_path,agency,file_name,
            created_date,modified_date,discovered_at,
            size_bytes,sha256,file_format,
            readable,read_error,error_category,
            table_count,local_table_count,linked_table_count,
            query_count,relationship_count,
            migration_issue_count,
            vba_module_count,vba_line_count
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(file_id) DO UPDATE SET
            sha256=excluded.sha256,
            modified_date=excluded.modified_date,
            discovered_at=excluded.discovered_at,
            size_bytes=excluded.size_bytes,
            readable=excluded.readable,
            read_error=excluded.read_error,
            error_category=excluded.error_category,
            table_count=excluded.table_count,
            local_table_count=excluded.local_table_count,
            linked_table_count=excluded.linked_table_count,
            query_count=excluded.query_count,
            relationship_count=excluded.relationship_count,
            migration_issue_count=excluded.migration_issue_count,
            vba_module_count=excluded.vba_module_count,
            vba_line_count=excluded.vba_line_count""",
        (
            file_id, job_id, path,
            fact.get("absolute_path"),
            fact.get("agency"),
            fact.get("file_name", Path(path).name),
            fact.get("created_date"),
            fact.get("modified") or fact.get("modified_date"),
            now,
            fact.get("size_bytes"),
            sha,
            fact.get("file_format"),
            1 if fact.get("readable") else 0,
            fact.get("read_error"),
            fact.get("error_category", "unknown"),
            fact.get("table_count"),
            fact.get("local_table_count"),
            fact.get("linked_table_count"),
            fact.get("query_count"),
            fact.get("relationship_count"),
            fact.get("migration_issue_count"),
            fact.get("vba_module_count"),
            fact.get("vba_line_count"),
        ),
    )

    # Replace child rows for this file (order matters: columns before tables)
    for tbl in ("db_column", "db_table", "db_relationship", "linked_table", "migration_issue"):
        conn.execute(f"DELETE FROM {tbl} WHERE file_id=?", (file_id,))

    for t in fact.get("tables", []):
        table_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO db_table(table_id,file_id,name,row_count,is_linked,has_pk) VALUES(?,?,?,?,?,?)",
            (table_id, file_id, t["name"], t.get("rows", 0), 0, 1 if t.get("has_primary_key") else 0),
        )
        for col in t.get("columns", []):
            if isinstance(col, dict):
                cname, ctype = col.get("name", ""), col.get("type", "")
                is_auto = 1 if col.get("autonumber") else 0
                is_ole = 1 if ctype == "OLE" else 0
            else:
                parts = str(col).split(":", 1)
                cname, ctype, is_auto, is_ole = parts[0], (parts[1] if len(parts) > 1 else ""), 0, 0
            conn.execute(
                "INSERT INTO db_column(column_id,table_id,file_id,name,data_type,is_autonumber,is_ole)"
                " VALUES(?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), table_id, file_id, cname, ctype, is_auto, is_ole),
            )

    for lt in fact.get("linked_tables", []):
        conn.execute(
            "INSERT INTO linked_table(link_id,file_id,local_name,linked_db_path,linked_db_name,linked_table,link_type)"
            " VALUES(?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), file_id,
             lt.get("name", ""), lt.get("linked_db", ""),
             Path(lt.get("linked_db", "")).name,
             lt.get("linked_table", ""), lt.get("type", "")),
        )

    for issue in fact.get("migration_issues", []):
        conn.execute(
            "INSERT INTO migration_issue(issue_id,file_id,issue_type,description,severity)"
            " VALUES(?,?,?,?,?)",
            (str(uuid.uuid4()), file_id, "migration", str(issue), "warning"),
        )

    return file_id


def file_is_complete(conn: sqlite3.Connection, job_id: str, path: str,
                     size_bytes: int | None = None, sha256: str | None = None) -> bool:
    """Return True if this path is already recorded as complete for this job
    and the source identity (size + hash) has not changed."""
    row = conn.execute(
        "SELECT size_bytes, sha256, error_category FROM database_file WHERE job_id=? AND path=?",
        (job_id, path),
    ).fetchone()
    if row is None:
        return False
    if row["error_category"] not in ("success", "protected", "unsupported", "denied",
                                     "damaged", "locked", "timeout", "unknown"):
        return False
    if size_bytes is not None and row["size_bytes"] != size_bytes:
        return False
    if sha256 and row["sha256"] and row["sha256"] != sha256:
        return False
    return True


# ── Classification write (preserves owner decisions) ─────────────────────────

def write_classification(conn: sqlite3.Connection, file_id: str, rec: dict,
                         cfg_hash: str, cfg_version: str, dry_run: bool = False) -> None:
    """Insert a new current classification row; never overwrites a decided owner_decision."""
    if dry_run:
        return
    # Carry forward any existing decided owner_decision
    existing = conn.execute(
        "SELECT owner_decision, owner_decision_by, owner_decision_at, owner_justification "
        "FROM classification WHERE file_id=? AND is_current=1 AND owner_decision != 'Pending'",
        (file_id,),
    ).fetchone()

    conn.execute(
        "UPDATE classification SET is_current=0 WHERE file_id=? AND is_current=1",
        (file_id,),
    )
    owner_decision = existing["owner_decision"] if existing else rec.get("owner_decision", "Pending")
    owner_by = existing["owner_decision_by"] if existing else rec.get("owner_decision_by")
    owner_at = existing["owner_decision_at"] if existing else rec.get("owner_decision_at")
    owner_just = existing["owner_justification"] if existing else rec.get("owner_justification")

    conn.execute(
        "INSERT INTO classification(classification_id,file_id,recommendation,confidence,"
        "score,score_breakdown,reasons,owner_decision,owner_decision_by,owner_decision_at,"
        "owner_justification,final_outcome,review_status,"
        "classification_version,config_hash,classified_at,is_current) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            str(uuid.uuid4()), file_id,
            rec.get("recommendation"),
            rec.get("confidence"),
            rec.get("score"),
            json.dumps(rec.get("score_breakdown", {})),
            json.dumps(rec.get("reasons", [])),
            owner_decision, owner_by, owner_at, owner_just,
            rec.get("final_outcome"),
            rec.get("review_status", "pending"),
            cfg_version, cfg_hash,
            rec.get("classified_at", _now()),
        ),
    )
    conn.commit()


# ── VBA extraction record ─────────────────────────────────────────────────────

def write_vba_modules(conn: sqlite3.Connection, file_id: str, modules: list[dict],
                      extraction_method: str,
                      extraction_status: str | None = None) -> None:
    """Save modules and extraction status without clearing modules on failed retries."""
    if extraction_status in (None, "success"):
        conn.execute("DELETE FROM vba_module WHERE file_id=?", (file_id,))
        for m in modules:
            conn.execute(
                "INSERT INTO vba_module(module_id,file_id,module_name,module_type,"
                "source_file,line_count,business_rule_lines,procedure_count,analysis_source)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()), file_id,
                    m.get("name", ""), m.get("type", "standard"),
                    m.get("source_file"), m.get("line_count", 0),
                    m.get("business_rule_lines", 0), m.get("procedure_count", 0),
                    extraction_method,
                ),
            )

    extraction_error = None if extraction_status in (None, "success") else extraction_status
    conn.execute(
        "UPDATE database_file SET vba_module_count=(SELECT COUNT(*) FROM vba_module WHERE file_id=?), "
        "vba_line_count=(SELECT COALESCE(SUM(line_count), 0) FROM vba_module WHERE file_id=?), "
        "extraction_error_cat=? WHERE file_id=?",
        (file_id, file_id, extraction_error, file_id),
    )
    conn.commit()


# ── Audit log ─────────────────────────────────────────────────────────────────

def append_audit(conn: sqlite3.Connection, actor: str, action: str,
                 entity_type: str, entity_id: str,
                 old_value: Any = None, new_value: Any = None,
                 job_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log(log_id,event_time,actor,action,entity_type,entity_id,"
        "old_value,new_value,job_id) VALUES(?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), _now(), actor, action, entity_type, entity_id,
         json.dumps(old_value) if old_value is not None else None,
         json.dumps(new_value) if new_value is not None else None,
         job_id),
    )
    conn.commit()


# ── Export: catalog → inventory.json / inventory.csv / report.html ────────────

def export_inventory(conn: sqlite3.Connection, out_dir: str | Path,
                     job_id: str | None = None) -> list[dict]:
    """Build inventory list from catalog state and write all three output files."""
    from discovery.report import write_report  # local import avoids circular dep

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    where = "WHERE df.job_id=?" if job_id else ""
    params = (job_id,) if job_id else ()

    rows = conn.execute(
        f"""SELECT df.*, c.recommendation, c.confidence, c.score, c.score_breakdown,
               c.reasons, c.owner_decision, c.owner_decision_by, c.owner_decision_at,
               c.owner_justification, c.final_outcome, c.review_status,
               c.classification_version, c.classified_at
        FROM database_file df
        LEFT JOIN classification c ON c.file_id=df.file_id AND c.is_current=1
        {where}
        ORDER BY df.agency, df.path""",
        params,
    ).fetchall()

    inventory = []
    for row in rows:
        d = dict(row)
        # Normalise JSON fields
        for field in ("score_breakdown", "reasons"):
            raw = d.get(field)
            if isinstance(raw, str):
                try:
                    d[field] = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    d[field] = {} if field == "score_breakdown" else []
            elif raw is None:
                d[field] = {} if field == "score_breakdown" else []

        # Legacy compatibility: expose 'outcome' alias
        d.setdefault("outcome", d.get("recommendation") or d.get("final_outcome"))
        # Ensure fields classify.py / report.py expect
        d.setdefault("role", "standalone")
        d.setdefault("users_90d", 0)
        d.setdefault("usage_source", "none")
        d.setdefault("size_kb", round((d.get("size_bytes") or 0) / 1024))
        d.setdefault("tables", d.get("table_count") or 0)
        d.setdefault("rows", 0)
        d.setdefault("vba_lines", d.get("vba_line_count") or 0)
        d.setdefault("business_rule_lines", 0)
        d.setdefault("external_calls", [])
        d.setdefault("linked_tables", d.get("linked_table_count") or 0)
        d.setdefault("linked_to", [])
        d.setdefault("last_activity", (d.get("modified_date") or "")[:10] or "unknown")
        d.setdefault("migration_issues", [])
        d.setdefault("owner_decision", "Pending")
        d.setdefault("final_outcome", d.get("recommendation") or "Manual review")
        d.setdefault("review_status", "pending")
        inventory.append(d)

    (out / "inventory.json").write_text(
        json.dumps(inventory, indent=2, default=str), encoding="utf-8"
    )

    _write_csv(inventory, out / "inventory.csv")

    now = datetime.now(timezone.utc)
    write_report(inventory, out / "report.html", now)

    return inventory


def _write_csv(inventory: list[dict], path: Path) -> None:
    cols = [
        "agency", "path", "recommendation", "confidence", "score", "role",
        "users_90d", "usage_source", "last_activity", "size_kb", "tables",
        "rows", "vba_lines", "business_rule_lines", "external_calls",
        "migration_issues", "owner_decision", "final_outcome",
        "review_status", "classification_version", "classified_at", "reasons",
    ]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(cols)
        for r in inventory:
            wr.writerow([
                "; ".join(r[c]) if isinstance(r.get(c), list) else r.get(c, "")
                for c in cols
            ])


# ── Schema upgrade detection ──────────────────────────────────────────────────

def schema_version(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(
            "SELECT version FROM schema_version ORDER BY applied_at DESC LIMIT 1"
        ).fetchone()
        return row["version"] if row else None
    except sqlite3.OperationalError:
        return None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def file_sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()
