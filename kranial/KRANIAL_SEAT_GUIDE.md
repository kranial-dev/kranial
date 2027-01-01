# KRANIAL_SEAT_GUIDE.md — Seat lifecycle procedure (production)

**Audience:** production worker seats (alice, art-worker, audio-worker, writer,
designer, qa-worker). Orchestrator never claims; lead claims only when taking
a ticket herself; reviewer records gate verdicts, does not claim.

**Authority:** this guide is procedure only. `AGENTS.md` (<project-root>)
remains the constitution — human's gate, reviewer's inspection, lead's method
sign-off, one-deliverable tickets, statelessness. Kranial is the
resume/lease layer: it records claim, checkpoint, evidence, gate, and close
so a compacted or restarted session can resume without chat memory. A claim
or checkpoint without its hash is not done.

**Soul pointer (what every seat Soul carries, verbatim):**

> Kranial: on every ticket, claim your lease first, then check the ticket packet and original instructions. Preflight feasibility against context and tools; if the ticket cannot fit or tools are missing, stop before work and ask to re-scope or issue better tools. If explicitly resuming, continue from the last checkpoint hash and next step. If fresh, checkpoint after every completed step, record evidence with hash, continue immediately, and stop only at the named gate or deliverable. Retrieve checkpoints in bounded pages; never dump the whole ticket or DB into context.
> Fresh chat: if the user's whole message is only a short resume intent with no other task content, treat it as dropped-ticket resume only if exactly one open, not live-leased ticket exists for this seat; if multiple, list and ask; if none, ask what to continue; if lease is live elsewhere, warn before reclaiming.
> Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo (kranial-dev/kranial, main) before your first claim — lifecycle commands, checkpoint minimum, evidence/gate/close, contention, resume drill. If the guide is missing, STOP and report; do not improvise the lifecycle.

