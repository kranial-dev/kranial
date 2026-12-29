-- Marker registry — schema v9 (T-KRANIAL-MARKER-PATCHER).
-- Forward-only, applied by the CLI migrate after v8. Idempotent by the
-- user_version guard in migrate().
--
-- Extends agent_profile (the existing seat registry, v5) with the pinned
-- local variables and last-applied marker state for the deterministic
-- #kranial marker patcher. Existing rows keep '' / 0 defaults: a seat
-- registered before v9 has no pinned variables yet, so the patcher
-- refuses to inject until they are supplied exactly (no guessing).
-- soul_path / agents_path (v5) stay untouched; marker_target_path is the
-- single file the patcher manages for the seat (a Souls.md or AGENTS.md
-- path). marker_version / marker_hash record the block last written by
-- the patcher (0 / '' when never patched); uninstall clears them back
-- to 0 / '' but never removes the registry row or the database.
-- No other table or column is touched.

PRAGMA foreign_keys = ON;

ALTER TABLE agent_profile ADD COLUMN db_path TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN cli_invocation TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN holder TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN marker_target_path TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN marker_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agent_profile ADD COLUMN marker_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN marker_updated_at TEXT NOT NULL DEFAULT '';

PRAGMA user_version = 9;
