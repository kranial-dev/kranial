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

> Kranial: on every ticket, claim your lease first, checkpoint state before any long step or context compaction, record evidence with hash, and stop at the named gate — a claim or checkpoint without its hash is not done.
> Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo (kranial-dev/kranial, main) before your first claim — lifecycle commands, checkpoint minimum, evidence/gate/close, contention, resume drill. If the guide is missing, STOP and report; do not improvise the lifecycle.

---

## 1. Pinned invocation

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite <command> …
```

- `<KRANIAL_PY>` is pinned verbatim by each ticket (AGENTS.md §3.1).
  Current pin: `<home>/shared/jobs/2026-12-26/<ticket>/kranial.py`
  (kranial-dev/kranial `main`). Promotion to `tools/script/kranial.py` in
  `github.com/kranial-dev/kranial` is proposed (T-KRANIAL-DOGFOOD-PHASE0),
  **not approved** — do not use it until human gates it.
- All timestamps SGT. Default lease TTL **900 s**; `--ttl-seconds` may be
  raised only when the ticket says so. Heartbeat at least every TTL/2
  (≤450 s default) during long runs (ComfyUI batches, Kokoro bakes).
- The live DB is opened read-write by `connect()` — never use it for setup or
  smoke verification; use a scratch DB (e.g. `shared/jobs/<date>/<ticket>/scratch.sqlite`).

## 2. Lifecycle — pinned commands, in order

### 2.1 Register (new ids only)

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite add-ticket \
  --ticket T-XXX --assignee <Seat> --attempt v1 --status OPEN
```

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

No claim, no work. Claim prints the expiry; record it in the first
checkpoint. Renew before expiry:

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite heartbeat \
  --ticket T-XXX --holder <Seat> [--ttl-seconds 900]
```

Heartbeat is holder-only and fails on an already-expired lease (takeover,
§4). If claim fails because another holder owns an unexpired lease, see §4.

### 2.3 Checkpoint — before every long step and before any compaction

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite checkpoint \
  --ticket T-XXX --holder <Seat> --state-file <job-folder>/state.json --require-lease
```

- `--state-file` or `--state-json`, exactly one. `--require-lease` rejects a
  checkpoint with no active lease, a different holder, or an expired lease.
  Always pass it on dogfood tickets.
- State is canonicalised (sorted keys, compact separators) and stored with
  `state_sha256`; `seq` auto-increments. **Never pass `--seq` manually.**
- Checkpoint before generation, extraction, bake, test suites — and
  **immediately before any context compaction**. Compaction is a scheduled
  checkpoint point, not an emergency.

#### Checkpoint state minimum (all fields required)

```json
{
  "ticket": "T-XXX",
  "attempt": "v1",
  "holder": "<Seat>",
  "stage": "<next gated step, verbatim from the ticket>",
  "inputs": ["<exact paths read>"],
  "outputs_so_far": [{"path": "<exact path>", "status": "done|in-progress|failed"}],
  "lease_expires_at": "<expiry printed by claim/heartbeat>",
  "acceptance_check": "<exact CLI command or evidence proving completion>",
  "must_remain_unchanged": ["<approved parts / source files / recipe fields, or 'none'>"]
}
```

A checkpoint missing any field is incomplete — re-issue it before the long
step. This state is what makes the §5 resume drill sufficient.

### 2.4 Evidence — as produced, hash before record

```text
python <KRANIAL_PY> --db <home>/data/kranial.sqlite evidence add \
  --ticket T-XXX --path <exact path> --kind <report|raw|extract|preview|qa|screenshot|log> \
  [--in-repo] [--committed-sha <sha>]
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
  [--verbatim "<decision, word-for-word>"] [--decision-md-anchor "<STATE/DECISIONS.md anchor>"]
```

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
  --ticket T-XXX --holder <Seat> --outcome PASS|FAIL|BLOCKED [--state-file <job-folder>/state.json]
```

Guards: unexpired lease held by `--holder`, ≥1 prior checkpoint, ≥1 gate row.
Close only after the ticket's named gate has been recorded — never close past
it. The lead's single `STATE/TICKETS.jsonl` line (AGENTS.md §5) is still appended on
completion; `close` records the Kranial side, the ledger line is the
historical record. A closed ticket is claimed again only for a versioned
retry (v2/v3/v4), explicitly re-claimed.

## 3. Ticket template snippet

Dispatchers paste this into tickets (full text:
`<home>/shared/jobs/2026-12-26/<ticket>/TICKET_SNIPPET.md`):

```text
- Kranial: follow KRANIAL_SEAT_GUIDE.md (kranial-dev/kranial, main) — read before first claim.
  Pinned CLI: python <KRANIAL_PY> --db <home>/data/kranial.sqlite
- Lifecycle: add-ticket (if new id) -> claim --holder <Seat> -> checkpoint --require-lease
  before every long step and before compaction -> evidence add as produced -> gate -> close.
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

---

---

## 6. Roles & topology (T-KRANIAL-ROLES-TOPOLOGY)

Roles are **contracts, not required seats** — full contracts, Soul
blocks, and setup flows are in `ROLES.md` (machine-readable via
`roles show --role <role>`). Seat ↔ lifecycle mapping:

- **decomposer** — writes the atomic ticket; `ticket schema` +
  `ticket lint` before dispatch. No claim, no production work.
- **worker** — the only role that claims: `claim` → `checkpoint
  --require-lease` → `evidence add` → stop at the named gate. Never
  records its own acceptance gate.
- **inspector** — verifies evidence from disk, records the REVIEWER gate
  first; REJECTED names the exact failed check.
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

*This guide changes only by a ticket that names it. Soul one-liner text is
pinned by T-KRANIAL-DOGFOOD-DESIGN §1; command behaviour by
T-KRANIAL-DOGFOOD-PHASE0 (release/close/--require-lease, self-hashing
evidence, single-row add-ticket); role contracts by
T-KRANIAL-ROLES-TOPOLOGY.*