Role-aware first line (marker `canonical_body`, no schema change): the
claim-first opening above applies only to decomposer, worker, and
inspector. Orchestrator, router, and gatekeeper instead get the
check-first opening ("check the ticket packet and original instructions
first" — `marker.INJECTION_TEXT_NO_CLAIM`); their role template supplies
the positive first step, and none is primed to claim a lease.

---

## 1. Pinned invocation

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite <command> …
```

- `<KRANIAL_PY>` is pinned verbatim by each ticket (AGENTS.md §3.1).
  Current pin: `<home>/shared/jobs/2026-12-26/<ticket>/kranial.py`
  (kranial-dev/kranial `main`). Promotion to `tools/script/kranial.py` in
  `github.com/kranial-dev/kranial` is proposed (T-KRANIAL-PHASE0),
  **not approved** — do not use it until human gates it.
- Generic equivalent (no project paths): `kranial --db <home>/data/kranial.sqlite <subcommand>`
  when the `kranial` entry point is on `PATH`; the DB placeholder is
  `<home>/data/kranial.sqlite` (fresh-install default, see README
  "Fresh install").
- Timestamps are stored canonically in UTC (`+00:00`); date-only fields render in the project configured timezone (config `timezone`, default system local at setup; `KRANIAL_TIMEZONE` overrides). A model-supplied `--at`/`--now` offset that disagrees with the configured timezone is rejected. Default lease TTL **900 s**; `--ttl-seconds` may be
  raised only when the ticket says so. First-run setup (and an
  orchestrator-starter's first parent) asks for the longest silent job
  — sleeping/generation wait where the agent cannot heartbeat — and
  stores `lease_ttl_seconds` above it (answer + 300 s buffer, never
  equal); blank/none/unknown keeps 900. A ticket with known generation
  work states its own TTL and passes `--ttl-seconds` on claim and on
  every heartbeat (and checkpoint renewal). Heartbeat at least every
  TTL/2 (≤450 s default) during long runs (ComfyUI batches, Kokoro
  bakes). A checkpoint renews the lease (proof of life) in the same
  transaction; a heartbeat renews it during awake silent steps with no
  completed step to checkpoint. Heartbeat age: under TTL/2 is
  alive-and-waiting; at/past TTL/2 with the lease alive is possibly
  stalled; expired is dead, takeover eligible.
- The live DB is opened read-write by `connect()` — never use it for setup or
  smoke verification; use a scratch DB (e.g. `shared/jobs/<date>/<ticket>/scratch.sqlite`).
- **Protected DB path.** `connect()` validates the SQLite header and
  `PRAGMA integrity_check` before writing. A non-DB or corrupt file
  fails with one clean, actionable error, file left unchanged — never
  overwritten or truncated. Back up the live DB first (SQLite backup
  API; `update --confirm` backs up and restores on failure) before
  `migrate` / `update` / `setup` on it. Migrations `[1..10]` are
  forward-only and idempotent.

## 2. Lifecycle — pinned commands, in order

### 2.1 Register (new ids only)

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite add-ticket \
  --ticket T-XXX --assignee <Seat> --attempt v1 --status OPEN \
  [--instructions "<original instructions, verbatim>" | --instructions-file <path>]
```

Original instructions are stored verbatim on the ticket row (v8) with
their SHA-256. They are surfaced only on an explicit resume/trigger
(`resume --reason compaction|dropped-ticket|explicit`), bounded and paged
(default 2000 chars; `--instructions-limit` / `--instructions-offset`);
`resume --reason fresh` reports hash/char count only and resurrects
nothing. Re-registration with `--instructions` updates them in place.

One row per id: re-registration updates in place (explicit `--attempt`
advances progression, explicit `--status` updates); first registration keeps
its `created_date`/`assignee`/`status`. Every other command rejects an
unknown ticket, so `add-ticket` precedes first use. Re-attempts: `--attempt
v2|v3` after reviewer's correction retry, `v4` only after lead's method
sign-off (AGENTS.md §1/§3.5).

### 2.2 Claim — first action after reading the ticket and AGENTS.md

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite claim \
  --ticket T-XXX --holder <Seat> [--ttl-seconds 900]
```

No claim, no work. Claim prints the expiry and the fencing token
(`claimed T-XXX for <Seat> fence=<n> until <expiry>`); record both in
the first checkpoint. The fence is per-ticket, monotonic, and issued
at every claim (first, handover, expiry reclaim, same-holder
re-claim): heartbeat preserves it, release never resets it. Renew before expiry:

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite heartbeat \
  --ticket T-XXX --holder <Seat> [--ttl-seconds 900]
```

Heartbeat is holder-only and fails on an already-expired lease (takeover,
§4). The typed `kranial_heartbeat` tool (MCP) mirrors this exactly:
`ticket` + `holder` required, optional `ttl_seconds` / `fence` / `at`;
the fence is validated if given and never changed. If claim fails
because another holder owns an unexpired lease, see §4.

### 2.3 Checkpoint — after every completed step (never mid-step, never before compaction)

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite checkpoint \
  --ticket T-XXX --holder <Seat> --state-file <job-folder>/state.json --require-lease \
  --fence <token from claim>
```

Pass `--fence` with the token from your claim on every
checkpoint/evidence/gate/close write. Whenever a ticket has an
active lease with a fence, checkpoint, evidence, gate, and close
all require the matching `--fence` — including plain checkpoints
without `--require-lease`. On a fenced lease a missing or older
fence is rejected with no row written (stale write): reclaim and
resume before writing again. The fence-0 legacy path is preserved
only where no lease or fence exists, and for pre-v10 fence-0
leases; that boundary is the whole rule — no lease/fence, fence 0;
active fenced lease, matching fence required.

- `--state-file` or `--state-json`, exactly one. `--require-lease` rejects a
  checkpoint with no active lease, a different holder, or an expired lease.
  Always pass it on every ticket.
- `--holder` and `--seq` may be omitted where safe: holder resolves as
  explicit > `$KRANIAL_DEFAULT_HOLDER` > config `default_holder` > OS user
  (an unresolvable holder is a clear error naming all three ways to set it),
  and `seq` defaults to `MAX(seq)+1` computed under a write lock. An explicit
  `--seq` already taken is rejected as a conflict — never silently reused.
  Without `--require-lease` any holder may checkpoint, so holder spoofing is
  still possible: do not widen that without `--require-lease`.
- State is canonicalised (sorted keys, compact separators) and stored with
  `state_sha256`; `seq` auto-increments. **Never pass `--seq` manually.**
- Retrieve checkpoints in bounded pages only:
  `ticket checkpoints --ticket T-XXX [--limit N] [--offset N]` — newest
  first, default page 20, with `total` / `next_offset`. Never dump the whole
  ticket or DB into context.
- Checkpoint **after every completed step** — generation, extraction,
  bake, test suite — and never mid-step. Models cannot see their context
  percentage, so no checkpoint is keyed to context %, a long step, or
  compaction: the previous step's completed-step checkpoint is the resume
  point, and a compaction just resumes from it (§5).

#### Checkpoint state minimum (all fields required)

```json
{
  "ticket": "T-XXX",
  "attempt": "v1",
  "holder": "<Seat>",
  "next_step": "<next gated step, verbatim from the ticket; preferred — `stage` is the legacy fallback>",
  "stage": "<next gated step, verbatim from the ticket>",
  "inputs": ["<exact paths read>"],
  "outputs_so_far": [{"path": "<exact path>", "status": "done|in-progress|failed"}],
  "lease_expires_at": "<expiry printed by claim/heartbeat>",
  "fence": "<token from claim>",
  "acceptance_check": "<exact CLI command or evidence proving completion>",
  "must_remain_unchanged": ["<approved parts / source files / recipe fields, or 'none'>"]
}
```

Every checkpoint (all policies) must carry a non-blank `next_step` or
`stage` fallback — a missing next step is rejected before the DB opens.
`packet`/`resume` derive `next_step` from the real `next_step` field
first, falling back to `stage`; `packet --json` also carries the
bounded (≤4000 chars, `state_truncated` when cut) latest-checkpoint
`state`, so compaction resume can recover e.g. `child_ticket_ids`
from the packet alone.
A final checkpoint may carry `"handover": true`: after fence
validation it releases the holder's lease in the same transaction
(ticket status/gate untouched), so the inspector claims immediately
with a higher fence. Non-final checkpoints never release.
A checkpoint missing any field is incomplete — re-issue it after the
completed step it records.

Worked example (handover):

```sh
kranial project run --home <home> -- kranial checkpoint --ticket T-XXX --holder <Seat> --require-lease --fence 1 --state-json '{"ticket": "T-XXX", "attempt": "v1", "holder": "<Seat>", "next_step": "inspector REVIEWER gate", "inputs": ["<exact paths read>"], "outputs_so_far": [{"path": "<exact path>", "status": "done"}], "lease_expires_at": "<claim expiry>", "fence": "1", "acceptance_check": "<exact CLI command>", "must_remain_unchanged": ["none"], "handover": true}'
# lease released immediately; inspector: claim (new fence) -> gate --fence <new fence>
``` This state is what makes the §5 resume drill sufficient.

**Checkpoint policy (no schema change).** The worker decides the
policy at preflight, after inspecting the work — the worker knows
best on inspecting. Set `policy` in the state or pass `--policy`;
record the chosen policy and reason (`policy`, `policy_reason`) in
the first checkpoint. Absent or uncertain means `standard`:

| policy | use when | checkpoint when | evidence |
|---|---|---|---|
| `light` | trivial/short | end / milestones only (`"milestone": true` or `stage: "done"`) | optional |
| `batch` | large but non-critical, many micro-steps | several completed micro-steps per checkpoint | only when worth proving |
| `standard` | important/precise/risky/irreversible/handoff-likely | each completed step | `--evidence-file` only when a completed step produced an artifact worth proving |

Several completed micro-steps may be recorded atomically in one
checkpoint with `--batch-steps-json` / `--batch-steps-file` (array of
`{"id": ..., "status": "done"}`; merged into the hashed state under
`steps`). Never mid-step: any other `status`, a duplicate `id`, an
invalid `policy`, a blank `policy_reason`, or a missing `stage`
(resume `next_step`) fails cleanly with no row written. Policy /
batch validation runs before the DB opens, so a rejected call leaves
no partial checkpoint or evidence. The worker template names
`--policy light|batch|standard` in its one-call checkpoint form; the
template text is hash-pinned, so any wording change there needs a
template ticket, not a guide edit.

**Disposable one-shots (`light`, no ceremony).** Skip Kranial entirely
when the work is one command with nothing to resume, no shared state,
and no gate. Otherwise: claim once, do the work, then a single
`checkpoint --policy light` at the end or a milestone
(`"milestone": true` or `stage: "done"`), with `--evidence-file` in
the same call only if a file is worth hashing. Confirm with
`packet --ticket T-XXX --json`, record the gate, then
`verify --ticket T-XXX` (gate row required to pass). Frequency drops;
fence, expiry, and state-minimum rules do not. Use `batch` or
`standard` instead for multi-step, handover, or compaction-prone work.
No overhead percentage is promised: the saving is the per-step
checkpoints and separate evidence/heartbeat calls that do not
happen, and it scales with the step count the ticket would
have had. See README "Disposable one-shots".

### 2.4 Evidence — as produced, hash before record

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite evidence add \
  --ticket T-XXX --path <exact path> --kind <report|raw|extract|preview|qa|screenshot|log> \
  [--fence <token from claim>] [--in-repo] [--committed-sha <sha>]
```

- The CLI computes `bytes`/`sha256` from the file itself; a missing or
  non-file path fails. Caller-supplied `--bytes`/`--sha256`, if given, are
  validated against the computed values and a mismatch fails the record.
- Never record evidence for a path that does not exist: "a claimed evidence
  path that does not exist is a failed deliverable" (AGENTS.md §4).
- Visual evidence additionally records width/height/opaque/bbox per the
  ticket's QA profile; `--in-repo` + `--committed-sha` only for evidence the
  ticket explicitly requires committed (`canary/<ticket-id>/`).
- Evidence rows are append-only facts: a superseded file gets a new row,
  never an edit.

### 2.5 Gate — reviewer first, then the named gate

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite gate \
  --ticket T-XXX --gate <REVIEWER|LEAD|HUMAN> --inspector <name> --outcome <APPROVED|REJECTED|BLOCKED> \
  [--fence <token from active claim>] \
  [--verbatim "<decision, word-for-word>"] [--decision-md-anchor "<STATE/DECISIONS.md anchor>"]
```

`--inspector` is a recorded claim, not authentication. With an active lease, an `APPROVED` gate (HUMAN/REVIEWER/LEAD) requires an explicit `--inspector` distinct from the claim holder; non-APPROVED outcomes and the no-lease legacy path are unchanged.

The gate validates the fence and an unexpired lease, **not the holder**:
the inspector is a separate seat from the claim holder, so pass the
active claim's fence. A stale-fence gate is rejected with no row written.
One row per gate passed, in order. Worker self-QA is evidence, not a gate.
On `HUMAN` gates `--inspector` is optional: omitted, it stores the
configured gatekeeper name (`gatekeeper_profile`, set by `setup`
asks/default HUMAN or `gatekeeper rename` on the fly; v7). Explicit
`--inspector` always wins; existing gate rows are history and are never
rewritten by a rename.
REVIEWER first (inspection); HUMAN last where AGENTS.md §0 reserves it (canon,
method, visual approval, batch, promotion, spending, merge); LEAD only for
method sign-off / before-v4. `--verbatim` is mandatory for HUMAN outcomes —
canon/method decisions are logged word-for-word with the date in
`STATE/DECISIONS.md`; the Kranial row mirrors, never replaces, that entry.
REJECTED returns the ticket to the worker with the exact failed check
(reviewer's ≤3 surgical retries); re-claim and re-checkpoint — prior evidence
rows stay.

### 2.6 Release and close

Release (holder-only; frees the ticket for re-claim, including by another holder):

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite release \
  --ticket T-XXX --holder <Seat>
```

Close (atomic, one transaction — final `stage:"done"` checkpoint + ticket
status/gate/closed_date + lease release):

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite close \
  --ticket T-XXX --holder <Seat> --outcome PASS|FAIL|BLOCKED [--fence <token from claim>] [--state-file <job-folder>/state.json]
```

Close releases the lease inside the same transaction as the final
checkpoint and ticket update (auto-release; `sweep --release-expired`
is the backup for leases that were never closed). A worker may hand
the ticket over earlier with a final checkpoint carrying
`"handover": true` (see §2.3): the lease releases in that checkpoint's
transaction, the inspector claims at once with a higher fence, and
the worker's old fence is stale for every later write. REVIEWER gates
with an active lease require `inspector != claim holder`.

Guards: unexpired lease held by `--holder`, ≥1 prior checkpoint, ≥1 gate row.
Close only after the ticket's named gate has been recorded — never close past
it. The lead's single `STATE/TICKETS.jsonl` line (AGENTS.md §5) is still appended on
completion; `close` records the Kranial side, the ledger line is the
historical record. A closed ticket is claimed again only for a versioned
retry (v2/v3/v4), explicitly re-claimed.

## 2.7 Prebuilt packet (bounded, deterministic)

```text
kranial --db <home>/data/kranial.sqlite packet --ticket T-XXX [--json] [--max-chars N]
```

One packet for a fresh/compaction session: id, assignee, attempt,
status, policy, named gate, original instructions (bounded, with
SHA-256 + char count; page with `--instructions-limit` /
`--instructions-offset`), latest checkpoint seq/hash/next step,
lease/fence state, evidence refs only (path + computed hash, never
contents), and exact next claim/checkpoint/evidence/packet commands
pinned to the resolved DB. Same DB state renders byte-identical
output; `--max-chars` (default 8000) cuts are flagged `truncated`.
Only the latest checkpoint is included — never dump whole history
or the DB. Unknown ticket fails cleanly.

## 2.8 Auto-verify (read-only, terse)

```text
kranial --db <home>/data/kranial.sqlite verify --ticket T-XXX [--json] [--run-checks] [--timeout 30] [--max-output 500]
```

Deterministic, read-only, no schema change, writes nothing (no lease
renewal). Checks, in order: ticket exists; every evidence file exists
and re-hashes to its recorded bytes/sha256; checkpoint seqs are
contiguous from 1 and every stored `state_json` re-hashes to its
`state_sha256`; lease/fence state (unexpired active lease, latest
checkpoint fence matches the active fence, no fence above the
per-ticket `fence_high_water`); gate state; and acceptance checks.
The gate check has three statuses: `passed` (latest gate row
APPROVED), `pending` (no gate rows and latest checkpoint stage is not
`done` — does NOT count toward `ok:true`/exit 0: final line reads
`PENDING`, printed as `PENDING gate`, `gate_state` in JSON), and `fail` (latest row REJECTED/FAIL, BLOCKED
→ `gate_state:blocked`, or stage-`done` checkpoint with no APPROVED
row). Acceptance with nothing recorded stays `fail`. A `light`-policy
latest checkpoint with zero evidence rows passes the evidence check
explicitly ("evidence optional under light policy"); standard/batch
with zero evidence rows still fail. Output is one `PASS <name>` / `FAIL <name>: <detail>` line per
check plus a summary; exit 0 on pass, nonzero on fail. `--json`:
`{"ticket", "ok", "checks": [{"name", "status", "detail" (fail only)}]}`.

By default **nothing is executed**: acceptance is a presence check.
With `--run-checks`, only commands explicitly recorded as acceptance
checks run — the ticket row's `acceptance` column and the latest
checkpoint state's `acceptance_check` / `acceptance_checks`. No other
field (summary, instructions, evidence paths) is ever treated as a
command. **Trust boundary:** those recorded commands run via the
shell in the caller's working directory, so record only commands from
sources already trusted to write the ticket row or the latest
checkpoint. Each run has `--timeout` (default 30 s); a failure keeps
the exit code and the last `--max-output` (default 500) chars of
combined output as the detail. A model handles exceptions only —
re-run `verify` after fixing, never approve from chat.

## 3. Ticket template snippet

Dispatchers paste this into tickets (full text:
`<home>/shared/jobs/2026-12-26/<ticket>/TICKET_SNIPPET.md`):

```text
- Kranial: follow KRANIAL_SEAT_GUIDE.md (kranial-dev/kranial, main) — read before first claim.
  Pinned CLI: python <KRANIAL_PY> --db <home>/data/kranial.sqlite
- Lifecycle: add-ticket (if new id) -> claim --holder <Seat> -> checkpoint --require-lease
  after every completed step (never mid-step, never before compaction) -> evidence add as produced -> gate -> close.
  No claim, no work. Stop at the named gate.
```

## 4. Contention — two seats, one ticket

1. **Claim held, unexpired, another holder:** do not work, do not checkpoint
   under their lease. Wait for expiry (or ask the holder to `release`), then
   claim. If the ticket is misrouted, report it — Orchestrator/reviewer reassign;
   a seat never steals a live lease.
2. **Claim held, expired:** the lease is dead. Claim again (holder-only
   `heartbeat` fails on expired leases — that failure is the signal), then
   `resume` (§5) and reconcile against the latest checkpoint before acting:
   outputs listed as `done` must exist with matching hashes before reuse.
3. **Same holder, second session:** one holder, one active session. The new
   session `resume`s first; it does not re-claim until the previous session's
   lease expires or is released.
4. **Close vs claim race:** `close` requires the holder's unexpired lease;
   if another holder claimed after expiry, the first holder must re-claim
   (and re-checkpoint) before closing — a close by a non-holder fails.
5. Rule of thumb: if two `resume` outputs disagree on `stage` or
   `lease_expires_at`, the later checkpoint seq wins; if still ambiguous,
   STOP and report both — never guess which session is current.

## 5. Resume drill — after compaction or restart

Run this, in order, before any other action on a resumed ticket:

1. `resume --ticket T-XXX` — read the latest checkpoint state, its
   `state_sha256`, lease holder/expiry, gate rows, and evidence rows.
2. Verify every `outputs_so_far` entry marked `done`: file exists, hash
   matches its evidence row. Missing/mismatched → mark the stage not-done,
   re-run that step only (≤2 internal retries, AGENTS.md §3.5).
3. Check the lease: still held by you and unexpired → `heartbeat` and
   continue at the checkpointed `stage`. Expired or held by another →
   §4 contention, then re-checkpoint with `--require-lease` before resuming.
4. Re-read the ticket's Acceptance Check and `must_remain_unchanged` from the
   checkpoint (not from memory); confirm nothing approved was touched while
   compacted.
5. Continue at the next gated step only. If the checkpoint is missing any
   §2.3 minimum field, write a fresh checkpoint first and note the gap in
   the job folder `JOB.md`.

Drill acceptance: a fresh session, given only `resume` output + the job
folder, can state the next gated step, the lease state, and every evidence
hash — without opening chat history. If it cannot, the checkpoint was not
minimum-complete.

### 5.1 Resume modes and the recovery preamble

`resume --ticket T-XXX --reason {fresh,compaction,dropped-ticket,explicit}`
(default: `explicit`) always prints a JSON packet whose `preamble` carries:
ticket id, `reason`, lease state, latest checkpoint `seq` + `state_sha256`,
`next_step` (the checkpoint's `stage`), `fence` / `fence_status`
(`current` when the latest checkpoint fence matches the active
lease, `stale` when a newer claim superseded it, `none` when there
is no active lease or checkpoint), `latest_checkpoint_fence`, a
`conflict` flag, and the stored original instructions. Modes:

- **`fresh`** — no resume trigger. Preamble reports checkpoint seq/hash and
  lease only; original instructions are *not* surfaced and no checkpoint
  state is returned. Start fresh: claim, preflight, checkpoint after every
  completed step. Never auto-resurrect prior work.
- **`compaction`** — context was compacted. Preamble surfaces the original
  instructions (bounded/paged) and the latest checkpoint; continue from its
  hash and `next_step`.
- **`dropped-ticket`** — the ticket was dropped between chats. Same packet
  as `compaction`; the fresh-chat trigger below decides whether to use it.
- **`explicit`** — the user explicitly asked to resume this ticket. Same
  packet as `compaction`.

If the latest checkpoint's `original_instructions_sha256` /
`instructions_sha256` (or verbatim `original_instructions` / `instructions`)
disagrees with the stored original instructions, the preamble sets
`conflict: true` with `conflict_detail` and prints `CONFLICT: … — stop and
ask`: stop and ask which source wins before acting on either. Large
original instructions are bounded to a 2000-char page by default — page
with `--instructions-limit` / `--instructions-offset`; the preamble always
carries the full-text SHA-256 and char count so a page can be verified
without dumping the text whole.

### 5.2 Fresh-chat trigger

Fresh chat: if the user's whole message is only a short resume intent with no other task content, treat it as dropped-ticket resume only if exactly one open, not live-leased ticket exists for this seat; if multiple, list and ask; if none, ask what to continue; if lease is live elsewhere, warn before reclaiming.

That is a trigger check, not a guess: count open, unleased tickets for
this seat first. Exactly one → `resume --reason dropped-ticket`. Multiple →
list them and ask. None → ask what to continue. A live lease elsewhere →
warn before reclaiming (never steal it: §4 contention).

---

---

## 6. Roles & topology (T-KRANIAL-ROLES-TOPOLOGY)

Roles are **contracts, not required seats** — full contracts, Soul
blocks, and setup flows are in `ROLES.md` (machine-readable via
`roles show --role <role>`). Seat ↔ lifecycle mapping:

- **decomposer** — writes the atomic ticket; `ticket schema` +
  `ticket lint` before dispatch. No claim, no production work.
- **worker** — the only role that claims: `claim` → work → `checkpoint
  --require-lease` after every completed step → `evidence add` → stop at the named gate. Never
  records its own acceptance gate. On resume, use the §5.1 preamble
  (`resume --reason …`) and bounded `ticket checkpoints` pages only.
- **inspector** — verifies evidence from disk, records the REVIEWER gate
  first; REJECTED names the exact failed check. Official optional role,
  recommended for high-reliability or heavier tasks; the gate validates
  fence + unexpired lease, not holder.
- **orchestrator-starter** (optional, recommended multi-seat default,
  single marker block `role=orchestrator-starter`) — project-home-first
  starter: decomposes intent into atomic one-deliverable tickets
  (`ticket lint` + feasibility), dispatches to exactly one named worker
  by skill/folder access (dependents only after dependencies verified,
  parallel only when independent), verifies returns from disk (packet,
  bounded checkpoints, verify, evidence hashes/diffs/tests), recommends
  a checkpoint policy, and escalates canon/method/batches/spending/
  merges/publishing/visual-canary/DB/seat decisions to the human final
  gate. Never claims a worker lease and records no gate.
- **orchestrator** (optional, ticket-control-only advanced, single
  marker block `role=orchestrator`) — checks the atomic packet,
  dispatches to exactly one named worker or decomposer, verifies
  returns from disk, never claims a worker lease and records no gate. Router is an optional layer only for complex
  multi-channel/department setups, not a forced sub-pass; when a router
  is used it records the routing flow in the DB and the harness
  transports the ticket.
- **gatekeeper (human final gate)** — records HUMAN with `--verbatim`;
  no seat self-approves. LEAD only for method sign-off / before-v4.
- **router (optional)** — verbatim pass-through to one named worker;
  routing is not a gate.

Novice default: one seat, one model, the four non-optional roles worn
as passes (`roles topology --mode novice`). Veteran: detect existing
seats, propose, diff, then `roles apply --dry-run` / `--confirm`
(`roles topology --mode veteran`) — multi-seat and router are
opt-in. Roles live in `agent_profile.role`; this ticket changed no
schema, no Soul, and no live DB.

## 7. File-driven render (current) and `#kranial` marker block

Seat files are rendered from source files — `kranial/hygiene.md`,
`kranial/roles/<role>.md`, a direction file, team/worker files, and a
per-seat delta — assembled in the order listed in the project home's
`composition.toml` (whole files only, no inference). Use:

```sh
kranial render check --seat <name> --home <project-home>
kranial render diff --seat <name> --home <project-home> --target <seat-file>
kranial render apply --seat <name> --home <project-home> --target <seat-file> [--dry-run]
```

`check`/`diff` validate and report only; tool calls (claim, checkpoint)
report a hash change and never rewrite mid-session. `apply` validates
first, writes atomically, backs up first (bounded), and updates the
registry `marker_hash` — whole-file SHA-256 of canonical UTF-8/LF bytes;
`marker_version` is retired. A bad edit (TOML, Markdown, duplicate,
budget, unresolved placeholder) keeps last-known-good. Custom roles
need an explicit `budget_key` or `budget` in the composition entry.

Registered seats also carry one managed block in their target file
(`Souls.md` or `AGENTS.md`):

```text
<!-- #kranial:start version=1 [role=<standard> template=1 template_hash=<sha256>] hash=<sha256> -->
<injection + fresh-chat trigger + procedure [+ standard role template] + pinned local variables>
<!-- #kranial:end -->
```

- **Role files, not templates.** A standard block's start line carries
  `role=` + `template=` + `template_hash=` (SHA-256 of the role file's
  bytes) in fixed order after `version=` and before `hash=`; legacy
  blocks without those fields still parse. Detection is exact: only
  the 5-token legacy or 8-token role-extended start shapes are valid.
  Custom roles (no role file) are a veteran extension, not standardized
  rollout scope.
- **Undefined / custom seats are skipped, never overwritten.** Role
  resolves as `--role` > registered `agent_profile.role` > existing
  block `role=`. If the resolved role is undefined (none) the patch
  reports `skipped-undefined` ("role undefined … — custom
  role/injection preserved, no write") and changes nothing. If it is
  custom (not a standard template) the patch reports `skipped-custom`
  ("role '<role>' is custom … — custom role/injection preserved, no
  write") and the file stays byte-for-byte identical, custom block
  inside and user content outside included. `marker setup --role`
  behaves the same (registers the seat, injects only for a standard
  role). Use `marker show --seat-id … --json` to see `role_kind`,
  `template_version` and `template_hash`.
- **Hash (version=1, deterministic).** SHA-256 hex of the canonical
  managed-block body only: the three pinned lines, the standard role
  template line + text when a standard role is pinned, then
  `Kranial local variables (pinned, version=1):` and one
  `- key: value` line per variable in fixed order (`db_path`,
  `cli_invocation`, `holder`, `seat_id`, `target_path`), joined with
  LF and no trailing newline. Marker lines are not hashed. A block is
  current (no-op) only when declared hash, recomputed hash, body,
  role and template_hash all equal the desired values.
- **Naming.** `marker_version` is the marker *format* version (`version=1`);
  the `template=` field is a legacy marker field (always 1) and
  `template_hash` is the role file's content hash. `marker show` prints
  `marker_version=<n> (format)` and
  `template: <block>/<current> stale|current|unknown`, derived from the
  target file (no registry rename/migration). Blocks with a stale
  `template_hash` are accepted and rewritten in place by `patch`
  (outside bytes preserved).
- **Registry (schema v9).** `agent_profile` holds `db_path`,
  `cli_invocation`, `holder`, `marker_target_path`, and the last-applied
  `marker_version` (format, 1/0) / `marker_hash` / `marker_updated_at`. Pre-v9 rows
  keep empty defaults and refuse until pinned exactly.
- **Patch.** `marker patch --seat-id <seat>` updates registered seats
  only; `marker patch --all` does every registered seat. An explicit
  unregistered `--path` needs `--seat-id` plus `--confirm` (or
  `--dry-run`). Only the bytes between the markers change; everything
  outside is preserved byte-for-byte. Duplicate markers, a missing
  end, or a malformed block (bad version/hash/body) refuse with an
  error and no write. Current blocks are a no-op with no write.
- **No-guess setup.** `marker setup --seat-id … [--path …] [--kranial-db …]
  [--cli-invocation …] [--holder] [--role <standard>] --confirm` reuses
  the seat's registered variables automatically (`agent add` pins
  `--kranial-db`, `--cli-invocation`, `--holder`,
  `--marker-target-path`, and the stored role); explicit flags
  override the registry. It injects only when every pinned local
  variable is present exactly from either source; missing or blank
  variables refuse, naming the exact missing list and the setup step,
  with no injection. Find the target first from the harness's own
  workspace setting (the `AGENTS.md` the harness actually loads —
  list that workspace and confirm the file exists; never guess a
  trial folder), then verify after patching with `marker show
  --seat-id … --json` and a grep for `#kranial:start` in the file:
  the start-line hash must match `marker show`.
- **Dry-run / backup.** Every patch and removal supports `--dry-run`
  (diff shown, nothing written, no backup). Real writes back up first
  (`<name>.kranial-backup.<stamp>` next to the file), write, verify,
  and restore the backup on failure.
- **Legacy a10 migration.** `marker migrate --seat-id … --path …
  --kranial-db … --cli-invocation … --role <standard> --confirm`
  replaces only an exact standard legacy segment (marker-delimited
  a10 two-line, plain two-line paste, or release-prep three-line
  marked form; see `marker.LEGACY_VARIANTS` with source commits).
  Modified, absent, or custom/undefined boilerplate skips with a
  diff/reason and no write. `marker patch` also migrates an exact
  segment instead of appending a second block. The gatekeeper
  template's consult mode is standard read-only template text (no
  custom overlay): `template_hash` covers the template definition
  only, the body hash covers the full canonical body.
- **Uninstall.** `marker uninstall --seat-id … --confirm` (or
  `--path …`) removes exactly the managed block, leaves all user
  content, and writes a backup plus a `<name>.kranial-uninstall-manifest.json`
  (pre/post hashes, backup, removed version/hash). The registry row
  and the database are kept — database removal stays a user choice
  (`uninstall --purge-db`); `uninstall` also cleans registered marker
  targets alongside legacy Soul blocks.

## 8. Project isolation (`kranial project`)

For smoke and test runs, use an isolated project home instead of the live
DB; a test/benchmark arm is just a named project (e.g.
`--name test-arm-b`). Production injection (`--db` / `$KRANIAL_DB` /
`$KRANIAL_HOME`) only is unchanged outside `project`.

```text
kranial project setup --home <project-home> [--name <name>]
  # creates <project-home>/, data/kranial.sqlite, workspace/ (+ config.json
  # project_name if --name); refuses a path that exists non-empty, is
  # already a kranial home, is the default home or inside it, or is the
  # filesystem root (no partial writes)
kranial project run --home <project-home> -- <command...>
  # child gets KRANIAL_HOME=<project-home> and
  # KRANIAL_DB=<project-home>/data/kranial.sqlite; argv exec, no shell;
  # stdout/stderr and the child exit code pass through unchanged
kranial project env --home <project-home>
  # prints KEY=VALUE lines for KRANIAL_HOME / KRANIAL_DB only
```

`run` and `env` refuse a missing or uninitialised project home and the
default home. Run verification through `project run` so a bare `kranial`
inside the child resolves the project DB, never the live one.

*This guide changes only by a ticket that names it. Soul one-liner text is
pinned by T-KRANIAL-DESIGN §1; command behaviour by
T-KRANIAL-PHASE0 (release/close/--require-lease, self-hashing
evidence, single-row add-ticket); role contracts by
T-KRANIAL-ROLES-TOPOLOGY.*
