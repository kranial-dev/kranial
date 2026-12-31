-- Cleanup audit ledger — schema v11.
-- Forward-only, applied by migrate() after v10. Idempotent by the
-- user_version guard in migrate().
--
-- One cleanup_run row per `cleanup execute` (manifest hash, counts,
-- bytes, status); cleanup_entry rows record every audited path
-- (kept, archived, deleted, failed, skipped) so a run can be
-- inspected without re-reading the manifest. No existing table or
-- column is altered.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS cleanup_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('archive', 'delete')),
    manifest_path   TEXT NOT NULL DEFAULT '',
    manifest_sha256 TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('ok', 'partial', 'failed')),
    counts_json     TEXT NOT NULL DEFAULT '{}',
    bytes_json      TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS cleanup_entry (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL REFERENCES cleanup_run(id) ON DELETE CASCADE,
    path         TEXT NOT NULL,
    rel_path     TEXT NOT NULL DEFAULT '',
    action       TEXT NOT NULL CHECK (action IN ('keep', 'archive', 'delete', 'failed', 'skipped')),
    size_bytes   INTEGER NOT NULL DEFAULT 0,
    archive_path TEXT,
    error        TEXT,
    UNIQUE (run_id, path)
);

CREATE INDEX IF NOT EXISTS idx_cleanup_entry_run ON cleanup_entry (run_id);

PRAGMA user_version = 11;
