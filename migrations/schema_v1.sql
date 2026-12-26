-- Transcendence production ledger — schema v1 (T-SQLITE-SCHEMA, 2026-12-24).
-- Per Carrie's plan: PLAN.md §3.
-- DB-first, RAG-second. Files stay files: evidence stores path+size+sha256, never blobs.
-- No paid-cloud / USD columns anywhere (PLAN §3.5, §7).
--
-- Apply to a file DB (WAL takes effect on file DBs; harmless no-op on :memory:):
--   sqlite3 transcendence.sqlite < tools/sql/schema_v1.sql
-- Standalone acceptance:
--   sqlite3 :memory: < tools/sql/schema_v1.sql   then   PRAGMA user_version;  -- 1
-- The CLI (tools/script/sqlite_ledger.py migrate) applies this file when
-- user_version = 0 and records the version in schema_migrations. Future
-- versions land as migrations/0002_*.sql, applied in order by the same CLI.

PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket (
    id             TEXT PRIMARY KEY,
    created_date   TEXT NOT NULL,
    closed_date    TEXT,
    assignee       TEXT NOT NULL,
    attempt        TEXT NOT NULL DEFAULT 'v1'
                   CHECK (attempt IN ('v1', 'v2', 'v3', 'v4')),
    status         TEXT NOT NULL DEFAULT 'OPEN'
                   CHECK (status IN ('OPEN', 'PASS', 'FAIL', 'BLOCKED', 'HOLD')),
    gate           TEXT NOT NULL DEFAULT 'NONE'
                   CHECK (gate IN ('MICA', 'CARRIE', 'ALBERT', 'NONE')),
    summary        TEXT NOT NULL DEFAULT '',
    working_folder TEXT NOT NULL DEFAULT '',
    must_remain    TEXT NOT NULL DEFAULT '',
    acceptance     TEXT NOT NULL DEFAULT '',
    prior_failures TEXT NOT NULL DEFAULT '',
    hold_reason    TEXT
);

CREATE TABLE IF NOT EXISTS ticket_gate (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id        TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    gate             TEXT NOT NULL CHECK (gate IN ('MICA', 'CARRIE', 'ALBERT', 'NONE')),
    inspector        TEXT NOT NULL CHECK (inspector IN ('Mica', 'Carrie', 'Albert')),
    outcome          TEXT NOT NULL CHECK (outcome IN ('PASS', 'FAIL', 'STOP', 'APPROVED')),
    at               TEXT NOT NULL,  -- ISO datetime, SGT
    verbatim         TEXT,
    decision_md_anchor TEXT
);

CREATE TABLE IF NOT EXISTS evidence (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    path          TEXT NOT NULL,
    kind          TEXT NOT NULL
                  CHECK (kind IN ('raw', 'extract', 'atlas', 'qa-capture', 'report', 'log', 'meta')),
    bytes         INTEGER,
    sha256        TEXT,
    width         INTEGER,
    height        INTEGER,
    opaque        INTEGER,
    bbox          TEXT,
    in_repo       INTEGER NOT NULL DEFAULT 0 CHECK (in_repo IN (0, 1)),
    committed_sha TEXT
);

CREATE TABLE IF NOT EXISTS pr_link (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id   TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    number      INTEGER NOT NULL,
    url         TEXT NOT NULL DEFAULT '',
    head_sha    TEXT NOT NULL DEFAULT '',
    merge_sha   TEXT,
    state       TEXT NOT NULL DEFAULT 'OPEN' CHECK (state IN ('OPEN', 'MERGED', 'CLOSED'))
);

CREATE TABLE IF NOT EXISTS cost_event (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT REFERENCES ticket(id) ON DELETE CASCADE,
    kind      TEXT NOT NULL
              CHECK (kind IN ('vram_seconds', 'comfy_run', 'kokoro_line',
                              'wall_minutes', 'disk_bytes')),
    qty       REAL NOT NULL,
    unit      TEXT NOT NULL DEFAULT '',
    note      TEXT NOT NULL DEFAULT '',
    CHECK (unit <> 'USD' AND unit <> 'usd')
);

CREATE TABLE IF NOT EXISTS job_folder (
    ticket_id       TEXT PRIMARY KEY REFERENCES ticket(id) ON DELETE CASCADE,
    created_date    TEXT NOT NULL,
    completed_date  TEXT,
    live_path       TEXT NOT NULL DEFAULT '',
    archive_path    TEXT,
    status          TEXT NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE', 'COMPLETE', 'ARCHIVED', 'HOLD')),
    hold            INTEGER NOT NULL DEFAULT 0 CHECK (hold IN (0, 1)),
    only_copy       INTEGER NOT NULL DEFAULT 0 CHECK (only_copy IN (0, 1)),
    repo_evidence_ok INTEGER NOT NULL DEFAULT 0 CHECK (repo_evidence_ok IN (0, 1))
);

CREATE TABLE IF NOT EXISTS retention_event (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id      TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    action         TEXT NOT NULL
                   CHECK (action IN ('INVENTORY', 'ARCHIVE_MOVE', 'DELETE_PROPOSE',
                                     'DELETE_APPROVED', 'DELETE_DONE', 'HOLD')),
    at             TEXT NOT NULL,
    albert_approved INTEGER NOT NULL DEFAULT 0 CHECK (albert_approved IN (0, 1)),
    notes          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS export_jsonl (
    ticket_id   TEXT PRIMARY KEY REFERENCES ticket(id) ON DELETE CASCADE,
    line_hash   TEXT NOT NULL,
    exported_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ticket_created_date ON ticket (created_date);
CREATE INDEX IF NOT EXISTS idx_ticket_status_gate  ON ticket (status, gate);
CREATE INDEX IF NOT EXISTS idx_evidence_sha256     ON evidence (sha256);
CREATE INDEX IF NOT EXISTS idx_pr_link_number      ON pr_link (number);
CREATE INDEX IF NOT EXISTS idx_job_folder_status_completed
    ON job_folder (status, completed_date);

PRAGMA user_version = 1;
