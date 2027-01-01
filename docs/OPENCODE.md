# OpenCode adapter — native MCP / hook config (Step 3)

No Claude Code support. Version pinned: `opencode v2.7.0`
(`AppData/Roaming/OpenBot/provider-runtimes/opencode/win32-x64/2.7.0/bin/opencode.exe`,
not on bare `PATH` — use the absolute path or a pinned shim).

Enforcement lives in the shared Kranial core, behind both the CLI and the
MCP typed tools. The adapter is a routing + argument guard only; it adds
no lease/fence/hash/gate logic of its own. Detection is Kranial-native
(heartbeat/TTL/checkpoint age, via `kranial poll`); OpenBot status is a
bonus only and never overrides a native fact.

## 1. Shell wrapper + OpenBot-mediated pre-tool check

Primary — OpenBot-mediated pre-tool check (`kranial adapter check` /
`kranial/adapter.py:pre_tool_check`): before a mutating tool call, run
`kranial packet --ticket <id> --json` (bounded, read-only) and assert an
active unexpired lease held by this holder, a matching fence, and a
latest checkpoint that is not terminal/gated-past. Fail-**closed** for
mutations (no lease, unknown ticket, missing/stale fence, expired lease,
or a packet error → block, claim/reclaim first); fail-**open** for pure
reads (`read`/`grep`/`glob`, `packet`, `verify`, `status`,
`ticket list`, diagnostics) so a dead lease cannot deadlock diagnosis.

Secondary — shell wrapper (`scripts/kranial-opencode.ps1`,
`kranial adapter wrap`, `adapter.route`): route shell Kranial calls
through

```powershell
kranial project run --home D:/Agents/Shared/kranial-projects/kranial -- kranial <command>
```

so the child resolves `KRANIAL_HOME`/`KRANIAL_DB` and never the
live/default DB. `adapter wrap` rejects `checkpoint` without
`--require-lease`/`--fence` and `gate`/`close`/`evidence add` without
`--fence` before the core runs, then runs the pre-tool check, then the
command. The seven MCP typed tools (`kranial_claim`, `kranial_heartbeat`,
`kranial_checkpoint`, `kranial_evidence`, `kranial_gate`,
`kranial_verify`, `kranial_packet`) remain the canonical write path,
alongside — never replaced by — the wrapper.

## 2. Standalone native MCP (stdio)

Verified state on this host before configuration: `opencode mcp list`
→ "No MCP servers configured"; `~/.config/opencode/` contained only
`service.json`. Prefer the CLI over hand-written JSON, then pin the
resulting file shape from disk:

```powershell
$opencode = "C:/Users/Admin/AppData/Roaming/OpenBot/provider-runtimes/opencode/win32-x64/2.7.0/bin/opencode.exe"
& $opencode mcp add --global kranial -- python -m kranial mcp --db D:/Agents/Shared/kranial-projects/kranial/data/kranial.sqlite
& $opencode mcp list        # must show kranial, connected
& $opencode debug config    # confirm which opencode.json source was written
```

`opencode mcp add` flags (v2.7.0): `--global` (global vs project
config), `--env key=value` for local servers, `--url`/`--header` for
remote servers; the command follows `--`. The `kranial mcp` server is
stdio newline-delimited JSON-RPC, protocol `2024-11-05`, server
`kranial` 0.1.0a21, local only. Environment form instead of `--db`:
`kranial project env --home <home>` prints `KRANIAL_HOME` /
`KRANIAL_DB`; pass those as `environment` only if `_resolve_db`
precedence is re-verified for the installed build — do not assert both
forms at once.

`opencode.json` equivalent (shape to be confirmed by `mcp add` output —
docs show both `mcp.<name>` and `mcp.servers.<name>` forms; write one,
verify with `mcp list`, never both):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kranial": {
      "type": "local",
      "command": ["python", "-m", "kranial", "mcp", "--db", "D:/Agents/Shared/kranial-projects/kranial/data/kranial.sqlite"],
      "enabled": true,
      "environment": {}
    }
  }
}
```

## 3. Hooks / plugins in v2.7.0 — smoke-tested, unproven

Observed CLI surface only: `opencode plugin {list,add,check,update,remove}`
and `plugin list` shows four OpenBot local plugins
(`openbot-account-models`, `openbot-discovered-models`,
`openbot-nul-text`, `openbot-thinking-limit`). No `hook` subcommand
exists and no plugin/hook config file exists in the config dir.

Smoke test (2027-01-01, this build): `plugin add <local directory>`
rejected — "Plugin target must be an npm registry package or Git
package specifier" (exit 1, plugin list unchanged). So `plugin add`
accepts only npm/Git specifiers in v2.7.0; no Kranial hook point is
demonstrated in this install and no hook event was observed firing.
Any design depending on a hook firing is a hypothesis until a
published plugin is installed and its events are recorded. `--auto`
(auto-approve non-denied permissions) exists but is unset; permissions
are ordered allow/deny/ask rules, and the OpenBot approval defaults
(`provider-state/opencode/openbot-agent-approval-defaults.json`:
`shell: ask`, `edit: ask`, question/MCP-resource: deny) are the only
defaults present — OpenBot-side only.

## 4. OpenBot-only items (no native OpenCode equivalent in v2.7.0)

The mediated 7-tool catalog and `openbot_read_result_page` helper,
`openbot.send_message` / `list_agents` / subagents, `execute`/`search`,
routines/`await_event`, Vault, `ask_ui` / approval prompts, and the
approval-defaults file. A standalone OpenCode session gets Kranial
lifecycle only, not OpenBot dispatch or UI gates. Do not claim native
duplicates: native mcp adds zero tools until §2 is configured, and the
mediated catalog lists each `kranial_*` exactly once.

## 5. Detection source of truth (summary)

`kranial poll` reads the project DB read-only (`mode=ro`) plus OpenBot
status, and emits kind/action only — it calls no claim/heartbeat/
checkpoint API. Fresh heartbeat (lease unexpired and `heartbeat_at`
age < ticket TTL) → `leave_alone` however long. `stalled`: status
`working` + lease expired + heartbeat age ≥ TTL + checkpoint not fresh.
`never-claimed`: `working` + unclaimed + dispatch age ≥ 1200 s
(date-granularity, ±1 day). `parked-idle`: `ready` + no checkpoint
advance for ≥ `max(900, TTL)`. OpenBot status gates which native
detectors can fire and adds `needs_person` escalation only; queued
messages and turn timestamps never count as progress. See `docs/POLL.md`.

## Tests

`python -m pytest tests/test_adapter.py -q` — scratch DB only: unclaimed
work blocked, stale heartbeat flagged, checkpoint without evidence
blocked/flagged, gate-stop blocks completion, valid
claim→checkpoint→evidence→gate→close→verify, guard routing, and the
7-tool contract unchanged.
