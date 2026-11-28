#!/usr/bin/env python3
"""Unified OMES command-line entry point."""
import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


def run(args):
    return subprocess.run(args, cwd=ROOT).returncode


def main():
    parser = argparse.ArgumentParser(prog="omes")
    sub = parser.add_subparsers(dest="command", required=True)

    # ── discover ──────────────────────────────────────────────────────────────
    discover = sub.add_parser("discover", help="Scan estate and checkpoint to catalog")
    discover.add_argument("estate", nargs="+", help="One or more root directories to scan")
    discover.add_argument("--catalog", default="output/inventory.db")
    discover.add_argument("--out", default="output/facts.jsonl")
    discover.add_argument("--output-dir", default="output",
                          help="Directory for inventory.json, inventory.csv and report.html")
    discover.add_argument("--log", action="append", help="Usage audit CSV; may be supplied more than once")
    discover.add_argument("--vba", default="vba_exports")
    discover.add_argument("--config", default="config/classification_config.json")
    discover.add_argument("--job-id", help="Resume an existing discovery job")
    discover.add_argument("--workers", type=int, default=4)
    discover.add_argument("--timeout", type=float, default=30.0, help="Per-file timeout seconds")
    discover.add_argument("--no-classify", action="store_true",
                          help="Skip classification after scanning")
    discover.add_argument("--follow-symlinks", action="store_true")

    # ── classify ──────────────────────────────────────────────────────────────
    classify = sub.add_parser("classify", help="Classify from facts.jsonl and write outputs")
    classify.add_argument("--dry-run", action="store_true")
    classify.add_argument("--facts", default="output/facts.jsonl")
    classify.add_argument("--log", action="append", help="Usage audit CSV; may be supplied more than once")
    classify.add_argument("--vba", default="vba_exports")
    classify.add_argument("--config", default="config/classification_config.json")
    classify.add_argument("--catalog", default="output/inventory.db")
    classify.add_argument("--out", default="output")

    # ── review ────────────────────────────────────────────────────────────────
    review = sub.add_parser("review", help="Start the review server")
    review.add_argument("--server", action="store_true")
    review.add_argument("--host", default="127.0.0.1")
    review.add_argument("--port", type=int, default=8080)

    # ── extract-vba ───────────────────────────────────────────────────────────
    evba = sub.add_parser("extract-vba", help="Extract VBA modules for discovered databases")
    evba.add_argument("--catalog", default="output/inventory.db")
    evba.add_argument("--job-id", help="Limit to a specific discovery job")
    evba.add_argument("--db", help="Extract VBA for a single database path")
    evba.add_argument("--vba-dir", default="vba_exports")
    evba.add_argument("--retry-failed", action="store_true",
                      help="Re-run extraction only for databases with a previous failure status")
    evba.add_argument("--timeout", type=float, default=60.0)

    # ── catalog ───────────────────────────────────────────────────────────────
    catcmd = sub.add_parser("catalog", help="Catalog management commands")
    cat_sub = catcmd.add_subparsers(dest="cat_action", required=True)

    cat_init = cat_sub.add_parser("init", help="Initialize or upgrade the catalog schema")
    cat_init.add_argument("--path", default="output/inventory.db")

    cat_status = cat_sub.add_parser("status", help="Show job status")
    cat_status.add_argument("--path", default="output/inventory.db")
    cat_status.add_argument("--job-id")

    cat_export = cat_sub.add_parser("export", help="Regenerate inventory.json, .csv, report.html from catalog")
    cat_export.add_argument("--path", default="output/inventory.db")
    cat_export.add_argument("--out", default="output")
    cat_export.add_argument("--job-id")

    # ── enterprise license ────────────────────────────────────────────────────
    license_cmd = sub.add_parser("license", help="Manage contract entitlements")
    license_sub = license_cmd.add_subparsers(dest="license_action", required=True)
    for action in ("grant", "revoke"):
        entitlement = license_sub.add_parser(action, help=f"{action.title()} a contract entitlement")
        entitlement.add_argument("--email", required=True, help="Verified account email")
        entitlement.add_argument("--actor", required=True, help="Operator identity for the audit record")
        entitlement.add_argument("--reason", required=True, help="Contract or revocation reference")
        entitlement.add_argument("--expires-at", help="Optional ISO 8601 expiry with timezone (grant only)")
        entitlement.add_argument("--database", help="Licensing database path; defaults to OMES_LICENSE_DB")

    # ── archive ───────────────────────────────────────────────────────────────
    archive = sub.add_parser("archive")
    archive.add_argument("--execute", action="store_true")

    # ── demo / status ─────────────────────────────────────────────────────────
    sub.add_parser("demo")
    sub.add_parser("status")

    args = parser.parse_args()

    # ── dispatch ──────────────────────────────────────────────────────────────

    if args.command == "discover":
        return _cmd_discover(args)

    if args.command == "classify":
        cmd = [
            PYTHON, str(ROOT / "discovery/classify.py"),
            "--facts", args.facts,
            "--vba", args.vba,
            "--config", args.config,
            "--catalog", args.catalog,
            "--out", args.out,
        ]
        for log_path in args.log or []:
            cmd.extend(["--log", log_path])
        if args.dry_run:
            cmd.append("--dry-run")
        return run(cmd)

    if args.command == "review":
        if not args.server:
            print("Use: omes review --server")
            return 2
        import uvicorn
        uvicorn.run("review.api:app", host=args.host, port=args.port)
        return 0

    if args.command == "extract-vba":
        return _cmd_extract_vba(args)

    if args.command == "catalog":
        return _cmd_catalog(args)

    if args.command == "license":
        return _cmd_license(args)

    if args.command == "archive":
        cmd = [
            PYTHON, str(ROOT / "datalake/publish_to_s3.py"), "archive",
            "--inventory", str(ROOT / "output/inventory.json"),
            "--estate", str(ROOT / "sample_estate"),
        ]
        if args.execute:
            print("AWS archive execution requires --bucket and --execute; "
                  "use the script with environment variables.")
        return run(cmd)

    if args.command == "demo":
        if sys.platform == "win32":
            return run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(ROOT / "run_demo.ps1")])
        return run(["bash", str(ROOT / "run_demo.sh")])

    if args.command == "status":
        print("OMES Access Modernization 2.0.0")
        print("Inventory:", ROOT / "output/inventory.json")
        print("Catalog:  ", ROOT / "output/inventory.db")
        print("Report:   ", ROOT / "output/report.html")
        return 0

    return 2


