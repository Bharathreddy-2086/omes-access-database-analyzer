-- OMES Access Modernization – Inventory Catalog Schema
-- Compatible with SQLite (local) and PostgreSQL (AWS/Aurora).
-- Version: 1.0.0  Effective: 2025-01-01
-- Apply via: catalog/migrations/001_initial.sql
-- Never drop or rename columns in a patch; add new columns only.

-- ── Discovery jobs ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS discovery_job (
    job_id              TEXT        PRIMARY KEY,
    created_at          TEXT        NOT NULL,
    updated_at          TEXT        NOT NULL,
    config_path         TEXT,
    estate_root         TEXT        NOT NULL,
    status              TEXT        NOT NULL DEFAULT 'running',
    -- running | paused | complete | failed
    total_found         INTEGER     NOT NULL DEFAULT 0,
    total_processed     INTEGER     NOT NULL DEFAULT 0,
    total_errors        INTEGER     NOT NULL DEFAULT 0,
    checkpoint_seq      INTEGER     NOT NULL DEFAULT 0,
    worker_count        INTEGER     NOT NULL DEFAULT 1,
    correlation_id      TEXT,
    error_message       TEXT
);

-- ── One row per discovered file ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS database_file (
    file_id                 TEXT    PRIMARY KEY,   -- UUID v4
    job_id                  TEXT    NOT NULL REFERENCES discovery_job(job_id),
    -- Location
    path                    TEXT    NOT NULL,       -- relative to estate_root
    absolute_path           TEXT,
    agency                  TEXT,
    file_name               TEXT    NOT NULL,
    -- Timestamps
    created_date            TEXT,
    modified_date           TEXT,
    last_opened_date        TEXT,
    discovered_at           TEXT    NOT NULL,
    -- Size and identity
    size_bytes              INTEGER,
    sha256                  TEXT,
    file_format             TEXT,                  -- MSACCESS_V2000 | MSACCESS_V2003 | etc.
    jackcess_version        TEXT,
    -- Readability
    readable                INTEGER NOT NULL DEFAULT 0,   -- 0/1
    read_error              TEXT,
    error_category          TEXT,
    -- success | protected | damaged | locked | timeout
    -- vba_unavailable | denied | unsupported | unknown
    -- Inventory counts
    table_count             INTEGER,
    local_table_count       INTEGER,
    linked_table_count      INTEGER,
    query_count             INTEGER,
    query_business_rule_hits INTEGER,
    relationship_count      INTEGER,
    form_count              INTEGER,
    report_count            INTEGER,
    macro_count             INTEGER,
    -- VBA
    vba_module_count        INTEGER,
    vba_line_count          INTEGER,
    business_rule_line_est  INTEGER,
    -- Usage
    recent_user_count       INTEGER,
    cross_agency_usage      INTEGER NOT NULL DEFAULT 0,   -- 0/1
    usage_source            TEXT,                  -- audit_log | laccdb | none | unknown
    -- Duplicate detection
    is_duplicate            INTEGER NOT NULL DEFAULT 0,   -- 0/1
    canonical_file_id       TEXT    REFERENCES database_file(file_id),
    -- Role
    role                    TEXT    NOT NULL DEFAULT 'standalone',
    -- standalone | front_end | back_end
    -- Classification
    migration_issue_count   INTEGER,
    data_sensitivity        TEXT,                  -- public | internal | confidential | restricted
    extraction_error_cat    TEXT,
    -- Ownership
    agency_owner            TEXT,
    -- Job linkage
    UNIQUE(job_id, path)
);

CREATE INDEX IF NOT EXISTS idx_dbfile_job      ON database_file(job_id);
CREATE INDEX IF NOT EXISTS idx_dbfile_sha256   ON database_file(sha256);
CREATE INDEX IF NOT EXISTS idx_dbfile_agency   ON database_file(agency);
CREATE INDEX IF NOT EXISTS idx_dbfile_readable ON database_file(readable);

