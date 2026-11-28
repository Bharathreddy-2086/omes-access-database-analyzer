"""Catalog-backed review queries and decision persistence."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from catalog import catalog


DEFAULT_CATALOG = Path(__file__).resolve().parents[1] / "output" / "inventory.db"


def _decode_json(value: Any, default: Any) -> Any:
    if not isinstance(value, str):
        return default if value is None else value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


def _record(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["score_breakdown"] = _decode_json(item.get("score_breakdown"), {})
    item["reasons"] = _decode_json(item.get("reasons"), [])
    item.setdefault("outcome", item.get("recommendation") or item.get("final_outcome") or "Manual review")
    item["owner_decision"] = item.get("owner_decision") or "Pending"
    item["final_outcome"] = item.get("final_outcome") or item.get("recommendation") or "Manual review"
    item["size_kb"] = round((item.get("size_bytes") or 0) / 1024)
    item["tables"] = item.get("table_count") or 0
    item["vba_lines"] = item.get("vba_line_count") or 0
    item["business_rule_lines"] = item.get("business_rule_line_est")
    item["linked_tables"] = item.get("linked_table_count") or 0
    item["last_activity"] = (item.get("modified_date") or "")[:10] or "unknown"
    return item


def _latest_job_id(conn: Any) -> str | None:
    row = conn.execute(
        "SELECT job_id FROM discovery_job WHERE status='complete' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        row = conn.execute("SELECT job_id FROM discovery_job ORDER BY created_at DESC LIMIT 1").fetchone()
    return row["job_id"] if row else None


def list_databases(
    db_path: str | Path = DEFAULT_CATALOG,
    *,
    agency: str | None = None,
    outcome: str | None = None,
    review_status: str | None = None,
    job_id: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    conn = catalog.connect(db_path)
    try:
        selected_job = job_id or _latest_job_id(conn)
        clauses: list[str] = ["df.job_id=?"] if selected_job else []
        params: list[Any] = [selected_job] if selected_job else []
        if agency:
            clauses.append("LOWER(df.agency)=LOWER(?)")
            params.append(agency)
        if outcome:
            clauses.append("LOWER(COALESCE(c.recommendation, c.final_outcome, 'Manual review'))=LOWER(?)")
            params.append(outcome)
        if review_status:
            clauses.append("LOWER(COALESCE(c.review_status, 'pending'))=LOWER(?)")
            params.append(review_status)
        if search:
            needle = f"%{search.strip()}%"
            clauses.append("(df.path LIKE ? OR df.file_name LIKE ? OR df.agency LIKE ? OR c.recommendation LIKE ?)")
            params.extend([needle] * 4)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = conn.execute(
            f"SELECT COUNT(*) FROM database_file df LEFT JOIN classification c "
            f"ON c.file_id=df.file_id AND c.is_current=1 {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"""SELECT df.*, c.recommendation, c.confidence, c.score, c.score_breakdown,
                       c.reasons, c.owner_decision, c.owner_decision_by, c.owner_decision_at,
                       c.owner_justification, c.final_outcome, c.review_status,
                       c.classification_version, c.classified_at
                FROM database_file df
                LEFT JOIN classification c ON c.file_id=df.file_id AND c.is_current=1
                {where}
                ORDER BY df.agency, df.path LIMIT ? OFFSET ?""",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        return {"total": total, "page": page, "page_size": page_size,
                "items": [_record(row) for row in rows]}
    finally:
        conn.close()


def get_database(path: str, db_path: str | Path = DEFAULT_CATALOG) -> dict[str, Any] | None:
    conn = catalog.connect(db_path)
    try:
        row = conn.execute(
            """SELECT df.*, c.recommendation, c.confidence, c.score, c.score_breakdown,
                      c.reasons, c.owner_decision, c.owner_decision_by, c.owner_decision_at,
                      c.owner_justification, c.final_outcome, c.review_status,
                      c.classification_version, c.classified_at
               FROM database_file df LEFT JOIN classification c
                 ON c.file_id=df.file_id AND c.is_current=1
               WHERE df.path=? ORDER BY df.discovered_at DESC LIMIT 1""",
            (path,),
        ).fetchone()
        if row is None:
            return None
        item = _record(row)
        item["tables_detail"] = []
        for table in conn.execute("SELECT * FROM db_table WHERE file_id=? ORDER BY name", (item["file_id"],)):
            table_data = dict(table)
            table_data["columns"] = [dict(col) for col in conn.execute(
                "SELECT name,data_type,is_pk,is_fk,is_nullable,is_autonumber,is_ole "
                "FROM db_column WHERE table_id=? ORDER BY name", (table["table_id"],)
            )]
            item["tables_detail"].append(table_data)
        item["linked_table_details"] = [dict(link) for link in conn.execute(
            "SELECT local_name,linked_db_path,linked_table,link_type FROM linked_table "
            "WHERE file_id=? ORDER BY local_name", (item["file_id"],)
        )]
        item["vba_modules"] = [dict(module) for module in conn.execute(
            "SELECT module_name,module_type,line_count,business_rule_lines,procedure_count "
            "FROM vba_module WHERE file_id=? ORDER BY module_name", (item["file_id"],)
        )]
        item["migration_issues_detail"] = [dict(issue) for issue in conn.execute(
            "SELECT table_name,column_name,issue_type,description,severity FROM migration_issue "
            "WHERE file_id=? ORDER BY severity,table_name", (item["file_id"],)
        )]
        return item
    finally:
        conn.close()


def summary(db_path: str | Path = DEFAULT_CATALOG) -> dict[str, Any]:
    conn = catalog.connect(db_path)
    try:
        job_id = _latest_job_id(conn)
        where = "WHERE job_id=?" if job_id else ""
        params = (job_id,) if job_id else ()
        total = conn.execute(f"SELECT COUNT(*) FROM database_file {where}", params).fetchone()[0]
        reviewed = conn.execute(
            "SELECT COUNT(*) FROM classification c JOIN database_file df ON df.file_id=c.file_id "
            "WHERE c.is_current=1 AND c.owner_decision!='Pending' "
            + ("AND df.job_id=?" if job_id else ""), params,
        ).fetchone()[0]
        agencies = conn.execute(
            "SELECT DISTINCT agency FROM database_file WHERE agency IS NOT NULL "
            + ("AND job_id=? " if job_id else "") + "ORDER BY agency", params,
        ).fetchall()
        outcome_query = (
            "SELECT COALESCE(c.recommendation,'Manual review') AS outcome, COUNT(*) AS count "
            "FROM database_file df LEFT JOIN classification c ON c.file_id=df.file_id AND c.is_current=1 "
            + ("WHERE df.job_id=? " if job_id else "")
            + "GROUP BY outcome ORDER BY count DESC"
        )
        outcomes = conn.execute(outcome_query, params).fetchall()
        return {"total": total, "reviewed": reviewed, "pending": total - reviewed,
                "agencies": [row[0] for row in agencies], "latest_job_id": job_id,
                "outcomes": [dict(row) for row in outcomes]}
    finally:
        conn.close()


def save_decision(
    path: str,
    owner_decision: str,
    justification: str,
    reviewer: str,
    db_path: str | Path = DEFAULT_CATALOG,
) -> dict[str, Any] | None:
    conn = catalog.connect(db_path)
    try:
        with conn:
            row = conn.execute(
                """SELECT df.file_id, c.owner_decision, c.recommendation
                   FROM database_file df LEFT JOIN classification c
                     ON c.file_id=df.file_id AND c.is_current=1
                   WHERE df.path=? ORDER BY df.discovered_at DESC LIMIT 1""",
                (path,),
            ).fetchone()
            if row is None:
                return None
            current = conn.execute(
                "SELECT classification_id FROM classification WHERE file_id=? AND is_current=1",
                (row["file_id"],),
            ).fetchone()
            if current is None:
                return None
            now = catalog._now()
            final_outcome = owner_decision if owner_decision != "Pending" else (row["recommendation"] or "Manual review")
            status = "pending" if owner_decision == "Pending" else "decided"
            conn.execute(
                """UPDATE classification SET owner_decision=?, owner_decision_by=?,
                   owner_decision_at=?, owner_justification=?, final_outcome=?,
                   review_status=?, review_timestamp=? WHERE classification_id=?""",
                (owner_decision, reviewer, now, justification, final_outcome, status, now,
                 current["classification_id"]),
            )
            catalog.append_audit(
                conn, reviewer, "owner_decision", "database", path,
                old_value=row["owner_decision"] or "Pending", new_value=owner_decision,
            )
        return get_database(path, db_path)
    finally:
        conn.close()
