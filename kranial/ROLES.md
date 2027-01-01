# Kranial roles & topology

**Roles are contracts, not required seats.** A role is a set of
responsibilities, inputs, outputs, and forbidden actions (below, and
machine-readable via `kranial roles show --role <role>`).

**File-driven sources (current).** Role behaviour is plain Markdown in
`kranial/roles/<role>.md`, assembled with `kranial/hygiene.md`, a
direction file, and per-seat deltas by the project's `composition.toml`
(whole files only, in listed order). `kranial roles show` prints the
contract plus the role file path; there are no embedded soul blocks or
template versions — the content hash is the version. Render with
`kranial render check|diff|apply --seat <name> --home <project-home>`.
One seat may wear several roles on different passes; several seats may
share one role. A seat needs only to be registered
(`agent add`) and to claim/checkpoint under its current role. Roles
are stored in the existing `agent_profile.role` column (schema v6) —
**no migration, no new table**. License: Apache-2.0 (see `LICENSE` /
`NOTICE`); any topology override below is acknowledged explicitly by
the human, never assumed.

Gate separation is structural, not head-count: **the worker who
produced evidence never records the gate that accepts it**, and the
**human final gate is a person** — never a seat on its own authority.

**Model floor.** The orchestrator needs a capable model: a capable
local model in the Qwen4 / Glimmer-1.5-30B class, or a capable API
route. Weak small models may fake-complete work, roleplay dispatch
instead of dispatching, or overwrite files and the database. Free
API routes work, but they have rate limits — dispatch within them.
The inspector is optional but recommended for high-reliability or
heavier tasks; the orchestrator + optional inspector + fencing
token is the recommended topology. Every claim issues a fencing
token — checkpoint, evidence, gate, and close use the matching
`--fence`, and close releases the lease in the same transaction.

**Tool restrictions** (least privilege where the harness allows):
orchestrator — create tickets, `ticket lint`, dispatch, verify
returns; no unrestricted write to the DB or deliverables (CLI
only). Worker — writes only ticket deliverables and evidence.
Inspector — read/verify files, hashes, diffs, and tests; record the
gate only. Decomposer — write tickets only. Router — pass through
verbatim only.

## The seven role contracts

| Role | Optional | One line | Gate recorded |
| --- | --- | --- | --- |
| `decomposer` | no | Splits intent into self-contained, one-deliverable atomic tickets. | none (REVIEWER checks ticket completeness) |
| `worker` | no | Executes exactly one ticket as written; returns evidence, not approval. | none — REVIEWER first, then the ticket's named gate |
| `inspector` | no | Independently checks actual files/hashes/diffs/tests against the ticket. | `REVIEWER` |
| `gatekeeper` | no | Final, human gate: canon, method, visual approval, batch, promotion, spending, merge. | `HUMAN` (word-for-word `--verbatim`); `LEAD` only for method sign-off / before-v4 |
| `router` | **yes** | Hands a ticket verbatim to exactly one named worker; returns the result faithfully. | none — routing is not a gate |
| `orchestrator` | **yes** | Ticket-control-only advanced profile. Checks the atomic packet, dispatches to exactly one named worker or decomposer, verifies returns from disk. Single marker block; router is an optional layer only for complex multi-channel/department setups, not a forced sub-pass. | none — dispatch/return-check is not a gate |
| `orchestrator-starter` | **yes** | Recommended multi-seat default. Project-home-first starter: decomposes into atomic one-deliverable tickets, dispatches to exactly one named worker by skill/folder access, verifies returns from disk, escalates to the human final gate. | none — REVIEWER first, then the named gate; final gate human |

Full contracts (does / does-not / inputs / outputs / lifecycle steps /
paste-ready Soul block) are the single source of truth in
`kranial.py:ROLE_CONTRACTS`:

```sh
python kranial.py roles list [--json]
python kranial.py roles show --role worker [--json]   # incl. Soul block
```

