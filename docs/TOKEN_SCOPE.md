# Token scope — what leaves the machine, and what a model ever sees

Kranial is **stdlib-only Python, one SQLite file, no daemon, no telemetry**.
This document pins, per command group, (a) network access, (b) DB access
(read-only vs write), and (c) what an LLM/agent harness will actually ingest
when it runs the command. If a command is not listed here, it does not exist
yet — do not assume scope by analogy.

Conventions: `--db` > `$KRANIAL_DB` > `$KRANIAL_PROJECT_DB` > config `db` >
`<home>/data/kranial.sqlite`. All timestamps SGT. `--json` output is the
machine form; plain output is the human form. Both are **local stdout** —
nothing is uploaded by Kranial itself.

## Global rules

1. **No background processes.** Every invocation is one foreground process
   that exits. Nothing polls, retries in a loop, or watches the DB.
2. **No paid services, no embeddings.** Precedents use SQLite FTS5 + BM25 (schema reserved, capture not shipped — search only).
   Search quality costs zero tokens beyond whatever the harness reads back.
3. **The harness decides token cost.** Kranial prints; the calling agent
   decides whether stdout enters context. `--limit N` (dashboard, agent,
   precedents) and `--json` exist to bound that. A full `resume` prints one
   checkpoint's canonical state — the minimum needed to continue.
4. **Evidence is hashed, not embedded.** `evidence add` stores path, bytes,
   and sha256 computed from the file; file contents are never copied into
   the DB. A consumer must open the path itself to see content.
5. **Checkpoints store state JSON verbatim** (canonicalised: sorted keys,
   compact separators). Whatever a seat puts in `--state-json` /
   `--state-file` is exactly what a later `resume` returns — keep secrets
   out of checkpoint state; the DB is a local file, not a vault.

## Network exceptions (only these two probe anything)

| Command | Network | What it touches |
|---|---|---|
| `detect` | Yes, read-only probes (2 s timeout) | `GET /health`, `/models`, `/v1/models` on configured endpoint candidates only. No request bodies, no credentials sent beyond the configured env. |
| `stack capture` | Yes, via `detect` probes | Same probes as `detect`; additionally records local hardware (GPU/RAM/CPU via `platform`/`subprocess` where available). |
| `setup --plan` | Same as `detect` when hardware is probed | Read-only plan; touches nothing unless `--out` is given (writes only that file). |

Every other command is **offline by construction**: no socket is opened.
`update`, `archive`, and `setup` write files locally only.

## Read-only commands (never create or mutate the DB)

These open the DB via a read-only connection (`_ro_conn`); a missing DB is
an error, never an implicit create.

| Command | Reads | Emits for a model |
|---|---|---|
| `status` | table counts, user_version | counts only |
| `dashboard [--json]` | all tables (limit-bounded, latest-first) | HTML or full JSON incl. `metrics` + `sweep` sections |
| `metrics [--json] [--baseline FILE]` | all lifecycle tables (aggregates) | counts, deltas vs baseline; no state JSON, no verbatim gate text |
| `sweep [--json]` (dry-run default) | lease + ticket + checkpoint tables | findings lists; writes nothing unless `--release-expired` |
| `resume --ticket T` | lease + latest checkpoint | lease state + latest checkpoint state (hash-verified) |
| `precedents "<query>"` | FTS5 episode/decision indexes | snippets (≤12 words context) + BM25 rank, limit-bounded; search only, capture not shipped |
| `agent list/show`, `stack list/show` | agent_profile / stack_snapshot | registry rows as stored |
| `roles list/show/topology` | static role contracts (no DB needed for list/show) | contract text |
| `ticket schema/lint` | stdin/file text | schema / lint verdicts |
| `gatekeeper show` | gatekeeper_profile | configured name |
| `guide show/path` | bundled package file | guide text / paths |

## Write commands (touch the DB or home directory)

| Command | Writes | Notes |
|---|---|---|
| `migrate` | schema migrations (forward-only, idempotent) | never rewrites history rows |
| `add-ticket` | one `ticket` row per id (re-registration updates in place) | first registration keeps created_date/assignee |
| `claim` / `heartbeat` / `release` | `lease` rows (TTL default 900 s) | holder-only; expired leases need re-claim |
| `checkpoint` | `checkpoint` row with canonical state + sha256 | `--require-lease` rejects non-holder/expired |
| `close` | final `stage:"done"` checkpoint + ticket status/gate/closed_date + lease release (one transaction) | requires unexpired lease, prior checkpoint, ≥1 gate row |
| `evidence add` | `evidence` row (path/bytes/sha256/kind) | append-only; missing path fails |
| `gate` | `ticket_gate` row (gate, inspector, outcome, verbatim) | HUMAN `--verbatim` mandatory by convention |
| `agent add` | `agent_profile` row | seat registry only |
| `stack capture` | `stack_snapshot` row (append-only) | see network note above |
| `setup` | home layout, `config.json`, migrates | `--dry-run` writes nothing; `--gatekeeper` seeds the HUMAN name |
| `update` | migrates with backup first (`--confirm` to apply; `--rollback` restores latest backup) | gated; never runs silently |
| `archive` | verified snapshot export to `--out` | `--dry-run` prints plan only |
| `guide install` | `<home>/KRANIAL_SEAT_GUIDE.md` (package data copy) | idempotent; `--force` overwrites. `show`/`path` write nothing |

## Environment variables that change scope

- `KRANIAL_DB`, `KRANIAL_PROJECT_DB` — DB location (see precedence above).
- `KRANIAL_GATEKEEPER` — HUMAN gate inspector fallback (DB profile > env >
  config > `HUMAN`).
- `KRANIAL_DASHBOARD_OUT` — default dashboard output path.
- `KRANIAL_HEARTBEAT_THRESHOLD_MINUTES`, `KRANIAL_AGE_THRESHOLD_HOURS` —
  stalled/sweep thresholds (defaults 30 / 24). `metrics` is threshold-free.
- Endpoint variables used by `detect` probes (see README "Agents & stack"):
  `OPENAI_COMPAT_URL` / `OPENAI_COMPAT_API_KEY` and `OMB_*` variants where
  configured. Only the endpoint candidate being probed receives a request.

## What a model should NOT be fed

- Raw `dashboard --json` on a large DB (use `metrics --json` for aggregates,
  `--limit` for lists).
- Full evidence file contents when the hash + kind already proves the point.
- Checkpoint state containing secrets (see rule 5) — redact before checkpoint.
- `setup --plan` JSON wholesale; read `decision` + `steps` only.

## Verification

```bash
python -m kranial --db <scratch>.sqlite metrics --json   # aggregates only
python -m kranial --db <scratch>.sqlite sweep --json     # dry-run, no writes
python -m kranial --db <scratch>.sqlite dashboard --json # includes metrics+sweep
python -m kranial guide path --home <scratch-home>       # no DB touched
```

No command in this version sends data to any host other than a locally
configured endpoint probed by `detect` / `stack capture`.
