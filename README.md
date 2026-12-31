# Kranial (alpha)

[![CI](https://github.com/kranial-dev/kranial/actions/workflows/ci.yml/badge.svg)](https://github.com/kranial-dev/kranial/actions/workflows/ci.yml)

CI runs the test suite on Python 3.10, 3.11, 3.12, and 3.13.

Kranial keeps your AI workers on-task through compaction, crashes, and stack swaps.

> **Status: alpha. Community-supported. No support commitment and no SLA.**
> Expect rough edges, breaking changes between alpha releases, and
> features that are planned but not yet shipped. Issues and pull requests
> are welcome; response times are best-effort.

Kranial is a **harness-agnostic layer** that any agent harness can plug
into. It is not a harness, and it does not compete with harnesses — it
sits underneath them and gives them shared, durable memory for work
in progress:

- **Ledger / state** — a single SQLite database recording tickets,
  leases, checkpoints, evidence, gates, and precedent decisions.
- **Precedents** — full-text search (FTS5) over recorded episodes and
  decisions, so past rulings can be found instead of re-argued. Schema
  reserved, capture not shipped: search only, no write command yet.
- **Gates** — named approval points recorded with inspector and
  outcome, so "who approved this, and on what evidence?" is answerable
  from the database, not from chat history.
- **Deterministic pipelines** — leases with TTL/heartbeat, hash-verified
  checkpoints, and resume from the last verified checkpoint in a new
  process, with no paid services or embeddings required.

Adoption is **additive**: enter anywhere on an existing stack. Keep your
harness, runtime, endpoint, engine, and model; Kranial records them as
separate layers (see "Agents & stack") and adds the ledger beside them.
No existing tool needs to be replaced for Kranial to be useful.

## Demo & benchmark

### Memory-retention benchmark: 257/260 vs 25/260

Over 52 chapters with the same model and a 262k context window,
Kranial checkpoints preserved what chat-only state lost to
compaction:

| Run | Verbatim chapter facts | Time |
|---|---|---|
| Chad1 (no Kranial) | 25/260 | 22m 01s |
| Chad2 (Kranial) | 257/260 | 37m 29s |

Chad2's checkpoints were identical to its final summary, and its
Kranial database was 282,624 bytes. This measures verbatim
retention across compaction, not judgement or selection accuracy:
the prompt's selection criteria were undefined (it did not define a
main or authoritative selection, and did not warn about decoys).
Warning: manually stop non-Kranial models after the second
compaction or they may loop indefinitely.

Full method and results: [`docs/benchmark-compaction.md`](docs/benchmark-compaction.md)
(live: [kranial.dev/benchmark-compaction.md](https://kranial.dev/benchmark-compaction.md)),
reproduction kit: [`examples/benchmark`](examples/benchmark).

---

*Older synthetic demo below.*

[![Kranial showcase (45 s) — watch on kranial.dev](docs/assets/showcase-thumbnail.jpg)](https://kranial.dev/#demo)

Showcase (45 s): one local model on a single machine
with a team of specialist bots — prompts of nearly 40,000 tokens, most
served from a local prefix cache. When the Windows Basalt model
unloads, the KV cache is destroyed and there is no warm-cache sleep
equivalent: the next request pays again. Kranial checkpoints the
critical info first, so the model returns from the checkpoint, not
from zero. Watch the video on
[kranial.dev](https://kranial.dev/#demo) — this README links the
thumbnail only; no video file is embedded here.

![Side-by-side demo: without Kranial (A) vs with Kranial (B)](docs/assets/demo-side-by-side.gif)

Older synthetic demo: the demo GIF and benchmark comparison below are
synthetic, rendered from recorded runs. Run A (in-memory only) redid 4 of 8 steps after
a simulated wipe — 12 executions, 443.1 s. Run B resumed from
hash-verified checkpoints — 8 executions, 0 redone, 292.9 s, identical
final SHA-256. See [`docs/benchmark.md`](docs/benchmark.md) for the
full report, reproducible script, and sanitized results.

![Benchmark comparison — synthetic](docs/assets/benchmark-comparison.png)

## Quickstart

> **Model floor — read this first.** Orchestration needs a capable
> model: a capable local model in the Qwen4 / Glimmer-1.5-30B class,
> or a capable API route. Weak small models may fake-complete work,
> roleplay dispatch instead of dispatching, or overwrite files and
> the database. Free API routes work, but they have rate limits —
> plan dispatch around them.
> Trial note: on the laptop, a weak 8B-class orchestrator
> faked dispatch and completion, while capable routes passed
> end-to-end with gate, close, and lease auto-release. The orchestrator is optional; the
> inspector is optional but recommended for high-reliability or
> heavier tasks. Every claim issues a fencing token; checkpoint,
> evidence, gate, and close must use the matching fence, and close
> releases the lease in the same transaction.

Prerequisites: **Python 3.10+** (CI-tested on 3.10, 3.11, 3.12, and 3.13). No third-party
dependencies — the CLI uses only the Python standard library, including
its built-in `sqlite3` module. **The `sqlite3` command-line tool is not
required**; every database operation goes through Python.
Use a venv (recommended):

```sh
# bash / zsh / PowerShell
python -m venv .venv && source .venv/bin/activate   # PowerShell: .venv\Scripts\Activate.ps1
# fish
python -m venv .venv && source .venv/bin/activate.fish
# Pre-release (alpha) build:
pip install --pre kranial
# Pin a known alpha revision instead of tracking the latest pre-release:
pip install "kranial==0.1.0a19"
kranial --version   # prints 0.1.0a19, exit 0
kranial --help
```

or run from a clone without installing:

```sh
python -m kranial --help
```

On some systems the interpreter is `python3` instead of `python`.

### Quickstart — five steps, in order

Do these in order. Stop conditions are part of each step: if a step
fails, fix that step before continuing — do not skip ahead.

1. **Install.** Explicitly install the CLI from PyPI (alpha):

   ```sh
   pip install --pre kranial   # or pin: pip install "kranial==0.1.0a19"
   kranial --version
   kranial --help
   ```

   From a clone without installing, use `python -m kranial --help`
   (or `python kranial.py --help`) instead — every `kranial …`
   command below then runs as `python -m kranial …` /
   `python kranial.py …`.

2. **Setup — creates `~/.kranial` and migrates the DB.** With no
   `--home`, `setup` resolves the home to `~/.kranial` (Windows:
   `%USERPROFILE%\.kranial`) and creates, under it, `data/`,
   `shared/jobs/`, `backups/`, and `archives/`, writes
   `config.json` (db=`<home>/data/kranial.sqlite`), and migrates
   that DB. Preview first — `--dry-run` writes nothing:

   ```sh
   kranial setup --dry-run
   kranial setup
   ```

   Expect `setup ok: db=<home>/data/kranial.sqlite migrated=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]`.
   `--plan` (hardware/stack detection and the gated install plan)
   touches nothing and is not a substitute for `setup`. `setup` is
   idempotent: re-running fills only unset config defaults and never
   moves or renames an existing (adopted) DB.

3. **Install the guide.** Copy the bundled `KRANIAL_SEAT_GUIDE.md`
   into the home (`<home>/KRANIAL_SEAT_GUIDE.md`, i.e.
   `~/.kranial/KRANIAL_SEAT_GUIDE.md` by default):

   ```sh
   kranial guide install
   kranial guide path
   ```

   `guide install` prints the destination with byte count and
   sha256; if the guide is already installed it reports that and
   writes nothing unless `--force` is given. If the guide is
   missing, STOP and report — do not improvise the lifecycle.

4. **Paste the Soul pointer.** Paste the exact two Soul lines into
   each seat's Soul, above any role blocks, before assigning it a
   ticket — see "Inject the Soul pointer" below.

5. **First ticket smoke — claim, checkpoint, resume.** Create the
   ticket first, then claim, checkpoint, and resume in a new
   process. A claim or checkpoint without its hash is not done:

   ```sh
   kranial add-ticket --ticket T-EXAMPLE-1 --assignee alice
   kranial claim --ticket T-EXAMPLE-1 --holder alice
   kranial checkpoint --ticket T-EXAMPLE-1 --holder alice \
     --state-json '{"step":"claimed","status":"in-progress"}' --require-lease
   kranial resume --ticket T-EXAMPLE-1
   ```

   `claim` prints the lease expiry; `checkpoint` prints its seq
   and full 64-char sha256; `resume` must show the active lease
   and the latest checkpoint with `sha256_ok: true`. If `resume`
   does not, STOP and re-checkpoint with `--require-lease` before
   doing any work. Then continue with evidence, gate, and close
   as in the worked example below.

### Inject the Soul pointer (do this first)

Kranial only works if every worker seat knows the lifecycle before it
starts. Paste these exact three lines into each seat's **Soul** — its
standing instructions / `SOUL.md` / agent-profile instructions, above
any role blocks — before assigning it a ticket. They are the Soul
pointer pinned in `KRANIAL_SEAT_GUIDE.md` §Soul pointer:

```text
Kranial: on every ticket, claim your lease first, then check the ticket packet and original instructions. Preflight feasibility against context and tools; if the ticket cannot fit or tools are missing, stop before work and ask to re-scope or issue better tools. If explicitly resuming, continue from the last checkpoint hash and next step. If fresh, checkpoint after every completed step, record evidence with hash, continue immediately, and stop only at the named gate or deliverable. Retrieve checkpoints in bounded pages; never dump the whole ticket or DB into context.
Fresh chat: if the user's whole message is only a short resume intent with no other task content, treat it as dropped-ticket resume only if exactly one open, not live-leased ticket exists for this seat; if multiple, list and ask; if none, ask what to continue; if lease is live elsewhere, warn before reclaiming.
Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo (kranial-dev/kranial, main) before your first claim — lifecycle commands, checkpoint minimum, evidence/gate/close, contention, resume drill. If the guide is missing, STOP and report; do not improvise the lifecycle.
```

Store the ticket's original instructions at creation (`add-ticket
--instructions …` / `--instructions-file …`); they are surfaced, bounded
and paged, only on explicit resume — `resume --reason
fresh|compaction|dropped-ticket|explicit` — and checkpoints are read back
in bounded pages with `ticket checkpoints --ticket … [--limit N]
[--offset N]`. See `KRANIAL_SEAT_GUIDE.md` §5.1–5.2.

Then add role-specific Soul blocks for the roles a seat holds, from
the CLI (paste-ready; full contracts in `kranial/ROLES.md`):

```sh
python -m kranial roles show --role orchestrator  # dispatch / return-check (optional)
python -m kranial roles show --role worker        # worker seat
python -m kranial roles show --role decomposer    # ticket writer
python -m kranial roles show --role inspector     # evidence inspector
python -m kranial roles show --role router        # verbatim pass-through (optional)
python -m kranial roles show --role gatekeeper    # human final gate
```

Novices wearing all roles as passes on one seat paste all four blocks
into that one seat's Soul, with the two pointer lines above them.

### Deterministic marker patcher (registered seats)

Instead of hand-pasting, a registered seat carries one managed block in
its `Souls.md` or `AGENTS.md`:

```text
<!-- #kranial:start version=1 [role=<standard> template=2 template_hash=<sha256>] hash=<sha256> -->
<injection + fresh-chat trigger + procedure [+ standard role template] + pinned local variables>
<!-- #kranial:end -->
```

Standardized rollout updates only the standard role templates for
this Kranial version (`decomposer`, `worker`, `inspector`,
`gatekeeper`, `router`, `orchestrator`; `template=2`, start line carries
`role=`/`template=`/`template_hash=`). A seat with an undefined or
custom role is skipped untouched (`skipped-undefined` /
`skipped-custom`): custom role/injection is a veteran extension,
preserved byte-for-byte. The hash (version 1) is deterministic:
SHA-256 of the canonical body only — the pinned lines, the standard
role template when pinned, plus the local variables `db_path`,
`cli_invocation`, `holder`, `seat_id`, `target_path` in fixed order.
Register and auto-inject with `marker setup --seat-id … --role
<standard> --confirm`. `marker setup` reuses the seat's registered
variables automatically when they are already pinned by `agent add`
(`--kranial-db`, `--cli-invocation`, `--holder`,
`--marker-target-path`, and the stored `--role`); explicit flags
override the registry. Only a variable missing from both is refused,
naming the exact missing list, with no guess. Before patching, find
the file the harness actually loads: check the harness's own
workspace setting, list that workspace, and confirm its `AGENTS.md`
exists — do not guess a trial folder. Then verify by read-back:
`marker show --seat-id … --json`, and grep the file for
`#kranial:start` after patching (the hash on the start line must
match `marker show`).
Updates use
`marker patch --seat-id …` (registered seats only; an explicit
`--path` needs `--confirm` or `--dry-run`) and replace only the
managed block, preserving all outside bytes. Duplicate, missing-end
or malformed blocks refuse with no write; a current block is a no-op.
`--dry-run` shows a diff and writes nothing; real writes are
backup-first and verified. `marker migrate` converts an exact
standard legacy a10 boilerplate segment (marker-delimited or plain
two-line paste, or the release-prep three-line form) into the
current block, replacing only that segment; a modified, absent, or
custom/undefined boilerplate is skipped with a diff and no write
(`skipped-modified` / `skipped-no-boilerplate` / `skipped-custom` /
`skipped-undefined`). The gatekeeper template's consult mode is
standard, read-only text in the template itself (no custom overlay):
`template_hash` covers the template definition only, the body hash
covers the full canonical body including pinned variables.
`marker uninstall` removes exactly the
block (backup + JSON manifest), leaving user content, the registry
row, and the database. See `KRANIAL_SEAT_GUIDE.md` §7.

Install, then scaffold with `setup` (below). A real
`setup --dry-run` on a fresh home prints the scaffold plan, then the
gated recipe plan — nothing is written:

```text
$ python -m kranial setup --home <home> --dry-run
would create dir: <home> [home]
would create dir: <home>/data [data]
would create dir: <home>/shared [shared]
would create dir: <home>/shared/jobs [jobs]
would create dir: <home>/shared/jobs/<today> [jobs_today]
would create dir: <home>/backups [backups]
would create dir: <home>/archives [archives]
would write config: <home>/config.json (db=<home>/data/kranial.sqlite) — fill: version, home, db, data_dir, shared_dir, jobs_dir, backup_dir, archive_dir, default_holder, lease_ttl_seconds, heartbeat_threshold_minutes, age_threshold_hours, dashboard_out, gate, gatekeeper_name, python_min
would ask gatekeeper name [HUMAN] (or --gatekeeper NAME)
would migrate db: <home>/data/kranial.sqlite (new)

setup --plan (recipe v1) — plan (touches nothing)

hardware: <probed OS/GPU, e.g. Windows 11 (AMD64), NVIDIA RTX 50-series, 31.8 GiB VRAM>
decision: engine=basalt — NVIDIA Blackwell (RTX 50-series / SM 12.0) on Windows
prerequisite checks (nothing run yet):
  [pass] nvidia-driver: nvidia-smi --query-gpu=driver_version (min: R580+) observed=621.47
  [unknown] cuda-13: nvidia-smi / nvcc --version (min: CUDA 13)
  ...
gated install plan (each step gated; rollback recorded):
  download-basalt: download prebuilt Basalt release archive v0.11.0 [source: https://github.com/basalt/basalt/releases/tag/v0.11.0] ...
Plan only: no files created, nothing downloaded/installed.
```

Drop the `<home>` placeholder for your real home path; the rest is
verbatim from the CLI (hardware lines vary by machine — re-run
`setup --plan` on yours, never trust another machine's probe).

```sh
# 1. Plan first — hardware/stack detection, engine recommendation, and a
#    gated install plan. Touches nothing: no directories, downloads, or installs.
python kranial.py setup --plan

# 2. Scaffold the home directory, write config defaults, and migrate.
#    Idempotent; --dry-run prints the plan without writing anything.
python kranial.py setup --dry-run
python kranial.py setup

# 3. Inspect the resolved database
python kranial.py status

# 4. Create a ticket before claiming, checkpointing, gating, or adding evidence
python kranial.py add-ticket --ticket T-EXAMPLE-1 --assignee alice

# 5. Claim a lease (default TTL 900 s; override with --ttl-seconds)
python kranial.py claim --ticket T-EXAMPLE-1 --holder alice
python kranial.py heartbeat --ticket T-EXAMPLE-1 --holder alice

# 6. Checkpoint state — prints the sequence number and the full 64-char
#    SHA-256 of the canonical (sorted-key, compact) state JSON
python kranial.py checkpoint --ticket T-EXAMPLE-1 --holder alice \
  --state-json '{"step":"claimed","status":"in-progress"}'
# One-call form: add --evidence-file <path> (repeatable) to also record
# evidence (bytes/sha256 computed from the file) and renew the lease in
# the same transaction; add --json for terse single-line JSON output.
# A stale fence or missing evidence file writes nothing.
python kranial.py checkpoint --ticket T-EXAMPLE-1 --holder alice \
  --state-json '{"step":"claimed","status":"in-progress"}' \
  --require-lease --fence 1 --evidence-file report.md --json

# 7. Resume in a new process: active lease + latest checkpoint, hash-verified
python kranial.py resume --ticket T-EXAMPLE-1

# 8. Record evidence and a gate decision (gate and inspector names are yours)
#    evidence add computes bytes/sha256 from the file itself and fails on a
#    missing path; caller-supplied --bytes/--sha256 are validated, not trusted.
python kranial.py evidence add --ticket T-EXAMPLE-1 --path report.md --kind report
python kranial.py gate --ticket T-EXAMPLE-1 --gate REVIEW --inspector alice --outcome APPROVED

# 9. Release the lease early, or close atomically once gated:
#    close writes a final stage:"done" checkpoint, sets ticket
#    status/gate/closed_date from the latest gate row, and releases the
#    lease — guarded on holding an unexpired lease, a prior checkpoint,
#    and at least one gate row. checkpoint --require-lease rejects
#    non-holder / expired-lease checkpoints.
python kranial.py release --ticket T-EXAMPLE-1 --holder alice
python kranial.py close --ticket T-EXAMPLE-1 --holder alice --outcome PASS

# 10. Search recorded precedents (schema reserved, capture not shipped)
python kranial.py precedents "lease"
```

#### Checkpoint after every completed step, resume after compaction

The snippet above is one pass through the agent loop. Wrap every pass
in it with a checkpoint discipline keyed to completed steps, not to
wall-clock or context percentage (models cannot see context %):

- **Checkpoint after every completed step.** After generation,
  extraction, a bake, a test suite, or any other completed step —
  never mid-step and never before compaction — re-run step 6 with
  `--require-lease`, recording the next gated step, inputs, outputs
  so far, lease expiry, acceptance check, and what must remain
  unchanged. The checkpoint prints its seq and full 64-char sha256; a
  checkpoint without its hash is not done. Heartbeat (step 5) at
  least every TTL/2 so the lease is still yours when you resume.
- **Worker-chosen checkpoint policy (no schema change).** The worker
  decides the policy at preflight, after inspecting the work, and
  records the choice and reason (`policy`, `policy_reason`) in the
  first checkpoint. Set `policy` in the checkpoint state or pass
  `--policy`: `light` (trivial/short) checkpoints only at end/
  milestones (`"milestone": true` or `stage: "done"`), evidence
  optional; `batch` (large but non-critical, many micro-steps)
  records several completed micro-steps per checkpoint, evidence
  only when worth proving; `standard` (important/precise/risky/
  irreversible/handoff-likely; default when absent or uncertain)
  checkpoints each completed step, with `--evidence-file` only when
  a completed step produced an artifact worth proving. An invalid
  policy fails cleanly with no row written.
- **Batched micro-steps.** Record several *completed* steps atomically
  in one checkpoint with `--batch-steps-json` (or
  `--batch-steps-file`): a JSON array of `{"id": ..., "status":
  "done"}` records, merged into the hashed state under `steps`.
  Mid-step records (`status` other than `done`), duplicate ids, and
  a missing `stage` (the resume next step) fail with no row written.
  Example:

  ```bash
  python kranial.py checkpoint --ticket T-EXAMPLE-1 --holder alice \
    --state-json '{"stage":"next gated step","policy":"batch","policy_reason":"many non-critical micro-steps"}' \
    --require-lease --fence 1 \
    --batch-steps-json '[{"id":"s1","status":"done"},{"id":"s2","status":"done"}]'
  ```
- **Prebuilt ticket packets.** `packet --ticket T-X [--json]
  [--max-chars N]` (default 8000) renders one deterministic, bounded
  packet a model can consume without assembling context: ticket
  id/assignee/attempt/status/policy, original instructions bounded
  with SHA-256/char count (page with `--instructions-limit` /
  `--instructions-offset`), latest checkpoint seq/hash/next step,
  lease/fence state, evidence refs (path + tool-computed hash, never
  contents), named gate, and exact next claim/checkpoint/evidence/
  packet commands pinned to the resolved `--db`. Same DB state =
  same bytes (`--json`: sorted keys, fixed order). Cuts are flagged
  (`truncated: true`); history beyond the latest checkpoint is never
  dumped. Unknown ticket is a clean error.
- **Auto-verify.** `verify --ticket T-X [--json] [--run-checks]
  [--timeout N] [--max-output N]` re-hashes evidence against recorded
  hashes, re-checks the checkpoint seq chain and stored state hashes,
  sanity-checks lease/fence state, requires an APPROVED gate row
  (a no-gate ticket reports the gate check as pending, which does not
  count toward ok), and reports
  acceptance checks recorded on the ticket row or latest checkpoint
  (only those explicitly recorded fields are ever run, via the shell
  in the caller's directory, with a timeout and bounded output tail;
  default is verify-only, nothing executes without `--run-checks`).
  Read-only and terse: `PASS`/`FAIL` per check, exit 0 on pass and
  nonzero on fail; `--json` gives per-check name/status with `detail`
  only on fail.
- **Resume after compaction.** Start the new session with step 7
  (`resume`) before anything else: verify the lease is still held by
  you and unexpired, and that `sha256_ok: true` on the latest
  checkpoint. Verify every output marked `done` exists with the hash
  from its evidence row, then continue at the checkpointed next
  gated step only — never re-run verified work, and never trust chat
  memory over the checkpoint. If the lease expired or another holder
  claimed it, re-claim and re-checkpoint with `--require-lease`
  before acting (see `KRANIAL_SEAT_GUIDE.md` §4–§5).

#### Disposable one-shots: light mode, no ceremony

Most tickets need the full discipline above. A disposable one-shot does
not: one deliverable, no compaction expected, no handover. Use the
light path, or skip Kranial entirely.

- **Skip Kranial entirely** when the work is a single command with
  nothing to resume, no shared state, and no gate: a one-off query, a
  scratch calculation, a throwaway render. If there is no second
  session that could need the result, a checkpoint records nothing
  anyone will read. Revisit if the work grows a second step, a second
  holder, or a gate.
- **Light policy** (`--policy light`) when the ticket exists but the
  work is still one pass: claim once, do the work, then checkpoint
  once at the end or at a milestone (`"milestone": true` or
  `stage: "done"`). Evidence is optional; attach it with
  `--evidence-file` in that same call if there is a file worth
  hashing. No per-step checkpoints, no separate evidence calls.
- **Minimal loop.** The whole light path is three calls after
  `add-ticket` and `claim`: one checkpoint (with evidence, if any),
  one `packet` to confirm what was recorded, one `verify` to
  re-hash it. `verify` needs a gate row to pass, so a light ticket
  still records its gate before closing; use `--run-checks` only
  when acceptance commands were explicitly recorded on the ticket
  row or latest checkpoint.

  ```bash
  kranial claim --ticket T-EXAMPLE-1 --holder alice
  # ... do the one-shot work ...
  kranial checkpoint --ticket T-EXAMPLE-1 --holder alice \
    --require-lease --fence 1 --policy light \
    --state-json '{"stage":"done","policy":"light", ...minimum fields...}' \
    --evidence-file report.md --json
  kranial packet --ticket T-EXAMPLE-1 --json
  kranial gate --ticket T-EXAMPLE-1 --gate REVIEWER --inspector reviewer --outcome APPROVED --fence 1
  kranial verify --ticket T-EXAMPLE-1
  ```

  Fence, expiry, and state-minimum rules are unchanged: a light
  checkpoint is still fence-checked and still writes nothing on a
  stale fence or a non-milestone `light` state. `light` only drops
  frequency, never correctness.
- **Overhead, honestly.** The fixed cost of Kranial on a one-shot is
  two calls before work (`add-ticket`, `claim`) and one checkpoint
  after it, plus a packet/verify pass if one is wanted. No percentage
  is claimed here: the saving from `light` over `standard` is the
  per-step checkpoints and separate evidence/heartbeat calls that do
  not happen, and its worth depends on how many steps the ticket
  would otherwise have had. Measure it on the ticket at hand (the
  sequence evidence for the one-call/packet/verify forms reports
  synthetic call counts, output sizes, and wall times on scratch
  databases); do not extrapolate a ratio from one run to a
  production ticket.
- **When light is the wrong choice.** Multi-step work, work that may
  compact or hand over, work with several evidence files produced
  across steps, or any gated decision that needs an intermediate
  checkpoint to resume from: use `batch` for many non-critical
  micro-steps, or `standard` for important, precise, risky, or
  handoff-likely work. Dropping to `light` mid ticket is safe only
  at a completed step; re-checkpoint with the new policy and record
  the change in the state.

All subcommands: `python kranial.py --help` (and `--help` after any
subcommand, e.g. `python kranial.py claim --help`).

> Kranial is published on PyPI as `kranial` (alpha). Install with
> `pip install kranial`, or run from a clone without installing with
> `python -m kranial`. The package includes the SQL migrations and seat
> documentation as package data.

## What works in this alpha

Verified against the current `main` branch (see "Evidence levels" below):

- **SQLite ledger** — schema migrations, applied forward-only and
  idempotently by `migrate`. `status` reports the resolved DB path,
  `user_version`, and row counts.
- **Leases, checkpoints, resume** — `claim` / `heartbeat` / `checkpoint`
  / `resume`, with lease TTL, stall thresholds, and full-hash checkpoint
  verification. Resume reconstructs state from the DB file alone in a
  new process.
- **Detect / setup / update / archive lifecycle** — `detect` is a
  read-only hardware/stack report; `setup` scaffolds the layout and
  fills unset config defaults; `update` is gated and reversible
  (backup with SHA-256 manifest before migrating, restore on failure,
  `--rollback` to the latest backup); `archive` exports a verified
  snapshot (manifest, byte copy of the DB, full schema dump, summary).
- **Dashboard** — `dashboard` renders a self-contained static HTML page
  (no external assets, no JS data fetches) with health, stalled work,
  agents, stack, tickets, leases, and gates. Read-only: the DB is opened
  `mode=ro` and never created or modified.
  `dashboard serve` is the one canonical serve command and serves the
  same dashboard over HTTP, regenerating it read-only on every request
  (`/` for HTML, `/dashboard.json` for data); `dashboard --serve` is a
  documented alias that behaves identically. The startup banner prints
  the actual bound URL. Port resolution is dynamic: `--port` >
  `$KRANIAL_DASHBOARD_PORT` > config `dashboard_port` > 8765 (host
  likewise via `--host` > `$KRANIAL_DASHBOARD_HOST` > config
  `dashboard_host` > `127.0.0.1`). The cleanup button works only on a
  served page: `POST /cleanup` releases expired leases only, nothing
  until clicked. `dashboard serve --check` probes the resolved port
  (bind check, with `--fallback` walking upward to the first free
  port) and exits 0/1 without serving; `--json` prints the check
  report. A static `dashboard` page is unchanged: it writes a file
  whose cleanup button falls back to the equivalent
  `kranial sweep --release-expired --json` command.
- **Stack detection** — `detect` and `stack capture` probe the local
  environment (endpoints, PATH binaries, config files) and record
  harness / runtime / endpoint / engine / model as separate layers,
  each with provenance (`detected`, `probed`, `config`,
  `user-confirmed`, `unknown`) and a confidence score. Unprobed layers
  stay `unknown` rather than guessed.
- **Guided setup recipes** — `setup --plan` detects hardware, picks an
  engine from a decision table (see below), and prints a gated,
  step-by-step install plan with prerequisite checks, source and
  hash/digest pins, rollback actions, a VRAM-sized default model, and a
  smoke ticket. Plan mode writes nothing.
- **Cleanup with deletion** — preview → select → archive/delete:
  `cleanup preview` inventories the project home's defined folders
  and writes an editable, hashed manifest (preview first, always;
  dry run by default); select keep/archive/delete per file in the
  manifest; `cleanup execute` acts only from an approved preview
  whose hashes still match disk, with archive (reversible move) or
  delete (bytes actually freed) chosen up front. Safety bounds refuse paths outside
  the defined roots, symlink/junction escapes, the filesystem root,
  home, and the project database; active-use files (agent injection
  targets, open/leased tickets) default to keep and need a second
  confirmation. Every run is audited (counts, bytes, per-file
  kept/archived/deleted/failed). See `docs/cleanup.md`.
- **Role contracts & topology** — seven roles (`decomposer`, `worker`,
  `inspector`, `gatekeeper`, optional `router`, optional `orchestrator`,
  optional `orchestrator-starter` (recommended multi-seat default))
  stored as contracts in
  `agent_profile.role` (no migration). Novice default: one seat, one
  model, roles worn as passes with structural gate separation and a
  human final gate. Veteran: detect existing seats, propose a mapping,
  diff, then gated apply. `ticket schema` / `ticket lint` scaffold the
  atomic ticket format for weak orchestrators. See `ROLES.md`.
- **Parent tickets** — for jobs too long, risky, or easy to lose
  track of for a single note, a parent ticket keeps the order while
  the orchestrator remembers it the same way workers remember
  tickets: the original request is kept word for word, and the
  orchestrator's reading, assumptions, and decisions are recorded
  separately, step by step, as the work is broken down, handed out,
  checked, and gated. One parent per order; the parent holds the
  coordination lease only, each child names its parent, and the
  parent closes at the final human gate once every child has been
  checked from disk. See `docs/parent-tickets.md`.

### Planned, not yet available

- A hosted or multi-user service of any kind.
- Larger-model proven profiles for the Windows AMD engine beyond the
  pinned smoke model.

If a feature is not listed under "What works", treat it as planned
unless a dated note says otherwise.

## Guided setup

```sh
python kranial.py setup --plan                 # detect + print plan, touches nothing
python kranial.py setup --plan --json          # machine-readable plan
python kranial.py setup --dry-run              # scaffold plan + recipe plan
python kranial.py setup                        # only this writes config + migrates
```

`setup --plan` (and `--dry-run`, which prints the scaffold plan first):

1. **Detects** hardware and OS — GPU vendor/model, VRAM, driver, and
   relevant runtimes — or accepts an override with
   `--hardware-json FILE` for reproducible plans.
2. **Recommends an engine** from the decision table below, based on
   vendor, GPU series, and OS.
3. **Prints a gated install/update plan** first: prerequisite checks
   with minimum versions, then per-step size, source, hash-or-digest
   pin, and rollback. Steps are gated — each waits for confirmation of
   the previous one, and nothing runs on the user's machine without a
   gate. Install or update starts only after the plan is approved.
4. **Sizes the default model to VRAM** (larger tiers use larger models;
   unknown VRAM falls back to the smallest safe default), wires the
   chosen harness/runtime/endpoint/engine/model, seeds profiles, and
   ends with a smoke ticket to verify the install end to end.

The `kranial/guided_setup.py` module (stdlib only) sits on top of
`detect` and `setup --plan`: it classifies the 5-layer stack gaps
(harness / runtime / endpoint / engine / model — a runtime binary never
implies an engine, and only `stack capture --harness` sets the harness),
annotates each install step with a confirmation gate, a hash check
(recorded at install time, never fabricated) and a hash-snapshot
rollback, and injects the Soul pointer marker-delimited, idempotently
and backup-first. It installs and writes nothing by itself. See
[`docs/GUIDED_SETUP.md`](docs/GUIDED_SETUP.md) for the setup guide:

```sh
python -m kranial.guided_setup --self-test
python -m kranial.guided_setup --detect detect.json --plan plan.json [--out REPORT.md]
```

`update` follows the same discipline: without `--confirm` it prints
pending migrations and exits without changing anything; with
`--confirm` it backs up first, migrates, verifies with
`PRAGMA integrity_check`, and restores the pre-update file on failure.

## Inference engines

Kranial does not bundle an inference engine. `setup --plan` recommends
one of three local engines based on detected hardware. Evidence levels
are stated per row and per path — an untested path is labelled
untested, never presented as supported.

| Engine | Best for | Platform / GPU fit | Evidence level | Provenance / source |
| --- | --- | --- | --- | --- |
| **Basalt** | NVIDIA GPUs, including Blackwell (RTX 50-series) | Windows / Linux, NVIDIA; CUDA 13 + cuBLAS, driver R580+; prebuilt release archive v0.11.0, hash-pinned | **Probed on NVIDIA hardware** (driver check via `nvidia-smi`); install steps gated, not auto-run | Kranial recipe `_recipe_basalt` in `kranial.py`; upstream release `basalt/basalt` v0.11.0 |
| **Radiance** | AMD GPUs on Linux (RDNA3/4, incl. Strix) | Linux, AMD RDNA3/4; ROCm 10.1, Docker (`stilldeadcode/radiance:2.13.0`, digest-pinned) or source build | **GPU validated 2026-12-26** — laptop Acer Swift 7840U/780M gfx1103 CachyOS Docker MiniCPM5-2B IQ8R loaded 2.1s 2.97GiB decode 22.75 tok/s prompt 199.7 TTFT 106ms. Earlier CPU/host-backend smoke also verified 2026-12-26 (SmolLM2-135M-Instruct, host backend, 126.7 tok/s decode, no GPU visible) | Kranial recipe `_recipe_radiance` in `kranial.py`; upstream `StillDeadcode/radiance` 2.13.0 (Codeberg); GPU validation recorded 2026-12-26 |
| **Brilliance** | AMD GPUs on Windows (RDNA4) | Windows 11, AMD RDNA4; Adrenalin 26.11.2; win64 zip 2026.12.25, SHA256-pinned; R9700 supported, 9070 / 9060 XT preview (labelled, never the default) | **Untested on AMD hardware** — recipe only; community evidence needed. Pinned smoke profile: MiniCPM5-2B (3.04 GiB) | Kranial recipe `_recipe_brilliance` in `kranial.py`; upstream `adamczhang/Brilliance` release 2026.12.25 |

Notes:

- Basalt also serves non-Blackwell NVIDIA cards; Blackwell-only kernels
  fall back where needed.
- Radiance's GPU route is validated 2026-12-26 on an Acer Swift
  7840U/780M gfx1103 (CachyOS, Docker, MiniCPM5-2B IQ8R: loaded 2.1s,
  2.97GiB, decode 22.75 tok/s, prompt 199.7, TTFT 106ms). Other GPU
  models and ROCm builds beyond that run remain unproven — re-run
  `setup --plan` and check the recorded evidence for your machine.
- Brilliance defaults to the pinned MiniCPM5-2B smoke profile until a
  larger model is proven on that engine; VRAM tiers do not promote it.
- Engine versions, pins, and sources are recorded in the plan Kranial
  prints for your machine — re-run `setup --plan` rather than trusting
  this table for exact pin values.

## Database layout

Path resolution, first match wins:

1. `--db <path>` on any command (global, before the subcommand).
2. `$KRANIAL_DB`
3. `config.json` `"db"` (written by `setup`)
4. `<home>/data/kranial.sqlite` — home is `--home`, else `$KRANIAL_HOME`,
   else `~/.kranial`.

Every other setting resolves the same way — explicit CLI flag, then
environment variable, then `config.json`, then the built-in default.
Fresh defaults are generic: no project or personal names are baked in.
Setup writes `config.json` with defaults such as lease TTL 900 s,
heartbeat/age stall thresholds (30 min / 24 h), and backup/archive
directories under the DB parent.

Adopting an existing database: point `--db` (or `$KRANIAL_DB`) at it.
Setup never moves or renames the file; with `--no-migrate` it leaves
the schema alone, otherwise only pending migrations are applied.

### Database safety

The DB path is **protected**: `connect()` checks the SQLite header
and runs `PRAGMA integrity_check` before writing anything. A
non-DB or corrupt file gives one clean, actionable error (no
traceback) and is left byte-for-byte unchanged — never overwritten
or truncated. Back up before `migrate` / `update` / `setup` on a
live DB (SQLite backup API or a file copy of the main file plus
`-wal`/`-shm` when present; `update --confirm` backs up first and
restores on failure). Keep the live DB off setup/smoke runs: use a
scratch DB under a job folder. Migrations are forward-only and
idempotent (schema v11; migration 0011): fresh installs apply
`[1..11]`; re-running applies nothing.

### Isolated project homes (`kranial project`)

Project isolation lives in tooling; production injection stays seamless
(`--db` / `$KRANIAL_DB` / `$KRANIAL_HOME` resolve exactly as before
outside `project`). A test/benchmark arm is just a named project, e.g.
`--name test-arm-b`.

```sh
kranial project setup --home <project-home> [--name <name>]  # creates <project-home>/,
                                                 # data/kranial.sqlite, workspace/
                                                 # (+ config.json project_name if --name)
kranial project run --home <project-home> -- <command...>  # KRANIAL_HOME/KRANIAL_DB
                                                 # set for the child only;
                                                 # no shell, exit code passed through
kranial project env --home <project-home>              # prints KRANIAL_HOME=… / KRANIAL_DB=…
```

`setup` refuses a path that exists non-empty, is already a kranial home,
is the default home (`~/.kranial`) or inside it, or is the filesystem
root — with no partial writes on refusal. `run` and `env` refuse a
missing or uninitialised project home and the default home. Prefer
`project run` for smoke checks so a bare `kranial` inside the child always
resolves the project DB, never the live one.

Role tool restrictions (grant the least the harness allows):
orchestrator — ticket creation, `ticket lint`, dispatch, and
return-check only; no unrestricted write to the DB or deliverables
(use the CLI). Worker — writes only ticket deliverables and
evidence. Inspector — read/verify files and hashes, record the gate
only. Gatekeeper (human) — records the final gate only.

## Agents & stack

The stack is modelled as five **separate layers** — harness, runtime,
endpoint, engine, model — each recorded with a name, optional version,
provenance, and confidence 0.0–1.0. Layers are never conflated: a
runtime binary found on `PATH` is evidence for the runtime layer only
and never implies an engine.

```sh
python kranial.py agent add --seat-id alice --display-name "Alice Example" \
  --role "Example role" --harness example-harness \
  --runtime example-runtime --endpoint http://localhost:8080 \
  --engine Basalt --model example-model
python kranial.py agent list [--json]
python kranial.py agent show --seat-id alice

python kranial.py detect [--json]
python kranial.py stack capture [--json]
python kranial.py stack list [--json] [--limit N]
python kranial.py stack show --id 1
```

Migrations are forward-only: `migrate` applies only pending migrations
when `user_version` is behind the latest; re-running applies nothing.

## Roles & topology

Roles are **contracts, not required seats**: seven contracts —
`decomposer`, `worker`, `inspector`, `gatekeeper`, optional `router`,
optional `orchestrator` (ticket-control-only advanced), and optional
`orchestrator-starter` (recommended multi-seat default) — each with responsibilities, forbidden actions, inputs,
outputs, gates, lifecycle steps, and a paste-ready Soul block.
Stored in the existing `agent_profile.role` column (no migration). One seat may wear several roles on different passes;
gate separation is structural — the worker pass never records the
gate that accepts its evidence, and the final gate is a person.
Schema v10 adds fencing: claim issues a per-ticket monotonic fence,
and checkpoint/evidence/gate/close validate it (gate: fence +
unexpired lease, not holder); close releases the lease in the same
transaction. Schema v11 (migration 0011) adds cleanup. Whenever a ticket has an active lease with a fence,
checkpoint, evidence, gate, and close all require the matching
`--fence` — a plain fence-0 write is accepted only where no lease
or fence exists (pre-v10 legacy fence-0 leases included).

Local serving with llama.cpp: start the server with `--jinja` for
chat templates, and set a context and parallel limit that fit the
workload, e.g. `llama-server -m <model>.gguf --jinja -c 32768
--parallel 2` (raise `-c` for long tickets; keep `--parallel`
small enough that concurrent requests do not thrash VRAM).
Orchestrator + optional inspector + fencing token is the
recommended topology for reliable runs; a worker alone is the
minimum.

```sh
python kranial.py roles list [--json]
python kranial.py roles show --role worker [--json]   # full contract + Soul block
```

Full design (contracts, Soul blocks, setup flows): **`ROLES.md`**.

### Novice default — single-model, step by step

One seat, one model, roles worn as passes
(`decomposer → worker → inspector → human gatekeeper`, router omitted):

```sh
python kranial.py setup --plan          # 1. detect + gated plan, touches nothing
python kranial.py setup                 # 2. scaffold, defaults, migrate
python kranial.py agent add --seat-id <you> --display-name "<You>" \
  --model <single-model> --role worker  # 3. the one seat
# 4. Paste Soul blocks: roles show --role decomposer|worker|inspector|gatekeeper
python kranial.py roles topology --mode novice   # 5. re-read the plan
# 6. First ticket: fill `ticket schema`, lint until ok:true
python kranial.py ticket schema
python kranial.py ticket lint --file ticket.txt
# 7. add-ticket -> claim -> checkpoint --require-lease -> evidence add
#    -> gate REVIEWER -> stop at the human final gate
```

### Veteran — detect, propose, diff, gated apply

```sh
python kranial.py roles topology --mode veteran [--json]   # read-only proposal
python kranial.py roles apply --mapping-json mapping.json            # diff only
python kranial.py roles apply --mapping-json mapping.json --confirm  # writes roles
```

The proposal maps existing `agent_profile` seats heuristically
(role already naming a contract stands; `decomp*`/`orchestrat*` →
decomposer, `inspect*`/`qa` → inspector, `gate*`/`human` →
gatekeeper, `rout*` → router, else worker); uncovered roles are
gaps, never phantom seats. Default and `--dry-run` write nothing;
`--confirm` writes exactly the printed diff. Multi-seat and router
use are opt-in. Any override is acknowledged explicitly by editing
the mapping and confirming its diff.

### Ticket lint / schema

```sh
python kranial.py ticket schema [--json]            # atomic ticket template
python kranial.py ticket lint --file <ticket> [--json]  # exit 1 on FAIL
```

`ticket lint` checks the `[T-XXX] [Assignee: …]` header and every
labelled field of the atomic format, plus a recipe
warning for visual-asset tickets. Scaffolding, not a gate: it proves
shape, never scope, method, or acceptance.

## Lifecycle commands

```sh
python kranial.py detect [--json] [--home DIR]          # read-only hardware/stack report
python kranial.py setup [--home DIR] [--db PATH] [--force] [--dry-run] [--no-migrate]
                        [--gatekeeper NAME]   # asks on a tty; default HUMAN
python kranial.py update [--confirm] [--dry-run] [--rollback] [--backup-dir DIR]
python kranial.py archive [--out DIR] [--ticket T-XXX] [--dry-run] [--force]
python kranial.py dashboard [--out FILE] [--json] [--limit N]
python kranial.py gatekeeper show
python kranial.py gatekeeper rename --name NAME        # on the fly, history unchanged
python kranial.py gate --ticket T-XXX --gate HUMAN --outcome APPROVED
                        # --inspector omitted: uses the configured gatekeeper name
```

**Gatekeeper name:** the final-gate person name is stored in
the DB (`gatekeeper_profile`, singleton, default `HUMAN`) and mirrored in
`config.json` as `gatekeeper_name`. `setup` asks for it on a tty
(`--gatekeeper NAME` / non-interactive default `HUMAN`). `gatekeeper
rename` updates the profile on the fly — existing `ticket_gate` history
and in-flight ticket rows are never rewritten. `gate --gate HUMAN`
without `--inspector` stores the configured name (DB profile >
`$KRANIAL_GATEKEEPER` > config > `HUMAN`); an explicit `--inspector`
always wins. The gatekeeper migration also admits `REJECTED`/`BLOCKED` gate outcomes
and free-form inspector names, copying history verbatim.

## Development

```sh
python -m unittest discover -s tests   # from the repo root
```

## Production lifecycle

- **Single row per ticket id:** `add-ticket` on an existing id advances
  `attempt` (and `status`, if given) in place; it never inserts a second row.
- **`checkpoint --require-lease`** rejects a checkpoint from a non-holder or
  an expired lease (without the flag, holder discipline is by convention).
- **`release --ticket --holder`** frees the lease for re-claim; **`close`**
  is the atomic end of the lifecycle (final checkpoint +
  status/gate/closed_date + lease release).
- Note: `connect()` opens the DB read-write (WAL) — for read-only
  inspection of a live DB use `mode=ro&immutable=1` via sqlite3 directly.

## License

Kranial is licensed under the [Apache License, Version 2.0](LICENSE).
See the `LICENSE` file for the full text, and `NOTICE` for attribution information. Copyright 2026 Reworked Pte Ltd.

## Evidence levels

How the claims in this README are backed:

- **Verified by test** — covered by the automated test suite
  (`python -m unittest discover -s tests`, 290 tests passing at time of
  writing, 2026-12-31).
- **Verified by run** — exercised end to end on a scratch database or
  in a container, with output recorded (e.g. Radiance GPU validation
  2026-12-26 — Acer Swift 7840U/780M gfx1103, CachyOS, Docker,
  MiniCPM5-2B IQ8R, loaded 2.1s, 2.97GiB, decode 22.75 tok/s, prompt
  199.7, TTFT 106ms; Radiance host-backend smoke, 2026-12-26;
  lifecycle detect/setup/update/archive smoke).
- **Recipe only** — the plan is implemented and printed by
  `setup --plan`, but no install has been run on that hardware yet
  (Brilliance).
- **Planned** — intended, not implemented. Labelled as such above.

*Describes the current alpha on the `main` branch; behaviour may change before a tagged release.*
