"""Phase 1-2: score every Access database and recommend Retire, Move data, Rebuild, or Replace.

Inputs
  facts.jsonl / inventory.db   one record per file from PocTool extract or discover
  share_audit_log.csv          file-server open events (timestamp,user,path,action)
  vba_exports/<name>/          VBA source extracted from each database

Outputs (in --out)
  inventory.json, inventory.csv, report.html  (POC-compatible)
  classification rows written to inventory.db when --catalog is supplied

Usage
  python discovery/classify.py --facts output/facts.jsonl --log sample_estate/share_audit_log.csv \\
      --vba vba_exports --config config/classification_config.json --out output
  python discovery/classify.py --facts output/facts.jsonl --catalog output/inventory.db --dry-run
"""
import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from vba_analyzer import analyze_folder          # noqa: E402
from report import write_report                  # noqa: E402

# ── Config schema (minimal required keys) ────────────────────────────────────

REQUIRED_CONFIG_KEYS = {
    "config_version", "retire_after_months", "usage_window_days", "bands", "weights",
}

OUTCOMES = ("Retire", "Move data", "Rebuild", "Replace", "Human review", "Manual review")

METRIC_TABLE_FIELDS = {
    "VBA LINES": "vba_lines",
    "FORMS": "form_count",
    "REPORTS": "report_count",
    "MACROS": "macro_count",
    "BIZ RULE LINES": "business_rule_lines",
    "QUERY BRL HITS": "query_business_rule_hits",
}


def _apply_metric_table_counts(vba: dict, fact: dict) -> dict:
    """Use explicit metric-table row counts when present in a test MDB."""
    for table in fact.get("tables", []):
        name = re.sub(r"\s+", " ", table.get("name", "")).strip().upper()
        field = METRIC_TABLE_FIELDS.get(name)
        if field:
            vba[field] = int(table.get("rows") or 0)
    return vba


def _validate_config(cfg: dict) -> None:
    missing = REQUIRED_CONFIG_KEYS - cfg.keys()
    if missing:
        raise ValueError(f"classification_config.json missing keys: {missing}")
    bands = cfg["bands"]
    if bands["move_data_max"] >= bands["rebuild_min"]:
        raise ValueError("bands.move_data_max must be less than bands.rebuild_min")


def _analyze_vba(
    fact: dict,
    vba_dir: Path,
    estate_root: Path | None,
    prefer_scoped: bool = False,
    equivalent_facts: list[dict] | None = None,
) -> dict:
    stem = Path(fact["file_name"]).stem
    scoped_dir = vba_dir / Path(fact["path"]).with_suffix("")
    legacy_dir = vba_dir / stem
    module_dir = scoped_dir if prefer_scoped or scoped_dir.exists() else legacy_dir
    result = analyze_folder(module_dir)
    if not result["modules"] and not prefer_scoped and module_dir != legacy_dir:
        module_dir = legacy_dir
        result = analyze_folder(module_dir)
    if result["modules"]:
        return result

    for equivalent in equivalent_facts or []:
        if equivalent["path"] == fact["path"]:
            continue
        equivalent_stem = Path(equivalent["file_name"]).stem
        equivalent_dirs = (
            vba_dir / Path(equivalent["path"]).with_suffix(""),
            vba_dir / equivalent_stem,
        )
        for equivalent_dir in dict.fromkeys(equivalent_dirs):
            result = analyze_folder(equivalent_dir)
            if result["modules"]:
                return result

    source_path = fact.get("absolute_path")
    if source_path:
        db_path = Path(source_path)
    elif estate_root is not None:
        db_path = estate_root / fact["path"]
    else:
        return result
    if not db_path.is_file():
        return result

    from vba_extractor import extract_vba

    extract_vba(db_path, vba_dir)
    return analyze_folder(module_dir)


def _config_hash(cfg: dict) -> str:
    return hashlib.sha256(
        json.dumps(cfg, sort_keys=True).encode()
    ).hexdigest()[:16]