def _cmd_license(args) -> int:
    sys.path.insert(0, str(ROOT))
    from review.licensing import LicenseError, LicensingStore

    store = LicensingStore(args.database)
    try:
        result = store.set_entitlement(
            args.email, args.license_action, args.actor, args.reason, args.expires_at,
        )
    except LicenseError as exc:
        print(f"License update rejected: {exc}", file=sys.stderr)
        return 2
    print(f"{result['email']}: plan={result['plan']} expires_at={result['expires_at'] or 'never'}")
    return 0


def _cmd_discover(args) -> int:
    sys.path.insert(0, str(ROOT))
    from catalog import catalog as cat_mod
    from discovery.scanner import run_discovery, ScanResult, _root_prefixes, _walk

    roots = [Path(r).expanduser().resolve() for r in args.estate]
    prefixes = _root_prefixes(roots)
    catalog_path = ROOT / args.catalog
    output_dir = ROOT / args.output_dir
    total_files = sum(1 for root in roots for _ in _walk(root, args.follow_symlinks))
    progress_conn = cat_mod.connect(catalog_path)
    if args.job_id is None:
        job_id = cat_mod.create_job(
            progress_conn, "; ".join(str(root) for root in roots), worker_count=args.workers
        )
    else:
        if cat_mod.get_job(progress_conn, args.job_id) is None:
            progress_conn.close()
            raise ValueError(f"job_id {args.job_id!r} not found in catalog")
        job_id = args.job_id
    cat_mod.update_job(progress_conn, job_id, status="running", total_found=total_files, total_processed=0)

    print(f"Scanning {len(roots)} root(s) -> catalog: {catalog_path}")

    def _progress(sr: ScanResult):
        if not sr.skipped:
            cat = sr.fact.get("error_category", "?")
            print(f"  {'SKIP' if sr.skipped else cat:<12} {sr.path}")

    facts_by_path: dict[str, dict] = {}
    java_dir = Path(os.environ.get("OMES_JAVA_DIR", ROOT / "java"))
    tool_jar = java_dir / "poc-tool.jar"
    jackcess_jar = java_dir / "lib" / "jackcess.jar"
    try:
        if tool_jar.is_file() and jackcess_jar.is_file():
            classpath = str(tool_jar) + os.pathsep + str(jackcess_jar)
            extracted = 0
            last_checkpoint = 0
            for root in roots:
                with tempfile.TemporaryDirectory(prefix="omes-facts-") as temp_dir:
                    facts_file = Path(temp_dir) / "facts.jsonl"
                    command = [
                        "java", "-cp", classpath, "omes.poc.PocTool", "extract",
                        str(root), str(facts_file), str(args.workers),
                    ]
                    process = subprocess.Popen(
                        command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace",
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    )
                    assert process.stdout is not None
                    for line in process.stdout:
                        print(line, end="")
                        if line.startswith("  scanned "):
                            extracted += 1
                            if extracted - last_checkpoint >= 25 or extracted == total_files:
                                cat_mod.update_job(
                                    progress_conn, job_id,
                                    total_found=total_files, total_processed=extracted,
                                )
                                last_checkpoint = extracted
                    return_code = process.wait()
                    if return_code:
                        cat_mod.update_job(
                            progress_conn, job_id, status="failed",
                            error_message=f"Jackcess extraction failed for {root} (exit {return_code})",
                        )
                        return return_code
                    for line in facts_file.read_text(encoding="utf-8").splitlines():
                        fact = json.loads(line)
                        facts_by_path[str((root / fact["path"]).resolve())] = fact
        else:
            print("Warning: Java/JACKCESS tools are unavailable; metadata will be marked unavailable.", file=sys.stderr)
    except OSError as exc:
        cat_mod.update_job(progress_conn, job_id, status="failed", error_message=str(exc)[:2000])
        return 1
    finally:
        progress_conn.close()

    extractor = (lambda path: facts_by_path[str(path.resolve())]) if facts_by_path else None

    job_id = run_discovery(
        roots=roots,
        db_path=catalog_path,
        job_id=job_id,
        worker_count=args.workers,
        per_file_timeout=args.timeout,
        extractor=extractor,
        follow_symlinks=args.follow_symlinks,
        progress_cb=_progress,
    )
    print(f"Discovery complete. job_id={job_id}")

    if args.no_classify:
        return 0

    # Export facts.jsonl from catalog for backward compatibility
    conn = cat_mod.connect(catalog_path)
    inventory = cat_mod.export_inventory(conn, output_dir, job_id=job_id)

    for row in inventory:
        row["modified"] = row.get("modified_date") or row.get("discovered_at")
        row["total_rows"] = 0
        row["tables"] = []
        for table in conn.execute(
            "SELECT table_id,name,row_count,has_pk FROM db_table WHERE file_id=? ORDER BY name",
            (row["file_id"],),
        ):
            columns = conn.execute(
                "SELECT name,data_type,is_autonumber,is_ole FROM db_column "
                "WHERE table_id=? ORDER BY name", (table["table_id"],),
            ).fetchall()
            row_count = table["row_count"] or 0
            row["total_rows"] += row_count
            row["tables"].append({
                "name": table["name"],
                "rows": row_count,
                "has_primary_key": bool(table["has_pk"]),
                "columns": [
                    {"name": column["name"], "type": column["data_type"],
                     "autonumber": bool(column["is_autonumber"]), "ole": bool(column["is_ole"])}
                    for column in columns
                ],
            })
        row["linked_tables"] = [dict(link) for link in conn.execute(
            "SELECT local_name AS name,linked_db_path AS linked_db,"
            "linked_table,link_type AS type FROM linked_table WHERE file_id=? ORDER BY local_name",
            (row["file_id"],),
        )]
        row["migration_issues"] = [issue["description"] for issue in conn.execute(
            "SELECT description FROM migration_issue WHERE file_id=? ORDER BY issue_id",
            (row["file_id"],),
        )]
    conn.close()

    # Also write facts.jsonl for classify.py compatibility
    facts_path = ROOT / args.out
    vba_path = Path(args.vba).expanduser()
    if not vba_path.is_absolute():
        vba_path = ROOT / vba_path
    config_path = Path(args.config).expanduser()
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    facts_path.parent.mkdir(parents=True, exist_ok=True)
    with open(facts_path, "w", encoding="utf-8") as fh:
        for row in inventory:
            fh.write(json.dumps(row, default=str) + "\n")

    # Run classification
    log_paths = [Path(path).expanduser().resolve() for path in (args.log or [])]
    temporary_logs = None
    if not log_paths:
        source_logs = [(root, root / "share_audit_log.csv") for root in roots]
        source_logs = [(root, path) for root, path in source_logs if path.is_file()]
        if len(roots) == 1:
            log_paths = [path for _, path in source_logs]
        elif source_logs:
            temporary_logs = tempfile.TemporaryDirectory(prefix="omes-usage-")
            merged_log = Path(temporary_logs.name) / "combined.csv"
            fieldnames = ["timestamp", "user", "path", "action"]
            with merged_log.open("w", newline="", encoding="utf-8") as target:
                writer = csv.DictWriter(target, fieldnames=fieldnames)
                writer.writeheader()
                for root, source_log in source_logs:
                    prefix = prefixes[root]
                    with source_log.open(newline="", encoding="utf-8") as source:
                        for row in csv.DictReader(source):
                            rel_path = (row.get("path") or "").replace("\\", "/")
                            if rel_path and not rel_path.lower().startswith(prefix.lower() + "/"):
                                row["path"] = f"{prefix}/{rel_path}"
                            writer.writerow({key: row.get(key, "") for key in fieldnames})
            log_paths = [merged_log]
    try:
        from discovery.classify import classify

        classify(argparse.Namespace(
            facts=str(facts_path),
            log=[str(path) for path in log_paths if path.is_file()],
            estate=str(roots[0]) if len(roots) == 1 else None,
            vba=str(vba_path),
            config=str(config_path),
            out=str(output_dir),
            catalog=str(catalog_path),
            dry_run=False,
            bedrock=False,
            model_id=None,
            region=None,
        ))
        return 0
    finally:
        if temporary_logs is not None:
            temporary_logs.cleanup()


