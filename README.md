# kranial (alpha)

Lease + checkpoint resume layer over the SQLite production ledger.
Stdlib-only Python CLI; migrations v1–v6 in `migrations/` (v5 adds
`agent_profile` + `stack_snapshot`; v6 adds the layered stack model — see
"Agents & stack (v6)" below).

## Prerequisites

- **Python 3.10+** (tested on 3.15.2). No third-party dependencies and no
  install step — the CLI uses only the Python standard library.
- Run every command **from the repo root** (the folder containing
  `kranial.py` and `migrations/`); the paths are relative.
- `python` is the interpreter name used below (on some systems `python3`).

## Fresh install

`setup` scaffolds the layout, fills unset defaults into
`config.json`, and migrates. It is idempotent: a re-run preserves every
set value and fills only keys that are missing (`--force` rewrites the
whole config). `--dry-run` prints every directory, the config write and
the migrate step before touching disk. `--no-migrate` scaffolds and
writes config without touching an existing DB.

```sh
python kranial.py setup --dry-run          # plan only, touches nothing
python kranial.py setup                    # scaffold + defaults + migrate
python kranial.py setup --home D:\kranial-home --db D:\kranial\dev.sqlite
python kranial.py setup --db D:\Kranial\data\transcendence.sqlite --no-migrate
```

Layout (home = `--home`, else `$KRANIAL_HOME`, else `~/.kranial` —
Windows: `%USERPROFILE%\.kranial`):

