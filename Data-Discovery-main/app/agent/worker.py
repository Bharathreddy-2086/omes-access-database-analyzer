"""Outbound-only Windows agent for local Microsoft Access estate scans."""
from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


APP_DIR = (Path(sys._MEIPASS) if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parents[1])
ROOT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
logger = logging.getLogger("omes.agent")

RECORD_FIELDS = {
    "file_name", "agency", "readable", "error_category", "size_bytes", "modified",
    "modified_date", "created_date", "table_count", "local_table_count",
    "linked_table_count", "query_count", "relationship_count", "migration_issue_count",
    "vba_module_count", "vba_line_count", "vba_summary", "recommendation", "confidence",
    "score", "score_breakdown", "reasons", "tables", "linked_tables", "migration_issues",
    "role", "users_90d", "usage_source", "last_activity", "size_kb", "rows",
    "business_rule_lines", "external_calls", "linked_to", "owner_decision", "final_outcome",
    "review_status", "classification_version", "classified_at",
}
WINDOWS_PATH_PATTERN = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>]+")
UNC_PATH_PATTERN = re.compile(r"\\\\[^\\\s]+\\[^\\\s]+(?:\\[^\s\"'<>]*)?")


class AgentError(RuntimeError):
    """Agent configuration, API, or scan failure without secret-bearing details."""


class AgentHTTPError(AgentError):
    def __init__(self, status_code: int):
        super().__init__(f"OMES agent API returned HTTP {status_code}")
        self.status_code = status_code


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class AgentClient:
    def __init__(self, server_url: str, agent_id: str, token: str):
        parsed = urllib.parse.urlsplit(server_url)
        local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and not local_http:
            raise AgentError("OMES agent server URL must use HTTPS")
        if not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise AgentError("Invalid OMES agent server URL")
        if not agent_id or len(token) < 32 or any(char.isspace() for char in token):
            raise AgentError("Agent ID or token is invalid")
        self.server_url = server_url.rstrip("/")
        self.agent_id = agent_id
        self.token = token
        self._opener = urllib.request.build_opener(NoRedirectHandler())

    def request(self, method: str, route: str, payload: dict, timeout: int = 60) -> dict:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            f"{self.server_url}{route}", data=body,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json", "Accept": "application/json"},
            method=method,
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                result = json.loads(response.read(2_000_001))
        except urllib.error.HTTPError as exc:
            raise AgentHTTPError(exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise AgentError("Could not securely reach the OMES server") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise AgentError("OMES returned an invalid response") from None
        if not isinstance(result, dict):
            raise AgentError("OMES returned an invalid response")
        return result


def load_config(config_path: str | Path) -> dict:
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise AgentError("Could not read agent configuration") from None
    if not isinstance(config, dict):
        raise AgentError("Agent configuration must be a JSON object")
    required = ("server_url", "agent_id", "token", "roots")
    if any(key not in config for key in required):
        raise AgentError("Agent configuration is missing required fields")
    if not isinstance(config["roots"], list) or not 1 <= len(config["roots"]) <= 25:
        raise AgentError("Configure between 1 and 25 local scan roots")
    seen = set()
    roots = []
    for root in config["roots"]:
        if not isinstance(root, dict):
            raise AgentError("Invalid root configuration")
        root_id = root.get("root_id")
        label = root.get("label")
        raw_path = root.get("path")
        if (not isinstance(root_id, str) or not ROOT_ID_PATTERN.fullmatch(root_id)
            or root_id in seen):
            raise AgentError("Root IDs must be unique, short alphanumeric identifiers")
        if not isinstance(label, str) or not label.strip() or len(label) > 120:
            raise AgentError("Each root needs a label of at most 120 characters")
        if not isinstance(raw_path, str) or not raw_path:
            raise AgentError("Each root needs a local or UNC path")
        path = Path(raw_path).expanduser()
        is_junction = getattr(path, "is_junction", lambda: False)
        if path.is_symlink() or is_junction() or not path.is_dir():
            raise AgentError(f"Configured root is not accessible: {root_id}")
        seen.add(root_id)
        roots.append({"root_id": root_id, "label": label.strip(), "path": path})
    return {"server_url": config["server_url"], "agent_id": config["agent_id"],
            "token": config["token"], "roots": roots}


def count_access_files(root: Path) -> int:
    count = 0
    for current, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories
                          if not (Path(current) / name).is_symlink()]
        for filename in filenames:
            path = Path(current) / filename
            if (not path.is_symlink() and path.suffix.lower() in {".mdb", ".accdb"}):
                count += 1
                if count > 5000:
                    return 5001
    return count


