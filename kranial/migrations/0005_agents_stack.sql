-- Kranial agent profiles + stack snapshots — schema v5 (T-KRANIAL-DASHBOARD-V2, 2026-12-26).
-- Forward-only, applied by the CLI migrate after v4. Idempotent: IF NOT EXISTS
-- throughout. The CLI sets PRAGMA user_version after executescript; the
-- trailing pragma below matches that (v4 precedent).
--
-- agent_profile: one row per seat (seat_id is the stable key, e.g. 'Sherry').
--   display_name/role/harness/model/soul_path/agents_path default to '' when
--   unset; status defaults to 'ACTIVE'. updated_at is SGT ISO on every write.
-- stack_snapshot: append-only capture of the machine/stack at a point in
--   time. Probable fields that the probe could not determine stay NULL
--   ('not captured' is distinct from 0). config_json holds the raw
--   ~/.kranial/config.json text ('{}' when no config file exists).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS agent_profile (
    seat_id      TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role         TEXT NOT NULL DEFAULT '',
    harness      TEXT NOT NULL DEFAULT '',
    model        TEXT NOT NULL DEFAULT '',
    soul_path    TEXT NOT NULL DEFAULT '',
    agents_path  TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'ACTIVE'
                 CHECK (status IN ('ACTIVE', 'IDLE', 'PAUSED', 'ARCHIVED')),
    updated_at   TEXT NOT NULL  -- ISO datetime, SGT
);

CREATE TABLE IF NOT EXISTS stack_snapshot (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at     TEXT NOT NULL,  -- ISO datetime, SGT
    hostname        TEXT NOT NULL DEFAULT '',
    os              TEXT NOT NULL DEFAULT '',
    cpu             TEXT NOT NULL DEFAULT '',
    ram_bytes       INTEGER,
    gpu             TEXT,
    vram_bytes      INTEGER,
    python_version  TEXT NOT NULL DEFAULT '',
    kranial_version TEXT NOT NULL DEFAULT '',
    kranial_schema  INTEGER,
    engine_name     TEXT NOT NULL DEFAULT '',
    engine_version  TEXT,
    engine_model    TEXT,
    harness_name    TEXT NOT NULL DEFAULT '',
    harness_version TEXT,
    config_json     TEXT NOT NULL DEFAULT '{}',
    source          TEXT NOT NULL DEFAULT 'cli:stack capture'
);

CREATE INDEX IF NOT EXISTS idx_stack_snapshot_captured
    ON stack_snapshot (captured_at DESC);

PRAGMA user_version = 5;
