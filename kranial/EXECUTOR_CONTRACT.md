# Executor contract

The contract an executor (worker seat) follows for one ticket. This
document is the reference for `T-KRANIAL-STRUCTURE-2A`; it changes no
lifecycle behaviour — **no lifecycle code change in 2A**. Claim,
checkpoint, evidence, gate, and close semantics are exactly as
`KRANIAL_SEAT_GUIDE.md` and `lifecycle.py` already define them; 2A adds
only `profile show`, `ticket new`, and this document.

## Claim with fence

- Claim first, before any work: `kranial claim --ticket <id>
  --holder <seat>`. The claim prints the lease expiry and a fencing
  token (`fence=<n>`).
- Every later write — checkpoint, evidence, gate, close — passes
  `--fence <token>` with `--require-lease` where the command requires
  it. A stale or missing fence is rejected with no row written; reclaim
  and resume before writing again.
- A checkpoint renews the lease; a heartbeat renews it during silent
  steps. Never steal a live lease held by another holder.

## Checkpoint policy by kind

Checkpoint after every completed step — never mid-step, never before
compaction. The worker chooses the policy at preflight and records
`policy` plus `policy_reason` in the first checkpoint:

| policy | when | checkpoint when |
|---|---|---|
| `light` | trivial / short | end or milestones only; evidence optional |
| `batch` | large, non-critical, many micro-steps | several completed micro-steps per checkpoint (`--batch-steps-json` / `--batch-steps-file`, each `{"id": ..., "status": "done"}`) |
| `standard` | important / precise / risky / irreversible / handoff-likely (default when uncertain) | each completed step; `--evidence-file` only when a step produced an artifact worth proving |

Every checkpoint carries the minimum state: ticket, attempt, holder,
`next_step` (preferred; `stage` is the legacy fallback), inputs,
`outputs_so_far`, `lease_expires_at`, `fence`, `acceptance_check`,
`must_remain_unchanged`, plus `policy` / `policy_reason`. A final
checkpoint may carry `"handover": true` to release the lease in the
same transaction so the inspector can claim immediately.

## Evidence: append-only and latest-per-path

- `evidence add` hashes the file itself (bytes / SHA-256 from file
  bytes); never record a path that does not exist.
- Evidence rows are append-only facts: a superseded file gets a new
  row, never an edit. Consumers read the latest row per path; older
  rows remain history.

## Gate honesty and `inspector_id` NULL legacy

- Worker self-QA is evidence, not a gate. The worker never records its
  own acceptance gate; it stops at the named gate and returns for
  inspection.
- A gate records who inspected (`--inspector`, a recorded claim, not
  authentication), the outcome, and the fence. With an active lease an
  `APPROVED` gate requires an explicit inspector distinct from the
  claim holder.
- `ticket_gate.inspector_id` (schema v12) is additive and unpopulated
  by the current `gate` command: legacy rows carry an empty
  `inspector_id` and the `inspector` name stays the authority. Do not
  backfill or reinterpret legacy `inspector_id` values.

## Dependency table and cycle check

- `ticket.depends_on` is a JSON array of ticket id strings (schema
  v12, stored canonically by `add-ticket`); `ticket.parent_id` links a
  child to its parent (`idx_ticket_parent`, `ON DELETE RESTRICT`).
- Claim is blocked until every `depends_on` entry is `PASS`
  (unknown ids also block).
- Cycle check: a ticket may not depend, directly or transitively, on
  itself. The dependency graph must be acyclic before claim; a cycle
  is a dispatch error, not a workable ticket. (2A documents the rule;
  enforcement stays with the existing claim / add-ticket validation.)

## `auto_close`, verify, rehash, atomic

- `ticket.auto_close` (0/1, schema v12) marks a ticket eligible for
  automatic close once its gate and acceptance checks pass; the close
  itself remains gate-before-close.
- `verify` is read-only and writes nothing. It rehashes every evidence
  file against its recorded bytes / SHA-256, re-checks checkpoint seq
  contiguity and every stored `state_sha256`, and checks lease / fence
  and gate state. With `--run-checks`, only commands explicitly
  recorded as acceptance checks run.
- Close is atomic: one transaction writes the final `stage: "done"`
  checkpoint, the ticket status / gate / `closed_date`, and the lease
  release. A handover checkpoint likewise releases the lease in the
  same transaction.

## Packet dimensions

`packet` reports three separate status dimensions — never merged:

1. **Stored status** — the `ticket.status` column as written.
2. **Derived status** — from lease, latest checkpoint, and gate rows
   only, defined exactly as: `CLAIMED` when an unexpired active lease
   exists regardless of stage; `REVIEW` when no active lease and the
   latest checkpoint stage is `done` or handover and no `APPROVED`
   gate row exists; otherwise `OPEN`. Implemented once as
   `lifecycle.derived_status` and shared by the packet helper and
   `profile show`.
3. **Named gate plus latest gate outcome** — the ticket's named gate
   and the most recent `ticket_gate` outcome (or none).

The packet is bounded, deterministic, and refs-only for evidence:
hashes and counts stay exact when output is truncated.

## References

- `kranial profile show` — read-only aggregation of config,
  `agent_profile`, `gatekeeper_profile`, and version. Includes hygiene
  (read-only, writes nothing, no secret values printed), a signing
  reference (reference-only: no signing key stored; evidence identity
  is the SHA-256 of file bytes), a no-secret reference (environment
  variables and secret-bearing config keys reported by key name /
  presence only, values redacted), and the three status dimensions
  above (`--ticket <id>` for one ticket, all tickets otherwise).
- `kranial ticket new --ticket <id> --parent-id <id> --kind <kind>
  --deliverable <path> --acceptance <command>` — emits a
  reference-only skeleton of at most 800 characters: parent id, kind,
  deliverable path, and acceptance command. It writes no DB row and
  accepts no instructions — nothing is re-quoted.