def _transport_value(value, depth: int = 0, truncation: dict | None = None):
    if depth > 8:
        raise AgentError("Scanner metadata nesting is too deep")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 2048:
            raise AgentError("Scanner metadata field is too long")
        if WINDOWS_PATH_PATTERN.search(value) or UNC_PATH_PATTERN.search(value):
            return "[local path redacted]"
        return value
    if isinstance(value, list):
        if len(value) > 100:
            if truncation is not None:
                truncation["value"] = True
            value = value[:100]
        return [_transport_value(item, depth + 1, truncation) for item in value]
    if isinstance(value, dict):
        if len(value) > 100:
            raise AgentError("Scanner metadata object is too large")
        safe = {}
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 100:
                raise AgentError("Scanner metadata key is invalid")
            lowered = key.lower()
            if "path" in lowered or lowered in {"read_error", "absolute_path", "linked_db"}:
                continue
            safe[key] = _transport_value(item, depth + 1, truncation)
        return safe
    raise AgentError("Scanner returned an unsupported metadata value")


def _transport_record(record: dict) -> dict:
    relative_path = record.get("path")
    if not isinstance(relative_path, str):
        raise AgentError("Scanner returned a record without a relative path")
    normalized = relative_path.replace("\\", "/")
    parts = normalized.split("/")
    if (normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized)
        or any(part in {"", ".", ".."} for part in parts)):
        raise AgentError("Scanner returned an unsafe path; metadata was not uploaded")
    result = {"path": normalized}
    truncation = {"value": False}
    for key in RECORD_FIELDS:
        if key in record:
            result[key] = _transport_value(record[key], truncation=truncation)
    result["file_name"] = Path(parts[-1]).name
    if truncation["value"]:
        result["metadata_truncated"] = True
    return result


