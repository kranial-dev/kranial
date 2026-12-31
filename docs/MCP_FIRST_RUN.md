# Kranial first run — orchestrator-starter flow

For an orchestrator-starter agent that will drive Kranial through
the MCP server. The driver is **opt-in and explicit**: nothing is
enabled, registered, or dispatched until the human says so.

## 1. Install

```sh
pip install kranial            # or from a local clone:
pip install .                  # then `kranial --version` → 0.1.0a18
```

## 2. Enable the MCP server on one agent

Configure `kranial mcp` as a stdio child for exactly one agent
(OpenBot snippet in `docs/MCP.md`; Claude Code / generic harnesses
use the same command). Point `KRANIAL_HOME` / `KRANIAL_DB` at a
scratch project home first — prove the tools on a scratch DB before
the live one. Check `tools/list` shows exactly the seven tools, including `kranial_heartbeat`.

## 3. "Set up Kranial for this project"

Ask the agent to set up Kranial for the project. It runs the guided
setup flow (`docs/GUIDED_SETUP.md`):

1. **Project home** — `kranial project setup --home <project-home>
   [--name <name>]` creates `data/kranial.sqlite` and `workspace/`;
   use `kranial project run --home <project-home> -- …` for every
   lifecycle call so the project DB is resolved, never the live one.
2. **Seat registration** — register each seat
   (`kranial agent add --seat-id …`) and prime its target file
   (`kranial marker setup --seat-id … --confirm`); verify with
   `kranial marker show --seat-id … --json`.
3. **Sub-agent priming** — workers get the claim-first Soul pointer
   from `KRANIAL_SEAT_GUIDE.md` (template=2); orchestrators and
   gatekeepers get the check-first opening and never claim a lease.
4. **Smoke ticket** — one atomic ticket end to end:
   `add-ticket` → `kranial_claim` → a completed step →
   `kranial_checkpoint` (with the claim fence) →
   `kranial_evidence` → `kranial_gate` (REVIEWER, distinct
   inspector) → `kranial_verify` (`ok: true`). Only then is the
   setup proven.

## 4. Opt in to the driver loop

Only after the smoke ticket passes, enable the driver for this
project explicitly (a human gate, not a default). The driver then:
preflights (project home, DB, ticket OPEN, never dispatch the same
ticket ID twice), dispatches a fresh context per ticket, branches on
measured exit codes (success → driver-side `verify`; failure →
re-prompt with defects; exit 3/4 → poll, never re-send), verifies
before dispatching dependents, parks on `/pending`, and retries at
most 3 times after the initial attempt with an identical-failure
stop. Driver-recorded gates use a named inspector (e.g.
`driver-inspector`), never `HUMAN`.

## Boundaries

- Production lifecycle on the laptop only; scratch DBs for tests.
- No commit, publish, merge, or version bump at setup — the human
  final gate decides those.
- Never dump environment variables or secrets while setting up;
  check presence and length only.
