"""FastAPI application for OMES account, discovery, review, and report workflows."""
from __future__ import annotations

import csv
import contextvars
import html
import io
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

APP_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = Path(os.environ.get("OMES_DATA_DIR", APP_DIR / "output")).resolve()
FRONTEND_DIST = Path(os.environ.get("OMES_FRONTEND_DIST", APP_DIR / "frontend" / "dist")).resolve()
ALLOWED_DECISIONS = {"Pending", "Retire", "Move data", "Rebuild", "Replace", "Human review", "Manual review"}
CURRENT_TENANT = contextvars.ContextVar("omes_current_tenant", default="anonymous")
logger = logging.getLogger("omes.api")


class TenantPath:
    def __init__(self, filename: str):
        self.filename = filename

    def _path(self) -> Path:
        return OUTPUT_DIR / "tenants" / CURRENT_TENANT.get() / self.filename

    def __fspath__(self) -> str:
        return os.fspath(self._path())

    def __str__(self) -> str:
        return str(self._path())

    def exists(self) -> bool:
        return self._path().exists()

    def is_file(self) -> bool:
        return self._path().is_file()

    def stat(self):
        return self._path().stat()

    def read_text(self, *args, **kwargs) -> str:
        return self._path().read_text(*args, **kwargs)

    def write_text(self, *args, **kwargs) -> int:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.write_text(*args, **kwargs)


INVENTORY = TenantPath("inventory.json")
REPORT = TenantPath("report.html")
CATALOG = TenantPath("inventory.db")

_DEFAULT_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"

from review.licensing import LicenseError, LicensingStore
from review.report_storage import ReportStore

licensing = LicensingStore()
report_store = ReportStore()


def _scan_worker(stop_event: Event) -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (OSError, ValueError):
                logger.warning("Could not configure a worker stream for UTF-8")
    while not stop_event.is_set():
        try:
            job = licensing.claim_scan()
        except Exception:
            logger.exception("Could not claim a queued scan")
            stop_event.wait(2)
            continue
        if job is None:
            stop_event.wait(1)
            continue
        try:
            _run_discovery_job(job["job_id"], job["estate_roots"],
                               job["worker_count"], job["user_id"])
        except Exception as exc:
            logger.exception("Scan worker failed for job %s", job["job_id"])
            _fail_scan(job, exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _validate_production_config()
    licensing.check_ready()
    report_store.check_ready()
    recovered = licensing.recover_interrupted_scans()
    if recovered:
        logger.warning("Requeued %d interrupted scan(s)", recovered)
    stop_event = Event()
    worker = Thread(target=_scan_worker, args=(stop_event,), name="omes-scan-worker", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop_event.set()
        worker.join(timeout=10)


app = FastAPI(title="OMES Access Estate API", version="3.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=(
        [origin.strip() for origin in os.environ["OMES_CORS_ORIGINS"].split(",") if origin.strip()]
        if os.environ.get("OMES_ENV", "development").lower() == "production"
        and os.environ.get("OMES_CORS_ORIGINS")
        else [] if os.environ.get("OMES_ENV", "development").lower() == "production"
        else os.environ.get("OMES_CORS_ORIGINS", _DEFAULT_ORIGINS).split(",")
    ),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type"],
)


def _validate_production_config() -> None:
    environment = os.environ.get("OMES_ENV", "development").lower()
    if environment not in {"development", "production"}:
        raise RuntimeError("OMES_ENV must be 'development' or 'production'")
    if environment != "production":
        return
    required = ("OMES_DATA_DIR", "OMES_PUBLIC_URL", "OMES_EMAIL_FROM")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f"Missing required production settings: {', '.join(missing)}")
    if not os.environ["OMES_PUBLIC_URL"].startswith("https://"):
        raise RuntimeError("OMES_PUBLIC_URL must use HTTPS in production")
    data_dir = Path(os.environ["OMES_DATA_DIR"]).expanduser()
    if not data_dir.is_absolute() or not data_dir.is_dir() or not os.access(data_dir, os.W_OK):
        raise RuntimeError("OMES_DATA_DIR must be an existing writable absolute path in production")
    cors_origins = [origin.strip() for origin in os.environ.get("OMES_CORS_ORIGINS", "").split(",") if origin.strip()]
    if any(
        origin == "*" or urlsplit(origin).scheme != "https" or not urlsplit(origin).netloc
        or urlsplit(origin).username or urlsplit(origin).password
        or urlsplit(origin).path not in {"", "/"} or urlsplit(origin).query or urlsplit(origin).fragment
        for origin in cors_origins
    ):
        raise RuntimeError("Production CORS origins must be explicit HTTPS origins")
    if not _agent_only_mode():
        roots = _allowed_estate_roots()
        if not roots or any(not root.is_dir() for root in roots):
            raise RuntimeError("Every configured OMES_ALLOWED_ESTATE_ROOTS path must exist and be a directory")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if os.environ.get("OMES_ENV", "development").lower() == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def _secure_cookie(request: Request) -> bool:
    return (os.environ.get("OMES_ENV", "development").lower() == "production"
            or request.url.scheme == "https")