def _cmd_extract_vba(args) -> int:
    sys.path.insert(0, str(ROOT))
    from catalog import catalog as cat_mod
    from discovery.vba_extractor import DirectAdapter, extract_vba, STATUS_SUCCESS

    catalog_path = ROOT / args.catalog
    vba_dir = ROOT / args.vba_dir
    adapter = DirectAdapter()

    conn = cat_mod.connect(catalog_path)

    if args.db:
        # Single database
        db_path = Path(args.db)
        result = extract_vba(db_path, vba_dir, adapter=adapter, timeout_s=args.timeout)
        print(f"{result.status}: {db_path.name}  ({len(result.modules)} modules)")
        if result.error:
            print(f"  error: {result.error}")
        row = conn.execute(
            "SELECT file_id FROM database_file WHERE file_name=? LIMIT 1",
            (db_path.name,),
        ).fetchone()
        if row:
            cat_mod.write_vba_modules(
                conn, row["file_id"], result.modules, result.extraction_method, result.status
            )
        if result.needs_manual_review:
            print("  manual review required: database VBA was not extracted")
        conn.close()
        return 0

    # All databases in job (or all)
    where = "WHERE job_id=?" if args.job_id else ""
    params = (args.job_id,) if args.job_id else ()
    rows = conn.execute(
        f"SELECT file_id, file_name, absolute_path, path FROM database_file {where}",
        params,
    ).fetchall()

    ok = failed = skipped = 0
    for row in rows:
        db_path = Path(row["absolute_path"] or row["path"])
        if not db_path.exists():
            skipped += 1
            continue

        if args.retry_failed:
            # Check if previous extraction succeeded
            existing = conn.execute(
                "SELECT module_id FROM vba_module WHERE file_id=? LIMIT 1",
                (row["file_id"],),
            ).fetchone()
            if existing:
                skipped += 1
                continue

        result = extract_vba(db_path, vba_dir, adapter=adapter, timeout_s=args.timeout)
        cat_mod.write_vba_modules(
            conn, row["file_id"], result.modules, result.extraction_method, result.status
        )
        if result.status == STATUS_SUCCESS:
            ok += 1
        else:
            failed += 1
            print(f"  {result.status}: {row['file_name']}  {result.error or ''}")
            if result.needs_manual_review:
                print("    manual review required")

    conn.close()
    print(f"VBA extraction: ok={ok} failed={failed} skipped={skipped}")
    return 0 if failed == 0 else 1


