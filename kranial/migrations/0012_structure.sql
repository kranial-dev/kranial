-- Ticket structure — schema v12 (T-KRANIAL-STRUCTURE-1A).
-- Forward-only, applied by migrate() after v11. Idempotent by the
-- user_version guard in migrate().
--
-- Storage only in 1A: parent/kind/dependency/deliverable/auto-close/
-- supersedes/schedule fields on ticket, plus ticket_gate.inspector_id
-- (additive; the existing inspector and gate command are unchanged and
-- inspector_id is unpopulated). Existing acceptance column is reused.
-- claim enforcement of depends_on is 1B.

PRAGMA foreign_keys = ON;

ALTER TABLE ticket ADD COLUMN parent_id TEXT REFERENCES ticket(id) ON DELETE RESTRICT;
ALTER TABLE ticket ADD COLUMN kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('task', 'parent', 'instance', 'qa', 'publish', 'standing'));
ALTER TABLE ticket ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]';
ALTER TABLE ticket ADD COLUMN deliverable TEXT NOT NULL DEFAULT '';
ALTER TABLE ticket ADD COLUMN auto_close INTEGER NOT NULL DEFAULT 0 CHECK (auto_close IN (0, 1));
ALTER TABLE ticket ADD COLUMN supersedes TEXT NOT NULL DEFAULT '';
ALTER TABLE ticket ADD COLUMN schedule_routine_id TEXT NOT NULL DEFAULT '';
ALTER TABLE ticket_gate ADD COLUMN inspector_id TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_ticket_parent ON ticket (parent_id);

PRAGMA user_version = 12;