### Soul blocks

Each contract carries one paste-ready block. Novices paste all four
non-optional blocks into their **one** seat's Soul and wear them as
passes; veterans paste the blocks for the roles their seats actually
hold. `roles show --role orchestrator-starter` (the recommended
multi-seat default; `--role orchestrator` is the
ticket-control-only advanced profile, and `--role router`)
gives the optional blocks:

```sh
python kranial.py roles show --role orchestrator-starter
python kranial.py roles show --role orchestrator
python kranial.py roles show --role worker
python kranial.py roles show --role inspector
python kranial.py roles show --role decomposer
python kranial.py roles show --role gatekeeper
``` The Kranial seat pointer (`KRANIAL_SEAT_GUIDE.md` §Soul pointer)
sits above all of them and is unchanged by this ticket.

## Novice default — single-model topology, step by step

One seat, one model. Roles are passes of that seat, in order:
`decomposer → worker → inspector → human gatekeeper`. The router is
omitted. Same-model self-checking is evidence, not a gate — the
inspector pass is a *different pass* (fresh claim, evidence re-read
from disk, hashes verified), even when the model is the same.

```sh
# 1. Plan first — hardware/engine detection, gated plan. Touches nothing.
python kranial.py setup --plan
# 2. Scaffold home, write config defaults, migrate.
python kranial.py setup
# 3. Register the single seat on the single chosen model.
python kranial.py agent add --seat-id <you> --display-name "<You>" \
  --model <single-model> --role worker
# 4. Paste the Soul blocks: roles show --role decomposer|worker|inspector|gatekeeper
# 5. Re-read the topology plan.
python kranial.py roles topology --mode novice
# 6. First ticket: scaffold + lint until ok:true.
python kranial.py ticket schema > ticket.txt   # fill in the fields
python kranial.py ticket lint --file ticket.txt
# 7. Run it: add-ticket -> claim -> checkpoint --require-lease (after
#    every completed step; never mid-step, never before compaction) -> evidence add -> gate REVIEWER ->
#    stop at the human final gate.
```

## Guided setup presets — solo → small → large → custom

The ladder between the novice single-model default above and the
veteran free mapping below. A preset is **guidance only**: it writes
nothing. Applying one means `agent add` for new seats, `roles apply
--confirm` for role changes (dry-run first), and pasting the listed
Soul blocks. The schema never changes — roles stay in
`agent_profile.role` (v6), tickets/checkpoints/evidence/gate rows are
append-only, and `add-ticket` re-registration updates in place.
**Upgrading or downgrading between presets never loses data** —
downgrades map roles back the same way and leave extra seats
registered but unclaimed; never delete a seat, ticket, or evidence
row to shrink a preset.

```sh
python kranial.py roles topology --mode solo|small|large|custom [--json]
```

Model tiers below are the `VRAM_TIERS` defaults from
`default_model_for_vram` (all Q4_K_M): ≥20 GiB Qwen3-32B · 12–20 GiB
Qwen3-14B · 6–12 GiB Qwen3-8B · <6 GiB/unknown MiniCPM5-2B. Run
`setup --plan` first in every preset — it probes hardware and picks
the engine (`decide_engine`) before any model is chosen. In every
preset the human final gate is a person, never a seat on its own
authority, and the worker who produced evidence never records the
gate that accepts it.

| Preset | Seats | Models | Router | Next step |
| --- | --- | --- | --- | --- |
| `solo` — solo model worker | 1 seat (`worker`) + human gatekeeper | 1 | omitted | → `small` |
| `small` — small orchestrated team | decomposer, worker, inspector + human | 1–2, sequential | optional | → `large` |
| `large` — large parallel team | decomposer, worker lanes (≥4), inspector(s), optional router + human | 2–3 tiers | optional, recommended | → `custom` |
| `custom` — veteran mapping | existing seats, detected | kept per seat | opt-in | top of the ladder |