def _cmd_catalog(args) -> int:
    sys.path.insert(0, str(ROOT))
    from catalog import catalog as cat_mod
    import json

    if args.cat_action == "init":
        path = cat_mod.initialize(args.path)
        print(f"Catalog initialized: {path}")
        return 0

    if args.cat_action == "status":
        conn = cat_mod.connect(args.path)
        ver = cat_mod.schema_version(conn)
        print(f"Schema version: {ver}")
        if args.job_id:
            status = cat_mod.job_status(conn, args.job_id)
            if status is None:
                print(f"Job {args.job_id!r} not found")
                conn.close()
                return 1
            print(json.dumps({k: v for k, v in status.items() if k != "files"}, indent=2, default=str))
            for row in status["files"]:
                print(f"  {row[0]}: {row[1]}")
        else:
            jobs = conn.execute(
                "SELECT job_id, status, total_found, total_processed, total_errors, created_at "
                "FROM discovery_job ORDER BY created_at DESC LIMIT 10"
            ).fetchall()
            for j in jobs:
                print(f"  {j['job_id'][:8]}… {j['status']:<10} "
                      f"found={j['total_found']} processed={j['total_processed']} "
                      f"errors={j['total_errors']}  {j['created_at'][:19]}")
        conn.close()
        return 0

    if args.cat_action == "export":
        conn = cat_mod.connect(args.path)
        inventory = cat_mod.export_inventory(conn, args.out, job_id=args.job_id)
        conn.close()
        print(f"Exported {len(inventory)} records to {args.out}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
