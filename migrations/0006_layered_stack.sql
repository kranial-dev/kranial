-- Kranial layered stack model — schema v6 (T-KRANIAL-STACK-V2, 2026-12-26).
-- Forward-only, applied by the CLI migrate after v5. Idempotent by the
-- user_version guard in migrate() (v5 precedent). The CLI sets PRAGMA
-- user_version after executescript; the trailing pragma below matches that.
--
-- Layers (harness, runtime, endpoint, engine, model) are kept SEPARATE: a
-- runtime binary (e.g. the `claude` CLI) never implies an engine, and an
-- unprobed layer stays 'unknown' rather than guessed. Each layer carries
-- name, version (nullable), provenance
--   detected | probed | config | user-confirmed | unknown
-- and confidence 0.0-1.0. The authoritative per-layer record is layers_json
-- (JSON object keyed by layer); flattened columns mirror it for SQL/dashboard
-- convenience and legacy v5 fields (harness, model, engine_name, ...) stay.
--
-- agent_profile: runtime/endpoint/engine columns + layers_json per seat.
-- stack_snapshot: runtime/endpoint/model flattened columns + layers_json
--   on every capture (append-only, as before).

PRAGMA foreign_keys = ON;

ALTER TABLE agent_profile ADD COLUMN runtime          TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN runtime_version  TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN endpoint_url     TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN endpoint_protocol TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN engine           TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN engine_version   TEXT NOT NULL DEFAULT '';
ALTER TABLE agent_profile ADD COLUMN layers_json      TEXT NOT NULL DEFAULT '{}';

ALTER TABLE stack_snapshot ADD COLUMN runtime_name     TEXT NOT NULL DEFAULT '';
ALTER TABLE stack_snapshot ADD COLUMN runtime_version  TEXT;
ALTER TABLE stack_snapshot ADD COLUMN endpoint_url     TEXT NOT NULL DEFAULT '';
ALTER TABLE stack_snapshot ADD COLUMN endpoint_protocol TEXT NOT NULL DEFAULT '';
ALTER TABLE stack_snapshot ADD COLUMN model_name       TEXT NOT NULL DEFAULT '';
ALTER TABLE stack_snapshot ADD COLUMN layers_json      TEXT NOT NULL DEFAULT '{}';

PRAGMA user_version = 6;
