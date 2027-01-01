# Driver poll — `kranial poll` / `python -m kranial.poll`

Deterministic, code-only detection pass (no model in the loop). Poll
sources: `GET /v1/agents` (status / turnStartedAt / queuedMessages),
project DB open tickets with lease heartbeat/expiry and checkpoint age,
and `/v1/agents/{id}/pending` when an agent is non-ready. The DB is
opened read-only (`mode=ro`) and never held across the interval; the
only write a non-dry-run pass makes is the history file (below).

Poll emits kind/action only. An orchestrator/harness consumes the JSON
log line's `actions[]` and executes (wake + resume, interrupt +
redispatch, cancel wait + resume, nudge, or escalate). Poll calls no
`send_message`, `claim`, `heartbeat`, or checkpoint APIs.

## 1. Discover

```sh
python -m kranial.poll --dry-run --db <scratch> --now <ISO> --agents-json <file>
kranial poll --dry-run --db <scratch> --now <ISO> --agents-json <file>
```

Both print one JSON log line and write nothing (dry-run writes no
history file and does not touch the DB). `kranial poll` is the same
single pass via the CLI; global `--db` wins over the poll-level `--db`,
then `--config`'s `db_path`. `--once` is explicit only — it is the
only mode (omitting it is also a single pass). Exit codes: `0` success,
`2` invalid `--now`, missing db, or live mode without credentials.

Dry-run needs no config. Live mode requires `--url-file`/`--token-file`
or `--config` and stops (exit 2) without them — never a fallback.
Secrets are never printed: presence/length only
(`describe_credentials` / `describe_config`).

## 2. Configure

`--config` JSON keys: `base_url`, `token`, `db_path`.
`--url-file` / `--token-file` (`automation/url`, `automation/token`)
override config. `--enablement` reports department name + `enabled`
flag only.

History file: `<db_path>.parent / "poll-history.json"` (next to the DB
actually read; derived from the resolved `db_path`, never from `cwd`).
Versioned JSON (`version: 1`, `updated_at`, per-ticket
`restarts`/`last_signature`/`last_action_at`/`cooldown_until`/
`failed_wakeups`/`consecutive_failed_wakeups`/`last_outcome`/
`baseline`/`interventions`, last 20 interventions per ticket). Writes
are atomic: `poll-history.json.tmp.<pid>` in the same directory,
`flush()` + `os.fsync()`, then `os.replace`. A corrupt file
(unparseable JSON, non-dict root, or non-dict `tickets`) is renamed to
`poll-history.json.corrupt-<UTC stamp>` (counter appended if needed),
`corrupt: true` is set in the log record, and the poll starts from
`{}`. `restarts` is a lifetime cap per ticket until a human/lead
clears the history — progress does not reset it. One poll process at
a time (single-writer; no locking).

## 3. Enable

Opt-in per project/routine: a routine runs `kranial poll --once` (or
the `-m kranial.poll` form) on the cadence from the record's
`interval_seconds` — 60 s active, 3600 s idle (`next_interval`).
Poll itself is read-only on the DB; the only write is the history
file. A future loop sleeps `interval_seconds` between passes and
re-reads history from disk each pass.

## 4. Quiet hours

02:00–05:00, configurable / default timezone (current build
defaults to Asia/Singapore/SGT in code) (`QUIET_START_HOUR_SGT` /
`QUIET_END_HOUR_SGT`, computed from UTC). Active (OPEN, non-standing)
tickets keep polling + recovery; standing tickets are `log_only`
unless `overnight_approved` (see §5). Cadence class is `quiet-hours`
regardless of open count.

## 5. Standing / `overnight_approved`

Markers from the latest checkpoint state (`standing: true` /
`overnight_approved: true`) or the exact instruction lines
`standing: true` / `overnight_approved: true`.

Standing = long-cadence, excluded from the active count
(`is_active_ticket`, `next_interval`). `overnight_approved` exempts a
standing ticket from quiet-hours `log_only` treatment only: standing +
overnight-approved recovers normally in quiet hours; standing alone is
`log_only`; overnight-approved alone (non-standing) is unchanged. The
marker changes no other behaviour (not cadence class, not TTL).

## 6. Costs / limits

One `GET /v1/agents` per pass plus one `GET /v1/agents/{id}/pending`
per non-ready agent; no model in the detection loop. Limits:
`MAX_RESTARTS=2` (durable via history; identical signature dedups
first), `COOLDOWN_SECONDS=900` (re-emission of the same
ticket/kind/signature is held; a different signature is not
suppressed), `PARKED_IDLE_SECONDS=900`, `NEVER_CLAIMED_BUDGET_SECONDS=1200`,
per-ticket `ttl_seconds` checkpoint override, intervention history cap
20/ticket. Two verified wakeups without progress escalate with
`failed_wakeups=<n>` and the emission baseline in the reason; the
next poll verifies progress by checkpoint seq/time advance, fence
advance, or heartbeat + expiry advance.

## 7. False-positive guards

- Fresh heartbeat left alone however long (lease unexpired, heartbeat
  within the ticket's TTL).
- Per-ticket TTL judged from the checkpoint, not the 900 s default.
- Checkpoint-progress check before any restart; a live wait (checkpoint
  fresh and counterpart pending) suppresses other detectors — a stale
  checkpoint falls through to stalled / never-claimed / parked-idle.
- Identical-signature dedup; cooldown suppresses only the signature
  that set it.
- `needs-person` escalates immediately, never auto-answered.
- Interrupt ownership-scoped (agent working on the ticket);
  reclaim + fence-bounce is fallback only.
- Counterpart-done verified from DB/packet data only (PASS status,
  APPROVED latest gate, or checkpoint `stage`/`next_step` `done`) —
  never from status text.
- Dispatch age for never-claimed is date-granularity from
  `created_date` — ±1 day uncertainty.
- Executor contract: each action carries `assignee`, `holder`, `fence`,
  and a `baseline` (`latest_checkpoint_at`, `heartbeat_at`,
  `expires_at`, `fence`, `checkpoint_seq`); the executor re-verifies
  the signature against current DB state before acting and drops a
  stale emission.
