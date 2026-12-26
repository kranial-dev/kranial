-- Gatekeeper profile — schema v7 (T-KRANIAL-GATEKEEPER-PROFILE, 2026-12-26).
-- Forward-only, applied by the CLI migrate after v6. Idempotent by the
-- user_version guard in migrate() (v6 precedent).
--
-- gatekeeper_profile: singleton row (id=1) holding the configured final-gate
-- person name. Default 'HUMAN' (generic, sanitized — no personal name).
-- Renamed on the fly with `gatekeeper rename --name <name>`; no migration
-- needed afterwards. Existing ticket_gate rows are history: copied verbatim
-- by the rebuild below, never rewritten. In-flight ticket rows (ticket
-- status/gate/attempt) are not touched by this migration at all.
--
-- ticket_gate rebuild (safe: all rows preserved, in id order):
--   * outcome gains REJECTED and BLOCKED (guide 2.5 outcomes) alongside
--     the existing PASS/FAIL/STOP/APPROVED.
--   * inspector CHECK relaxed to non-empty: the configured gatekeeper name
--     (any person name) is stored here by `gate` when --inspector is
--     omitted, instead of the old reviewer/lead/human enum. Existing
--     values (e.g. project-specific names already in history) are kept
--     exactly as stored — no value translation.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS gatekeeper_profile (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    name       TEXT NOT NULL CHECK (name <> ''),
    updated_at TEXT NOT NULL  -- ISO datetime, SGT
);

INSERT OR IGNORE INTO gatekeeper_profile (id, name, updated_at)
    VALUES (1, 'HUMAN', '2026-12-26T21:53:00+08:00');

PRAGMA foreign_keys = OFF;
DROP TABLE IF EXISTS ticket_gate_new;
CREATE TABLE ticket_gate_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id        TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    gate             TEXT NOT NULL,
    inspector        TEXT NOT NULL CHECK (inspector <> ''),
    outcome          TEXT NOT NULL CHECK (outcome IN
                        ('PASS', 'FAIL', 'STOP', 'APPROVED', 'REJECTED', 'BLOCKED')),
    at               TEXT NOT NULL,  -- ISO datetime, SGT
    verbatim         TEXT,
    decision_md_anchor TEXT
);
INSERT INTO ticket_gate_new (id, ticket_id, gate, inspector, outcome, at,
                             verbatim, decision_md_anchor)
    SELECT id, ticket_id, gate, inspector, outcome, at, verbatim,
           decision_md_anchor
    FROM ticket_gate ORDER BY id;
DROP TABLE ticket_gate;
ALTER TABLE ticket_gate_new RENAME TO ticket_gate;
PRAGMA foreign_keys = ON;

PRAGMA user_version = 7;
