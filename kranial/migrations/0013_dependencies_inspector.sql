-- Dependencies + inspector_id NULL legacy — schema v13 (T-KRANIAL-STRUCTURE-2B).
-- Forward-only, applied by migrate() after v12. Idempotent by the
-- user_version guard in migrate().
--
-- ticket_dependency: relational form of ticket.depends_on JSON (the JSON
-- column stays as written). Backfill is tolerant: a ticket whose
-- depends_on is invalid JSON, is not an array of strings, or names an
-- unknown ticket id produces no rows for that ticket, and migration does
-- not fail. add-ticket / re-register keep the two in sync; claim reads
-- this table as the source of truth.
--
-- ticket_gate rebuild (FK off, per 0007 precedent): inspector_id becomes
-- TEXT nullable with no default, so legacy and pre-1A rows are NULL, not
-- empty string. Existing empty strings convert to NULL explicitly on
-- copy; non-empty values, id order, CHECKs, and fence are preserved.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS ticket_dependency (
    ticket_id  TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    depends_on TEXT NOT NULL,
    PRIMARY KEY (ticket_id, depends_on)
);

CREATE INDEX IF NOT EXISTS idx_ticket_dependency_depends_on
    ON ticket_dependency (depends_on);

INSERT OR IGNORE INTO ticket_dependency (ticket_id, depends_on)
    SELECT t.id, je.value
    FROM (SELECT id, depends_on FROM (SELECT id, depends_on FROM ticket
          WHERE json_valid(depends_on)) WHERE json_type(depends_on) = 'array') AS t,
         json_each(t.depends_on) AS je
    WHERE NOT EXISTS (
          SELECT 1 FROM json_each(t.depends_on) AS bad
          WHERE NOT EXISTS (SELECT 1 FROM ticket d WHERE d.id = bad.value))
      AND NOT EXISTS (
          SELECT 1 FROM json_each(t.depends_on) AS bad
          WHERE bad.type <> 'text' OR bad.value = '');

PRAGMA foreign_keys = OFF;
DROP TABLE IF EXISTS ticket_gate_new;
CREATE TABLE ticket_gate_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id        TEXT NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
    gate             TEXT NOT NULL CHECK (gate IN ('REVIEWER', 'LEAD', 'HUMAN', 'NONE')),
    inspector        TEXT NOT NULL CHECK (inspector <> ''),
    outcome          TEXT NOT NULL CHECK (outcome IN
                        ('PASS', 'FAIL', 'STOP', 'APPROVED', 'REJECTED', 'BLOCKED')),
    at               TEXT NOT NULL,
    verbatim         TEXT,
    decision_md_anchor TEXT,
    fence            INTEGER NOT NULL DEFAULT 0,
    inspector_id     TEXT
);
INSERT INTO ticket_gate_new (id, ticket_id, gate, inspector, outcome, at,
                             verbatim, decision_md_anchor, fence, inspector_id)
    SELECT id, ticket_id, gate, inspector, outcome, at, verbatim,
           decision_md_anchor, fence,
           CASE WHEN inspector_id = '' THEN NULL ELSE inspector_id END
    FROM ticket_gate ORDER BY id;
DROP TABLE ticket_gate;
ALTER TABLE ticket_gate_new RENAME TO ticket_gate;
PRAGMA foreign_keys = ON;

PRAGMA user_version = 13;
