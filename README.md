# kranial (alpha)

Lease + checkpoint resume layer over the SQLite production ledger.
Stdlib-only Python CLI; migrations v1–v5 in `migrations/` (v5 adds
`agent_profile` + `stack_snapshot`).

## Prerequisites

- **Python 3.10+** (tested on 3.15.2). No third-party dependencies and no
  install step — the CLI uses only the Python standard library.
- Run every command **from the repo root** (the folder containing
  `kranial.py` and `migrations/`); the paths are relative.
- `python` is the interpreter name used below (on some systems `python3`).

## Database path

`migrate` creates the DB if needed. Path resolution, first match wins:

1. `--db <path>` on any command (global, before the subcommand).
2. `$KRANIAL_DB`
3. `$TRANSCENDENCE_DB`
4. `~/.kranial/transcendence.sqlite` — on Windows this resolves to
   `C:\Users\Admin\.kranial\transcendence.sqlite` (user = the current account).

Example: `python kranial.py --db D:\kranial\dev.sqlite migrate`

`python kranial.py status` prints the resolved path, `user_version`, and row
counts. Always run `migrate` first; other commands fail with
`error: table … missing — run migrate first` on a fresh DB.

## Example flow

```sh
# 1. Create/upgrade the DB (idempotent; prints applied versions, e.g. [1, 2, 3, 4, 5])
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

# First run: create the home dir (~/.kranial by default), write config.json
# defaults (lease TTL 900s, gate ALBERT, backup/archive dirs under the DB
# parent) and migrate. Idempotent; --force rewrites config, --dry-run prints
# the plan without writing anything. With --db, that path wins; otherwise
# setup uses <home>/transcendence.sqlite.
python kranial.py setup [--home DIR] [--db PATH] [--force] [--dry-run]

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

## Agents & stack (v5)

```sh
# Seat registry: add upserts by --seat-id (display_name/role/harness/model/
# soul_path/agents_path default to '', status defaults to ACTIVE, updated_at
# stamped on every write). list prints one line per seat (--json for rows);
# show prints one profile as JSON.
python kranial.py agent add --seat-id Sherry --display-name Sherry \
  --role "Lead Systems & Engine Coder" --harness MausBot --model claude-opus-5-6
python kranial.py agent list [--json]
python kranial.py agent show --seat-id Sherry

# Stack capture: read-only probes only, reusing `detect` (plus RAM, an
# optional nvidia-smi GPU probe, and a `claude --version` engine probe —
# nothing is installed). Fields the probes cannot determine stay NULL;
# engine/harness fall back to 'unknown'/'kranial-cli'. config_json is the
# ~/.kranial/config.json text ('{}' when no config exists). Snapshots are
# append-only; list is newest first, show takes --id.
python kranial.py stack capture [--json] [--home DIR]
python kranial.py stack list [--json] [--limit N]
python kranial.py stack show --id 1
```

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
# mode=ro and never created or modified. --out defaults to dashboard.html
# in the current directory; --json also prints the same data as JSON;
# --limit caps recent rows (20). Stall thresholds are configurable:
# --heartbeat-threshold-minutes (default 30), --age-threshold-hours
# (default 24; created_date is date-only, taken as 00:00 SGT), and --now
# pins 'now' for reproducible renders.
python kranial.py --db D:\Kranial\data\transcendence.sqlite dashboard \
  --out D:\Agents\Shared\jobs\2026-12-26\T-KRANIAL-DASHBOARD-V2\dashboard.html
python kranial.py dashboard --json --limit 10
```

Note: as of T-KRANIAL-DASHBOARD-V2 the live DB `D:\Kranial\data\transcendence.sqlite`
is still at schema v4 — the v5 migration is forward-only and has not been
applied to it yet; dashboard v2 renders against it read-only (Agents/Stack
sections show empty / "not captured yet", pending migrations lists 5).

Tests: `python -m unittest discover -s tests` (from repo root).

**Alpha status:** skeleton only — Albert merge/publish gate pending. No registry publish.