### Solo model worker (`--mode solo`)

- **Seats/roles:** one seat registered as `worker` (the only seat);
  `decomposer` and `inspector` are separate passes by the same seat
  (fresh claim, evidence re-read from disk); `gatekeeper` is the
  human person.
- **Soul blocks:** `worker`, then `decomposer` and `inspector`
  (worn as separate passes); the `gatekeeper` block goes to the
  human's instructions, not the seat's. Plus the Kranial seat
  pointer above all of them.
- **Gate policy:** worker pass produces evidence only, never a gate;
  inspector pass records REVIEWER first (same-model self-checking is
  evidence, not a gate); HUMAN final, word-for-word
  `--verbatim`; LEAD only before v4. Stop at the named gate.
- **Hardware/model:** any single GPU, including <6 GiB / unknown
  VRAM. One model only — the VRAM-tier default for the probed GPU.
  One job at a time; generation keeps the single-runner VRAM
  hand-off (unload before, free after).
- **Upgrade → `small`, no data loss:** keep the solo seat as
  `worker`; `agent add` a decomposer (strongest model) and an
  inspector (different/stronger model than the worker if VRAM
  allows); `roles apply --confirm` only if the stored role changes;
  paste the new seats' Soul blocks. Existing tickets, checkpoints,
  evidence, and gate rows are untouched.

### Small orchestrated team (`--mode small`)

- **Seats/roles:** `decomposer` lead (strongest model; no production
  work), one `worker` (mid tier), one `inspector` (different or
  stronger than the worker preferred; same model only with an
  independent evidence re-read), human `gatekeeper`. Router optional
  — add only for a verbatim pass-through with no judgement.
- **Soul blocks:** `decomposer`, `worker`, `inspector` per seat;
  `router` only if that seat exists; `gatekeeper` to the human only.
- **Gate policy:** gate separation by seat — the producing worker
  never records the accepting gate. REVIEWER first by the inspector
  from actual files/hashes/diffs (REJECTED names the exact failed
  check; ≤3 surgical retries); LEAD method sign-off before v4;
  HUMAN final for canon, method, visual approval, batch,
  promotion, spending, merge. Router records no gate.
- **Hardware/model:** `setup --plan` first. 12 GiB+ preferred so
  the decomposer/inspector tier fits with sequential worker
  loading; below that, one model loaded at a time. Two tiers max:
  decomposer/inspector Qwen3-14B (12–20 GiB) or Qwen3-32B
  (≥20 GiB); worker Qwen3-8B (6–12 GiB) or the same model
  reloaded. Unknown/<6 GiB: MiniCPM5-2B worker, human-led
  decomposition.
- **Upgrade → `large`, no data loss:** keep all three seats and
  their roles. Add a router (optional) and one specialised
  `worker` seat per parallel lane (art, sound, writing, design,
  QA…) plus a second inspector when lanes run concurrently;
  `roles apply --confirm` for role changes only; paste the new
  seats' Soul blocks.

### Large parallel team (`--mode large`)

- **Seats/roles:** `decomposer` lead; a pool of specialised
  `worker` lanes (art, sound, writer, designer, QA — all the same
  `worker` contract; specialisation lives in the seat_id and the
  ticket recipe, not in new roles); one or more `inspector` seats,
  never the producer of the evidence they accept; optional
  `router`; human `gatekeeper`. At least 6 seats in total.
- **Soul blocks:** `decomposer`, `worker` (every lane seat),
  `inspector` (every inspector seat), `router` if added,
  `gatekeeper` to the human only.
- **Gate policy:** gate separation by seat *and* by evidence —
  an inspector never checks a lane it worked. REVIEWER first on every
  ticket from actual files/hashes/diffs; same-model checker bots
  are evidence, not gates. LEAD before v4; HUMAN final,
  human, word-for-word. Parallelism is ticket-scoped: distinct
  tickets, distinct job folders/files, one claim per ticket;
  generation stays behind a single runner with VRAM hand-off —
  heavy models serialise even across lanes.
