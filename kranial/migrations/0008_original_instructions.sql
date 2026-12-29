-- Original instructions — schema v8 (T-KRANIAL-RELEASE-PREP).
-- Forward-only, applied by the CLI migrate after v7. Idempotent by the
-- user_version guard in migrate().
--
-- ticket.original_instructions: the ticket's original instructions, stored
-- verbatim at add-ticket time (--instructions / --instructions-file).
-- ticket.original_instructions_sha256: hex SHA-256 of that text (empty
-- when no instructions were stored). Existing rows keep '' / '' — the
-- packet/resume preamble reports present=false for them instead of
-- inventing text. Instructions are surfaced only on explicit resume /
-- trigger (resume --reason compaction|dropped-ticket|explicit), bounded
-- and paged (see cmd_resume), never dumped whole by default.
-- No other table or column is touched.

PRAGMA foreign_keys = ON;

ALTER TABLE ticket ADD COLUMN original_instructions TEXT NOT NULL DEFAULT '';
ALTER TABLE ticket ADD COLUMN original_instructions_sha256 TEXT NOT NULL DEFAULT '';

PRAGMA user_version = 8;
