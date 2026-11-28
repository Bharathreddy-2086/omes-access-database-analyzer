"""Local development licensing store; production secrets must remain server-side."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


TRIAL_HOURS = 24
TRIAL_DATABASE_LIMIT = 2
SESSION_MAX_AGE = 60 * 60 * 24 * 30
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
AGENT_MAX_PER_ACCOUNT = 10
AGENT_ROOT_LIMIT = 25
AGENT_JOB_MAX_FILES = 5000
AGENT_JOB_MAX_METADATA_BYTES = 25_000_000
AGENT_JOB_LEASE_SECONDS = 300
AGENT_JOB_MAX_ATTEMPTS = 5


class LicenseError(ValueError):
    """An account or trial operation was rejected."""


class LicensingStore:
    def __init__(self, database_path: str | Path | None = None):
        data_dir = Path(os.environ.get(
            "OMES_DATA_DIR", Path(__file__).resolve().parents[1] / "output"
        ))
        default_path = data_dir / "licensing.db"
        self.database_path = Path(database_path or os.environ.get("OMES_LICENSE_DB", default_path))
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.secret = self._load_secret()
        self._initialize()

    def _load_secret(self) -> bytes:
        configured = os.environ.get("OMES_SESSION_SECRET")
        production = os.environ.get("OMES_ENV", "development").lower() == "production"
        if configured:
            if len(configured) < 32:
                raise RuntimeError("OMES_SESSION_SECRET must contain at least 32 characters")
            return configured.encode("utf-8")
        if production:
            raise RuntimeError("OMES_SESSION_SECRET is required when OMES_ENV=production")

        secret_path = self.database_path.with_suffix(self.database_path.suffix + ".key")
        if secret_path.exists():
            return secret_path.read_bytes()
        secret = secrets.token_bytes(48)
        descriptor = os.open(secret_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(secret)
        return secret

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    @contextlib.contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS account (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    trial_started_at TEXT NOT NULL,
                    trial_databases_used INTEGER NOT NULL DEFAULT 0,
                    session_version INTEGER NOT NULL DEFAULT 1,
                    device_fingerprint TEXT NOT NULL UNIQUE,
                    plan TEXT NOT NULL DEFAULT 'trial',
                    plan_expires_at TEXT,
                    email_verified INTEGER NOT NULL DEFAULT 0,
                    access_revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS trial_reservation (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    database_count INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'reserved',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trial_reservation_user
                    ON trial_reservation(user_id, status);
                CREATE TABLE IF NOT EXISTS scan_queue (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    estate_roots TEXT NOT NULL,
                    worker_count INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scan_queue_status
                    ON scan_queue(status, created_at);
                CREATE TABLE IF NOT EXISTS auth_rate_limit (
                    bucket_key TEXT PRIMARY KEY,
                    window_started INTEGER NOT NULL,
                    attempts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS email_verification (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    expires_at INTEGER NOT NULL,
                    consumed_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS entitlement_audit (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    action TEXT NOT NULL CHECK(action IN ('grant', 'revoke')),
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    expires_at TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schema_migration (
                    migration_id TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scan_agent (
                    agent_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'revoked')),
                    roots_json TEXT NOT NULL DEFAULT '[]',
                    last_seen_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_scan_agent_user_status
                    ON scan_agent(user_id, status);
                CREATE TABLE IF NOT EXISTS agent_scan_job (
                    job_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES account(user_id),
                    agent_id TEXT NOT NULL REFERENCES scan_agent(agent_id),
                    root_id TEXT NOT NULL,
                    root_label TEXT NOT NULL,
                    database_limit INTEGER NOT NULL,
                    accepted_count INTEGER NOT NULL DEFAULT 0,
                    accepted_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK(status IN ('queued', 'running', 'complete', 'failed', 'cancelled')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    lease_expires_at TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_scan_job_queue
                    ON agent_scan_job(agent_id, status, created_at);
                CREATE TABLE IF NOT EXISTS agent_scan_record (
                    job_id TEXT NOT NULL REFERENCES agent_scan_job(job_id),
                    relative_path TEXT NOT NULL,
                    record_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(job_id, relative_path)
                );
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(account)")}
            for name, definition in (
                ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
                ("plan_expires_at", "TEXT"),
                ("access_revoked", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE account ADD COLUMN {name} {definition}")
            job_columns = {row[1] for row in connection.execute("PRAGMA table_info(agent_scan_job)")}
            if "accepted_bytes" not in job_columns:
                connection.execute(
                    "ALTER TABLE agent_scan_job ADD COLUMN accepted_bytes INTEGER NOT NULL DEFAULT 0"
                )
            if os.environ.get("OMES_ENV", "development").lower() == "production":
                migration_id = "production_reverify_existing_accounts_v1"
                applied = connection.execute(
                    "SELECT 1 FROM schema_migration WHERE migration_id=?", (migration_id,),
                ).fetchone()
                if applied is None:
                    connection.execute("UPDATE account SET email_verified=0")
                    connection.execute(
                        "INSERT INTO schema_migration(migration_id,applied_at) VALUES(?,?)",
                        (migration_id, datetime.now(timezone.utc).isoformat()),
                    )

    def check_ready(self) -> None:
        with self._connection() as connection:
            connection.execute("SELECT 1").fetchone()

    def consume_auth_rate_limit(self, scope: str, identity: str,
                                limit: int, window_seconds: int) -> int:
        now = int(time.time())
        material = f"{scope}\0{identity.strip().casefold()}".encode("utf-8")
        bucket_key = hmac.new(self.secret, material, hashlib.sha256).hexdigest()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT window_started,attempts FROM auth_rate_limit WHERE bucket_key=?",
                (bucket_key,),
            ).fetchone()
            if row and now - row["window_started"] < window_seconds:
                if row["attempts"] >= limit:
                    return max(1, window_seconds - (now - row["window_started"]))
                connection.execute(
                    "UPDATE auth_rate_limit SET attempts=attempts+1 WHERE bucket_key=?",
                    (bucket_key,),
                )
            else:
                connection.execute(
                    "INSERT INTO auth_rate_limit(bucket_key,window_started,attempts) VALUES(?,?,1) "
                    "ON CONFLICT(bucket_key) DO UPDATE SET window_started=excluded.window_started,attempts=1",
                    (bucket_key, now),
                )
            connection.execute(
                "DELETE FROM auth_rate_limit WHERE window_started<?", (now - 86400,)
            )
        return 0

    def device_fingerprint(self, device_cookie: str) -> str:
        return hmac.new(self.secret, device_cookie.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _password_hash(password: str, salt: bytes) -> bytes:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)

    def register(self, email: str, password: str, device_cookie: str,
                 email_verified: bool = True) -> dict:
        normalized_email = email.strip().lower()
        if not EMAIL_PATTERN.fullmatch(normalized_email):
            raise LicenseError("Enter a valid email address")
        if len(password) < 12:
            raise LicenseError("Password must be at least 12 characters")
        fingerprint = self.device_fingerprint(device_cookie)
        user_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        salt = secrets.token_bytes(16)
        password_hash = self._password_hash(password, salt)
        try:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO account(user_id,email,password_salt,password_hash,created_at,"
                    "trial_started_at,device_fingerprint,email_verified) VALUES(?,?,?,?,?,?,?,?)",
                    (user_id, normalized_email, salt, password_hash,
                     now.isoformat(), now.isoformat(), fingerprint, int(email_verified)),
                )
        except sqlite3.IntegrityError as exc:
            raise LicenseError("An account or free trial already exists for this email or device") from exc
        return {"user_id": user_id, "email": normalized_email, "session_version": 1}

    def authenticate(self, email: str, password: str) -> dict | None:
        normalized_email = email.strip().lower()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id,email,password_salt,password_hash,session_version,email_verified,"
                "access_revoked,plan,plan_expires_at "
                "FROM account WHERE email=?", (normalized_email,),
            ).fetchone()
        salt = row["password_salt"] if row else bytes(16)
        expected = row["password_hash"] if row else bytes(64)
        actual = self._password_hash(password, salt)
        if row is None or not hmac.compare_digest(actual, expected):
            return None
        plan_expiry = datetime.fromisoformat(row["plan_expires_at"]) if row["plan_expires_at"] else None
        access_revoked = bool(row["access_revoked"]) or (
            row["plan"] == "paid" and plan_expiry is not None
            and datetime.now(timezone.utc) >= plan_expiry
        )
        return {"user_id": row["user_id"], "email": row["email"],
                "session_version": row["session_version"],
                "email_verified": bool(row["email_verified"]),
                "access_revoked": access_revoked}

    def create_email_verification(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        now = int(time.time())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE email_verification SET consumed_at=? WHERE user_id=? AND consumed_at IS NULL",
                (now, user_id),
            )
            connection.execute(
                "INSERT INTO email_verification(token_hash,user_id,expires_at) VALUES(?,?,?)",
                (token_hash, user_id, now + 60 * 60),
            )
        return token

    def verify_email(self, token: str) -> dict | None:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = int(time.time())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT user_id FROM email_verification WHERE token_hash=? "
                "AND consumed_at IS NULL AND expires_at>=?", (token_hash, now),
            ).fetchone()
            if row is None:
                return None
            connection.execute("UPDATE account SET email_verified=1 WHERE user_id=?", (row["user_id"],))
            connection.execute(
                "UPDATE email_verification SET consumed_at=? WHERE token_hash=?",
                (now, token_hash),
            )
            account = connection.execute(
                "SELECT user_id,email,session_version,email_verified FROM account WHERE user_id=?",
                (row["user_id"],),
            ).fetchone()
        return {"user_id": account["user_id"], "email": account["email"],
                "session_version": account["session_version"],
                "email_verified": bool(account["email_verified"])}

    def create_session(self, user: dict) -> str:
        expires = int(time.time()) + SESSION_MAX_AGE
        payload = f"{user['user_id']}:{expires}:{user['session_version']}".encode("utf-8")
        signature = hmac.new(self.secret, payload, hashlib.sha256).digest()
        encoded_payload = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return f"{encoded_payload}.{encoded_signature}"

    def read_session(self, token: str | None) -> dict | None:
        if not token:
            return None
        try:
            encoded_payload, encoded_signature = token.split(".", 1)
            payload = base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
            signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
            user_id, expires, version = payload.decode("utf-8").split(":")
            expected = hmac.new(self.secret, payload, hashlib.sha256).digest()
            if not hmac.compare_digest(signature, expected) or int(expires) < int(time.time()):
                return None
        except (ValueError, UnicodeDecodeError):
            return None
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id,email,session_version,email_verified,access_revoked,plan,plan_expires_at "
                "FROM account WHERE user_id=?",
                (user_id,),
            ).fetchone()
        plan_expiry = datetime.fromisoformat(row["plan_expires_at"]) if row and row["plan_expires_at"] else None
        contract_expired = bool(row and row["plan"] == "paid" and plan_expiry is not None
                                and datetime.now(timezone.utc) >= plan_expiry)
        if (row is None or row["session_version"] != int(version)
            or not row["email_verified"] or row["access_revoked"] or contract_expired):
            return None
        return {"user_id": row["user_id"], "email": row["email"]}

    def revoke_sessions(self, user_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE account SET session_version=session_version+1 WHERE user_id=?",
                (user_id,),
            )

    @staticmethod
    def _agent_roots(raw_roots: str) -> list[dict]:
        try:
            roots = json.loads(raw_roots)
        except (TypeError, json.JSONDecodeError):
            return []
        return roots if isinstance(roots, list) else []

    def create_agent(self, user_id: str, name: str) -> dict:
        normalized_name = name.strip()
        if not normalized_name or len(normalized_name) > 100:
            raise LicenseError("Agent name must be between 1 and 100 characters")
        agent_id = str(uuid.uuid4())
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = connection.execute(
                "SELECT email_verified,access_revoked FROM account WHERE user_id=?", (user_id,),
            ).fetchone()
            if account is None:
                raise LicenseError("Account not found")
            if not account["email_verified"]:
                raise LicenseError("Verify the account email before enrolling an agent")
            if account["access_revoked"]:
                raise LicenseError("Account access has been revoked")
            active_count = connection.execute(
                "SELECT COUNT(*) FROM scan_agent WHERE user_id=? AND status='active'", (user_id,),
            ).fetchone()[0]
            if active_count >= AGENT_MAX_PER_ACCOUNT:
                raise LicenseError("The account has reached its active agent limit")
            connection.execute(
                "INSERT INTO scan_agent(agent_id,user_id,name,token_hash,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (agent_id, user_id, normalized_name, token_hash, now, now),
            )
        return {"agent_id": agent_id, "name": normalized_name, "token": token,
                "created_at": now}

    def list_agents(self, user_id: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT agent_id,name,status,roots_json,last_seen_at,created_at "
                "FROM scan_agent WHERE user_id=? ORDER BY created_at DESC", (user_id,),
            ).fetchall()
        return [{"agent_id": row["agent_id"], "name": row["name"],
                 "status": row["status"], "roots": self._agent_roots(row["roots_json"]),
                 "last_seen_at": row["last_seen_at"], "created_at": row["created_at"]}
                for row in rows]

    def revoke_agent(self, user_id: str, agent_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE scan_agent SET status='revoked',revoked_at=?,updated_at=? "
                "WHERE user_id=? AND agent_id=? AND status='active'",
                (now, now, user_id, agent_id),
            ).rowcount
            if not changed:
                return False
            jobs = connection.execute(
                "SELECT job_id,accepted_count FROM agent_scan_job WHERE user_id=? AND agent_id=? "
                "AND status IN ('queued','running')", (user_id, agent_id),
            ).fetchall()
            for job in jobs:
                connection.execute(
                    "UPDATE agent_scan_job SET status='cancelled',lease_expires_at=NULL,"
                    "updated_at=? WHERE job_id=?", (now, job["job_id"]),
                )
                reservation = connection.execute(
                    "SELECT status FROM trial_reservation WHERE job_id=?", (job["job_id"],),
                ).fetchone()
                if reservation and reservation["status"] == "reserved":
                    connection.execute(
                        "UPDATE trial_reservation SET status='complete' WHERE job_id=?",
                        (job["job_id"],),
                    )
                    connection.execute(
                        "UPDATE account SET trial_databases_used=trial_databases_used+? WHERE user_id=?",
                        (job["accepted_count"], user_id),
                    )
        return True

    def authenticate_agent(self, token: str | None) -> dict | None:
        if not token or len(token) > 256:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._connection() as connection:
            row = connection.execute(
                "SELECT a.agent_id,a.user_id,a.name,a.status,ac.email_verified,ac.access_revoked,"
                "ac.plan,ac.plan_expires_at "
                "FROM scan_agent a JOIN account ac ON ac.user_id=a.user_id WHERE a.token_hash=?",
                (token_hash,),
            ).fetchone()
        plan_expiry = datetime.fromisoformat(row["plan_expires_at"]) if row and row["plan_expires_at"] else None
        contract_expired = bool(row and row["plan"] == "paid" and plan_expiry is not None
                                and datetime.now(timezone.utc) >= plan_expiry)
        if (row is None or row["status"] != "active" or not row["email_verified"]
            or row["access_revoked"] or contract_expired):
            return None
        return {"agent_id": row["agent_id"], "user_id": row["user_id"],
                "name": row["name"]}

    def update_agent_heartbeat(self, agent_id: str, roots: list[dict]) -> None:
        if len(roots) > AGENT_ROOT_LIMIT:
            raise LicenseError("Agent root limit exceeded")
        root_ids = [root["root_id"] for root in roots]
        if len(root_ids) != len(set(root_ids)):
            raise LicenseError("Agent root IDs must be unique")
        now = datetime.now(timezone.utc)
        lease = (now + timedelta(seconds=AGENT_JOB_LEASE_SECONDS)).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE scan_agent SET roots_json=?,last_seen_at=?,updated_at=? "
                "WHERE agent_id=? AND status='active'",
                (json.dumps(roots, separators=(",", ":")), now.isoformat(),
                 now.isoformat(), agent_id),
            ).rowcount
            if not changed:
                raise LicenseError("Agent is revoked or no longer exists")
            connection.execute(
                "UPDATE agent_scan_job SET lease_expires_at=?,updated_at=? "
                "WHERE agent_id=? AND status='running'",
                (lease, now.isoformat(), agent_id),
            )

    def create_agent_job(self, user_id: str, agent_id: str, job_id: str,
                         root_id: str, database_limit: int) -> dict:
        if not 1 <= database_limit <= AGENT_JOB_MAX_FILES:
            raise LicenseError(f"Scan root must contain between 1 and {AGENT_JOB_MAX_FILES} databases")
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            agent = connection.execute(
                "SELECT name,roots_json FROM scan_agent WHERE user_id=? AND agent_id=? "
                "AND status='active'", (user_id, agent_id),
            ).fetchone()
            if agent is None:
                raise LicenseError("Agent not found or revoked")
            root = next((item for item in self._agent_roots(agent["roots_json"])
                         if item.get("root_id") == root_id), None)
            if root is None:
                raise LicenseError("Scan root is not configured on this agent")
            if int(root.get("database_count", 0)) != database_limit:
                raise LicenseError("Agent root inventory changed; refresh the agent before scanning")
            active_job = connection.execute(
                "SELECT 1 FROM agent_scan_job WHERE agent_id=? AND status IN ('queued','running')",
                (agent_id,),
            ).fetchone()
            if active_job:
                raise LicenseError("This agent already has an active scan job")
            connection.execute(
                "INSERT INTO agent_scan_job(job_id,user_id,agent_id,root_id,root_label,"
                "database_limit,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, user_id, agent_id, root_id, root["label"], database_limit, now, now),
            )
        return {"job_id": job_id, "agent_id": agent_id, "root_id": root_id,
                "root_label": root["label"], "database_limit": database_limit,
                "status": "queued", "created_at": now}

    def list_agent_jobs(self, user_id: str, limit: int = 50) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT job_id,agent_id,root_id,root_label,database_limit,accepted_count,"
                "status,attempts,error_message,created_at,updated_at FROM agent_scan_job "
                "WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_agent_job(self, agent_id: str) -> dict | None:
        now = datetime.now(timezone.utc)
        lease = (now + timedelta(seconds=AGENT_JOB_LEASE_SECONDS)).isoformat()
        now_iso = now.isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active_agent = connection.execute(
                "SELECT 1 FROM scan_agent WHERE agent_id=? AND status='active'",
                (agent_id,),
            ).fetchone()
            if active_agent is None:
                raise LicenseError("Agent is revoked or no longer exists")
            abandoned = connection.execute(
                "SELECT job_id,user_id,accepted_count FROM agent_scan_job WHERE agent_id=? "
                "AND status='running' AND lease_expires_at<? AND attempts>=?",
                (agent_id, now_iso, AGENT_JOB_MAX_ATTEMPTS),
            ).fetchall()
            for job in abandoned:
                connection.execute(
                    "UPDATE agent_scan_job SET status='failed',error_message='Agent lease expired',"
                    "lease_expires_at=NULL,updated_at=? WHERE job_id=?",
                    (now_iso, job["job_id"]),
                )
                reservation = connection.execute(
                    "SELECT status FROM trial_reservation WHERE job_id=?", (job["job_id"],),
                ).fetchone()
                if reservation and reservation["status"] == "reserved":
                    connection.execute(
                        "UPDATE trial_reservation SET status='complete' WHERE job_id=?",
                        (job["job_id"],),
                    )
                    connection.execute(
                        "UPDATE account SET trial_databases_used=trial_databases_used+? WHERE user_id=?",
                        (job["accepted_count"], job["user_id"]),
                    )
            connection.execute(
                "UPDATE agent_scan_job SET status='queued',lease_expires_at=NULL,updated_at=? "
                "WHERE agent_id=? AND status='running' AND lease_expires_at<? "
                "AND attempts<?",
                (now_iso, agent_id, now_iso, AGENT_JOB_MAX_ATTEMPTS),
            )
            row = connection.execute(
                "SELECT job_id,user_id,root_id,root_label,database_limit,attempts "
                "FROM agent_scan_job WHERE agent_id=? AND status='queued' "
                "ORDER BY created_at,job_id LIMIT 1", (agent_id,),
            ).fetchone()
            if row is None:
                return None
            changed = connection.execute(
                "UPDATE agent_scan_job SET status='running',attempts=attempts+1,"
                "lease_expires_at=?,updated_at=? WHERE job_id=? AND status='queued'",
                (lease, now_iso, row["job_id"]),
            ).rowcount
            if not changed:
                return None
        return {"job_id": row["job_id"], "user_id": row["user_id"],
                "root_id": row["root_id"], "root_label": row["root_label"],
                "database_limit": row["database_limit"], "attempts": row["attempts"] + 1,
                "lease_seconds": AGENT_JOB_LEASE_SECONDS}

    def store_agent_records(self, agent_id: str, job_id: str, records: list[dict]) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            active_agent = connection.execute(
                "SELECT 1 FROM scan_agent WHERE agent_id=? AND status='active'",
                (agent_id,),
            ).fetchone()
            if active_agent is None:
                raise LicenseError("Agent is revoked or no longer exists")
            job = connection.execute(
                "SELECT database_limit,accepted_count,accepted_bytes,status,lease_expires_at "
                "FROM agent_scan_job "
                "WHERE agent_id=? AND job_id=?", (agent_id, job_id),
            ).fetchone()
            if (job is None or job["status"] != "running" or not job["lease_expires_at"]
                or datetime.fromisoformat(job["lease_expires_at"]) <= datetime.now(timezone.utc)):
                raise LicenseError("Scan job is not active for this agent")
            inserted = 0
            accepted_bytes = job["accepted_bytes"]
            for record in records:
                record_json = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO agent_scan_record(job_id,relative_path,record_json,created_at) "
                    "VALUES(?,?,?,?)",
                    (job_id, record["path"], record_json, now),
                )
                inserted += cursor.rowcount
                if cursor.rowcount:
                    accepted_bytes += len(record_json.encode("utf-8"))
            accepted = job["accepted_count"] + inserted
            if accepted > job["database_limit"]:
                raise LicenseError("Agent submitted more databases than the reserved job limit")
            if accepted_bytes > AGENT_JOB_MAX_METADATA_BYTES:
                raise LicenseError("Agent metadata exceeds the maximum job size")
            connection.execute(
                "UPDATE agent_scan_job SET accepted_count=?,accepted_bytes=?,lease_expires_at=?,"
                "updated_at=? WHERE job_id=?",
                (accepted, accepted_bytes,
                 (datetime.now(timezone.utc) + timedelta(seconds=AGENT_JOB_LEASE_SECONDS)).isoformat(),
                 now, job_id),
            )
        return accepted

    def get_agent_records(self, agent_id: str, job_id: str) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT record_json FROM agent_scan_record WHERE job_id=? AND EXISTS "
                "(SELECT 1 FROM agent_scan_job WHERE job_id=? AND agent_id=?) "
                "ORDER BY relative_path", (job_id, job_id, agent_id),
            ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def get_agent_job_context(self, agent_id: str, job_id: str) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT user_id,status,accepted_count FROM agent_scan_job "
                "WHERE agent_id=? AND job_id=?", (agent_id, job_id),
            ).fetchone()
        return dict(row) if row else None

    def finish_agent_job(self, agent_id: str, job_id: str,
                         error_message: str | None = None) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        status = "failed" if error_message else "complete"
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT user_id,accepted_count,status,lease_expires_at FROM agent_scan_job "
                "WHERE agent_id=? AND job_id=?", (agent_id, job_id),
            ).fetchone()
            if row is None:
                raise LicenseError("Scan job not found for this agent")
            if row["status"] not in {"running", status}:
                raise LicenseError("Scan job is no longer active")
            if (row["status"] == "running" and (not row["lease_expires_at"]
                or datetime.fromisoformat(row["lease_expires_at"]) <= datetime.now(timezone.utc))):
                raise LicenseError("Agent job lease has expired")
            connection.execute(
                "UPDATE agent_scan_job SET status=?,error_message=?,lease_expires_at=NULL,"
                "updated_at=? WHERE job_id=?",
                (status, error_message, now, job_id),
            )
        return {"user_id": row["user_id"], "accepted_count": row["accepted_count"],
                "status": status}

    def set_entitlement(self, email: str, action: str, actor: str, reason: str,
                        expires_at: str | None = None) -> dict:
        normalized_email = email.strip().lower()
        actor = actor.strip()
        reason = reason.strip()
        if action not in {"grant", "revoke"}:
            raise LicenseError("Entitlement action must be 'grant' or 'revoke'")
        if not actor or len(actor) > 200:
            raise LicenseError("An operator identity of at most 200 characters is required")
        if not reason or len(reason) > 1000:
            raise LicenseError("A reason of at most 1000 characters is required")
        normalized_expiry = None
        if expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise LicenseError("Entitlement expiry must be an ISO 8601 timestamp") from exc
            if expiry.tzinfo is None:
                raise LicenseError("Entitlement expiry must include a timezone")
            expiry = expiry.astimezone(timezone.utc)
            if expiry <= datetime.now(timezone.utc):
                raise LicenseError("Entitlement expiry must be in the future")
            if action == "revoke":
                raise LicenseError("A revoked entitlement cannot have an expiry")
            normalized_expiry = expiry.isoformat()

        now = datetime.now(timezone.utc).isoformat()
        plan = "paid" if action == "grant" else "expired"
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            account = connection.execute(
                "SELECT user_id,email_verified FROM account WHERE email=?", (normalized_email,),
            ).fetchone()
            if account is None:
                raise LicenseError("Account not found")
            if action == "grant" and not account["email_verified"]:
                raise LicenseError("Email must be verified before granting a contract entitlement")
            connection.execute(
                "UPDATE account SET plan=?,plan_expires_at=?,access_revoked=?,"
                "session_version=session_version+1 WHERE user_id=?",
                (plan, normalized_expiry, int(action == "revoke"), account["user_id"]),
            )
            connection.execute(
                "INSERT INTO entitlement_audit(user_id,action,actor,reason,expires_at,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (account["user_id"], action, actor, reason, normalized_expiry, now),
            )
            if action == "revoke":
                connection.execute(
                    "UPDATE scan_agent SET status='revoked',revoked_at=?,updated_at=? "
                    "WHERE user_id=? AND status='active'",
                    (now, now, account["user_id"]),
                )
                active_jobs = connection.execute(
                    "SELECT job_id,accepted_count FROM agent_scan_job WHERE user_id=? "
                    "AND status IN ('queued','running')", (account["user_id"],),
                ).fetchall()
                for job in active_jobs:
                    connection.execute(
                        "UPDATE agent_scan_job SET status='cancelled',lease_expires_at=NULL,"
                        "error_message='Contract entitlement revoked',updated_at=? WHERE job_id=?",
                        (now, job["job_id"]),
                    )
                    reservation = connection.execute(
                        "SELECT status FROM trial_reservation WHERE job_id=?", (job["job_id"],),
                    ).fetchone()
                    if reservation and reservation["status"] == "reserved":
                        connection.execute(
                            "UPDATE trial_reservation SET status='complete' WHERE job_id=?",
                            (job["job_id"],),
                        )
                        connection.execute(
                            "UPDATE account SET trial_databases_used=trial_databases_used+? "
                            "WHERE user_id=?", (job["accepted_count"], account["user_id"]),
                        )
        return {"email": normalized_email, "plan": plan, "expires_at": normalized_expiry}

    def trial_status(self, user_id: str) -> dict:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT email,plan,plan_expires_at,trial_started_at,trial_databases_used,access_revoked "
                "FROM account WHERE user_id=?",
                (user_id,),
            ).fetchone()
            reserved = connection.execute(
                "SELECT COALESCE(SUM(database_count),0) FROM trial_reservation "
                "WHERE user_id=? AND status='reserved'", (user_id,),
            ).fetchone()[0]
        if row is None:
            raise LicenseError("Account not found")
        started = datetime.fromisoformat(row["trial_started_at"])
        expires = started + timedelta(hours=TRIAL_HOURS)
        used = row["trial_databases_used"]
        remaining = max(0, TRIAL_DATABASE_LIMIT - used - reserved)
        plan_expiry = datetime.fromisoformat(row["plan_expires_at"]) if row["plan_expires_at"] else None
        paid_active = row["plan"] == "paid" and (
            plan_expiry is None or datetime.now(timezone.utc) < plan_expiry
        )
        active = not row["access_revoked"] and (paid_active or (
            row["plan"] == "trial" and datetime.now(timezone.utc) < expires and remaining > 0
        ))
        return {"email": row["email"], "plan": row["plan"], "trial_expires_at": expires.isoformat(),
                "plan_expires_at": row["plan_expires_at"],
                "databases_used": used, "databases_reserved": reserved,
                "databases_remaining": remaining, "can_scan": active}

    def reserve_trial(self, user_id: str, job_id: str, database_count: int) -> None:
        if database_count < 1:
            raise LicenseError("No Access databases were found in the selected folders")
        now = datetime.now(timezone.utc)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT plan,plan_expires_at,trial_started_at,trial_databases_used,access_revoked "
                "FROM account WHERE user_id=?",
                (user_id,),
            ).fetchone()
            if row is None:
                raise LicenseError("Account not found")
            if row["access_revoked"]:
                raise LicenseError("Account access has been revoked")
            reserved = connection.execute(
                "SELECT COALESCE(SUM(database_count),0) FROM trial_reservation "
                "WHERE user_id=? AND status='reserved'", (user_id,),
            ).fetchone()[0]
            if row["plan"] == "paid":
                plan_expiry = datetime.fromisoformat(row["plan_expires_at"]) if row["plan_expires_at"] else None
                if plan_expiry is not None and now >= plan_expiry:
                    raise LicenseError("Your contracted plan has expired")
            elif row["plan"] == "trial":
                expires = datetime.fromisoformat(row["trial_started_at"]) + timedelta(hours=TRIAL_HOURS)
                if now >= expires:
                    raise LicenseError("Your 24-hour free trial has expired")
                remaining = TRIAL_DATABASE_LIMIT - row["trial_databases_used"] - reserved
                if database_count > remaining:
                    raise LicenseError(f"Your free trial has {max(0, remaining)} database scan(s) remaining")
            else:
                raise LicenseError("An active paid plan is required to scan")
            connection.execute(
                "INSERT INTO trial_reservation(job_id,user_id,database_count,created_at) VALUES(?,?,?,?)",
                (job_id, user_id, database_count, now.isoformat()),
            )

    def finish_reservation(self, job_id: str, scanned_count: int) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = connection.execute(
                "SELECT user_id,status FROM trial_reservation WHERE job_id=?", (job_id,)
            ).fetchone()
            if reservation is None or reservation["status"] != "reserved":
                return
            connection.execute(
                "UPDATE trial_reservation SET status='complete' WHERE job_id=?", (job_id,)
            )
            connection.execute(
                "UPDATE account SET trial_databases_used=trial_databases_used+? WHERE user_id=?",
                (max(0, scanned_count), reservation["user_id"]),
            )

    def enqueue_scan(self, job_id: str, user_id: str, estate_roots: list[str], worker_count: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO scan_queue(job_id,user_id,estate_roots,worker_count,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (job_id, user_id, json.dumps(estate_roots), worker_count, now, now),
            )

    def recover_interrupted_scans(self) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE scan_queue SET status='queued',updated_at=? WHERE status='running'", (now,)
            )
            return cursor.rowcount

    def claim_scan(self) -> dict | None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT job_id,user_id,estate_roots,worker_count,attempts FROM scan_queue "
                "WHERE status='queued' ORDER BY created_at,job_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            changed = connection.execute(
                "UPDATE scan_queue SET status='running',attempts=attempts+1,updated_at=? "
                "WHERE job_id=? AND status='queued'", (now, row["job_id"]),
            ).rowcount
            if not changed:
                return None
            return {"job_id": row["job_id"], "user_id": row["user_id"],
                    "estate_roots": json.loads(row["estate_roots"]),
                    "worker_count": row["worker_count"], "attempts": row["attempts"] + 1}

    def finish_scan(self, job_id: str, *, error_message: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        status = "failed" if error_message else "complete"
        with self._connection() as connection:
            connection.execute(
                "UPDATE scan_queue SET status=?,error_message=?,updated_at=? WHERE job_id=?",
                (status, error_message, now, job_id),
            )