- **Hardware/model:** `setup --plan` first; size the pool to
  probed VRAM/GPUs. 20 GiB+ or multi-GPU/multi-host recommended;
  below that run lanes sequentially and treat the setup as
  `small`. Tiers: decomposer Qwen3-32B (≥20 GiB); inspectors
  Qwen3-14B (12–20 GiB), a different model from the lanes they
  check; worker lanes Qwen3-8B (6–12 GiB) per lane,
  MiniCPM5-2B for lightweight lanes. Unknown/<6 GiB: do not
  scale past `solo`. Heartbeat leases at least every TTL/2 during
  long parallel runs.
- **Upgrade → `custom`, no data loss:** freeze the large topology
  and remap freely with `roles topology --mode custom` +
  `roles apply` (dry-run first, `--confirm` to write). To shrink:
  map lanes back to `worker`/`inspector` and leave extra seats
  registered but unclaimed.

### Custom / veteran mapping (`--mode custom`)

The veteran path with its ladder position made explicit: detect
existing `agent_profile` seats, propose a role per seat, report
uncovered non-optional roles as gaps, and apply only a confirmed
mapping (see the Veteran section below for the full heuristic and
apply rules). Models stay as registered per seat; re-run
`setup --plan` only when hardware or engine changes. Custom is the
top of the ladder — jump straight here from any preset by mapping
the existing seats, or refine a large topology in place, without
data loss.

## Veteran — detect, propose, diff, gated apply

Existing seats are detected from `agent_profile`; nothing is invented
and nothing is written until the human confirms.

```sh
python kranial.py roles topology --mode veteran [--json]   # read-only
```

The proposal maps each seat by heuristic (a stored role already naming
a contract stands; `decomp*`/`orchestrat*` → decomposer,
`inspect*`/`qa` → inspector, `gate*`/`human` → gatekeeper,
`rout*` → router, otherwise → worker). Roles no seat covers are
reported as **gaps** — a seat is never created for a role, and the
router stays optional. A seat whose stored role is free text keeps
its model; only the role column is proposed for change.

Apply is gated — default (and `--dry-run`) prints the diff only:

```sh
# mapping.json: {"alice": "inspector"} or [{"seat_id": "alice", "role": "inspector"}]
python kranial.py roles apply --mapping-json mapping.json          # diff only
python kranial.py roles apply --mapping-json mapping.json --dry-run
python kranial.py roles apply --mapping-json mapping.json --confirm  # writes roles
```

Unknown seats or roles are rejected; `--dry-run` with `--confirm` is
an error. **Override acknowledged:** if the proposal is wrong, edit
the mapping file and re-run `--dry-run` first — the diff you confirm
is the diff that is written, and the human who confirms it owns the
override. Multi-seat and router use are opt-in on top of this: add
seats with `agent add`, assign the router only when a pass-through
with no judgement is genuinely needed.

## Ticket lint / schema scaffolding (for weak orchestrators)

`ticket schema` prints the atomic format (AGENTS.md §5) as a fill-in
template. `ticket lint --file <ticket>` checks presence and
non-emptiness of every labelled field plus the `[T-XXX] [Assignee: …]`
header, exits non-zero on any error, and warns on visual-asset tickets
missing a recipe block. Lint is scaffolding, not a gate: it proves
shape, never scope, method, or acceptance.

```sh
python kranial.py ticket schema [--json]
python kranial.py ticket lint --file ticket.txt [--json]   # exit 1 on FAIL
```

## Relationship to the seat guide

`KRANIAL_SEAT_GUIDE.md` is still the lifecycle procedure (claim →
checkpoint → evidence → gate → close, contention, resume drill).
This document is the topology layer above it: which contract each
seat wears, and how a setup of one or many seats maps onto that
lifecycle. Where they overlap, the guide wins on commands, this
document wins on role assignment.
