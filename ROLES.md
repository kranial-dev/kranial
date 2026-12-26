# Kranial roles & topology (T-KRANIAL-ROLES-TOPOLOGY)

**Roles are contracts, not required seats.** A role is a set of
responsibilities, inputs, outputs, and forbidden actions (below, and
machine-readable via `python kranial.py roles show --role <role>`).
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

## The five role contracts

| Role | Optional | One line | Gate recorded |
| --- | --- | --- | --- |
| `decomposer` | no | Splits intent into self-contained, one-deliverable atomic tickets. | none (MICA checks ticket completeness) |
| `worker` | no | Executes exactly one ticket as written; returns evidence, not approval. | none — MICA first, then the ticket's named gate |
| `inspector` | no | Independently checks actual files/hashes/diffs/tests against the ticket. | `MICA` |
| `gatekeeper` | no | Final, human gate: canon, method, visual approval, batch, promotion, spending, merge. | `ALBERT` (word-for-word `--verbatim`); `CARRIE` only for method sign-off / before-v4 |
| `router` | **yes** | Hands a ticket verbatim to exactly one named worker; returns the result faithfully. | none — routing is not a gate |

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
hold. The Kranial seat pointer (`KRANIAL_SEAT_GUIDE.md` §Soul pointer)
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
# 7. Run it: add-ticket -> claim -> checkpoint --require-lease (before
#    every long step / compaction) -> evidence add -> gate MICA ->
#    stop at the human final gate.
```

## Veteran — detect, propose, diff, gated apply

Existing seats are detected from `agent_profile`; nothing is invented
and nothing is written until the human confirms.

```sh
python kranial.py roles topology --mode veteran [--json]   # read-only
```

The proposal maps each seat by heuristic (a stored role already naming
a contract stands; `decomp*`/`orchestrat*` → decomposer,
`inspect*`/`qa` → inspector, `gate*`/`albert` → gatekeeper,
`rout*` → router, otherwise → worker). Roles no seat covers are
reported as **gaps** — a seat is never created for a role, and the
router stays optional. A seat whose stored role is free text keeps
its model; only the role column is proposed for change.

Apply is gated — default (and `--dry-run`) prints the diff only:

```sh
# mapping.json: {"Sherry": "inspector"} or [{"seat_id": "Sherry", "role": "inspector"}]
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