def scan_root(root: Path) -> list[dict]:
    from argparse import Namespace
    from contextlib import redirect_stderr, redirect_stdout

    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    from cli.omes import _cmd_discover

    with tempfile.TemporaryDirectory(prefix="omes-agent-scan-") as temp_dir:
        working = Path(temp_dir)
        output = working / "output"
        output.mkdir()
        args = Namespace(
            estate=[str(root)],
            catalog=str(working / "catalog.db"),
            output_dir=str(output),
            out=str(working / "facts.jsonl"),
            log=None,
            vba=str(APP_DIR / "vba_exports"),
            config=str(APP_DIR / "config" / "classification_config.json"),
            job_id=None,
            workers=2,
            timeout=30.0,
            no_classify=False,
            follow_symlinks=False,
        )
        environment = os.environ.copy()
        environment["OMES_JAVA_DIR"] = str(APP_DIR / "java")
        with open(os.devnull, "w", encoding="utf-8") as sink:
            old_java = os.environ.get("OMES_JAVA_DIR")
            os.environ["OMES_JAVA_DIR"] = environment["OMES_JAVA_DIR"]
            try:
                with redirect_stdout(sink), redirect_stderr(sink):
                    result = _cmd_discover(args)
            finally:
                if old_java is None:
                    os.environ.pop("OMES_JAVA_DIR", None)
                else:
                    os.environ["OMES_JAVA_DIR"] = old_java
        if result != 0:
            raise AgentError("Local Access scan failed")
        inventory_path = output / "inventory.json"
        try:
            records = json.loads(inventory_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise AgentError("Local scanner did not create its metadata output") from None
        if not isinstance(records, list):
            raise AgentError("Local scanner returned invalid metadata")
        safe_records = [_transport_record(record) for record in records if isinstance(record, dict)]
        return sorted(safe_records, key=lambda record: record["path"].casefold())


class AgentWorker:
    def __init__(self, config: dict):
        self.config = config
        self.client = AgentClient(config["server_url"], config["agent_id"], config["token"])
        self.roots = {root["root_id"]: root for root in config["roots"]}
        self._root_counts: list[dict] = []
        self._root_counts_at = 0.0

    def _root_snapshot(self, force: bool = False) -> list[dict]:
        if force or not self._root_counts or time.monotonic() - self._root_counts_at > 300:
            self._root_counts = [
                {"root_id": root_id, "label": root["label"],
                 "database_count": count_access_files(root["path"])}
                for root_id, root in self.roots.items()
            ]
            self._root_counts_at = time.monotonic()
        return self._root_counts

    def _heartbeat(self, stop: threading.Event) -> None:
        while not stop.wait(60):
            try:
                self.client.request("POST", "/api/agent/poll",
                                    {"roots": self._root_snapshot()})
            except AgentError:
                logger.warning("Agent heartbeat failed; retrying")

    def _process_job(self, job: dict) -> None:
        root = self.roots.get(job.get("root_id"))
        if root is None:
            self.client.request("POST", f"/api/agent/jobs/{job['job_id']}/finish",
                                {"status": "failed", "error": "root_not_configured"})
            return

        stop = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(stop,), daemon=True)
        heartbeat.start()
        try:
            try:
                records = scan_root(root["path"])
            except AgentError:
                self.client.request("POST", f"/api/agent/jobs/{job['job_id']}/finish",
                                    {"status": "failed", "error": "local_scan_failed"})
                return
            limit = int(job.get("database_limit", 0))
            if len(records) > limit:
                self.client.request("POST", f"/api/agent/jobs/{job['job_id']}/finish",
                                    {"status": "failed", "error": "root_inventory_changed"})
                return
            if not records:
                self.client.request("POST", f"/api/agent/jobs/{job['job_id']}/finish",
                                    {"status": "failed", "error": "no_access_databases"})
                return
            for batch in _record_batches(records):
                self.client.request(
                    "POST", f"/api/agent/jobs/{job['job_id']}/records",
                    {"records": batch}, timeout=120,
                )
            self.client.request("POST", f"/api/agent/jobs/{job['job_id']}/finish",
                                {"status": "complete"})
        except AgentError:
            logger.warning("Agent scan or upload failed; the server will retry the leased job")
            raise
        finally:
            stop.set()
            heartbeat.join(timeout=2)


    def run_forever(self) -> None:
        delay = 5
        self._root_snapshot(force=True)
        while True:
            try:
                response = self.poll_once()
                delay = int(response.get("poll_after_seconds", 20))
                job = response.get("job")
                if job:
                    self._process_job(job)
            except AgentError as exc:
                if isinstance(exc, AgentHTTPError) and exc.status_code in {401, 403}:
                    logger.error("Agent authorization failed; revoke or re-enroll this agent")
                    return
                logger.warning("Agent cycle failed: %s", exc)
                delay = min(max(delay * 2, 10), 120)
            except Exception:
                logger.error("Unexpected agent failure; retrying without reporting local paths")
                delay = min(max(delay * 2, 10), 120)
            time.sleep(delay)

    def poll_once(self) -> dict:
        return self.client.request(
            "POST", "/api/agent/poll", {"roots": self._root_snapshot()},
        )


def _record_batches(records: list[dict], *, max_records: int = 25,
                    max_bytes: int = 1_500_000):
    batch: list[dict] = []
    for record in records:
        candidate = batch + [record]
        encoded_size = len(json.dumps({"records": candidate}, ensure_ascii=False).encode("utf-8"))
        if encoded_size > max_bytes:
            if not batch:
                raise AgentError("One database metadata record exceeds the upload limit")
            yield batch
            batch = [record]
            if len(json.dumps({"records": batch}, ensure_ascii=False).encode("utf-8")) > max_bytes:
                raise AgentError("One database metadata record exceeds the upload limit")
        else:
            batch = candidate
        if len(batch) >= max_records:
            yield batch
            batch = []
    if batch:
        yield batch


def main() -> None:
    parser = argparse.ArgumentParser(description="OMES Windows Access scan agent")
    parser.add_argument("--config", required=True, help="Path to protected agent JSON config")
    parser.add_argument("--once", action="store_true", help="Poll once and exit; intended for diagnostics")
    args = parser.parse_args()
    log_dir = Path(args.config).expanduser().resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[RotatingFileHandler(log_dir / "agent.log", maxBytes=5_000_000,
                                      backupCount=5, encoding="utf-8")],
    )
    config = load_config(args.config)
    logger.info("Starting OMES scan agent %s", config["agent_id"])
    worker = AgentWorker(config)
    if args.once:
        result = worker.poll_once()
        if result.get("job"):
            worker._process_job(result["job"])
    else:
        worker.run_forever()


if __name__ == "__main__":
    main()