-- ── Tables within each database ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS db_table (
    table_id        TEXT    PRIMARY KEY,
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    name            TEXT    NOT NULL,
    row_count       INTEGER,
    is_linked       INTEGER NOT NULL DEFAULT 0,
    linked_db       TEXT,
    linked_table    TEXT,
    has_pk          INTEGER NOT NULL DEFAULT 0,
    index_count     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_dbtable_file ON db_table(file_id);

-- ── Columns ───────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS db_column (
    column_id       TEXT    PRIMARY KEY,
    table_id        TEXT    NOT NULL REFERENCES db_table(table_id),
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    name            TEXT    NOT NULL,
    data_type       TEXT,
    is_pk           INTEGER NOT NULL DEFAULT 0,
    is_fk           INTEGER NOT NULL DEFAULT 0,
    is_nullable     INTEGER NOT NULL DEFAULT 1,
    length          INTEGER,
    precision       INTEGER,
    scale           INTEGER,
    is_autonumber   INTEGER NOT NULL DEFAULT 0,
    is_complex      INTEGER NOT NULL DEFAULT 0,   -- attachment / multivalued
    is_ole          INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_dbcol_table ON db_column(table_id);
CREATE INDEX IF NOT EXISTS idx_dbcol_file  ON db_column(file_id);

-- ── Relationships ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS db_relationship (
    rel_id          TEXT    PRIMARY KEY,
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    name            TEXT,
    parent_table    TEXT,
    child_table     TEXT,
    parent_columns  TEXT,   -- JSON array
    child_columns   TEXT,   -- JSON array
    enforced        INTEGER NOT NULL DEFAULT 0,
    cascade_delete  INTEGER NOT NULL DEFAULT 0
);

-- ── Linked-table references ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS linked_table (
    link_id         TEXT    PRIMARY KEY,
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    local_name      TEXT    NOT NULL,
    linked_db_path  TEXT,
    linked_db_name  TEXT,
    linked_table    TEXT,
    link_type       TEXT
);

-- ── VBA modules ───────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS vba_module (
    module_id           TEXT    PRIMARY KEY,
    file_id             TEXT    NOT NULL REFERENCES database_file(file_id),
    module_name         TEXT    NOT NULL,
    module_type         TEXT,   -- standard | class | form | report
    source_file         TEXT,
    line_count          INTEGER,
    business_rule_lines INTEGER,
    ui_lines            INTEGER,
    procedure_count     INTEGER,
    rule_procedures     TEXT,   -- JSON array of procedure names
    external_calls      TEXT,   -- JSON array
    analysis_source     TEXT    -- heuristic | bedrock:<model-id>
);

-- ── Migration issues ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS migration_issue (
    issue_id        TEXT    PRIMARY KEY,
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    table_name      TEXT,
    column_name     TEXT,
    issue_type      TEXT    NOT NULL,
    description     TEXT    NOT NULL,
    severity        TEXT    NOT NULL DEFAULT 'warning'  -- info | warning | error | blocker
);

-- ── Classification (versioned; never overwrites a decided owner_decision) ─────
CREATE TABLE IF NOT EXISTS classification (
    classification_id       TEXT    PRIMARY KEY,
    file_id                 TEXT    NOT NULL REFERENCES database_file(file_id),
    recommendation          TEXT,
    -- Retire | Move data | Rebuild | Replace | Human review | Manual review
    confidence              TEXT,   -- high | medium | low
    score                   INTEGER,
    score_breakdown         TEXT,   -- JSON object {reason: points}
    reasons                 TEXT,   -- JSON array of strings
    owner_decision          TEXT    NOT NULL DEFAULT 'Pending',
    owner_decision_by       TEXT,
    owner_decision_at       TEXT,
    owner_justification     TEXT,
    final_outcome           TEXT,
    review_status           TEXT    NOT NULL DEFAULT 'pending',
    -- pending | in_review | decided | overridden
    review_timestamp        TEXT,
    reviewer_id             TEXT,
    classification_version  TEXT    NOT NULL,
    config_hash             TEXT    NOT NULL,
    classified_at           TEXT    NOT NULL,
    bedrock_authorized      INTEGER NOT NULL DEFAULT 0,
    is_current              INTEGER NOT NULL DEFAULT 1,   -- 0 for superseded rows
    UNIQUE(file_id, is_current) -- enforced by application for is_current=1
);

CREATE INDEX IF NOT EXISTS idx_class_file    ON classification(file_id);
CREATE INDEX IF NOT EXISTS idx_class_current ON classification(file_id, is_current);

-- ── Audit log (append-only; never update or delete rows) ─────────────────────
CREATE TABLE IF NOT EXISTS audit_log (
    log_id          TEXT    PRIMARY KEY,
    event_time      TEXT    NOT NULL,
    actor           TEXT,
    action          TEXT    NOT NULL,
    entity_type     TEXT,
    entity_id       TEXT,
    old_value       TEXT,   -- JSON
    new_value       TEXT,   -- JSON
    ip_address      TEXT,
    correlation_id  TEXT,
    job_id          TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_time   ON audit_log(event_time);

-- ── Migration jobs ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS migration_job (
    migration_id        TEXT    PRIMARY KEY,
    file_id             TEXT    NOT NULL REFERENCES database_file(file_id),
    export_path         TEXT,
    target_url_masked   TEXT,   -- password replaced with ***
    target_schema       TEXT,
    status              TEXT    NOT NULL DEFAULT 'pending',
    -- pending | running | complete | failed | rolled_back | cancelled
    source_hash         TEXT    NOT NULL,
    started_at          TEXT,
    completed_at        TEXT,
    rows_migrated       INTEGER,
    validation_status   TEXT,   -- pass | warn | fail | pending
    wave_id             TEXT,
    dry_run             INTEGER NOT NULL DEFAULT 0,
    error_message       TEXT,
    checkpoint_table    TEXT,   -- last table successfully loaded
    lock_token          TEXT    -- prevents concurrent migration of same file_id
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_migjob_lock
    ON migration_job(file_id) WHERE status = 'running';

-- ── Bedrock request metadata ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bedrock_request (
    request_id      TEXT    PRIMARY KEY,
    file_id         TEXT    NOT NULL REFERENCES database_file(file_id),
    module_id       TEXT    REFERENCES vba_module(module_id),
    model_id        TEXT    NOT NULL,
    prompt_version  TEXT    NOT NULL,
    code_hash       TEXT    NOT NULL,   -- SHA-256 of submitted code; used for cache
    submitted_at    TEXT    NOT NULL,
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    cost_usd        REAL,
    status          TEXT    NOT NULL,   -- success | error | cached
    error           TEXT,
    response_hash   TEXT                -- SHA-256 of raw response for audit
);

CREATE INDEX IF NOT EXISTS idx_bedrock_codehash ON bedrock_request(code_hash);
CREATE INDEX IF NOT EXISTS idx_bedrock_file     ON bedrock_request(file_id);

-- ── Schema version marker ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS schema_version (
    version         TEXT    PRIMARY KEY,
    applied_at      TEXT    NOT NULL,
    description     TEXT
);

INSERT OR IGNORE INTO schema_version VALUES
    ('1.0.0', datetime('now'), 'Initial production schema');
