# Kranial lifecycle — skill (policy only)

Policy for agents using Kranial through the MCP driver or the CLI.
Procedure, commands, and role templates live in `KRANIAL_SEAT_GUIDE.md`
and the agent's `AGENTS.md`; this file adds no lifecycle of its own.

## Identity is self-declared

`holder` (and `inspector` on gates) is a string, not authentication.
Anyone who can spawn or write to the MCP server / run the CLI can
claim any seat. Treat the local process and file permissions as the
trust boundary. Pass `holder` explicitly on every tool call — never
rely on a default, environment, or config fallback for identity.

## Claim first, fence passthrough

- Claim before any work; record the expiry and the fence from the
  claim output in the first checkpoint.
- Pass the claim fence unchanged on every checkpoint, evidence, and
  gate write. Never compute, predict, cache, or retry with a fence.
- On a stale-fence rejection, no row was written: reclaim and resume
  from the latest checkpoint. Never retry with the old fence.
- Gate validates fence + unexpired lease, not holder. The inspector
  is a separate seat from the claim holder; an APPROVED gate with an
  active lease needs an explicit inspector distinct from the holder.

## Checkpoint policy — choose at preflight, record in the first checkpoint

| Policy | Use when | Checkpoint when | Evidence |
|---|---|---|---|
| `light` | trivial / short | end or milestones only | optional |
| `batch` | large but non-critical, many micro-steps | several completed micro-steps per checkpoint | only when worth proving |
| `standard` | important / precise / risky / irreversible / handoff-likely | after each completed step | only when a step produced an artifact worth proving |

Uncertain → `standard`. Checkpoint only after a completed step, never
mid-step and never before compaction. Every checkpoint needs a
non-blank `next_step` (preferred) or `stage` naming the next gated
step. Use `require_lease` on ticket checkpoints. A final checkpoint
may carry `"handover": true` to release the lease in the same
transaction so the inspector can claim immediately.

## Evidence and gates

- Record evidence as it is produced. Hashes are computed from the
  file itself; never record a path that does not exist.
- Worker self-QA is evidence, not a gate. Never approve your own
  evidence or record your own acceptance gate.
- REVIEWER first (inspection), then the ticket's named gate. HUMAN
  gates are the human's only, verbatim, with the date. A driver
  records gates under a named inspector (e.g. `driver-inspector`),
  never `HUMAN`, and never as the claim holder for APPROVED.

## Verify before depending

- Read tools (`verify`, `packet`) are side-effect-free: they create
  no lease and renew nothing. `verify` re-hashes evidence and checks
  the checkpoint chain, state hashes, lease/fence, and gate state.
- A `pending` gate state is not a pass — it blocks dependents
  exactly as a failure does. Only `ok: true` dispatches a dependent.
- `verify --run-checks` executes only commands recorded as
  acceptance checks from a trusted source; treat those commands as
  shell code in your working directory.

## Diagnostics hygiene

- Never dump environment variables or secrets in diagnostics,
  tickets, or reports. Check presence and length only, keep values
  redacted. Redact logs and evidence before saving.
- If a secret appears in tool output, stop, do not repeat it, and
  report only that an exposure occurred.
