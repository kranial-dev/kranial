# Kranial MCP driver — configuration

`kranial mcp` is a stdio, newline-delimited JSON-RPC server
(stdlib only, no `mcp` dependency, no network listener). It exposes
exactly seven tools, each delegating to the existing core functions
with no reimplemented lease, fence, hash, gate, or seq logic:

| Tool | Core entry point | When to use |
|---|---|---|
| `kranial_claim` | `cmd_claim` | First action on a fresh ticket; returns the core-issued fence |
| `kranial_heartbeat` | `cmd_heartbeat` | Awake long silent steps: liveness only, no step completed; renews lease, holder-only, fails on expired lease |
| `kranial_checkpoint` | `cmd_checkpoint` | After each completed step (policy-dependent); renews the lease (proof of life) |
| `kranial_evidence` | `cmd_evidence_add` | As each artifact is produced |
| `kranial_gate` | `cmd_gate` | REVIEWER first, then the named gate |
| `kranial_verify` | `build_verify` | After work is reported done; before dispatching dependents |
| `kranial_packet` | `build_packet` | Fresh / compaction session: bounded resume packet |

`holder` is a **required** argument on all seven tools. It is a
self-declared string, not authentication — the trust boundary is the
local process and file permissions. The fence is parsed from the
core's claim output and passed through unchanged by the caller;
read tools never create or renew a lease.

## Lease TTL and heartbeat age

The built-in default lease TTL is 900 s. First-run setup asks for the
longest silent job (sleeping / generation wait where the agent cannot
heartbeat) and stores `lease_ttl_seconds` above that duration
(answer + 300 s buffer, never equal); blank/none/unknown keeps 900.
An orchestrator-starter first run asks the same question before the
first dispatch and records the answer in the parent checkpoint state.
For known generation work, a ticket states its own TTL and the seat
passes `ttl_seconds` on claim and on every heartbeat (and checkpoint
renewal) — explicit beats env, config, and the 900 default; do not
rely on `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. A checkpoint
renews the lease (proof of life); `kranial_heartbeat` renews it
during awake silent steps with no completed step to checkpoint.
Heartbeat age distinguishes waiting from stalled: age under TTL/2 is
alive-and-waiting; age at or past TTL/2 with the lease still alive is
possibly stalled — check before dispatching dependents or reclaiming;
expired means dead, takeover eligible.

## Launch

```sh
python -m kranial mcp --db <project-home>/data/kranial.sqlite
# or, with the server's env set (as `kranial project run` injects):
KRANIAL_HOME=<project-home> KRANIAL_DB=<project-home>/data/kranial.sqlite \
    python -m kranial mcp
```

DB resolution follows the CLI: `--db` > `$KRANIAL_DB` >
`$KRANIAL_PROJECT_DB` > config `db` > `<home>/data/kranial.sqlite`.
Run it through `kranial project run --home <project-home> -- …`
whenever you want the project DB guaranteed, never the live one.

## OpenBot

Add to the agent's MCP server configuration (replace paths with the
project home; use the installed `kranial` entry point if preferred):

```json
{
  "mcpServers": {
    "kranial": {
      "command": "python",
      "args": ["-m", "kranial", "mcp"],
      "env": {
        "KRANIAL_HOME": "<project-home>",
        "KRANIAL_DB": "<project-home>/data/kranial.sqlite"
      }
    }
  }
}
```

Enable it on one agent first (see `docs/MCP_FIRST_RUN.md`); the
driver is opt-in per agent, never silent.

## Other harnesses (Claude Code, VS Code Copilot, generic stdio MCP)

Any harness that spawns a stdio MCP child and speaks JSON-RPC over
newline-delimited lines can use the same command. Claude Code
(`.mcp.json` in the project root):

```json
{
  "mcpServers": {
    "kranial": {
      "command": "python",
      "args": ["-m", "kranial", "mcp"],
      "env": {
        "KRANIAL_HOME": "/path/to/kranial-projects/kranial",
        "KRANIAL_DB": "/path/to/kranial-projects/kranial/data/kranial.sqlite"
      }
    }
  }
}
```

Generic form, for harnesses with a command + env server definition:

```text
command: python
args:    -m kranial mcp
env:     KRANIAL_HOME=<project-home>
         KRANIAL_DB=<project-home>/data/kranial.sqlite
```

## Protocol notes

- `initialize`, `tools/list`, `tools/call`, `ping`; notifications
  (`notifications/*`) are acknowledged with no response; unknown
  methods return JSON-RPC `-32601`, unknown tools / missing required
  arguments `-32602`. The server exits 0 on stdin EOF.
- Core `SystemExit` errors become structured tool errors
  (`isError: true`) with the core message verbatim — a stale fence
  says "reclaim and resume"; the server never rewords it.
- `kranial_verify` returns the core result JSON with `isError` set
  when `ok` is false (a pending gate state is not a pass).
- `kranial_claim` adds `structuredContent.fence` parsed from core
  output. `kranial_packet` / `kranial_verify` return the core result
  dict as `structuredContent` as well as JSON text.
