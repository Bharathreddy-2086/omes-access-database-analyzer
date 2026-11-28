"""Resumable, bounded parallel Access database discovery scanner.

Walks configured roots recursively (no symlinks by default), identifies .mdb/.accdb files,
records a result or explicit failure category for every file, and checkpoints each completed
file transactionally so interruption does not lose work.

Resume: pass an existing job_id to skip files that are already complete and unchanged.
Concurrency: bounded thread pool; no unbounded queues.

This module is read-only with respect to source databases.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from catalog import catalog as cat

logger = logging.getLogger("omes.scanner")

ACCESS_EXTENSIONS = frozenset({".mdb", ".accdb"})

# Error categories (mirrors schema.sql comment)
CAT_SUCCESS = "success"
CAT_PERMISSION = "denied"
CAT_TIMEOUT = "timeout"
CAT_LOCKED = "locked"
CAT_DAMAGED = "damaged"
CAT_UNSUPPORTED = "unsupported"
CAT_UNKNOWN = "unknown"


# ── Walk ──────────────────────────────────────────────────────────────────────

def _walk(root: Path, follow_symlinks: bool = False) -> Iterator[Path]:
    """Yield .mdb/.accdb paths under root without following symlinks by default."""
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        logger.warning("cannot scan %s: %s", root, exc)
        return
    for entry in entries:
        try:
            is_dir = entry.is_dir(follow_symlinks=follow_symlinks)
            is_symlink = entry.is_symlink()
        except OSError:
            continue
        if is_dir and (follow_symlinks or not is_symlink):
            yield from _walk(Path(entry.path), follow_symlinks)
        elif not is_dir and (follow_symlinks or not is_symlink):
            p = Path(entry.path)
            if p.suffix.lower() in ACCESS_EXTENSIONS:
                yield p


# ── Per-file processing ───────────────────────────────────────────────────────

def _agency_from_path(path: Path, root: Path) -> str:
    """Infer agency from the first path component relative to root."""
    try:
        rel = path.relative_to(root)
        return rel.parts[0] if rel.parts else "unknown"
    except ValueError:
        return "unknown"


def _process_file(abs_path: Path, root: Path, job_id: str,
                  timeout_s: float, extractor: Callable | None,
                  path_prefix: str = "") -> dict:
    """Return a fact dict for one file. Never raises; always returns error_category."""
    local_rel = str(abs_path.relative_to(root)).replace("\\", "/")
    rel = f"{path_prefix}/{local_rel}" if path_prefix else local_rel
    agency = rel.split("/", 1)[0] if path_prefix else _agency_from_path(abs_path, root)
    base: dict = {
        "path": rel,
        "absolute_path": str(abs_path),
        "file_name": abs_path.name,
        "agency": agency,
        "readable": False,
        "error_category": CAT_UNKNOWN,
        "read_error": None,
        "size_bytes": None,
        "sha256": None,
        "modified": None,
        "created_date": None,
        "tables": [],
        "linked_tables": [],
        "relationship_count": 0,
        "query_count": 0,
        "migration_issues": [],
        "migration_issue_count": 0,
        "table_count": 0,
        "local_table_count": 0,
        "linked_table_count": 0,
        "total_rows": 0,
    }

    try:
        stat = abs_path.stat()
        base["size_bytes"] = stat.st_size
        base["modified"] = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        base["created_date"] = datetime.fromtimestamp(stat.st_ctime, tz=timezone.utc).isoformat()
    except OSError as exc:
        base["error_category"] = CAT_PERMISSION
        base["read_error"] = str(exc)
        return base

    # Hash with timeout guard
    try:
        base["sha256"] = _hash_with_timeout(abs_path, timeout_s)
    except TimeoutError:
        base["error_category"] = CAT_TIMEOUT
        base["read_error"] = f"SHA-256 hash timed out after {timeout_s}s"
        return base
    except PermissionError as exc:
        base["error_category"] = CAT_PERMISSION
        base["read_error"] = str(exc)
        return base
    except OSError as exc:
        base["error_category"] = CAT_DAMAGED
        base["read_error"] = str(exc)
        return base

    # Attempt metadata extraction via injected extractor (e.g. Jackcess wrapper)
    if extractor is not None:
        try:
            result = _call_with_timeout(extractor, abs_path, timeout_s=timeout_s)
            base.update(result)
            base.update(path=rel, absolute_path=str(abs_path), file_name=abs_path.name, agency=agency)
            readable = bool(result.get("readable", True))
            base["readable"] = readable
            base["error_category"] = result.get(
                "error_category", CAT_SUCCESS if readable else CAT_UNKNOWN
            )
            if not readable:
                base["read_error"] = result.get("read_error") or "Metadata reader could not open this database"
        except TimeoutError:
            base["error_category"] = CAT_TIMEOUT
            base["read_error"] = f"Metadata extraction timed out after {timeout_s}s"
        except PermissionError as exc:
            base["error_category"] = CAT_PERMISSION
            base["read_error"] = str(exc)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if "lock" in msg or "laccdb" in msg:
                base["error_category"] = CAT_LOCKED
            elif "unsupported" in msg or "version" in msg:
                base["error_category"] = CAT_UNSUPPORTED
            elif "corrupt" in msg or "invalid" in msg:
                base["error_category"] = CAT_DAMAGED
            else:
                base["error_category"] = CAT_UNKNOWN
            base["read_error"] = str(exc)[:500]
    else:
        # No extractor: record file identity only; readable stays False
        base["error_category"] = "no_extractor"

    return base


def _hash_with_timeout(path: Path, timeout_s: float) -> str:
    result: list = []
    exc_holder: list = []

    def _do():
        try:
            result.append(cat.file_sha256(path))
        except Exception as e:  # noqa: BLE001
            exc_holder.append(e)

    t = threading.Thread(target=_do, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        raise TimeoutError()
    if exc_holder:
        raise exc_holder[0]
    return result[0]


def _call_with_timeout(fn: Callable, *args, timeout_s: float) -> dict:
    result: list = []
    exc_holder: list = []

    def _do():
        try:
            result.append(fn(*args))
        except Exception as e:  # noqa: BLE001
            exc_holder.append(e)

    t = threading.Thread(target=_do, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        raise TimeoutError()
    if exc_holder:
        raise exc_holder[0]
    return result[0]


# ── Scanner ───────────────────────────────────────────────────────────────────

class ScanResult:
    __slots__ = ("path", "fact", "elapsed", "skipped")

    def __init__(self, path: str, fact: dict, elapsed: float, skipped: bool = False):
        self.path = path
        self.fact = fact
        self.elapsed = elapsed
        self.skipped = skipped


def run_discovery(
    roots: list[str | Path],
    db_path: str | Path = cat.DEFAULT_DB,
    job_id: str | None = None,
    worker_count: int = 4,
    per_file_timeout: float = 30.0,
    batch_size: int = 100,
    extractor: Callable | None = None,
    follow_symlinks: bool = False,
    progress_cb: Callable[[ScanResult], None] | None = None,
) -> str:
    """Discover all Access databases under roots and checkpoint each to the catalog.

    If job_id is given, resumes that job and skips already-complete unchanged files.
    Returns the job_id.
    """
    roots = [Path(r).expanduser().resolve() for r in roots]
    if not roots:
        raise ValueError("at least one estate root is required")
    if any(left == right or left in right.parents or right in left.parents
           for index, left in enumerate(roots) for right in roots[index + 1:]):
        raise ValueError("estate roots must be distinct and non-overlapping")
    prefixes = _root_prefixes(roots)
    conn = cat.connect(db_path)
    estate_root = "; ".join(str(root) for root in roots)

    if job_id is None:
        job_id = cat.create_job(conn, estate_root, worker_count=worker_count)
        logger.info("job=%s started estate=%s workers=%d", job_id, estate_root, worker_count)
    else:
        row = cat.get_job(conn, job_id)
        if row is None:
            raise ValueError(f"job_id {job_id!r} not found in catalog")
        logger.info("job=%s resuming", job_id)

    # Collect all candidate paths first (bounded list)
    all_paths: list[Path] = []
    for root in roots:
        root = Path(root)
        if not root.exists():
            logger.warning("job=%s root does not exist: %s", job_id, root)
            continue
        for p in _walk(root, follow_symlinks):
            all_paths.append(p)

    cat.update_job(conn, job_id, total_found=len(all_paths))
    conn.close()  # each worker opens its own connection

    total = len(all_paths)
    processed = 0
    errors = 0
    lock = threading.Lock()

    def _process_batch(batch: list[Path]) -> list[ScanResult]:
        wconn = cat.connect(db_path)
        results = []
        for abs_path in batch:
            root = _find_root(abs_path, roots)
            prefix = prefixes.get(root, "") if root else ""
            local_rel = str(abs_path.relative_to(root)).replace("\\", "/") if root else str(abs_path)
            rel = f"{prefix}/{local_rel}" if prefix else local_rel
            t0 = time.monotonic()

            # Resume: skip if complete and unchanged
            try:
                stat = abs_path.stat()
                sz = stat.st_size
            except OSError:
                sz = None

            if cat.file_is_complete(wconn, job_id, rel, size_bytes=sz):
                results.append(ScanResult(rel, {}, time.monotonic() - t0, skipped=True))
                continue
            fact = _process_file(
                abs_path, root or abs_path.parent, job_id, per_file_timeout, extractor,
                path_prefix=prefix,
            )
            elapsed = time.monotonic() - t0

            try:
                cat.upsert_file(wconn, job_id, fact)
            except sqlite3.Error as exc:
                logger.error("job=%s catalog write failed path=%s err=%s", job_id, rel, exc)

            sr = ScanResult(rel, fact, elapsed)
            results.append(sr)
            logger.info(
                "job=%s path=%s category=%s elapsed=%.2fs",
                job_id, rel, fact.get("error_category"), elapsed,
            )
        wconn.close()
        return results

    # Process in bounded batches using thread pool
    futures = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        for i in range(0, total, batch_size):
            batch = all_paths[i: i + batch_size]
            futures.append(pool.submit(_process_batch, batch))

        for future in as_completed(futures):
            try:
                batch_results = future.result()
            except Exception as exc:  # noqa: BLE001
                logger.error("job=%s batch failed: %s", job_id, exc)
                continue
            with lock:
                for sr in batch_results:
                    if not sr.skipped:
                        processed += 1
                        if sr.fact.get("error_category") not in (CAT_SUCCESS, "no_extractor"):
                            errors += 1
                    if progress_cb:
                        progress_cb(sr)

    # Final job update
    final_conn = cat.connect(db_path)
    cat.update_job(final_conn, job_id,
                   status="complete",
                   total_processed=processed,
                   total_errors=errors)
    final_conn.close()
    logger.info("job=%s complete total=%d processed=%d errors=%d", job_id, total, processed, errors)
    return job_id


def _find_root(path: Path, roots: list[Path]) -> Path | None:
    for r in roots:
        try:
            path.relative_to(r)
            return r
        except ValueError:
            continue
    return None


def _root_prefixes(roots: list[Path]) -> dict[Path, str]:
    if len(roots) == 1:
        return {roots[0]: ""}
    try:
        common_root = Path(os.path.commonpath([str(root) for root in roots]))
        if all(root != common_root and common_root in root.parents for root in roots):
            return {root: root.relative_to(common_root).as_posix() for root in roots}
    except ValueError:
        pass
    names: dict[str, int] = {}
    for root in roots:
        names[root.name.lower()] = names.get(root.name.lower(), 0) + 1
    prefixes = {}
    for root in roots:
        name = root.name or root.anchor.replace(":\\", "").replace(":/", "") or "source"
        if names.get(name.lower(), 0) > 1:
            suffix = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
            name = f"{name}-{suffix}"
        prefixes[root] = name
    return prefixes
