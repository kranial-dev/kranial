-- Transcendence caretaker layer — schema v3 (T-CARETAKER-1, 2026-12-24).
-- Forward-only, applied by tools/script/sqlite_ledger.py migrate after v2.
-- Idempotent: IF NOT EXISTS throughout. The CLI sets PRAGMA user_version
-- after executescript; the trailing pragma below matches that (v2 precedent).
--
-- Separate from the RAG layer: `decision_records` is NOT the v2 `decision`
-- table / `decision_fts`. add-decision / precedents / seed-rag are untouched.
-- caretaker_runs records one measure|inventory|drift|seed pass; child rows
-- hang off run_id (ON DELETE RESTRICT) so a run cannot vanish under its rows.
-- Nothing here deletes or moves files: classification is a proposal for Albert.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS caretaker_runs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,  -- ISO datetime, SGT
    finished_at TEXT,
    kind       TEXT NOT NULL CHECK (kind IN ('measure', 'inventory', 'drift', 'seed')),
    status     TEXT NOT NULL DEFAULT 'partial' CHECK (status IN ('ok', 'partial', 'error')),
    summary    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS measurements (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES caretaker_runs(id) ON DELETE RESTRICT,
    taken_at TEXT NOT NULL,  -- ISO datetime, SGT
    metric   TEXT NOT NULL,
    value    REAL,
    unit     TEXT NOT NULL DEFAULT '',
    detail   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS inventory_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER NOT NULL REFERENCES caretaker_runs(id) ON DELETE RESTRICT,
    path           TEXT NOT NULL,
    kind           TEXT NOT NULL,
    size_bytes     INTEGER,
    age_days       INTEGER,
    classification TEXT NOT NULL,
    detail         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS drift_findings (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES caretaker_runs(id) ON DELETE RESTRICT,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warn', 'error')),
    subject  TEXT NOT NULL,
    expected TEXT NOT NULL DEFAULT '',
    found    TEXT NOT NULL DEFAULT '',
    status   TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'unknown', 'ok'))
);

CREATE TABLE IF NOT EXISTS decision_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    decided_at     TEXT NOT NULL,  -- YYYY-MM-DD
    subject        TEXT NOT NULL,
    decision       TEXT NOT NULL,
    evidence       TEXT NOT NULL DEFAULT '',
    supersedes_id  INTEGER REFERENCES decision_records(id) ON DELETE RESTRICT,
    UNIQUE (subject, decided_at)
);

CREATE INDEX IF NOT EXISTS idx_measurements_run_id   ON measurements (run_id);
CREATE INDEX IF NOT EXISTS idx_inventory_items_run_id ON inventory_items (run_id);
CREATE INDEX IF NOT EXISTS idx_drift_findings_run_id ON drift_findings (run_id);
CREATE INDEX IF NOT EXISTS idx_inventory_items_classification ON inventory_items (classification);
CREATE INDEX IF NOT EXISTS idx_drift_findings_status ON drift_findings (status);

PRAGMA user_version = 3;
