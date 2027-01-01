# Kranial (alpha)

[![CI](https://github.com/kranial-dev/kranial/actions/workflows/ci.yml/badge.svg)](https://github.com/kranial-dev/kranial/actions/workflows/ci.yml)

CI runs the test suite on Python 3.10, 3.11, 3.12, and 3.13.

> **Status: alpha, version `0.1.0a23`. Community-supported. No support
> commitment and no SLA.** Expect rough edges and breaking changes between
> alpha releases. Issues and pull requests are welcome; response times are
> best-effort.

Kranial is **persistent work infrastructure for autonomous agents —
continuity, coordination, liveness, and governance**. It is not durable
memory alone, and it is not a harness: it sits underneath any agent
harness and records, in one local SQLite database, the tickets, leases,
checkpoints, evidence, and gates that let work survive compaction,
crashes, restarts, and stack swaps — and let a second seat take over
without chat history.

Adoption is additive. Keep your harness, runtime, endpoint, engine, and
model; Kranial records them as separate stack layers and adds the ledger
beside them. No existing tool needs to be replaced for Kranial to be
useful.

## Problem

Agent work fails at boundaries chat cannot see:

- **Compaction** discards the facts a task was built on. The next turn
  re-derives, contradicts, or silently drops earlier decisions.
- **A crash or restart** loses the lease, the next step, and the proof
  that a step finished. A new process starts from zero — or worse, from
  a guess about what was done.
- **Several seats, one job.** Without recorded order, ownership, and
  approval, seats duplicate work, overwrite each other, or finish work
  nobody checked.
- **Liveness is invisible.** A worker that stopped, is waiting on a
  counterpart, or never started looks identical from chat: nothing new.
  "Still working?" has no evidence-based answer.
- **Approval lives in chat.** Who approved what, on which evidence, and
  under which fence cannot be reconstructed after the session ends.

Kranial makes each of these a recorded, hash-checked fact in the
database instead of a claim in chat.

## How it works

One SQLite ledger, one lease per active ticket, hash-verified
checkpoints, and gates recorded by a seat other than the worker. The
CLI and the MCP typed tools share the same core; enforcement lives in
that core, not in any one harness.

### The ledger

- Tickets, leases, checkpoints, evidence, gates, stack captures, and
  recorded decisions live in a single SQLite file
  (`<home>/data/kranial.sqlite` by default; `--db` / `$KRANIAL_DB` /
  `config.json` override it). Schema migrations are forward-only and
  idempotent. `connect()` validates the SQLite header and runs
  `PRAGMA integrity_check` before writing; a non-DB or corrupt file
  fails with one clean error and is left byte-for-byte unchanged.
- No third-party dependencies: the CLI uses only the Python standard
  library, including its built-in `sqlite3`. The `sqlite3`
  command-line tool is not required.
- `status` reports the resolved DB path, `user_version`, and row
  counts. `verify` re-checks the ledger read-only (see below).
  The current schema version is 13: migration v12 added the ticket
  structure fields (`parent_id`, `kind`, `depends_on`, `deliverable`,
  `auto_close`, `supersedes`, `schedule_routine_id`) and
  `ticket_gate.inspector_id`; migration v13 added the relational
  `ticket_dependency` table and made `inspector_id` nullable.

### Parent and child tickets

Long, risky, or multi-step jobs use one parent ticket per job. The
parent keeps the order: the original request is stored verbatim, and
the orchestrator's reading, assumptions, and decisions are recorded
separately, step by step, as work is broken down, handed out, checked,
and gated.

- The parent holds the **coordination lease only**; it does the
  production work through children.
- Each child names its parent and is one atomic deliverable, claimed
  and checkpointed by exactly one worker.
- The parent closes at the final human gate, only once every child has
  been checked from disk — evidence re-hashed, not taken on trust.
  Closing a parent with unfinished children needs an explicit
  `--force-orphan` with a recorded `--force-orphan-verbatim`.

Ticket structure (schema v12, dependency table in v13) is stored on
the ticket row itself. `add-ticket` accepts `--parent-id`, `--kind`
(`task`, `parent`, `instance`, `qa`, `publish`, `standing`; default
`task`), `--depends-on` (a JSON array of ticket ids), `--deliverable`,
`--auto-close` (0/1), `--supersedes` (one predecessor ticket id), and
`--schedule-routine-id`. `ticket.depends_on` is mirrored in the
relational `ticket_dependency` table, which claim reads as the source
of truth: claim is blocked until every dependency is `PASS` (unknown
ids also block), and a dependency cycle is a dispatch error, not a
claimable ticket. `ticket children` and `ticket rollup` (alias:
`parent rollup`) report a parent's direct children read-only;
`ticket retry` creates a retry ticket superseding a prior failure;
`ticket cancel` closes or releases the open children of a standing
parent, then records the parent gate. With `auto_close` set, an
`APPROVED` gate on a ticket whose latest checkpoint stage is `done`
re-hashes the latest evidence per path and closes the ticket in the
same transaction — the close is still gate-before-close, never
automatic on checkpoint alone.

Depth: [`docs/parent-tickets.md`](docs/parent-tickets.md).

### Leases and fencing

A claim is the first action on a fresh ticket — no claim, no work.

- `claim --ticket <id> --holder <seat>` takes a lease with a TTL
  (default **900 s**) and prints the expiry and a **fencing token**.
  The fence is per-ticket, monotonic, issued at every claim (first,
  handover, expiry reclaim, same-holder re-claim). Heartbeat preserves
  it; release never resets it.
- `checkpoint`, `evidence`, `gate`, and `close` all require the
  matching `--fence` while a lease is active. A missing or older fence
  is rejected with **no row written** — a stale writer cannot
  overwrite newer work after losing the lease.
- `heartbeat` renews the lease during silent steps with no completed
  step to checkpoint; it fails on an already-expired lease, which is
  the signal to reclaim and resume instead of writing under a dead
  lease. A final checkpoint with `"handover": true` releases the lease
  in the same transaction, so the next seat claims immediately with a
  higher fence.
- Default lease TTL is set at setup from the longest silent wait a job
  can have (answer + 300 s buffer, never equal); blank or unknown
  keeps 900 s. See "Long-workflow exceptions" below for per-claim
  overrides.

### Checkpoints and packets

- Checkpoint **after every completed step** — never mid-step, never
  before compaction. The previous completed-step checkpoint is the
  resume point; a compaction just resumes from it.
- State is canonicalised and stored with its SHA-256 (`state_sha256`)
  and a contiguous `seq`. A claim or checkpoint without its hash is
  not done.
- `packet --ticket <id> [--json]` is the bounded, deterministic
  prebuilt view for a fresh or compacted session: id, assignee,
  attempt, status, policy, named gate, original instructions (bounded
  and paged, with SHA-256), the **latest checkpoint only** (seq, hash,
  next step), lease/fence state, and evidence references (path +
  computed hash, never contents). Never dump the whole ticket or DB
  into context.
- `resume --ticket <id> --reason fresh|compaction|dropped-ticket|explicit`
  reconstructs state from the DB file alone in a new process: verify
  every `done` output against its evidence hash, check the lease, then
  continue at the checkpointed `next_step` only.

### Evidence and verify

- `evidence add --ticket <id> --path <path> --kind <report|raw|extract|preview|qa|screenshot|log>`
  computes `bytes` and `sha256` from the file itself; a missing path
  fails the record. Evidence rows are append-only facts — a superseded
  file gets a new row, never an edit.
- `verify --ticket <id> [--json] [--run-checks]` is read-only and
  writes nothing (no lease renewal). It checks, in order: ticket
  exists; every evidence file exists and re-hashes to its recorded
  values; checkpoint seqs are contiguous from 1 and every stored
  state re-hashes; lease/fence state (unexpired active lease, latest
  checkpoint fence matches the active fence); gate state; and
  acceptance checks. By default nothing is executed — acceptance is a
  presence check. With `--run-checks`, only commands recorded as
  acceptance checks run, via the shell in the caller's working
  directory: record only commands from sources already trusted to
  write the ticket row or the latest checkpoint.
- Worker self-QA is evidence, not a gate. A model handles verify
  exceptions only — re-run `verify` after fixing; never approve from
  chat.

### Gates

Gates are named approval points recorded in the database, in order,
one row per gate passed:

1. **REVIEWER** first — inspection against evidence from disk.
   REJECTED names the exact failed check and returns the ticket to
   the worker for a re-claim and re-checkpoint.
2. **LEAD** only for method sign-off / before a v4 attempt.
3. **HUMAN** last, where reserved (canon, method, visual approval,
   batches, promotion, spending, merge). `--verbatim` is mandatory
   for HUMAN outcomes.

With an active lease, an APPROVED gate requires an explicit
`--inspector` distinct from the claim holder; the gate validates the
fence and an unexpired lease, not the holder. `close` is atomic — final
`stage: "done"` checkpoint, ticket status/gate/closed date, and lease
release in one transaction — and requires an unexpired holder lease,
at least one prior checkpoint, and at least one gate row. A worker
never records its own acceptance gate and stops at the named gate.

Gate honesty, in detail:

- The `--inspector` value is a recorded claim, not authentication —
  the same trust boundary as `holder` (see "Security boundary").
  The single exception is an `instance` ticket's LEAD gate: the
  holder may inspect it only with an explicit `--self-gate`, which
  is recorded with the gate.
- `ticket_gate.inspector_id` (schema v12) is additive and
  unpopulated by the current `gate` command, so the `inspector`
  name stays the authority. Migration v13 made the column nullable
  and converted legacy empty strings to `NULL`; non-empty values
  are preserved as-is, and legacy rows are not backfilled or
  reinterpreted.

### Status dimensions

A ticket's state is three separate dimensions, never merged into
one field:

1. **Stored status** — the `ticket.status` column as written.
2. **Derived status** — computed from the lease, the latest
   checkpoint, and gate rows only: `CLAIMED` when an unexpired
   active lease exists, regardless of stage; `REVIEW` when no
   active lease exists and the latest checkpoint stage is `done`
   or a handover and no `APPROVED` gate row exists; otherwise
   `OPEN`.
3. **Named gate plus latest gate outcome** — the ticket's named
   gate and the most recent `ticket_gate` outcome (or none).

`packet --ticket <id> [--json]` reports all three dimensions, and
`profile show` reports them per ticket (or for one ticket with
`--ticket <id>`). A derived status of `REVIEW` means work is
recorded as done but not yet gated — it is not an approval.

### Profile and ticket skeletons

`kranial profile show` is a read-only aggregation of version,
schema version, safe config values, registered agents, the
resolved gatekeeper (name and source), and the status dimensions
above. It opens the DB read-only and writes nothing. Secret
handling is by presence only: secret-bearing config keys are
listed by key name, and no environment variable or secret value
is ever printed. Signing is reference-only — no signing key is
stored in the DB or config; evidence identity is the SHA-256 of
the file bytes, computed by the CLI. It is built for one laptop:
one local database, one trusted set of people running it.

`kranial ticket new --ticket <id> --parent-id <id> --kind <kind>
--deliverable <path> --acceptance <command>` emits a reference-only
skeleton of at most 800 characters — parent, kind, deliverable,
and acceptance command. It writes no DB row, accepts no
instructions, and re-quotes none: the parent ticket stays the
source of the original request.

### MCP: seven typed tools

The canonical write path alongside the CLI is the local, stdio
newline-delimited JSON-RPC MCP server (`kranial mcp`, protocol
`2024-11-05`), with exactly seven typed tools:

| Tool | Purpose |
|---|---|
| `kranial_claim` | Claim a lease; returns expiry and fencing token |
| `kranial_heartbeat` | Renew a lease, fence preserved |
| `kranial_checkpoint` | Checkpoint a completed step, `--require-lease` semantics |
| `kranial_evidence` | Record hash-verified evidence |
| `kranial_gate` | Record a gate verdict |
| `kranial_verify` | Read-only verify |
| `kranial_packet` | Bounded packet for resume / pre-tool checks |

Enforcement (lease, fence, hash, gate rules) is in the shared core
behind both the CLI and these tools; the OpenCode adapter adds no
lifecycle logic of its own. Depth: [`docs/MCP.md`](docs/MCP.md) and
[`docs/OPENCODE.md`](docs/OPENCODE.md).

### Poll loop and the action contract

Detection is code only — no model in the loop. `kranial poll --once`
(or `python -m kranial.poll`) makes one deterministic pass:

- **Sources:** agent status / `turnStartedAt` / queued messages, open
  project tickets with lease `heartbeat_at` / `expires_at` and
  checkpoint age, and pending state for non-ready agents. The DB is
  opened read-only (`mode=ro`) and never held across the interval.
  Agent status gates which detectors can fire and adds escalation
  only; queued messages and turn timestamps never count as progress.
- **Poll emits `kind` / `action` only.** It calls no `send_message`,
  `claim`, `heartbeat`, or checkpoint API. An orchestrator or harness
  consumes the JSON log line's `actions[]` and executes.
- **Action contract.** Each action carries `assignee`, `holder`,
  `fence`, and a `baseline` (`latest_checkpoint_at`, `heartbeat_at`,
  `expires_at`, `fence`, `checkpoint_seq`). The executor re-verifies
  the signature against current DB state before acting and drops a
  stale emission. History is a versioned JSON file next to the DB,
  written atomically, one poll process at a time.

Cadence: 60 s when any active (non-standing) ticket is open, 3600 s
when none are. Standing tickets (`"standing": true` in the latest
checkpoint state or in the original instructions) are a long-cadence
class, excluded from the active count; `overnight_approved` exempts a
standing ticket from quiet-hours (02:00–05:00, configurable;
default timezone — current build defaults to Asia/Singapore/SGT in
code) `log_only` treatment only, and changes nothing else.

Depth: [`docs/POLL.md`](docs/POLL.md).

### OpenCode enforcement

OpenCode v2.7.0 is the pinned harness target. Two layers, both thin
over the shared core:

1. **Pre-tool check** (`kranial adapter check`): before a mutating
   tool call, read `kranial packet --ticket <id> --json` and assert an
   active unexpired lease held by this holder, a matching fence, and a
   latest checkpoint that is not terminal/gated-past. **Fail-closed**
   for mutations (no lease, unknown ticket, missing/stale fence,
   expired lease, or packet error → block; claim/reclaim first) and
   **fail-open** for pure reads (`read` / `grep` / `glob`, `packet`,
   `verify`, `status`, `ticket list`, diagnostics), so a dead lease
   cannot deadlock diagnosis.
2. **Shell wrapper** (`scripts/kranial-opencode.ps1`,
   `kranial adapter wrap`): route shell Kranial calls through

   ```sh
   kranial project run --home <project-home> -- kranial <command>
   ```

   so the child resolves `KRANIAL_HOME` / `KRANIAL_DB` and never the
   default DB. The wrapper rejects `checkpoint` without
   `--require-lease` / `--fence` and `gate` / `close` / `evidence add`
   without `--fence` before the core runs, then runs the pre-tool
   check, then the command.

Honest limits: no `hook` subcommand exists in OpenCode v2.7.0 and
`plugin add` accepts only npm/Git specifiers, so no hook firing is
demonstrated in this install — any design depending on a hook is a
hypothesis until a published plugin's events are recorded. The
standalone native MCP server (`opencode mcp add --global kranial --
python -m kranial mcp --db <db>`) gives a standalone session the
lifecycle only, not harness dispatch or UI gates.

Depth: [`docs/OPENCODE.md`](docs/OPENCODE.md).

### Stalled-worker detection

Detection is Kranial-native: **heartbeat age, lease expiry, and
checkpoint age**, judged against the ticket's own TTL. Agent status
from the harness is a bonus only and never overrides a native fact.

| Kind | Condition | Action |
|---|---|---|
| `fresh-heartbeat` | Lease unexpired and heartbeat age < ticket TTL | `leave_alone` — however long the work takes |
| `stalled` | Agent `working` + lease expired + heartbeat age ≥ TTL + checkpoint not fresh | `reclaim_resume` — reclaim, resume from the latest checkpoint hash |
| `never-claimed` | `working` + unclaimed + dispatch age ≥ 1200 s (from `created_date`, date granularity, ±1 day) | `interrupt_redispatch` — interrupt (ownership-scoped) and redispatch; reclaim + fence-bounce is fallback only |
| `parked-idle` | Agent `ready` + no checkpoint advance for ≥ `max(900, TTL)` | `resume_nudge` |
| `stale-wait` | Wait recorded but stale (see below) | Falls through to stalled / never-claimed / parked-idle; a live wait suppresses the others |
| `needs-person` | Work needs a human | `escalate` immediately, never auto-answered |

Guards, all enforced before any restart or wake:

- A fresh heartbeat is left alone however long the ticket runs; a
  stale heartbeat with the lease still alive is only possibly
  stalled, an expired lease is dead and takeover-eligible.
- Per-ticket TTL is judged from the latest checkpoint, not the 900 s
  default (see below).
- Checkpoint-progress check before any restart: advance in checkpoint
  seq/time, fence, or heartbeat + expiry counts as progress; a live
  wait suppresses other detectors.
- Identical-signature dedup and a 900 s cooldown per signature; a
  different signature is not suppressed. Restarts are bounded by
  `MAX_RESTARTS=2` per ticket (durable in history, not reset by
  progress) — after two verified wakeups without progress, the next
  poll escalates with history instead of waking a third time.
- Counterpart-done is verified from DB/packet data only (PASS status,
  APPROVED latest gate, or checkpoint `stage` / `next_step` `done`) —
  never from status text.

Stale means wake, not answer: the executor wakes or interrupts the
worker, the worker reclaims and resumes from the last verified
checkpoint, and the next poll verifies progress against the emission
baseline before acting again.

### Long-workflow exceptions

Long work is not stalled work. Three explicit mechanisms keep a
correctly waiting or silently working ticket out of the detectors:

1. **Custom wait.** Record in checkpoint state:

   ```json
   {"waiting_for": "<counterpart ticket id>", "wait_status": "open"}
   ```

   A live wait — checkpoint fresh and the counterpart still pending —
   suppresses stalled / never-claimed / parked-idle. When the
   checkpoint goes stale, the wait falls through to the normal
   detectors; a `cancel_resume` action cancels the wait and resumes.
   Clear or supersede the wait with a new checkpoint when the
   counterpart lands.

2. **Per-claim TTL override.** A ticket with known silent work
   (generation, bake, batch) states its own TTL and passes
   `--ttl-seconds` on **claim**, on every **heartbeat**, and on
   checkpoint renewal — and records `"ttl_seconds": <int > 0>` in
   checkpoint state, which poll then judges against instead of the
   900 s default. Set the project `lease_ttl_seconds` at setup above
   the longest silent wait (answer + 300 s buffer, never equal).

3. **Heartbeat / checkpoint lease renewal.** A checkpoint renews the
   lease in the **same transaction** as the checkpoint write — proof
   of life, fence unchanged. A heartbeat renews it during awake
   silent steps with no completed step to checkpoint, and must run
   **at least every TTL/2** (≤450 s at the default TTL) so the lease
   is still yours when you resume. Heartbeat is holder-only and
   preserves the fence; an expired lease cannot be heartbeated —
   reclaim first, then resume, then re-checkpoint with
   `--require-lease` and the new fence.

The Production lifecycle rule that ties these together: silent work
must either heartbeat at least every TTL/2 or finish in a checkpoint
before expiry. If neither happens, poll is right to treat the worker
as stalled — the exception is recorded in advance, not argued after
the fact.

## Quickstart

Prerequisites: **Python 3.10+** (CI-tested on 3.10, 3.11, 3.12, and
3.13). No third-party dependencies. Use a venv (recommended):

```sh
python -m venv .venv && source .venv/bin/activate   # PowerShell: .venv\Scripts\Activate.ps1
# fish: python -m venv .venv && source .venv/bin/activate.fish
pip install --pre kranial          # or pin: pip install "kranial==0.1.0a23"
kranial --version                  # prints 0.1.0a23, exit 0
kranial --help
```

From a clone without installing, use `python -m kranial --help`
(or `python kranial.py --help`) instead — every `kranial …` command
below then runs as `python -m kranial …` / `python kranial.py …`.
On some systems the interpreter is `python3` instead of `python`.

### Model floor — read this first

Orchestration needs a capable model: a capable local model in the
Qwen4 / Glimmer-1.5-30B class — Qwen4 and Glimmer-1.5-30B named
explicitly as tested models / minimum known working — or a capable
API route. Future tested models will be added to this list as they
are proven. Weak small
models may fake-complete work, roleplay dispatch instead of
dispatching, or overwrite files and the database. Free API routes
work, but they have rate limits — plan dispatch around them. Trial
note: a weak 8B-class orchestrator faked dispatch and completion,
while capable routes passed end-to-end with gate, close, and lease
auto-release. The orchestrator is optional; the inspector is
optional but recommended for high-reliability or heavier tasks.

### Quickstart — five steps, in order

Do these in order. Stop conditions are part of each step: if a step
fails, fix that step before continuing — do not skip ahead.

1. **Install.** Install the CLI from PyPI (alpha):

   ```sh
   pip install --pre kranial   # or pin: pip install "kranial==0.1.0a23"
   kranial --version
   kranial --help
   ```

2. **Setup — creates `~/.kranial` and migrates the DB.** With no
   `--home`, `setup` resolves the home to `~/.kranial` (Windows:
   `%USERPROFILE%\.kranial`) and creates, under it, `data/`,
   `shared/jobs/`, `backups/`, and `archives/`, writes `config.json`
   (db=`<home>/data/kranial.sqlite`), and migrates that DB. Preview
   first — `--dry-run` writes nothing:

   ```sh
   kranial setup --dry-run
   kranial setup
   ```

   Expect `setup ok: db=<home>/data/kranial.sqlite migrated=[...]`.
   `setup` is idempotent: re-running fills only unset config
   defaults and never moves or renames an existing (adopted) DB.

3. **Install the guide.** Copy the bundled `KRANIAL_SEAT_GUIDE.md`
   into the home (`<home>/KRANIAL_SEAT_GUIDE.md`):

   ```sh
   kranial guide install
   kranial guide path
   ```

   `guide install` prints the destination with byte count and sha256;
   if the guide is already installed it reports that and writes
   nothing unless `--force` is given. If the guide is missing, STOP
   and report — do not improvise the lifecycle.

4. **Paste the Soul pointer.** Paste the exact three lines into each
   worker seat's standing instructions / `SOUL.md` / agent-profile
   instructions, above any role blocks, before assigning it a ticket.
   They are pinned in `KRANIAL_SEAT_GUIDE.md` §Soul pointer:

   ```text
   Kranial: on every ticket, claim your lease first, then check the ticket packet and original instructions. Preflight feasibility against context and tools; if the ticket cannot fit or tools are missing, stop before work and ask to re-scope or issue better tools. If explicitly resuming, continue from the last checkpoint hash and next step. If fresh, checkpoint after every completed step, record evidence with hash, continue immediately, and stop only at the named gate or deliverable. Retrieve checkpoints in bounded pages; never dump the whole ticket or DB into context.
   Fresh chat: if the user's whole message is only a short resume intent with no other task content, treat it as dropped-ticket resume only if exactly one open, not live-leased ticket exists for this seat; if multiple, list and ask; if none, ask what to continue; if lease is live elsewhere, warn before reclaiming.
   Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo (kranial-dev/kranial, main) before your first claim — lifecycle commands, checkpoint minimum, evidence/gate/close, contention, resume drill. If the guide is missing, STOP and report; do not improvise the lifecycle.
   ```

5. **First ticket smoke — claim, checkpoint, resume.** Create the
   ticket first, then claim, checkpoint, and resume in a new
   process. A claim or checkpoint without its hash is not done:

   ```sh
   kranial add-ticket --ticket T-EXAMPLE-1 --assignee worker-1
   kranial claim --ticket T-EXAMPLE-1 --holder worker-1
   kranial checkpoint --ticket T-EXAMPLE-1 --holder worker-1 \
     --state-json '{"step":"claimed","status":"in-progress"}' --require-lease
   kranial resume --ticket T-EXAMPLE-1
   ```

   `claim` prints the lease expiry and fencing token; `checkpoint`
   prints its seq and full 64-char sha256; `resume` must show the
   active lease and the latest checkpoint with `sha256_ok: true`.
   If `resume` does not, STOP and re-checkpoint with `--require-lease`
   before doing any work. Then continue with evidence, gate, and
   close as in the lifecycle above.

For project-isolated runs (smoke tests, benchmarks, a second project
on the same machine), use a project home instead of the default:

```sh
kranial project setup --home <project-home> --name <project-name>
kranial project run --home <project-home> -- kranial <command>
```

`project run` sets `KRANIAL_HOME` / `KRANIAL_DB` for the child only,
so a bare `kranial` inside it resolves the project DB, never the
default one. Run verification through `project run`.

## Security boundary

**The holder is not authentication.** `holder` and `inspector` are
self-declared strings — recorded claims, not identity proof. Anyone
able to spawn a `kranial` process or write to the DB file can claim,
checkpoint, gate, and close under any holder name; no signature, key,
or proof is checked anywhere in the lifecycle.

The trust boundary is therefore the local filesystem and process
spawn: who can read and write `<home>` / the DB file, and who can run
commands on this machine. The MCP server is stdio, local only, with
no network transport; `verify --run-checks` executes recorded
acceptance commands via the shell in the caller's working directory,
so record only commands from sources already trusted to write the
ticket row or the latest checkpoint. The dashboard is loopback-only
by default (see below), and there is no hosted or multi-user service
in this alpha: one machine, one DB file, one trusted set of seats.

## Dashboard

`kranial dashboard` renders a self-contained static HTML page (no
external assets, no JS data fetches) with health, stalled work,
agents, stack, tickets, leases, and gates. It is read-only: the DB
is opened `mode=ro` and never created or modified.

`kranial dashboard serve` is the canonical serve command: it serves
the same dashboard over HTTP, regenerating it read-only on every
request (`/` for HTML, `/dashboard.json` for data); `dashboard
--serve` is an identical alias. The startup banner prints the actual
bound URL. Host and port are loopback-first, resolved as:

- Host: `--host` > `$KRANIAL_DASHBOARD_HOST` > config
  `dashboard_host` > **`127.0.0.1`** — bind explicitly if a wider
  interface is intended; nothing is exposed beyond loopback by
  default.
- Port: `--port` > `$KRANIAL_DASHBOARD_PORT` > config
  `dashboard_port` > `8765`.

The cleanup button works only on a served page (`POST /cleanup`
releases expired leases only, nothing until clicked); on a static
page it falls back to the equivalent
`kranial sweep --release-expired --json` command. `dashboard serve
--check` probes the resolved port (with `--fallback` walking upward
to the first free port) and exits 0/1 without serving.

## Benchmark — retention only

Memory-retention benchmark: **257/260 vs 25/260** verbatim
chapter-local recall. Over 52 chapters, with the same model and a
262k context window, chat-only state (Arm A, 22m 01s) lost specific
facts to repeated compaction while Kranial checkpointing (Arm B,
37m 29s, one checkpoint per chapter, DB 282,624 bytes) preserved
them: 257 of 260 planted fields verbatim in the final file, 260 of
260 fields identical checkpoint-to-final.

This measures **retention only**. It makes no claim about judgement
or selection accuracy: the prompt's selection criteria were
undefined (it did not define a main or authoritative selection, and
did not warn about decoys). Reading coverage did not predict
retention, and Arm B's checkpoints were re-sent in every request.

Full method, scoring, caveats, and reproduction kit:
[`docs/benchmark-compaction.md`](docs/benchmark-compaction.md) and
[`examples/benchmark`](examples/benchmark). An older synthetic
demo report is kept at [`docs/benchmark.md`](docs/benchmark.md);
its numbers are synthetic and labelled as such there.

## Roles and production lifecycle

Roles are contracts, not required seats: seven contracts —
`decomposer`, `worker`, `inspector`, and the human final gate, plus
the optional `router`, `orchestrator`, and `orchestrator-starter`
(recommended multi-seat default) — stored in `agent_profile.role`. The novice
default is one seat, one model, roles worn as passes, with
structural gate separation and a human final gate.

### File-driven roles

Seat instructions are plain files, not Python strings or JSON. A rendered
seat file is assembled, in order, from whole files only — no inference,
no conditional blocks:

- `kranial/hygiene.md` — shared hygiene, all seats.
- `kranial/roles/<role>.md` — role procedure (orchestrator, builder,
  qa, gatekeeper, decomposer, router).
- `kranial/directions/<direction>.md` — direction behaviour (for example
  framework production or a game-production direction).
- `kranial/teams/<project>.md`, `kranial/workers/<direction>.md`,
  `projects/<project>/deltas/<seat>.md` — team list, worker clauses,
  and per-seat deltas (specialty included).
- `composition.toml` — one per project home, the single source for that
  project: `[seat."<name>"]` entries list `files` in render order.
  A project composition replaces the packaged default whole; there is
  no merge. Thresholds live in `policy.toml`, checks in `checks.toml`
  (including per-role byte budgets), first-run defaults in `setup.toml`.

Render and apply from the project home:

```sh
kranial render show --seat <name> --home <project-home>
kranial render check --seat <name> --home <project-home>   # exit 0 ok, 1 validation, 2 over budget
kranial render diff --seat <name> --home <project-home> --target <seat-file>
kranial render apply --seat <name> --home <project-home> --target <seat-file> [--dry-run]
```

`check`/`diff` validate and report only — tool calls (claim, checkpoint)
never rewrite a seat file mid-session. `apply` validates before writing,
writes atomically (temp file + replace), backs up first (bounded, oldest
pruned), and updates the registry `marker_hash` (whole-file SHA-256 of
canonical UTF-8/LF bytes) only on a successful write; a bad edit keeps
last-known-good. Tool calls report a hash change with "re-read if
mid-session"; apply runs at setup, session start, manual apply, or
pre-claim. Byte budgets per role live in `checks.toml` `[budgets]`
(orchestrator-starter/orchestrator 4150, worker/builder 2900, inspector/qa
2150, gatekeeper 2000, custom 2900); a custom role needs an explicit
`budget_key` or `budget` — an unknown role with no mapping is an error,
never unlimited. The old marker-template authority is deleted:
`marker_hash` is the whole-file hash and `marker_version` is retired.

Behaviour is tuned by editing these files. Tool versions change only
for mechanism, schema, CLI, or security changes. Direction, team, and
hardware packs are importable file packs: a pack is a directory with
`directions/<direction>.md`, optional `teams/<project>.md` and
`workers/<direction>.md`, seat `deltas/*.md`, and its share of
`composition.toml` entries — copy it in, point a project composition
at it, and run `render check`.

The Production lifecycle for every ticket is the same: read the seat
guide, claim first, checkpoint after each completed step with
`--require-lease` and the claim fence, record evidence with hash, stop
at the named gate, and let a different seat record the gate and run
`verify`.

Depth: [`kranial/KRANIAL_SEAT_GUIDE.md`](kranial/KRANIAL_SEAT_GUIDE.md)
and [`kranial/ROLES.md`](kranial/ROLES.md).

## What works in this alpha

- SQLite ledger with forward-only, idempotent migrations; protected
  DB path with header + `PRAGMA integrity_check` validation.
- Leases, heartbeats, fencing, hash-verified checkpoints, bounded
  packets, resume from the DB file alone in a new process.
- Evidence (self-hashing, append-only) and read-only `verify`
  (presence by default, `--run-checks` for recorded commands only).
- Gates in order (REVIEWER, then LEAD / HUMAN), atomic `close`,
  parent/child tickets, `add-ticket` with verbatim original
  instructions, `sweep` for expired leases.
- Ticket structure on schema v13: parent/kind/`depends_on`/
  deliverable/`auto_close`/`supersedes`/schedule, claim blocked
  until dependencies are `PASS`, dependency-cycle check,
  `ticket children` / `rollup` / `retry` / `cancel`, and
  `profile show` / `ticket new` (read-only, reference-only).
- Seven MCP typed tools over stdio; OpenCode adapter with pre-tool
  check (fail-closed mutations, fail-open reads) and shell wrapper.
- `kranial poll` — code-only detection with the kind/action executor
  contract, per-ticket TTL and custom-wait exceptions.
- Dashboard (static + loopback serve), `detect` / `stack capture`
  (harness, runtime, endpoint, engine, model as separate layers),
  gated `setup` / `update` / `archive`, `cleanup` (preview →
  approved execute), and guided `setup --plan` recipes.
- Project isolation: `kranial project setup` / `run` / `env`.

Planned, not yet available: a hosted or multi-user service; larger
models proven on every guided-setup engine path. If a feature is not
listed above, treat it as planned unless a dated note says otherwise.

## Further reading

- [`kranial/KRANIAL_SEAT_GUIDE.md`](kranial/KRANIAL_SEAT_GUIDE.md) —
  seat lifecycle: claim, checkpoint, evidence, gate, close, contention,
  resume drill. Read before a first claim.
- [`docs/POLL.md`](docs/POLL.md) — poll configuration, cadence,
  quiet hours, standing tickets, limits, and false-positive guards.
- [`docs/OPENCODE.md`](docs/OPENCODE.md) — OpenCode adapter: pre-tool
  check, wrapper, native MCP, hooks status, detection source of truth.
- [`docs/MCP.md`](docs/MCP.md) — MCP tools and trust boundary.
- [`docs/parent-tickets.md`](docs/parent-tickets.md) — parent/child
  order, coordination lease, final gate.
- [`docs/benchmark-compaction.md`](docs/benchmark-compaction.md) —
  retention benchmark method and results.
- [`docs/GUIDED_SETUP.md`](docs/GUIDED_SETUP.md) — guided setup guide.
- [`docs/cleanup.md`](docs/cleanup.md) — cleanup preview/execute.

## License

Apache-2.0. See `LICENSE`.