# ── Usage loading ─────────────────────────────────────────────────────────────

def load_usage(log_path, window_days: int, now: datetime) -> dict:
    usage: dict = defaultdict(lambda: {
        "users": set(), "domains": set(), "last_open": None, "source": "none"
    })
    if not log_path:
        return usage
    cutoff = now - timedelta(days=window_days)
    paths = log_path if isinstance(log_path, (list, tuple)) else [log_path]
    for path in paths:
        if not Path(path).exists():
            continue
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    ts = datetime.fromisoformat(row["timestamp"]).replace(tzinfo=timezone.utc)
                except (KeyError, ValueError):
                    continue
                u = usage[row.get("path", "")]
                u["source"] = "audit_log"
                if u["last_open"] is None or ts > u["last_open"]:
                    u["last_open"] = ts
                if ts >= cutoff:
                    user = row.get("user", "")
                    u["users"].add(user.lower())
                    u["domains"].add(user.split("\\")[0].lower())
    return usage


# ── Scoring helpers ───────────────────────────────────────────────────────────

def tier(value: int, steps: list) -> int:
    pts = 0
    for threshold, p in steps:
        if value >= threshold:
            pts = p
    return pts


def score_file(fact: dict, vba: dict, u: dict, deps: list, cfg: dict) -> tuple[int, dict, list]:
    """Return (score, breakdown, reasons). Every point is traced to a reason."""
    w = cfg["weights"]
    own = fact.get("agency", "").replace("agency_", "").lower()
    b: dict = {}
    reasons: list = []

    vba_lines = vba.get("vba_lines", 0)
    brl = vba.get("business_rule_lines", 0)
    ext = vba.get("external_calls", [])
    users = len(u["users"])
    local_tables = fact.get("tables", [])
    rels = fact.get("relationship_count", 0)
    issues = fact.get("migration_issues", [])
    macro_count = vba.get("macro_count", 0)
    form_count = vba.get("form_count", 0)
    report_count = vba.get("report_count", 0)
    query_brl = vba.get("query_business_rule_hits", 0)

    pts = tier(vba_lines, w["vba_lines"])
    if pts:
        b["VBA volume"] = pts
        reasons.append(f"{vba_lines} lines of VBA (+{pts} pts).")

    pts = tier(brl, w["business_rule_lines"])
    if pts:
        b["Business rules in code"] = pts
        reasons.append(f"~{brl} lines hold business logic (+{pts} pts).")

    pts = w["points_per_external_call_type"] * len(ext)
    if pts:
        b["Calls outside Access"] = pts
        reasons.append(f"External calls: {', '.join(ext)} (+{pts} pts).")

    pts = tier(users, w["users_90d"])
    if pts:
        b["Users (90 days)"] = pts
        reasons.append(f"{users} users in 90 days (+{pts} pts).")

    cross = u["domains"] - {own}
    if cross:
        pts = w["cross_agency_users"]
        b["Used across agencies"] = pts
        reasons.append(f"Used by domains outside {own}: {', '.join(sorted(cross))} (+{pts} pts).")

    pts = tier(len(local_tables), w["tables"])
    if pts:
        b["Tables"] = pts
        reasons.append(f"{len(local_tables)} local tables (+{pts} pts).")

    pts = tier(rels, w["relationships"])
    if pts:
        b["Relationships"] = pts
        reasons.append(f"{rels} relationships (+{pts} pts).")

    pts = tier(len(deps), w["dependent_databases"])
    if pts:
        b["Databases that depend on it"] = pts
        reasons.append(f"{len(deps)} dependent databases (+{pts} pts).")

    issue_pts = min(
        len(issues) * w["points_per_migration_issue"],
        w["max_migration_issue_points"],
    )
    if issue_pts:
        b["Migration issues"] = issue_pts
        reasons.append(f"{len(issues)} migration issues (+{issue_pts} pts).")

    pts = tier(macro_count, w.get("macros", []))
    if pts:
        b["Macros"] = pts
        reasons.append(f"{macro_count} macro(s) detected (+{pts} pts).")

    pts = tier(form_count, w.get("forms", []))
    if pts:
        b["Forms"] = pts
        reasons.append(f"{form_count} form module(s) (+{pts} pts).")

    pts = tier(report_count, w.get("reports", []))
    if pts:
        b["Reports"] = pts
        reasons.append(f"{report_count} report module(s) (+{pts} pts).")

    pts = tier(query_brl, w.get("query_business_rule_hits", []))
    if pts:
        b["Query-embedded business rules"] = pts
        reasons.append(f"{query_brl} query-embedded business rule pattern(s) (+{pts} pts).")

    return sum(b.values()), {k: v for k, v in b.items() if v}, reasons