| Path | Purpose |
| --- | --- |
| `<home>/config.json` | Pointer + defaults (see below) |
| `<home>/data/kranial.sqlite` | Fresh generic DB. Per-project DBs live as `<home>/data/<project>.sqlite` |
| `<home>/shared/jobs/YYYY-MM-DD/<ticket>/` | Job folders (today's date dir is scaffolded) |
| `<home>/backups/` | `update` backups |
| `<home>/archives/` | `archive` exports |

Fresh defaults are generic — no project names baked in. `config.json`
is filled when unset: `db` (fresh `data/kranial.sqlite`, or the
`--db`/env value), `data_dir`, `shared_dir`, `jobs_dir`, `backup_dir`,
`archive_dir`, `default_holder` (the OS user), `lease_ttl_seconds`
900, `heartbeat_threshold_minutes` 30, `age_threshold_hours` 24,
`dashboard_out` (`<home>/dashboard.html`), `gate` ALBERT,
`python_min` 3.10.

**Adopting an existing DB:** point config at it instead of moving it —
`--db D:\Kranial\data\transcendence.sqlite` (or `$TRANSCENDENCE_DB`).
Setup never moves/renames the file; with `--no-migrate` it leaves the
schema alone, otherwise only pending migrations are applied
(forward-only, idempotent).

## Guided setup recipes

`setup --plan` (or `--dry-run`, which prints the scaffold plan first) detects
hardware/OS, picks an engine from a decision table, and prints a gated install
plan — prerequisite checks, per-step size/source/hash-or-digest pin/rollback,
a VRAM-sized default model, harness/runtime wiring, seed profiles and a smoke
ticket. **Plan mode touches nothing:** no directories, no downloads, no
installs. Each step is gated until the previous one is confirmed; nothing runs
on the user's machine without a gate. `--hardware-json FILE` overrides probing
(`{"platform": ..., "gpus": [{"name": ..., "vram_bytes": ..., "driver": ...}]}`),
`--json` prints machine-readable output, `--out FILE` writes the plan JSON to
that one file (scratch only).

| Hardware | Engine | Route |
|---|---|---|
| Windows/Linux NVIDIA Blackwell (RTX 50-series) | **Basalt** | Prebuilt release archive v0.11.0 (hash-pinned), driver R580+, CUDA 13 + cuBLAS, `uv` venv, `basalt doctor` |
| Linux AMD RDNA3/4 (incl. Strix) | **Radiance** | Codeberg StillDeadcode/radiance 2.13.0, Docker `stilldeadcode/radiance` (digest-pinned), amdgpu + ROCm 10.1 check, compose `tp1`; source-build fallback (CMake/Ninja/ROCm) |
| Windows AMD RDNA4 | **Brilliance** | adamczhang/Brilliance 2026.12.25 win64 zip (SHA256-pinned), Windows 11 + Adrenalin 26.11.2; R9700 supported, 9070/9060 XT **preview** (labelled, never the default); smoke profile MiniCPM5-2B (3.04 GiB) |

Default model is sized to VRAM (≥20 GiB → Qwen3-32B Q4_K_M, ≥12 GiB →
Qwen3-14B, ≥6 GiB → Qwen3-8B, else MiniCPM5-2B); Brilliance defaults to the
pinned MiniCPM5-2B smoke profile until a larger model is proven.

**Validation provenance is stated honestly:** this machine has no AMD GPU, so
the Radiance and Brilliance recipes are marked
*untested-on-AMD here — community evidence needed* in every plan and seed
profile. Preview GPUs are labelled `preview` in the GPU-support check and
never promoted to default.

```sh
python kranial.py setup --plan                 # detect + print plan, touches nothing
python kranial.py setup --plan --json --out scratch/plan.json
python kranial.py setup --dry-run              # scaffold plan + recipe plan
python kranial.py setup                        # only this writes config + migrates
```

## Database path

`migrate` creates the DB if needed. Path resolution, first match wins:

1. `--db <path>` on any command (global, before the subcommand).
2. `$KRANIAL_DB`
3. `$TRANSCENDENCE_DB` (adopt-existing override)
4. `config.json` `"db"` (written by `setup`)
5. `~/.kranial/data/kranial.sqlite` — on Windows this resolves to
   `C:\Users\Admin\.kranial\data\kranial.sqlite` (user = current account).

Every setting resolves the same way — explicit CLI flag, then env var,
then `config.json`, then the built-in default:

| Setting | Env var | Config key | Default |
| --- | --- | --- | --- |
| Home | `KRANIAL_HOME` | — | `~/.kranial` |
| DB | `KRANIAL_DB`, `TRANSCENDENCE_DB` | `db` | `<home>/data/kranial.sqlite` |
| Default holder | `KRANIAL_DEFAULT_HOLDER` | `default_holder` | OS user |
| Lease TTL (s) | `KRANIAL_LEASE_TTL_SECONDS` | `lease_ttl_seconds` | 900 |
| Heartbeat stall (min) | `KRANIAL_HEARTBEAT_THRESHOLD_MINUTES` | `heartbeat_threshold_minutes` | 30 |
| Age stall (h) | `KRANIAL_AGE_THRESHOLD_HOURS` | `age_threshold_hours` | 24 |
| Dashboard out | `KRANIAL_DASHBOARD_OUT` | `dashboard_out` | `dashboard.html` (cwd) |
| Backups | `KRANIAL_BACKUPS_DIR` | `backup_dir` | `<db-parent>/backup` |
| Archives | `KRANIAL_ARCHIVES_DIR` | `archive_dir` | `<db-parent>/archives` |

Example: `python kranial.py --db D:\kranial\dev.sqlite migrate`

`python kranial.py status` prints the resolved path, `user_version`, and row
counts. Always run `migrate` first; other commands fail with
`error: table … missing — run migrate first` on a fresh DB.

## Example flow

```sh
# 1. Create/upgrade the DB (idempotent; prints applied versions, e.g. [1, 2, 3, 4, 5, 6])
python kranial.py migrate

# 2. Create the ticket first — claim/checkpoint/resume/gate/evidence all
#    fail with "error: unknown ticket … (add-ticket first)" until it exists.
python kranial.py add-ticket --ticket T-KRANIAL-FIX1 --assignee Sherry
# Optional: --created-date YYYY-MM-DD (default: today, SGT),
#           --attempt v1|v2|v3|v4 (default v1), --status OPEN|PASS|FAIL|BLOCKED|HOLD

# 3. Claim a lease (default TTL 900s; override with --ttl-seconds)
python kranial.py claim --ticket T-KRANIAL-FIX1 --holder Sherry [--ttl-seconds 900]
python kranial.py heartbeat --ticket T-KRANIAL-FIX1 --holder Sherry

# 4. Checkpoint state — prints seq and the FULL 64-char sha256 of the
#    canonical (sorted-key, compact) state JSON
python kranial.py checkpoint --ticket T-KRANIAL-FIX1 --holder Sherry \
  --state-json '{"step":"claimed","status":"in-progress"}'

# 5. Resume in a new process: active lease + latest checkpoint, hash-verified
python kranial.py resume --ticket T-KRANIAL-FIX1

# 6. Record evidence and a gate decision
python kranial.py evidence add --ticket T-KRANIAL-FIX1 --path report.md --kind report
python kranial.py gate --ticket T-KRANIAL-FIX1 --gate ALBERT --inspector Albert --outcome APPROVED

# 7. Search seeded episodes/decisions (FTS5)
python kranial.py precedents "lease"
```

All subcommands: `python kranial.py --help` (and `--help` after any
subcommand, e.g. `python kranial.py claim --help`) for extra flags
(`--at`, `--state-file`, `--seq`, `--verbatim`, `--decision-md-anchor`, …).

## Lifecycle

```sh
# Detect hardware/stack (read-only): Python, platform/arch, CPU count,
# sqlite3 version, git path, resolved DB path + free disk. --json for machines.
python kranial.py detect [--json] [--home DIR]

# First run: scaffold ~/.kranial (data/, shared/jobs/<today>/, backups/,
# archives/), write config.json defaults (generic data/kranial.sqlite,
# holder = OS user, lease TTL 900s, stall thresholds 30m/24h, dashboard
# out) and migrate. Idempotent — fills only unset defaults, --force
# rewrites config, --dry-run prints the plan without writing anything,
# --no-migrate adopts an existing DB without touching its schema.
# With --db, that path wins (adopt e.g. D:\Kranial\data\transcendence.sqlite).
python kranial.py setup [--home DIR] [--db PATH] [--force] [--dry-run] [--no-migrate]

# Update = migrate, gated and reversible: without --confirm it prints the
# pending versions and exits 2, changing nothing. With --confirm it first
# copies the DB to <db-parent>/backup/<timestamp>/ (with manifest.json:
# sha256, bytes, user_version_before), applies migrations, then verifies
# PRAGMA integrity_check. On any failure the pre-update file is restored.
# --dry-run shows the plan; --rollback restores the latest backup.
python kranial.py update [--confirm] [--dry-run] [--rollback] [--backup-dir DIR]

# Export a verified snapshot to <out>/kranial-archive-<timestamp>/:
# manifest.json (sha256/bytes/user_version/row counts), a byte copy of the
# DB, schema.sql (full dump), summary.json, README.txt restore notes, and
# ticket.json when --ticket is given. --dry-run prints the plan only.
python kranial.py archive [--out DIR] [--ticket T-XXX] [--dry-run] [--force]
```

## Agents & stack (v6)

The stack is modelled as five **separate layers** — harness, runtime,
endpoint, engine, model — each recorded with a name, optional version,
provenance (`detected` | `probed` | `config` | `user-confirmed` |
`unknown`) and confidence 0.0–1.0. Layers are never conflated: a runtime
binary (e.g. the `claude` CLI found on PATH) is evidence for the runtime
layer only and never implies an engine; unprobed layers stay `unknown`
(0.0) rather than guessed. The authoritative record is `layers_json`
(JSON keyed by layer) on `agent_profile` and `stack_snapshot`; flattened
columns mirror it for SQL/dashboard use, and the legacy v5 fields
(`harness`, `model`, `engine_name`, …) are kept.

```sh
# Seat registry: add upserts by --seat-id (display_name/role/harness/model/
# soul_path/agents_path default to '', status defaults to ACTIVE, updated_at
# stamped on every write). Layered fields: --runtime, --runtime-version,
# --endpoint, --engine, --engine-version, --model-version, or replace the
# whole record with --layers-json '{"harness": {"name": "MausBot", ...}}'.
# Omitted layers are recorded as unknown; explicit --harness/--runtime/…
# overrides become user-confirmed (confidence 1.0) while leaving other
# layers untouched. list prints one line per seat (--json for rows, incl.
# layers); show prints one profile as JSON.
python kranial.py agent add --seat-id Sherry --display-name Sherry \
  --role "Lead Systems & Engine Coder" --harness MausBot \
  --runtime claude-code --endpoint http://localhost:8080 \
  --engine Basalt --model muse-glimmer-1.5-30b-unbound
python kranial.py agent list [--json]
python kranial.py agent show --seat-id Sherry

# detect: read-only layer detection. Probes localhost:8080 (and 127.0.0.1)
# /health, /models, /v1/models (a healthy /health yields endpoint, engine
# and model as probed; a non-JSON or auth-gated /models is reported in
# probes only). Fallbacks read C:\basalt\basalt_config.json (override with
# $KRANIAL_BASALT_CONFIG; key names only, never values/secrets) for engine
# and first-model hints, and PATH binaries for runtime. Env names honoured:
# $KRANIAL_BASALT_CONFIG, $KRANIAL_ENDPOINT (comma-separated candidates),
# $KRANIAL_DB, $TRANSCENDENCE_DB. --json prints layers + probes.
python kranial.py detect [--json] [--home DIR]

# Stack capture: read-only probes only, reusing `detect` (plus human
# RAM/VRAM, an optional nvidia-smi GPU probe, and a `claude --version`
# probe — nothing is installed). --harness/--runtime/--endpoint/--engine/
# --model overrides become user-confirmed layers. config_json is the
# ~/.kranial/config.json text ('{}' when no config exists). Snapshots are
# append-only; list is newest first, show takes --id.
python kranial.py stack capture [--json] [--home DIR]
python kranial.py stack list [--json] [--limit N]
python kranial.py stack show --id 1
```

Migration v6 is forward-only from v5: `migrate` applies `0006` only when
`user_version < 6` (re-running applies nothing), adding the layer columns
to `agent_profile` and `stack_snapshot`.

## Dashboard

```sh
# Render a self-contained static HTML page (no external assets, no JS data
# fetches) with Health (integrity, user_version, pending migrations, table
# counts), Stalled (expired lease, heartbeat age > threshold, OPEN/BLOCKED
# age > threshold, claimed ticket with no checkpoint — each with reason +
# age), Agents (profile registry joined to active lease + latest checkpoint),
# Stack (latest snapshot + captured age, or an explicit "not captured yet"
# state), Tickets (by status/assignee, recent), Leases (active/expired,
# recent, latest checkpoint per ticket) and Gates (by gate/outcome, recent
# decisions). Wide tables scroll inside their own container on narrow
# viewports instead of squeezing columns. Read-only: the DB is opened
# mode=ro and never created or modified. --out resolves --out >
# $KRANIAL_DASHBOARD_OUT > config dashboard_out (setup writes
# <home>/dashboard.html) > dashboard.html in the current directory;
# --json also prints the same data as JSON;
# --limit caps recent rows (20). Stall thresholds are configurable:
# --heartbeat-threshold-minutes (default 30), --age-threshold-hours
# (default 24; created_date is date-only, taken as 00:00 SGT), and --now
# pins 'now' for reproducible renders.
python kranial.py --db D:\Kranial\data\transcendence.sqlite dashboard \
  --out D:\Agents\Shared\jobs\2026-12-26\T-KRANIAL-DASHBOARD-V2\dashboard.html
python kranial.py dashboard --json --limit 10
```

Note: as of T-KRANIAL-STACK-V2 the live DB `D:\Kranial\data\transcendence.sqlite`
is still at schema v4 — the v5 and v6 migrations are forward-only and have
not been applied to it yet; the dashboard renders against it read-only
(Agents/Stack sections show empty / "not captured yet", pending migrations
lists 5 and 6). The dashboard also shows a Layers (v6) table with
provenance/confidence and human-readable RAM/VRAM; the Agents table scrolls
inside its own container at min-width 1100px so layered rows don't wrap.

Tests: `python -m unittest discover -s tests` (from repo root).

**Alpha status:** skeleton only — Albert merge/publish gate pending. No registry publish.
