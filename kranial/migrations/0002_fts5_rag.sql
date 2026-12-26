-- Transcendence RAG layer — schema v2 (T-RAG-FTS, 2026-12-24).
-- FTS5 (external-content) indexes over `episode` and `decision`, kept in sync
-- by triggers. Applied by tools/script/sqlite_ledger.py migrate after v1.
-- Idempotent: IF NOT EXISTS throughout; safe to re-run on an already-v2 DB
-- (the CLI skips it once user_version >= 2).
--
-- episode  : a dated production-history entry (e.g. one STATE/DECISIONS.md
--            section). decision: a gate ruling / canon-method decision,
--            typically a ticket_gate verbatim, promotable to canon text.
-- FTS tables are external-content (content=<table>, content_rowid=id) so
-- there is exactly one source of truth; triggers below are the only writers
-- to the FTS tables. Search via:  sqlite_ledger.py precedents "<fts5 query>"

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS episode (
    id        TEXT PRIMARY KEY,
    date      TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL,
    body      TEXT NOT NULL DEFAULT '',
    source    TEXT NOT NULL DEFAULT '',
    ticket_id TEXT REFERENCES ticket(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS decision (
    id        TEXT PRIMARY KEY,
    date      TEXT NOT NULL DEFAULT '',
    author    TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL,
    body      TEXT NOT NULL DEFAULT '',
    verbatim  TEXT,
    source    TEXT NOT NULL DEFAULT '',
    ticket_id TEXT REFERENCES ticket(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_episode_date   ON episode (date);
CREATE INDEX IF NOT EXISTS idx_decision_date  ON decision (date);
CREATE INDEX IF NOT EXISTS idx_decision_ticket ON decision (ticket_id);

CREATE VIRTUAL TABLE IF NOT EXISTS episode_fts USING fts5(
    title, body,
    content = 'episode', content_rowid = 'rowid',
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE IF NOT EXISTS decision_fts USING fts5(
    title, body, verbatim,
    content = 'decision', content_rowid = 'rowid',
    tokenize = 'unicode61 remove_diacritics 2'
);

-- External-content FTS5 needs triggers to stay in sync (fts5 docs).
CREATE TRIGGER IF NOT EXISTS episode_fts_ai AFTER INSERT ON episode BEGIN
    INSERT INTO episode_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS episode_fts_ad AFTER DELETE ON episode BEGIN
    INSERT INTO episode_fts(episode_fts, rowid, title, body)
        VALUES ('delete', old.rowid, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS episode_fts_au AFTER UPDATE ON episode BEGIN
    INSERT INTO episode_fts(episode_fts, rowid, title, body)
        VALUES ('delete', old.rowid, old.title, old.body);
    INSERT INTO episode_fts(rowid, title, body) VALUES (new.rowid, new.title, new.body);
END;

CREATE TRIGGER IF NOT EXISTS decision_fts_ai AFTER INSERT ON decision BEGIN
    INSERT INTO decision_fts(rowid, title, body, verbatim)
        VALUES (new.rowid, new.title, new.body, new.verbatim);
END;
CREATE TRIGGER IF NOT EXISTS decision_fts_ad AFTER DELETE ON decision BEGIN
    INSERT INTO decision_fts(decision_fts, rowid, title, body, verbatim)
        VALUES ('delete', old.rowid, old.title, old.body, old.verbatim);
END;
CREATE TRIGGER IF NOT EXISTS decision_fts_au AFTER UPDATE ON decision BEGIN
    INSERT INTO decision_fts(decision_fts, rowid, title, body, verbatim)
        VALUES ('delete', old.rowid, old.title, old.body, old.verbatim);
    INSERT INTO decision_fts(rowid, title, body, verbatim)
        VALUES (new.rowid, new.title, new.body, new.verbatim);
END;

-- Rebuild once in case rows pre-date the FTS tables on a re-run.
INSERT INTO episode_fts(episode_fts) VALUES ('rebuild');
INSERT INTO decision_fts(decision_fts) VALUES ('rebuild');

PRAGMA user_version = 2;