@app.middleware("http")
async def require_account(request: Request, call_next):
    user = licensing.read_session(request.cookies.get("omes_session"))
    request.state.user = user
    tenant_token = CURRENT_TENANT.set(user["user_id"] if user else "anonymous")
    try:
        public = (request.url.path in {"/", "/login", "/api/health", "/api/health/ready"}
              or request.url.path.startswith("/api/auth/")
              or request.url.path.startswith("/api/agent/"))
        if request.method == "OPTIONS" or public or user:
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return Response(
                content=json.dumps({"detail": "Sign in to continue"}),
                status_code=401,
                media_type="application/json",
            )
        return RedirectResponse("/login", status_code=303)
    finally:
        CURRENT_TENANT.reset(tenant_token)


def outcome(record: dict) -> str:
    return record.get("outcome") or record.get("recommendation") or record.get("final_outcome") or "Manual review"


def inventory() -> list[dict]:
    if not INVENTORY.exists():
        return []
    return json.loads(INVENTORY.read_text(encoding="utf-8"))


class Decision(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    path: str
    owner_decision: str
    justification: str = Field(default="", max_length=4000)
    reviewer: str = Field(default="local-reviewer", min_length=1, max_length=200)


class DiscoveryRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    estate_roots: list[str] = Field(default_factory=list, max_length=100)
    estate_root: str | None = Field(default=None, max_length=4096)
    workers: int = Field(default=4, ge=1, le=16)


class Credentials(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class Registration(Credentials):
    password: str = Field(min_length=12, max_length=256)


class EmailVerification(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class AgentEnrollment(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)


class AgentRoot(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    root_id: str = Field(min_length=1, max_length=64,
                         pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    label: str = Field(min_length=1, max_length=120)
    database_count: int = Field(ge=0, le=5001)


class AgentPoll(BaseModel):
    roots: list[AgentRoot] = Field(default_factory=list, max_length=25)


class AgentScanRequest(BaseModel):
    root_id: str = Field(min_length=1, max_length=64,
                         pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class AgentMetadataBatch(BaseModel):
    records: list[dict] = Field(min_length=1, max_length=100)


class AgentJobFinish(BaseModel):
    status: str = Field(pattern=r"^(complete|failed)$")
    error: str | None = Field(default=None, max_length=64,
                              pattern=r"^[A-Za-z0-9_-]{1,64}$")


def _catalog_exists() -> bool:
    return CATALOG.exists()


def _legacy_inventory() -> list[dict]:
    if not INVENTORY.exists():
        return []
    try:
        return json.loads(INVENTORY.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def _allowed_estate_roots() -> list[Path]:
    configured = os.environ.get("OMES_ALLOWED_ESTATE_ROOTS")
    if not configured and os.environ.get("OMES_ENV", "development").lower() == "production":
        raise RuntimeError("OMES_ALLOWED_ESTATE_ROOTS is required in production")
    values = configured.split(os.pathsep) if configured else [str(APP_DIR / "sample_estate")]
    return [Path(value).expanduser().resolve() for value in values if value.strip()]


def _agent_only_mode() -> bool:
    return os.environ.get("OMES_AGENT_ONLY", "false").strip().lower() in {"1", "true", "yes"}


def _tenant_output_dir(user_id: str) -> Path:
    return OUTPUT_DIR / "tenants" / user_id


def _count_access_databases(roots: list[Path]) -> int:
    count = 0
    for root in roots:
        for current, directories, filenames in os.walk(root, followlinks=False):
            directories[:] = [name for name in directories
                              if not (Path(current) / name).is_symlink()]
            count += sum(
                not (Path(current) / name).is_symlink()
                and Path(name).suffix.lower() in {".mdb", ".accdb"}
                for name in filenames
            )
    return count


def _run_discovery_job(job_id: str, estate_roots: list[str], workers: int, user_id: str) -> None:
    from catalog import catalog
    from argparse import Namespace
    from cli.omes import _cmd_discover

    tenant_token = CURRENT_TENANT.set(user_id)
    output_dir = _tenant_output_dir(user_id)
    succeeded = False
    try:
        result_code = _cmd_discover(Namespace(
            estate=estate_roots,
            catalog=str(CATALOG),
            output_dir=str(output_dir),
            out=str(output_dir / "facts.jsonl"),
            log=None,
            vba="vba_exports",
            config="config/classification_config.json",
            job_id=job_id,
            workers=workers,
            timeout=30.0,
            no_classify=False,
            follow_symlinks=False,
        ))
        failure = f"Discovery command exited with code {result_code}" if result_code else None
        succeeded = result_code == 0
    except Exception as exc:
        failure = str(exc)[:2000]
    try:
        conn = catalog.connect(CATALOG)
        try:
            if failure:
                catalog.update_job(conn, job_id, status="failed", error_message=failure)
            scanned_count = conn.execute(
                "SELECT COUNT(*) FROM database_file WHERE job_id=?", (job_id,)
            ).fetchone()[0]
        finally:
            conn.close()
        licensing.finish_reservation(job_id, scanned_count)
        if succeeded:
            try:
                report_store.save_job(user_id, job_id, output_dir)
            except Exception as exc:
                logger.exception("Could not store reports for job %s", job_id)
                conn = catalog.connect(CATALOG)
                failure = f"Report storage failed: {str(exc)[:1500]}"
                try:
                    catalog.update_job(conn, job_id, status="failed",
                                       error_message=failure)
                finally:
                    conn.close()
        licensing.finish_scan(job_id, error_message=failure)
    finally:
        CURRENT_TENANT.reset(tenant_token)


def _fail_scan(job: dict, error: Exception) -> None:
    tenant_token = CURRENT_TENANT.set(job["user_id"])
    try:
        from catalog import catalog

        conn = catalog.connect(CATALOG)
        try:
            scanned_count = conn.execute(
                "SELECT COUNT(*) FROM database_file WHERE job_id=?", (job["job_id"],)
            ).fetchone()[0]
            catalog.update_job(conn, job["job_id"], status="failed",
                               error_message=f"Discovery worker failed: {str(error)[:1500]}")
        finally:
            conn.close()
        licensing.finish_reservation(job["job_id"], scanned_count)
        licensing.finish_scan(job["job_id"], error_message=str(error)[:1500])
    except Exception:
        logger.exception("Could not persist failure state for scan %s", job["job_id"])
    finally:
        CURRENT_TENANT.reset(tenant_token)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/health/ready")
def readiness():
    try:
        _validate_production_config()
        licensing.check_ready()
        report_store.check_ready()
    except Exception as exc:
        logger.exception("OMES readiness check failed")
        raise HTTPException(503, "Service dependencies are not ready") from exc
    return {"status": "ready"}


def _set_session(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        "omes_session", token, max_age=60 * 60 * 24 * 30, httponly=True,
        secure=_secure_cookie(request), samesite="strict", path="/",
    )


def _send_verification_email(email: str, token: str) -> None:
    import boto3

    verification_url = f"{os.environ['OMES_PUBLIC_URL'].rstrip('/')}/login#verify={token}"
    client = boto3.client("ses", region_name=os.environ.get("AWS_REGION"))
    client.send_email(
        Source=os.environ["OMES_EMAIL_FROM"],
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": "Verify your OMES email", "Charset": "UTF-8"},
            "Body": {"Text": {"Data": (
                "Verify your email address to activate your OMES account. "
                f"This link expires in one hour:\n\n{verification_url}"
            ), "Charset": "UTF-8"}},
        },
    )


def _enforce_auth_rate_limit(request: Request, email: str, action: str) -> None:
    source_ip = request.client.host if request.client else "unknown"
    limits = ((f"{action}-ip", source_ip, 30, 900),
              (f"{action}-email", email, 8, 900))
    retry_after = max(licensing.consume_auth_rate_limit(*limit) for limit in limits)
    if retry_after:
        raise HTTPException(429, "Too many attempts. Try again later.",
                            headers={"Retry-After": str(retry_after)})


def _agent_identity(request: Request) -> dict:
    authorization = request.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Agent bearer token required",
                            headers={"WWW-Authenticate": "Bearer"})
    if os.environ.get("OMES_ENV", "development").lower() == "production" \
        and request.url.scheme != "https":
        raise HTTPException(400, "Agent requests require HTTPS")
    agent = licensing.authenticate_agent(token.strip())
    if agent is None:
        raise HTTPException(401, "Agent token is invalid or revoked",
                            headers={"WWW-Authenticate": "Bearer"})
    return agent


def _agent_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("Invalid relative database path")
    normalized = value.replace("\\", "/")
    if (normalized.startswith("/") or normalized.startswith("//")
        or re.match(r"^[A-Za-z]:", normalized)
        or any(ord(char) < 32 for char in normalized)):
        raise ValueError("Agent may submit relative paths only")
    components = normalized.split("/")
    if any(component in {"", ".", ".."} for component in components):
        raise ValueError("Invalid relative database path")
    if Path(components[-1]).suffix.lower() not in {".mdb", ".accdb"}:
        raise ValueError("Only Access database metadata is accepted")
    return "/".join(components)


_AGENT_METADATA_FIELDS = {
    "file_name", "agency", "readable", "error_category", "size_bytes", "modified",
    "modified_date", "created_date", "table_count", "local_table_count",
    "linked_table_count", "query_count", "relationship_count", "migration_issue_count",
    "vba_module_count", "vba_line_count", "vba_summary", "recommendation", "confidence",
    "score", "score_breakdown", "reasons", "tables", "linked_tables", "migration_issues",
    "role", "users_90d", "usage_source", "last_activity", "size_kb", "rows",
    "business_rule_lines", "external_calls", "linked_to", "owner_decision", "final_outcome",
    "review_status", "classification_version", "classified_at", "metadata_truncated",
}


def _bounded_agent_value(value, depth: int = 0):
    if depth > 8:
        raise ValueError("Agent metadata nesting is too deep")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 2048:
            raise ValueError("Agent metadata field is too long")
        if re.search(r"[A-Za-z]:[\\/]|\\\\[^\\\s]+\\[^\\\s]+", value):
            return "[local path redacted]"
        return value
    if isinstance(value, list):
        return [_bounded_agent_value(item, depth + 1) for item in value[:100]]
    if isinstance(value, dict):
        if len(value) > 100:
            raise ValueError("Agent metadata object is too large")
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 100:
                raise ValueError("Invalid agent metadata key")
            lowered = key.lower()
            if "path" in lowered or lowered in {"read_error", "absolute_path", "linked_db"}:
                continue
            result[key] = _bounded_agent_value(item, depth + 1)
        return result
    raise ValueError("Unsupported agent metadata value")


def _sanitize_agent_record(record: dict) -> dict:
    safe_path = _agent_relative_path(record.get("path"))
    result = {"path": safe_path}
    for key in _AGENT_METADATA_FIELDS:
        if key in record:
            result[key] = _bounded_agent_value(record[key])
    result["file_name"] = Path(safe_path).name
    return result


def _write_agent_reports(output_dir: Path, records: list[dict]) -> None:
    (output_dir / "inventory.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    columns = ("path", "file_name", "agency", "readable", "error_category",
               "size_bytes", "table_count", "query_count", "recommendation", "confidence")
    with (output_dir / "inventory.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    rows = "".join(
        "<tr>" + "".join(
            f"<td>{html.escape(str(record.get(column, '')))}</td>" for column in columns
        ) + "</tr>"
        for record in records
    )
    headings = "".join(f"<th>{html.escape(column.replace('_', ' ').title())}</th>" for column in columns)
    report = (
        "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><title>OMES Agent Scan</title>"
        "<style>body{font:14px sans-serif;margin:2rem;color:#1d2b2b}table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #d7dfd8;padding:.5rem;text-align:left}th{background:#f2f4ef}</style>"
        f"<h1>Access database scan</h1><p>{len(records)} database record(s)</p>"
        f"<table><thead><tr>{headings}</tr></thead><tbody>{rows}</tbody></table></html>"
    )
    (output_dir / "report.html").write_text(report, encoding="utf-8")


@app.post("/api/auth/register", status_code=201)
def register(payload: Registration, request: Request, response: Response):
    _enforce_auth_rate_limit(request, payload.email, "register")
    device_cookie = request.cookies.get("omes_device") or secrets.token_urlsafe(32)
    production = os.environ.get("OMES_ENV", "development").lower() == "production"
    try:
        user = licensing.register(payload.email, payload.password, device_cookie,
                                  email_verified=not production)
    except LicenseError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.set_cookie("omes_device", device_cookie, max_age=60 * 60 * 24 * 365,
                        httponly=True, secure=_secure_cookie(request),
                        samesite="strict", path="/")
    if production:
        token = licensing.create_email_verification(user["user_id"])
        email_sent = True
        try:
            _send_verification_email(user["email"], token)
        except Exception:
            logger.exception("Could not send verification email for account %s", user["user_id"])
            email_sent = False
        return {"email": user["email"], "verification_required": True,
                "verification_email_sent": email_sent}
    _set_session(response, licensing.create_session(user), request)
    return {"email": user["email"], "trial": licensing.trial_status(user["user_id"]),
            "verification_required": False}


@app.post("/api/auth/verify-email")
def verify_email(payload: EmailVerification, request: Request, response: Response):
    user = licensing.verify_email(payload.token)
    if user is None:
        raise HTTPException(400, "Verification link is invalid or expired")
    _set_session(response, licensing.create_session(user), request)
    return {"email": user["email"], "trial": licensing.trial_status(user["user_id"])}


@app.post("/api/auth/resend-verification")
def resend_verification(payload: Credentials, request: Request):
    _enforce_auth_rate_limit(request, payload.email, "verify")
    user = licensing.authenticate(payload.email, payload.password)
    if user and not user.get("email_verified") and os.environ.get(
        "OMES_ENV", "development"
    ).lower() == "production":
        token = licensing.create_email_verification(user["user_id"])
        try:
            _send_verification_email(user["email"], token)
        except Exception:
            logger.exception("Could not resend verification email for account %s", user["user_id"])
            raise HTTPException(503, "Could not send verification email. Try again later.")
    return {"message": "If the account needs verification, a verification email will be sent."}


@app.post("/api/auth/login")
def login(payload: Credentials, request: Request, response: Response):
    _enforce_auth_rate_limit(request, payload.email, "login")
    user = licensing.authenticate(payload.email, payload.password)
    if user is None:
        raise HTTPException(401, "Email or password is incorrect")
    if user.get("access_revoked"):
        raise HTTPException(403, "Account access has been revoked")
    if not user.get("email_verified", True):
        raise HTTPException(403, "Verify your email before signing in")
    _set_session(response, licensing.create_session(user), request)
    return {"email": user["email"], "trial": licensing.trial_status(user["user_id"])}


@app.get("/api/auth/me")
def auth_me(request: Request):
    user = request.state.user
    if user is None:
        raise HTTPException(401, "Sign in to continue")
    return licensing.trial_status(user["user_id"])


@app.post("/api/auth/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    if request.state.user is not None:
        licensing.revoke_sessions(request.state.user["user_id"])
    response.delete_cookie("omes_session", path="/", httponly=True, samesite="strict")


@app.post("/api/agents", status_code=201)
def enroll_agent(payload: AgentEnrollment, request: Request, response: Response):
    user = request.state.user
    try:
        enrollment = licensing.create_agent(user["user_id"], payload.name)
    except LicenseError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    enrollment["server_url"] = os.environ.get("OMES_PUBLIC_URL", str(request.base_url).rstrip("/"))
    return enrollment


@app.get("/api/agents")
def agents(request: Request):
    return {"items": licensing.list_agents(request.state.user["user_id"])}


@app.post("/api/agents/{agent_id}/revoke", status_code=204)
def revoke_agent(agent_id: str, request: Request) -> None:
    if not licensing.revoke_agent(request.state.user["user_id"], agent_id):
        raise HTTPException(404, "Agent not found")


@app.post("/api/agents/{agent_id}/jobs", status_code=202)
def create_agent_scan(agent_id: str, payload: AgentScanRequest, request: Request):
    user_id = request.state.user["user_id"]
    agent = next((item for item in licensing.list_agents(user_id)
                  if item["agent_id"] == agent_id and item["status"] == "active"), None)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    root = next((item for item in agent["roots"] if item["root_id"] == payload.root_id), None)
    if root is None:
        raise HTTPException(422, "Scan root is not configured on this agent")
    job_id = str(uuid.uuid4())
    database_count = root["database_count"]
    try:
        licensing.reserve_trial(user_id, job_id, database_count)
        job = licensing.create_agent_job(
            user_id, agent_id, job_id, payload.root_id, database_count,
        )
    except LicenseError as exc:
        licensing.finish_reservation(job_id, 0)
        raise HTTPException(402, str(exc)) from exc
    return job


@app.get("/api/agent-jobs")
def agent_jobs(request: Request):
    user_id = request.state.user["user_id"]
    report_jobs = {item["job_id"]: item for item in report_store.list_jobs(user_id)}
    items = licensing.list_agent_jobs(user_id)
    for item in items:
        item["files"] = report_jobs.get(item["job_id"], {}).get("files", [])
    return {"items": items}


@app.post("/api/agent/poll")
def agent_poll(payload: AgentPoll, request: Request):
    agent = _agent_identity(request)
    roots = [root.model_dump() for root in payload.roots]
    try:
        licensing.update_agent_heartbeat(agent["agent_id"], roots)
        job = licensing.claim_agent_job(agent["agent_id"])
    except LicenseError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"agent_id": agent["agent_id"], "job": job,
            "poll_after_seconds": 20}


@app.post("/api/agent/jobs/{job_id}/records")
async def agent_upload_records(job_id: str, request: Request):
    agent = _agent_identity(request)
    content_length = request.headers.get("content-length", "")
    if not content_length.isdigit():
        raise HTTPException(411, "Content-Length is required")
    if int(content_length) > 2_000_000:
        raise HTTPException(413, "Agent metadata batch is too large")
    body = await request.body()
    if len(body) > 2_000_000:
        raise HTTPException(413, "Agent metadata batch is too large")
    try:
        payload = AgentMetadataBatch.model_validate_json(body)
        records = [_sanitize_agent_record(record) for record in payload.records]
    except ValueError as exc:
        raise HTTPException(422, "Invalid or unsafe agent metadata") from exc
    if len(json.dumps(records, ensure_ascii=False).encode("utf-8")) > 1_800_000:
        raise HTTPException(413, "Sanitized metadata batch is too large")
    try:
        accepted = licensing.store_agent_records(agent["agent_id"], job_id, records)
    except LicenseError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"accepted_count": accepted}


@app.post("/api/agent/jobs/{job_id}/finish")
def agent_finish_job(job_id: str, payload: AgentJobFinish, request: Request):
    agent = _agent_identity(request)
    if payload.status == "failed":
        error = payload.error or "agent_scan_failed"
        try:
            result = licensing.finish_agent_job(agent["agent_id"], job_id, error)
        except LicenseError as exc:
            raise HTTPException(409, str(exc)) from exc
        licensing.finish_reservation(job_id, result["accepted_count"])
        return {"job_id": job_id, "status": result["status"]}

    records = licensing.get_agent_records(agent["agent_id"], job_id)
    if not records:
        raise HTTPException(422, "Agent submitted no database metadata")
    context = licensing.get_agent_job_context(agent["agent_id"], job_id)
    if context is None:
        raise HTTPException(404, "Agent job not found")
    with tempfile.TemporaryDirectory(prefix="omes-agent-report-") as temp_dir:
        _write_agent_reports(Path(temp_dir), records)
        try:
            report_store.save_job(context["user_id"], job_id, Path(temp_dir))
        except Exception as exc:
            logger.exception("Could not store agent reports for job %s", job_id)
            raise HTTPException(503, "Could not store scan reports") from exc
    try:
        result = licensing.finish_agent_job(agent["agent_id"], job_id)
    except LicenseError as exc:
        raise HTTPException(409, str(exc)) from exc
    licensing.finish_reservation(job_id, result["accepted_count"])
    return {"job_id": job_id, "status": result["status"],
            "databases_scanned": result["accepted_count"]}


@app.get("/api/version")
def report_version():
    if _catalog_exists():
        stat = CATALOG.stat()
        return {"version": f"{stat.st_mtime_ns}:{stat.st_size}"}
    try:
        stat = INVENTORY.stat()
    except FileNotFoundError:
        return {"version": "missing"}
    return {"version": f"{stat.st_mtime_ns}:{stat.st_size}"}


@app.get("/api/databases")
def databases(
    agency: str | None = None,
    outcome_filter: str | None = Query(default=None, alias="outcome"),
    review_status: str | None = None,
    job_id: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
):
    from review import repository

    if _catalog_exists():
        return repository.list_databases(
            CATALOG, agency=agency, outcome=outcome_filter, review_status=review_status, job_id=job_id,
            search=search, page=page, page_size=page_size,
        )
    rows = _legacy_inventory()
    if agency:
        rows = [r for r in rows if r.get("agency", "").lower() == agency.lower()]
    if outcome_filter:
        rows = [r for r in rows if outcome(r).lower() == outcome_filter.lower()]
    if review_status:
        rows = [r for r in rows if r.get("review_status", "pending").lower() == review_status.lower()]
    if search:
        needle = search.lower()
        rows = [r for r in rows if needle in str(r).lower()]
    start = (page - 1) * page_size
    return {"total": len(rows), "page": page, "page_size": page_size, "items": rows[start:start + page_size]}


@app.get("/api/summary")
def summary():
    from review import repository

    if _catalog_exists():
        return repository.summary(CATALOG)
    rows = _legacy_inventory()
    return {"total": len(rows), "reviewed": sum(r.get("owner_decision", "Pending") != "Pending" for r in rows),
            "pending": sum(r.get("owner_decision", "Pending") == "Pending" for r in rows),
            "agencies": sorted({r.get("agency", "unknown") for r in rows}), "outcomes": []}


@app.get("/api/databases/detail")
def database_detail(path: str = Query(min_length=1, max_length=4096)):
    from review import repository

    if _catalog_exists():
        record = repository.get_database(path, CATALOG)
    else:
        record = next((r for r in _legacy_inventory() if r.get("path") == path), None)
    if record is None:
        raise HTTPException(404, "Database not found")
    return record


@app.post("/api/decisions")
def decide(decision: Decision):
    if decision.owner_decision not in ALLOWED_DECISIONS:
        raise HTTPException(422, "Unknown owner decision")
    from review import repository

    if _catalog_exists():
        updated = repository.save_decision(
            decision.path, decision.owner_decision, decision.justification, decision.reviewer, CATALOG
        )
        if updated is None:
            raise HTTPException(404, "Database or current classification not found")
        return updated

    rows = _legacy_inventory()
    found = next((r for r in rows if r.get("path") == decision.path), None)
    if found is None:
        raise HTTPException(404, "Database not found")
    found.update(owner_decision=decision.owner_decision, owner_justification=decision.justification,
                 reviewer=decision.reviewer, review_timestamp=datetime.now(timezone.utc).isoformat(),
                 final_outcome=decision.owner_decision if decision.owner_decision != "Pending"
                 else found.get("recommendation", found.get("outcome")),
                 review_status="pending" if decision.owner_decision == "Pending" else "decided")
    INVENTORY.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    _write_report(rows)
    return found


def _write_report(rows: list[dict]) -> None:
    from discovery.report import write_report
    write_report(rows, Path(REPORT), datetime.now(timezone.utc))


@app.get("/api/decisions/export")
def export_decisions():
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["path", "recommended", "owner_decision", "justification", "reviewer", "review_timestamp"])
    if _catalog_exists():
        from review import repository

        first_page = repository.list_databases(CATALOG, page=1, page_size=500)
        rows = list(first_page["items"])
        for page_number in range(2, (first_page["total"] + 499) // 500 + 1):
            rows.extend(repository.list_databases(CATALOG, page=page_number, page_size=500)["items"])
    else:
        rows = _legacy_inventory()
    for r in rows:
        writer.writerow([r.get("path"), outcome(r), r.get("owner_decision", "Pending"),
                         r.get("owner_justification", ""), r.get("reviewer", ""),
                         r.get("review_timestamp", "")])
    stream.seek(0)
    return StreamingResponse(iter([stream.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=owner_decisions.csv"})


@app.get("/api/jobs")
def jobs(page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=200)):
    if not _catalog_exists():
        return {"total": 0, "items": []}
    from catalog import catalog

    conn = catalog.connect(CATALOG)
    try:
        total = conn.execute("SELECT COUNT(*) FROM discovery_job").fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM discovery_job ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (page_size, (page - 1) * page_size),
        ).fetchall()
        items = []
        for row in rows:
            item = catalog.job_status(conn, row["job_id"])
            item["files"] = [dict(file_row) for file_row in item["files"]]
            items.append(item)
        return {"total": total, "items": items}
    finally:
        conn.close()


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: str):
    if not _catalog_exists():
        raise HTTPException(404, "Job not found")
    from catalog import catalog

    conn = catalog.connect(CATALOG)
    try:
        status = catalog.job_status(conn, job_id)
        if status is None:
            raise HTTPException(404, "Job not found")
        status["files"] = [dict(row) for row in status["files"]]
        return status
    finally:
        conn.close()


@app.post("/api/jobs/discovery", status_code=202)
def start_discovery(request: DiscoveryRequest, http_request: Request):
    from catalog import catalog

    if _agent_only_mode() and os.environ.get("OMES_ENV", "development").lower() == "production":
        raise HTTPException(403, "Direct EC2 scans are disabled; use a registered customer agent")

    requested_roots = request.estate_roots or ([request.estate_root] if request.estate_root else [])
    if not requested_roots:
        raise HTTPException(422, "At least one estate root is required")
    estate_roots = []
    allowed_roots = _allowed_estate_roots()
    for raw_root in requested_roots:
        requested_root = Path(raw_root).expanduser()
        if not requested_root.is_absolute():
            requested_root = APP_DIR / requested_root
        estate_root = requested_root.resolve()
        if not estate_root.is_dir():
            raise HTTPException(422, f"Estate root must be an existing directory: {raw_root}")
        if (os.environ.get("OMES_ENV", "development").lower() == "production"
            and not any(estate_root == allowed or allowed in estate_root.parents for allowed in allowed_roots)):
            raise HTTPException(403, f"Estate root is outside the configured allowlist: {raw_root}")
        estate_roots.append(estate_root)
    if len(set(estate_roots)) != len(estate_roots) or any(
        left in right.parents or right in left.parents
        for index, left in enumerate(estate_roots) for right in estate_roots[index + 1:]
    ):
        raise HTTPException(422, "Estate roots must be distinct and non-overlapping")

    database_count = _count_access_databases(estate_roots)
    if database_count < 1:
        raise HTTPException(422, "No Access databases were found in the selected folders")

    conn = catalog.connect(CATALOG)
    try:
        job_id = catalog.create_job(
            conn, "; ".join(str(root) for root in estate_roots), worker_count=request.workers
        )
    finally:
        conn.close()
    user = http_request.state.user
    try:
        licensing.reserve_trial(user["user_id"], job_id, database_count)
    except LicenseError as exc:
        conn = catalog.connect(CATALOG)
        try:
            catalog.update_job(conn, job_id, status="failed", error_message=str(exc))
        finally:
            conn.close()
        raise HTTPException(402, str(exc)) from exc
    root_strings = [str(root) for root in estate_roots]
    try:
        licensing.enqueue_scan(job_id, user["user_id"], root_strings, request.workers)
    except Exception as exc:
        licensing.finish_reservation(job_id, 0)
        conn = catalog.connect(CATALOG)
        try:
            catalog.update_job(conn, job_id, status="failed", error_message="Could not queue scan")
        finally:
            conn.close()
        logger.exception("Could not queue scan %s", job_id)
        raise HTTPException(503, "Could not queue scan") from exc
    return {"job_id": job_id, "status": "queued", "estate_roots": root_strings}


@app.get("/")
def root(request: Request):
    if request.state.user is None:
        page = FileResponse(Path(__file__).with_name("login.html"))
        if not request.cookies.get("omes_device"):
            page.set_cookie("omes_device", secrets.token_urlsafe(32), max_age=60 * 60 * 24 * 365,
                            httponly=True, secure=_secure_cookie(request),
                            samesite="strict", path="/")
        return page
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    return {"service": "OMES Access Estate API", "version": "3.0.0", "docs": "/docs"}


@app.get("/login")
def login_page(request: Request):
    if request.state.user is not None:
        return RedirectResponse("/portal", status_code=303)
    return FileResponse(Path(__file__).with_name("login.html"))


@app.get("/portal")
def portal_page():
    return FileResponse(Path(__file__).with_name("portal.html"))


@app.get("/report.html")
def report_page():
    jobs = report_store.list_jobs(CURRENT_TENANT.get())
    report_job = next((job for job in jobs if "report.html" in job["files"]), None)
    if report_job is None:
        raise HTTPException(404, "Report not found")
    content = report_store.read(CURRENT_TENANT.get(), report_job["job_id"], "report.html")
    if content is None:
        raise HTTPException(404, "Report not found")
    return Response(content=content, media_type="text/html")


@app.get("/api/reports")
def reports(request: Request):
    user = request.state.user
    return {"items": report_store.list_jobs(user["user_id"])}


@app.get("/api/reports/{job_id}/{filename}")
def download_report(job_id: str, filename: str, request: Request):
    user = request.state.user
    try:
        content = report_store.read(user["user_id"], job_id, filename)
    except ValueError as exc:
        raise HTTPException(404, "Report not found") from exc
    if content is None:
        raise HTTPException(404, "Report not found")
    media_type = "text/html" if filename == "report.html" else (
        "application/json" if filename.endswith(".json") else "text/csv"
    )
    return Response(content=content, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


if FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
