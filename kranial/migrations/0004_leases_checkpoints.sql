-- Kranial leases + checkpoints — schema v4 (T-KRANIAL-ALPHA, 2026-12-26).
-- Forward-only, applied by tools/script/sqlite_ledger.py migrate after v3.
-- Idempotent: IF NOT EXISTS throughout. The CLI sets PRAGMA user_version
-- after executescript; the trailing pragma below matches that (v3 precedent).
--
-- lease: one ACTIVE lease per ticket (partial unique index on
-- released_at IS NULL). A lease is claimable when no active lease exists
-- or the active lease has expired (expires_at <= now); heartbeat extends
-- expires_at for the holder only. Release sets released_at, freeing the
-- ticket for a new claim.
-- checkpoint: append-only resume state per ticket. seq is strictly
-- increasing per ticket (UNIQUE(ticket_id, seq)); state_sha256 is the
-- hex SHA-256 of the canonical state_json, verified on resume so a
-- compacted/resumed context can prove the state it woke with is intact.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lease (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    holder       TEXT NOT NULL CHECK (holder <> ''),
    acquired_at  TEXT NOT NULL,  -- ISO datetime, SGT
    heartbeat_at TEXT NOT NULL,  -- ISO datetime, SGT
    expires_at   TEXT NOT NULL,  -- ISO datetime, SGT
    released_at  TEXT            -- ISO datetime, SGT; NULL while active
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_lease_active
    ON lease (ticket_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_lease_ticket
    ON lease (ticket_id, released_at);

CREATE TABLE IF NOT EXISTS checkpoint (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id    TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    holder       TEXT NOT NULL CHECK (holder <> ''),
    seq          INTEGER NOT NULL CHECK (seq >= 1),
    state_json   TEXT NOT NULL,
    state_sha256 TEXT NOT NULL CHECK (length(state_sha256) = 64),
    created_at   TEXT NOT NULL,  -- ISO datetime, SGT
    UNIQUE (ticket_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_checkpoint_ticket_seq
    ON checkpoint (ticket_id, seq DESC);

PRAGMA user_version = 4;