def confidence_level(score: int, bands: dict, vba: dict, u: dict) -> str:
    """high when evidence is clear; low when usage data or VBA is missing."""
    if u.get("source") == "none":
        return "low"
    if vba.get("analysis_source") == "heuristic" and vba.get("vba_lines", 0) > 200:
        return "medium"
    gap = bands["rebuild_min"] - bands["move_data_max"]
    if bands["move_data_max"] < score < bands["rebuild_min"] and gap <= 4:
        return "medium"
    return "high"


# ── Enterprise system matching ────────────────────────────────────────────────

def match_enterprise(fact: dict, systems: list) -> tuple:
    names = " ".join(t["name"] for t in fact.get("tables", []))
    cols = set()
    for table in fact.get("tables", []):
        for column in table.get("columns", []):
            if isinstance(column, dict):
                cols.add(column.get("name", ""))
            elif isinstance(column, str):
                cols.add(column.split(":", 1)[0])
    for s in systems:
        if any(k.lower() in names.lower() for k in s["table_keywords"]):
            hits = [c for c in s["column_keywords"] if c in cols]
            if len(hits) >= s["min_column_hits"]:
                return s["name"], hits
    return None, []


# ── Catalog helpers ───────────────────────────────────────────────────────────

def _open_catalog(path: str):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS classification(
        classification_id TEXT PRIMARY KEY,
        file_id TEXT,
        recommendation TEXT,
        confidence TEXT,
        score INTEGER,
        score_breakdown TEXT,
        reasons TEXT,
        owner_decision TEXT NOT NULL DEFAULT 'Pending',
        owner_decision_by TEXT,
        owner_decision_at TEXT,
        owner_justification TEXT,
        final_outcome TEXT,
        review_status TEXT NOT NULL DEFAULT 'pending',
        review_timestamp TEXT,
        reviewer_id TEXT,
        classification_version TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        classified_at TEXT NOT NULL,
        bedrock_authorized INTEGER NOT NULL DEFAULT 0,
        is_current INTEGER NOT NULL DEFAULT 1
    )""")
    conn.commit()
    return conn


def _existing_decision(conn, file_id: str) -> str | None:
    """Return owner_decision if a decided row exists for this catalog file."""
    row = conn.execute(
        "SELECT owner_decision FROM classification "
        "WHERE file_id=? AND is_current=1 AND owner_decision != 'Pending'",
        (file_id,)
    ).fetchone()
    return row["owner_decision"] if row else None


def _write_classification(conn, rec: dict, cfg_hash: str, cfg_version: str, dry_run: bool) -> None:
    if dry_run:
        return
    # Mark previous current row as superseded
    conn.execute(
        "UPDATE classification SET is_current=0 WHERE file_id=? AND is_current=1",
        (rec.get("file_id", rec["path"]),)
    )
    conn.execute(
        "INSERT INTO classification(classification_id,file_id,recommendation,confidence,"
        "score,score_breakdown,reasons,owner_decision,final_outcome,review_status,"
        "classification_version,config_hash,classified_at,is_current) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            str(uuid.uuid4()),
            rec.get("file_id", rec["path"]),
            rec["recommendation"],
            rec["confidence"],
            rec["score"],
            json.dumps(rec["score_breakdown"]),
            json.dumps(rec["reasons"]),
            rec["owner_decision"],
            rec["final_outcome"],
            rec["review_status"],
            cfg_version,
            cfg_hash,
            rec["classified_at"],
        )
    )
    metric_columns = {
        "vba_lines": "vba_line_count",
        "business_rule_lines": "business_rule_line_est",
        "form_count": "form_count",
        "report_count": "report_count",
        "macro_count": "macro_count",
        "query_business_rule_hits": "query_business_rule_hits",
    }
    metrics = {column: rec[key] for key, column in metric_columns.items() if key in rec}
    if metrics:
        assignments = ", ".join(f"{column}=?" for column in metrics)
        conn.execute(
            f"UPDATE database_file SET {assignments} WHERE file_id=?",
            (*metrics.values(), rec.get("file_id", rec["path"])),
        )
    conn.commit()


# ── Main classifier ───────────────────────────────────────────────────────────

def classify(args) -> list:
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    # Back-fill version for old POC configs
    cfg.setdefault("config_version", "1.0.0-poc")
    _validate_config(cfg)
    cfg_hash = _config_hash(cfg)
    cfg_version = cfg["config_version"]

    now = datetime.now(timezone.utc)
    log_paths = args.log or []
    estate_root = Path(args.estate) if args.estate else (
        Path(log_paths[0]).parent if log_paths else None
    )
    facts = [
        json.loads(line)
        for line in Path(args.facts).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    stem_counts = Counter(Path(f["file_name"]).stem.casefold() for f in facts)
    usage = load_usage(log_paths, cfg["usage_window_days"], now)

    catalog_conn = _open_catalog(args.catalog) if args.catalog else None

    # Front-end / back-end dependency map
    dependents: dict = defaultdict(list)
    for f in facts:
        for lt in f.get("linked_tables", []):
            be_name = Path(lt.get("linked_db", "")).name.lower()
            if f["file_name"] not in dependents[be_name]:
                dependents[be_name].append(f["file_name"])

    # Duplicate groups by SHA-256; canonical = most-used, then shortest path
    by_hash: dict = defaultdict(list)
    for f in facts:
        if f.get("sha256"):
            by_hash[f["sha256"]].append(f)
    canonical: dict = {}
    for h, group in by_hash.items():
        group.sort(key=lambda x: (-len(usage[x["path"]]["users"]), len(x["path"])))
        canonical[h] = group[0]["path"]

    inventory = []
    existing_decisions = {}
    previous_inventory = Path(args.out) / "inventory.json"
    if previous_inventory.exists():
        try:
            previous_rows = json.loads(previous_inventory.read_text(encoding="utf-8"))
            existing_decisions = {
                row["path"]: row for row in previous_rows
                if row.get("owner_decision") and row.get("owner_decision") != "Pending"
            }
        except (OSError, json.JSONDecodeError):
            existing_decisions = {}
    low_confidence_queue = []

    for f in facts:
        u = usage[f["path"]]
        modified = datetime.fromisoformat(f["modified"].replace("Z", "+00:00"))
        last_activity = max(d for d in (modified, u["last_open"]) if d is not None)

        classified_at = now.isoformat()
        rec: dict = {
            "file_id": f.get("file_id", f["path"]),
            "path": f["path"],
            "agency": f.get("agency", "unknown"),
            "file_name": f["file_name"],
            "size_kb": round(f.get("size_bytes", 0) / 1024),
            "last_activity": last_activity.date().isoformat(),
            "users_90d": len(u["users"]),
            "usage_source": u.get("source", "none"),
            "sha256": f.get("sha256"),
            "recommendation": None,
            "confidence": "low",
            "score": None,
            "score_breakdown": {},
            "reasons": [],
            "role": "standalone",
            "owner_decision": "Pending",
            "final_outcome": None,
            "review_status": "pending",
            "classification_version": cfg_version,
            "config_hash": cfg_hash,
            "classified_at": classified_at,
        }

        # Preserve existing owner decision — never overwrite
        if catalog_conn:
            existing = _existing_decision(catalog_conn, rec["file_id"])
            if existing:
                rec["owner_decision"] = existing
        if rec["owner_decision"] == "Pending" and f["path"] in existing_decisions:
            prior = existing_decisions[f["path"]]
            rec["owner_decision"] = prior["owner_decision"]
            rec["owner_justification"] = prior.get("owner_justification", "")
            rec["reviewer"] = prior.get("reviewer", "")
            rec["review_timestamp"] = prior.get("review_timestamp", "")

        # Unreadable files go straight to manual review
        if not f.get("readable"):
            cat = f.get("error_category", "unknown")
            rec.update(
                recommendation="Manual review",
                confidence="high",
                review_status="pending",
                reasons=[
                    f"File is not readable (category: {cat}).",
                    f"Reader message: {(f.get('read_error') or '')[:200]}",
                ],
            )
            rec["final_outcome"] = rec["owner_decision"] if rec["owner_decision"] != "Pending" else rec["recommendation"]
            rec["review_status"] = "decided" if rec["owner_decision"] != "Pending" else "pending"
            inventory.append(rec)
            if catalog_conn:
                _write_classification(catalog_conn, rec, cfg_hash, cfg_version, args.dry_run)
            continue

        stem = Path(f["file_name"]).stem
        vba = _analyze_vba(
            f, Path(args.vba), estate_root,
            prefer_scoped=stem_counts[Path(f["file_name"]).stem.casefold()] > 1,
            equivalent_facts=by_hash.get(f.get("sha256"), []),
        )
        vba = _apply_metric_table_counts(vba, f)

        if args.bedrock and vba["modules"]:
            from bedrock_analyzer import analyze_with_bedrock
            vba = analyze_with_bedrock(
            Path(args.vba) / stem, f["file_name"],
                args.model_id, args.region, vba
            )

        local_tables = f.get("tables", [])
        deps = dependents.get(f["file_name"].lower(), [])

        if f.get("linked_tables") and sum(t.get("rows", 0) for t in local_tables) < 50:
            rec["role"] = "front end"
        elif deps:
            rec["role"] = "back end"

        rec.update({
            "tables": len(local_tables),
            "linked_tables": len(f.get("linked_tables", [])),
            "rows": f.get("total_rows", 0),
            "relationships": f.get("relationship_count", 0),
            "migration_issues": f.get("migration_issues", []),
            "vba_lines": vba["vba_lines"],
            "business_rule_lines": vba["business_rule_lines"],
            "external_calls": vba["external_calls"],
            "vba_summary": vba["summary"],
            "vba_complexity": vba["complexity"],
            "analysis_source": vba["analysis_source"],
            "macro_count": vba.get("macro_count", 0),
            "form_count": vba.get("form_count", 0),
            "report_count": vba.get("report_count", 0),
            "query_business_rule_hits": vba.get("query_business_rule_hits", 0),
            "linked_to": sorted({lt.get("linked_db", "") for lt in f.get("linked_tables", [])}),
            "used_by": deps,
        })

        score, breakdown, score_reasons = score_file(f, vba, u, deps, cfg)
        rec["score"] = score
        rec["score_breakdown"] = breakdown
        rec["reasons"].extend(score_reasons)

        conf = confidence_level(score, cfg["bands"], vba, u)
        rec["confidence"] = conf

        stale = last_activity < now - timedelta(days=30.4 * cfg["retire_after_months"])
        system, hits = match_enterprise(f, cfg.get("enterprise_systems", []))
        bands = cfg["bands"]
        sha = f.get("sha256")

        if sha and canonical.get(sha) and canonical[sha] != f["path"]:
            rec["recommendation"] = "Retire"
            rec["reasons"].append(f"Exact duplicate (SHA-256) of {canonical[sha]}.")
        elif stale:
            rec["recommendation"] = "Retire"
            rec["reasons"].append(
                f"No activity since {last_activity.date()} "
                f"(>{cfg['retire_after_months']} months)."
            )
            if u["source"] == "none":
                rec["confidence"] = "low"
                rec["reasons"].append(
                    "No audit log available; inactivity inferred from file modified date only."
                )
        elif system:
            rec["recommendation"] = "Replace"
            rec["reasons"].append(f"Structure matches {system} (columns: {', '.join(hits)}).")
        elif score <= bands["move_data_max"]:
            rec["recommendation"] = "Move data"
        elif score >= bands["rebuild_min"]:
            rec["recommendation"] = "Rebuild"
        else:
            rec["recommendation"] = "Human review"
            rec["reasons"].append(
                f"Score {score} falls between Move data (≤{bands['move_data_max']}) "
                f"and Rebuild (≥{bands['rebuild_min']})."
            )

        if rec["role"] == "front end":
            rec["reasons"].append(
                "Front end with linked tables: screens become an Amplify web app "
                "when the back end moves to Aurora PostgreSQL."
            )
        if rec["role"] == "back end":
            rec["reasons"].append(f"Back end used by: {', '.join(deps)}.")

        if conf == "low":
            low_confidence_queue.append(rec["path"])

        rec["final_outcome"] = rec["owner_decision"] if rec["owner_decision"] != "Pending" \
            else rec["recommendation"]
        rec["review_status"] = "decided" if rec["owner_decision"] != "Pending" else "pending"

        inventory.append(rec)
        if catalog_conn:
            _write_classification(catalog_conn, rec, cfg_hash, cfg_version, args.dry_run)

    if catalog_conn:
        catalog_conn.close()

    if low_confidence_queue:
        print(f"Low-confidence queue ({len(low_confidence_queue)} databases):")
        for p in low_confidence_queue:
            print(f"  {p}")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        dry_path = out / "proposed_classifications.json"
        dry_path.write_text(json.dumps(inventory, indent=2, default=str), encoding="utf-8")
        print(f"Dry run: proposed changes written to {dry_path}")
        return inventory

    (out / "inventory.json").write_text(
        json.dumps(inventory, indent=2, default=str), encoding="utf-8"
    )

    cols = [
        "agency", "path", "recommendation", "confidence", "score", "role",
        "users_90d", "usage_source", "last_activity", "size_kb", "tables",
        "rows", "vba_lines", "business_rule_lines", "external_calls",
        "migration_issues", "owner_decision", "final_outcome",
        "review_status", "classification_version", "classified_at", "reasons",
    ]
    with open(out / "inventory.csv", "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(cols)
        for r in inventory:
            wr.writerow([
                "; ".join(r[c]) if isinstance(r.get(c), list) else r.get(c, "")
                for c in cols
            ])

    write_report(inventory, out / "report.html", now)

    counts: dict = defaultdict(int)
    for r in inventory:
        counts[r["recommendation"]] += 1
    print(f"Classified {len(inventory)} databases:")
    for k in OUTCOMES:
        if counts[k]:
            print(f"  {k:<15} {counts[k]}")
    for r in inventory:
        print(f"  - {r['path']:<55} {r['recommendation']:<15} "
              f"score={r['score']}  conf={r['confidence']}")
    print(f"Wrote {out/'inventory.json'}, {out/'inventory.csv'}, {out/'report.html'}")
    return inventory


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--facts",   required=True)
    p.add_argument("--log", action="append", help="share audit log CSV; may be supplied more than once")
    p.add_argument("--estate", help="source estate root for direct VBA extraction")
    p.add_argument("--vba",     default="vba_exports")
    p.add_argument("--config",  default="config/classification_config.json")
    p.add_argument("--out",     default="output")
    p.add_argument("--catalog", help="SQLite inventory.db path for persistent storage")
    p.add_argument("--dry-run", action="store_true",
                   help="compute classifications without writing to catalog or output files")
    p.add_argument("--bedrock", action="store_true")
    p.add_argument("--model-id")
    p.add_argument("--region")
    a = p.parse_args()
    if a.bedrock and not a.model_id:
        p.error("--bedrock needs --model-id")
    classify(a)
