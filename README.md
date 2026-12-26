# kranial (alpha)

Lease + checkpoint resume layer over the SQLite production ledger.
Stdlib-only Python CLI; migrations v1–v4 in `migrations/`.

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
# 1. Create/upgrade the DB (idempotent; prints applied versions, e.g. [1, 2, 3, 4])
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

Tests: `python -m unittest discover -s tests` (from repo root).

**Alpha status:** skeleton only — Albert merge/publish gate pending. No registry publish.
