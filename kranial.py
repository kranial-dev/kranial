#!/usr/bin/env python3
"""kranial — alpha CLI: leases, checkpoints, resume over the SQLite ledger.

Stdlib only. DB path: --db, else $KRANIAL_DB, else $TRANSCENDENCE_DB,
else ~/.kranial/transcendence.sqlite. No other defaults are assumed.

    python kranial.py migrate
    python kranial.py add-ticket --ticket T-XXX --assignee Sherry
    python kranial.py claim --ticket T-XXX --holder Sherry
    python kranial.py heartbeat --ticket T-XXX --holder Sherry
    python kranial.py checkpoint --ticket T-XXX --holder Sherry --state-json '{...}'
    python kranial.py resume --ticket T-XXX
    python kranial.py evidence add --ticket T-XXX --path <p> --kind report
    python kranial.py gate --ticket T-XXX --gate ALBERT --inspector Albert --outcome APPROVED
    python kranial.py precedents "<fts5 query>"
    python kranial.py detect [--json]
    python kranial.py setup [--home DIR] [--force] [--dry-run]
    python kranial.py update [--confirm] [--dry-run] [--rollback] [--backup-dir DIR]
    python kranial.py archive [--out DIR] [--ticket T-XXX] [--dry-run]
    python kranial.py dashboard [--out dashboard.html] [--json] [--limit N]

Lifecycle: detect reports hardware/stack (read-only), setup writes
defaults + migrates, update is gated (--confirm) and backs up before
migrating with rollback on failure, archive exports a verified snapshot.

Migrations live in migrations/ (v1..v4), applied forward-only and
idempotently by `migrate`, tracked in schema_migrations + PRAGMA user_version.
"""

import argparse
import hashlib
import html
import json
import os
import platform
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SQL_DIR = Path(__file__).resolve().parent / "migrations"
MIGRATIONS = [(1, SQL_DIR / "schema_v1.sql"),
              (2, SQL_DIR / "0002_fts5_rag.sql"),
              (3, SQL_DIR / "0003_caretaker.sql"),
              (4, SQL_DIR / "0004_leases_checkpoints.sql")]
SGT = timezone(timedelta(hours=8))


def default_db_path() -> Path:
    return Path(os.environ.get("KRANIAL_DB")
                or os.environ.get("TRANSCENDENCE_DB")
                or Path.home() / ".kranial" / "transcendence.sqlite")


def now_sgt() -> str:
    return datetime.now(SGT).isoformat(timespec="seconds")


def _fmt_iso(dt):
    return dt.astimezone(SGT).isoformat(timespec="seconds")


def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def db_conn(db):
    conn = connect(Path(db))
    try:
        yield conn
    finally:
        conn.close()


def user_version(conn) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(db: Path) -> list[int]:
    applied = []
    with db_conn(db) as conn:
        for version, path in MIGRATIONS:
            if user_version(conn) >= version:
                continue
            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, now_sgt()))
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
            applied.append(version)
    return applied


# ---------------------------------------------------------------- lifecycle

def _stamp() -> str:
    """Filesystem-safe SGT timestamp for backup/archive folder names."""
    return now_sgt().replace(":", "-")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _config_home(home) -> Path:
    return Path(home) if home else Path.home() / ".kranial"


def default_config(db: Path) -> dict:
    return {"version": 1, "db": str(db),
            "lease_ttl_seconds": 900,
            "backup_dir": str(db.parent / "backup"),
            "archive_dir": str(db.parent / "archives"),
            "gate": "ALBERT", "python_min": "3.10"}


def detect_stack(db=None, home=None, which=shutil.which) -> dict:
    db = Path(db) if db else default_db_path()
    parent = db.parent
    disk = None
    try:
        disk = {"free_bytes": shutil.disk_usage(str(parent)).free}
    except OSError:
        disk = None
    return {"ok": sys.version_info >= (3, 10),
            "python": sys.version.split()[0],
            "platform": platform.system(),
            "platform_release": platform.release(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "sqlite_version": sqlite3.sqlite_version,
            "git": which("git"),
            "home": str(_config_home(home)),
            "db_path": str(db),
            "db_exists": db.exists(),
            "disk": disk}


def cmd_detect(args):
    info = detect_stack(db=args.db, home=args.home)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        for key in ("python", "platform", "platform_release", "machine",
                    "cpu_count", "sqlite_version", "git", "home",
                    "db_path", "db_exists"):
            print(f"{key}: {info[key]}")
        print(f"disk_free_bytes: {info['disk']['free_bytes'] if info['disk'] else 'unknown'}")
        print(f"ok: {info['ok']}")
    if not info["ok"]:
        raise SystemExit("error: Python 3.10+ required")


def cmd_setup(args):
    home = _config_home(args.home)
    db = Path(args.db) if args.db != str(default_db_path()) else home / "transcendence.sqlite"
    if args.dry_run:
        print(f"would create dir: {home}")
        print(f"would write config: {home / 'config.json'} (defaults, db={db})")
        print(f"would migrate db: {db}")
        return
    home.mkdir(parents=True, exist_ok=True)
    config_path = home / "config.json"
    if config_path.exists() and not args.force:
        print(f"config exists (use --force to overwrite): {config_path}")
    else:
        config_path.write_text(json.dumps(default_config(db), indent=2) + "\n",
                               encoding="utf-8")
        print(f"wrote config: {config_path}")
    applied = migrate(db)
    print(f"setup ok: db={db} migrated={applied if applied else 'already up to date'}")


def _pending_migrations(conn) -> list[int]:
    current = user_version(conn)
    return [v for v, _ in MIGRATIONS if v > current]


def _backup_db(db: Path, backup_dir: Path) -> Path:
    dest = backup_dir / _stamp()
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(db, dest / db.name)
    with db_conn(db) as conn:
        before = user_version(conn)
    manifest = {"created_at": now_sgt(), "source": str(db), "file": db.name,
                "bytes": db.stat().st_size, "sha256": _sha256_file(dest / db.name),
                "user_version_before": before}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                        encoding="utf-8")
    return dest


def _latest_backup(backup_dir: Path):
    if not backup_dir.is_dir():
        return None
    dirs = sorted((d for d in backup_dir.iterdir()
                   if d.is_dir() and (d / "manifest.json").exists()),
                  key=lambda d: d.name)
    return dirs[-1] if dirs else None


def _restore_backup(backup: Path, db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    shutil.copyfile(backup / db.name, db)


def _integrity(db: Path) -> tuple[bool, int]:
    with db_conn(db) as conn:
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return ok, user_version(conn)


def cmd_update(args):
    db = Path(args.db)
    backup_dir = Path(args.backup_dir) if args.backup_dir else db.parent / "backup"
    if args.rollback:
        backup = _latest_backup(backup_dir)
        if backup is None:
            raise SystemExit(f"error: no backup found under {backup_dir} — nothing to roll back")
        _restore_backup(backup, db)
        ok, version = _integrity(db)
        print(f"rolled back {db} from {backup} integrity_ok={ok} user_version={version}")
        if not ok:
            raise SystemExit("error: rollback failed integrity_check")
        return
    if not db.exists():
        print(f"db missing: {db} — nothing to update (run setup first)")
        return
    with db_conn(db) as conn:
        pending = _pending_migrations(conn)
    if not pending:
        print("already up to date")
        return
    if args.dry_run:
        print(f"pending migrations: {pending}")
        print(f"would back up {db} to {backup_dir}/<timestamp> then apply")
        return
    if not args.confirm:
        print(f"pending migrations: {pending} — gated: re-run with --confirm "
              f"to back up and apply (rollback available via update --rollback)")
        raise SystemExit(2)
    backup = _backup_db(db, backup_dir)
    try:
        applied = migrate(db)
        ok, version = _integrity(db)
        if not ok:
            raise RuntimeError("integrity_check failed after migrate")
    except Exception as exc:  # roll back to the pre-update file, then report
        _restore_backup(backup, db)
        print(f"update failed ({exc}) — rolled back {db} from {backup}")
        raise SystemExit(1)
    print(f"backup: {backup}")
    print(f"updated: applied={applied} integrity_ok=True user_version={version}")


_KNOWN_TABLES = ("schema_migrations", "ticket", "ticket_gate", "evidence",
                 "pr_link", "cost_event", "job_folder", "retention_event",
                 "export_jsonl", "lease", "checkpoint", "episode", "decision")


def _table_counts(conn) -> dict[str, int]:
    existing = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in _KNOWN_TABLES if t in existing}


def cmd_archive(args):
    db = Path(args.db)
    if not db.exists():
        raise SystemExit(f"error: db missing: {db} — run setup/migrate first")
    out_root = Path(args.out) if args.out else db.parent / "archives"
    dest = out_root / f"kranial-archive-{_stamp()}"
    if args.dry_run:
        print(f"would export {db} to {dest} (manifest, db copy, schema.sql, summary.json"
              + (f", ticket.json for {args.ticket}" if args.ticket else "") + ")")
        return
    if dest.exists() and not args.force:
        raise SystemExit(f"error: archive already exists: {dest} (use --force)")
    dest.mkdir(parents=True, exist_ok=True)
    with db_conn(db) as conn:
        counts = _table_counts(conn)
        version = user_version(conn)
        dump = "\n".join(conn.iterdump())
        ticket_rows = None
        if args.ticket:
            _require_ticket(conn, args.ticket)
            ticket_rows = {}
            for table, col in (("ticket", "id"), ("lease", "ticket_id"),
                               ("checkpoint", "ticket_id"), ("evidence", "ticket_id"),
                               ("ticket_gate", "ticket_id")):
                if table in {r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}:
                    ticket_rows[table] = [dict(r) for r in conn.execute(
                        f"SELECT * FROM {table} WHERE {col} = ? ORDER BY rowid",
                        (args.ticket,))]
    shutil.copyfile(db, dest / db.name)
    manifest = {"created_at": now_sgt(), "source_db": str(db), "file": db.name,
                "bytes": db.stat().st_size, "sha256": _sha256_file(dest / db.name),
                "user_version": version, "tables": counts,
                "ticket": args.ticket}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                        encoding="utf-8")
    (dest / "summary.json").write_text(json.dumps(
        {"user_version": version, "tables": counts, "ticket": args.ticket},
        indent=2) + "\n", encoding="utf-8")
    (dest / "schema.sql").write_text(dump + "\n", encoding="utf-8")
    if ticket_rows is not None:
        (dest / "ticket.json").write_text(json.dumps(
            {"ticket": args.ticket, "rows": ticket_rows}, indent=2,
            ensure_ascii=False) + "\n", encoding="utf-8")
    (dest / "README.txt").write_text(
        "kranial archive export\n"
        f"source db: {db}\ncreated_at (SGT): {manifest['created_at']}\n"
        f"user_version: {version}  sha256: {manifest['sha256']}\n\n"
        "Restore: copy the .sqlite file back over the live db, then\n"
        "  python kranial.py status   (verify user_version + row counts)\n"
        "  python kranial.py migrate  (only if a newer schema is needed)\n"
        "schema.sql is a full SQL dump; summary.json/manifest.json hold counts.\n",
        encoding="utf-8")
    print(f"archived {db} -> {dest} user_version={version} sha256={manifest['sha256']}")


def _require_ticket(conn, ticket_id):
    if not conn.execute("SELECT 1 FROM ticket WHERE id = ?", (ticket_id,)).fetchone():
        raise SystemExit(f"error: unknown ticket {ticket_id!r} (add-ticket first)")


def _require_table(conn, table):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone():
        raise SystemExit(f"error: table {table} missing — run migrate first")


def _active_lease(conn, ticket_id):
    return conn.execute(
        "SELECT * FROM lease WHERE ticket_id = ? AND released_at IS NULL",
        (ticket_id,)).fetchone()


def cmd_migrate(args):
    applied = migrate(Path(args.db))
    print(f"migrated: {applied}" if applied else "already up to date")


def cmd_status(args):
    db = Path(args.db)
    if not db.exists():
        print(f"db: {db} (missing — run migrate)")
        return
    with db_conn(db) as conn:
        print(f"db: {db}")
        print(f"user_version: {user_version(conn)}")
        for table in ("ticket", "lease", "checkpoint", "evidence", "ticket_gate"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone():
                print(f"  {table}: {conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]} rows")


# ---------------------------------------------------------------- dashboard

def _has_table(conn, table):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone())


def _ro_conn(db: Path) -> sqlite3.Connection:
    """Read-only connection: dashboard never creates or mutates the DB."""
    if not db.exists():
        raise SystemExit(f"error: db missing: {db} — run migrate first")
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _dashboard_data(db: Path, limit: int = 20) -> dict:
    now = now_sgt()
    with _ro_conn(db) as conn:
        version = user_version(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        pending = [v for v, _ in MIGRATIONS if v > version]
        counts = _table_counts(conn)

        def grouped(sql):
            return [{"key": r[0], "count": r[1]} for r in conn.execute(sql)]

        tickets = {"by_status": [], "by_assignee": [], "recent": []}
        if _has_table(conn, "ticket"):
            tickets["by_status"] = grouped(
                "SELECT status, COUNT(*) FROM ticket GROUP BY status ORDER BY 2 DESC, 1")
            tickets["by_assignee"] = grouped(
                "SELECT assignee, COUNT(*) FROM ticket GROUP BY assignee ORDER BY 2 DESC, 1")
            tickets["recent"] = [dict(r) for r in conn.execute(
                "SELECT id, created_date, assignee, attempt, status, gate, summary"
                " FROM ticket ORDER BY rowid DESC LIMIT ?", (limit,))]

        leases = {"active": [], "expired_active": 0, "recent": []}
        if _has_table(conn, "lease"):
            active = [dict(r) for r in conn.execute(
                "SELECT * FROM lease WHERE released_at IS NULL ORDER BY rowid DESC")]
            leases["active"] = active
            leases["expired_active"] = sum(
                1 for r in active if r["expires_at"] and r["expires_at"] <= now)
            leases["recent"] = [dict(r) for r in conn.execute(
                "SELECT * FROM lease ORDER BY rowid DESC LIMIT ?", (limit,))]

        checkpoints = []
        if _has_table(conn, "checkpoint"):
            for r in conn.execute(
                    "SELECT * FROM checkpoint WHERE id IN"
                    " (SELECT MAX(id) FROM checkpoint GROUP BY ticket_id)"
                    " ORDER BY id DESC LIMIT ?", (limit,)):
                row = dict(r)
                row["sha256_ok"] = hashlib.sha256(
                    row["state_json"].encode("utf-8")).hexdigest() == row["state_sha256"]
                checkpoints.append(row)

        gates = {"by_gate_outcome": [], "recent": []}
        if _has_table(conn, "ticket_gate"):
            gates["by_gate_outcome"] = [
                {"gate": r[0], "outcome": r[1], "count": r[2]} for r in conn.execute(
                    "SELECT gate, outcome, COUNT(*) FROM ticket_gate"
                    " GROUP BY gate, outcome ORDER BY 3 DESC, 1, 2")]
            gates["recent"] = [dict(r) for r in conn.execute(
                "SELECT ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor FROM ticket_gate ORDER BY id DESC LIMIT ?",
                (limit,))]
    return {"generated_at": now, "db_path": str(db), "db_bytes": db.stat().st_size,
            "db_sha256": _sha256_file(db), "user_version": version,
            "integrity": integrity, "pending_migrations": pending,
            "python": sys.version.split()[0], "sqlite_version": sqlite3.sqlite_version,
            "table_counts": counts, "tickets": tickets, "leases": leases,
            "checkpoints": checkpoints, "gates": gates}


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def _table(headers, rows):
    if not rows:
        return '<p class="empty">None recorded.</p>'
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in row) + "</tr>"
                   for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _render_dashboard(data: dict) -> str:
    d = data["tickets"]; l = data["leases"]; g = data["gates"]
    counts = data["table_counts"]
    health_rows = [
        ["db_path", data["db_path"]], ["db_bytes", data["db_bytes"]],
        ["db_sha256", data["db_sha256"]], ["user_version", data["user_version"]],
        ["integrity_check", data["integrity"]],
        ["pending_migrations", data["pending_migrations"] or "none"],
        ["python", data["python"]], ["sqlite_version", data["sqlite_version"]],
    ]
    count_rows = [[t, n] for t, n in counts.items()]
    ticket_rows = [[r["id"], r["created_date"], r["assignee"], r["attempt"],
                    r["status"], r["gate"], r["summary"]] for r in d["recent"]]
    lease_rows = [[r["id"], r["ticket_id"], r["holder"], r["acquired_at"],
                   r["heartbeat_at"], r["expires_at"], r["released_at"]]
                  for r in l["recent"]]
    cp_rows = [[r["ticket_id"], r["holder"], r["seq"], r["created_at"],
                r["sha256_ok"], r["state_sha256"]] for r in data["checkpoints"]]
    gate_rows = [[r["ticket_id"], r["gate"], r["inspector"], r["outcome"],
                  r["at"], r["verbatim"]] for r in g["recent"]]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kranial dashboard</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;line-height:1.45}}
h1{{font-size:1.5rem}} h2{{font-size:1.15rem;margin-top:2rem;border-bottom:1px solid #ccc;padding-bottom:.25rem}}
table{{border-collapse:collapse;width:100%}} th,td{{border:1px solid #ccc;padding:.35rem .5rem;text-align:left;vertical-align:top;word-break:break-word}}
th{{background:#eee}} .empty{{color:#666;font-style:italic}}
.meta{{color:#555}} .bad{{color:#b00020;font-weight:600}}
</style></head><body>
<h1>kranial dashboard</h1>
<p class="meta">Generated {_esc(data["generated_at"])} (SGT) from {_esc(data["db_path"])}.
Read-only: generating this page does not modify the DB.</p>

<h2>Health</h2>
<p>Integrity: <strong class="{'bad' if data['integrity'] != 'ok' else ''}">{_esc(data['integrity'])}</strong>
&middot; user_version: {_esc(data['user_version'])} &middot; pending migrations:
{_esc(data['pending_migrations'] or 'none')} &middot; active leases:
{_esc(len(l['active']))} ({_esc(l['expired_active'])} expired)</p>
{_table(["Field", "Value"], health_rows)}
<h3>Table counts</h3>
{_table(["Table", "Rows"], count_rows)}

<h2>Tickets</h2>
<p>{_esc(sum(r['count'] for r in d['by_status']))} tickets total.</p>
<h3>By status</h3>
{_table(["Status", "Count"], [[r['key'], r['count']] for r in d['by_status']])}
<h3>By assignee</h3>
{_table(["Assignee", "Count"], [[r['key'], r['count']] for r in d['by_assignee']])}
<h3>Recent tickets</h3>
{_table(["Ticket", "Created", "Assignee", "Attempt", "Status", "Gate", "Summary"], ticket_rows)}

<h2>Leases</h2>
<p>{_esc(len(l['active']))} active lease(s), {_esc(l['expired_active'])} expired.</p>
<h3>Recent leases</h3>
{_table(["Id", "Ticket", "Holder", "Acquired", "Heartbeat", "Expires", "Released"], lease_rows)}
<h3>Latest checkpoints (per ticket)</h3>
{_table(["Ticket", "Holder", "Seq", "Created", "sha256_ok", "sha256"], cp_rows)}

<h2>Gates</h2>
<h3>By gate / outcome</h3>
{_table(["Gate", "Outcome", "Count"], [[r['gate'], r['outcome'], r['count']] for r in g['by_gate_outcome']])}
<h3>Recent gate decisions</h3>
{_table(["Ticket", "Gate", "Inspector", "Outcome", "At", "Verbatim"], gate_rows)}

<p class="meta">kranial dashboard — static HTML generated by
<code>python kranial.py dashboard</code>; no data is fetched after generation.</p>
</body></html>
"""


def cmd_dashboard(args):
    db = Path(args.db)
    data = _dashboard_data(db, limit=args.limit)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_render_dashboard(data), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"dashboard written: {out}")


def cmd_add_ticket(args):
    with db_conn(Path(args.db)) as conn:
        _require_table(conn, "ticket")
        if conn.execute("SELECT 1 FROM ticket WHERE id = ?", (args.ticket,)).fetchone():
            raise SystemExit(f"error: ticket already exists {args.ticket!r}")
        conn.execute(
            "INSERT INTO ticket (id, created_date, assignee, attempt, status)"
            " VALUES (?, ?, ?, ?, ?)",
            (args.ticket, args.created_date or now_sgt()[:10],
             args.assignee, args.attempt, args.status))
        conn.commit()
    print(f"added ticket {args.ticket} for {args.assignee}")


def cmd_claim(args):
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
    expires = _fmt_iso(at + timedelta(seconds=args.ttl_seconds))
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        cur = _active_lease(conn, args.ticket)
        if cur and datetime.fromisoformat(cur["expires_at"]) > at and cur["holder"] != args.holder:
            raise SystemExit(
                f"error: {args.ticket} leased by {cur['holder']} until {cur['expires_at']}")
        if cur:
            conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                         (_fmt_iso(at), cur["id"]))
        conn.execute(
            "INSERT INTO lease (ticket_id, holder, acquired_at, heartbeat_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (args.ticket, args.holder, _fmt_iso(at), _fmt_iso(at), expires))
        conn.commit()
    print(f"claimed {args.ticket} for {args.holder} until {expires}")


def cmd_heartbeat(args):
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        cur = _active_lease(conn, args.ticket)
        if not cur or cur["holder"] != args.holder:
            raise SystemExit(f"error: {args.ticket} not leased by {args.holder}")
        if datetime.fromisoformat(cur["expires_at"]) <= at:
            raise SystemExit(f"error: lease for {args.ticket} expired at {cur['expires_at']}")
        expires = _fmt_iso(at + timedelta(seconds=args.ttl_seconds))
        conn.execute("UPDATE lease SET heartbeat_at = ?, expires_at = ? WHERE id = ?",
                     (_fmt_iso(at), expires, cur["id"]))
        conn.commit()
    print(f"heartbeat {args.ticket} for {args.holder} until {expires}")


def cmd_checkpoint(args):
    if bool(args.state_file) == bool(args.state_json):
        raise SystemExit("error: exactly one of --state-file / --state-json is required")
    raw = (Path(args.state_file).read_text(encoding="utf-8")
           if args.state_file else args.state_json)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: state is not JSON: {exc}")
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "checkpoint")
        seq = args.seq
        if seq is None:
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM checkpoint WHERE ticket_id = ?",
                (args.ticket,)).fetchone()[0]
        conn.execute(
            "INSERT INTO checkpoint (ticket_id, holder, seq, state_json, state_sha256,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (args.ticket, args.holder, seq, canonical, digest, now_sgt()))
        conn.commit()
    print(f"checkpoint seq={seq} for {args.ticket} sha256={digest}")


def cmd_resume(args):
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "checkpoint")
        lease = _active_lease(conn, args.ticket)
        row = conn.execute(
            "SELECT * FROM checkpoint WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (args.ticket,)).fetchone()
        out = {"ticket": args.ticket, "lease": dict(lease) if lease else None,
               "checkpoint": None}
        if row:
            ok = hashlib.sha256(row["state_json"].encode("utf-8")).hexdigest() == row["state_sha256"]
            out["checkpoint"] = {"id": row["id"], "holder": row["holder"], "seq": row["seq"],
                                 "created_at": row["created_at"], "sha256_ok": ok,
                                 "state": json.loads(row["state_json"])}
            if not ok:
                print(f"warning: checkpoint seq={row['seq']} sha256 mismatch", file=sys.stderr)
        print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_evidence_add(args):
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        conn.execute(
            "INSERT INTO evidence (ticket_id, path, kind, bytes, sha256, width, height,"
            " opaque, bbox, in_repo, committed_sha) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (args.ticket, args.path, args.kind, args.bytes, args.sha256,
             args.width, args.height, args.opaque, args.bbox,
             1 if args.in_repo else 0, args.committed_sha))
        conn.commit()
    print(f"evidence recorded for {args.ticket}: {args.path}")


def cmd_gate(args):
    with db_conn(Path(args.db)) as conn:
        _require_ticket(conn, args.ticket)
        conn.execute(
            "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
            " decision_md_anchor) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (args.ticket, args.gate, args.inspector, args.outcome,
             args.at or now_sgt(), args.verbatim, args.decision_md_anchor))
        conn.commit()
    print(f"gate {args.outcome} recorded for {args.ticket}")


def _fts_query(query: str) -> str:
    if any(c in query for c in '"*:^') or any(
            t in ("AND", "OR", "NOT", "NEAR") for t in query.split()):
        return query
    return " ".join(f'"{t}"' for t in query.split())


def cmd_precedents(args):
    kinds = ("episode", "decision") if args.kind == "all" else (args.kind,)
    hits = []
    with db_conn(Path(args.db)) as conn:
        for kind in kinds:
            if kind == "episode":
                q = ("SELECT e.id, e.date, e.title, e.source, e.ticket_id,"
                     " snippet(episode_fts, 1, '[', ']', '…', 12) AS snippet,"
                     " bm25(episode_fts) AS rank"
                     " FROM episode_fts JOIN episode e ON e.rowid = episode_fts.rowid"
                     " WHERE episode_fts MATCH ? ORDER BY rank LIMIT ?")
            else:
                q = ("SELECT d.id, d.date, d.author, d.title, d.source, d.ticket_id,"
                     " snippet(decision_fts, -1, '[', ']', '…', 12) AS snippet,"
                     " bm25(decision_fts) AS rank"
                     " FROM decision_fts JOIN decision d ON d.rowid = decision_fts.rowid"
                     " WHERE decision_fts MATCH ? ORDER BY rank LIMIT ?")
            for r in conn.execute(q, (_fts_query(args.query), args.limit)):
                hit = dict(r); hit["kind"] = kind
                hits.append(hit)
    hits.sort(key=lambda h: h["rank"])
    for h in hits[:args.limit]:
        print(json.dumps(h, ensure_ascii=False))
    if not hits:
        print(f"no precedents for {args.query!r}", file=sys.stderr)


def build_parser():
    p = argparse.ArgumentParser(description="kranial alpha CLI")
    p.add_argument("--db", default=str(default_db_path()), help="DB path (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("status").set_defaults(fn=cmd_status)

    a = sub.add_parser("detect"); a.set_defaults(fn=cmd_detect)
    a.add_argument("--json", action="store_true"); a.add_argument("--home")

    a = sub.add_parser("setup"); a.set_defaults(fn=cmd_setup)
    a.add_argument("--home"); a.add_argument("--force", action="store_true")
    a.add_argument("--dry-run", action="store_true")

    a = sub.add_parser("update"); a.set_defaults(fn=cmd_update)
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--rollback", action="store_true")
    a.add_argument("--backup-dir")

    a = sub.add_parser("archive"); a.set_defaults(fn=cmd_archive)
    a.add_argument("--out"); a.add_argument("--ticket")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--force", action="store_true")

    a = sub.add_parser("dashboard"); a.set_defaults(fn=cmd_dashboard)
    a.add_argument("--out", default="dashboard.html")
    a.add_argument("--json", action="store_true")
    a.add_argument("--limit", type=int, default=20)

    a = sub.add_parser("add-ticket"); a.set_defaults(fn=cmd_add_ticket)
    a.add_argument("--ticket", required=True); a.add_argument("--assignee", required=True)
    a.add_argument("--created-date", help="YYYY-MM-DD (default: today, SGT)")
    a.add_argument("--attempt", default="v1", choices=["v1", "v2", "v3", "v4"])
    a.add_argument("--status", default="OPEN",
                   choices=["OPEN", "PASS", "FAIL", "BLOCKED", "HOLD"])

    a = sub.add_parser("claim"); a.set_defaults(fn=cmd_claim)
    a.add_argument("--ticket", required=True); a.add_argument("--holder", required=True)
    a.add_argument("--ttl-seconds", type=int, default=900); a.add_argument("--at")

    a = sub.add_parser("heartbeat"); a.set_defaults(fn=cmd_heartbeat)
    a.add_argument("--ticket", required=True); a.add_argument("--holder", required=True)
    a.add_argument("--ttl-seconds", type=int, default=900); a.add_argument("--at")

    a = sub.add_parser("checkpoint"); a.set_defaults(fn=cmd_checkpoint)
    a.add_argument("--ticket", required=True); a.add_argument("--holder", required=True)
    a.add_argument("--state-file"); a.add_argument("--state-json"); a.add_argument("--seq", type=int)

    a = sub.add_parser("resume"); a.set_defaults(fn=cmd_resume)
    a.add_argument("--ticket", required=True)

    ev = sub.add_parser("evidence")
    ev_sub = ev.add_subparsers(dest="ev_cmd", required=True)
    a = ev_sub.add_parser("add"); a.set_defaults(fn=cmd_evidence_add)
    a.add_argument("--ticket", required=True); a.add_argument("--path", required=True)
    a.add_argument("--kind", required=True); a.add_argument("--bytes", type=int)
    a.add_argument("--sha256"); a.add_argument("--width", type=int)
    a.add_argument("--height", type=int); a.add_argument("--opaque", type=int)
    a.add_argument("--bbox"); a.add_argument("--in-repo", action="store_true")
    a.add_argument("--committed-sha")

    a = sub.add_parser("gate"); a.set_defaults(fn=cmd_gate)
    a.add_argument("--ticket", required=True); a.add_argument("--gate", required=True)
    a.add_argument("--inspector", required=True); a.add_argument("--outcome", required=True)
    a.add_argument("--at"); a.add_argument("--verbatim"); a.add_argument("--decision-md-anchor")

    a = sub.add_parser("precedents"); a.set_defaults(fn=cmd_precedents)
    a.add_argument("query"); a.add_argument("--kind", default="all",
                                            choices=["all", "episode", "decision"])
    a.add_argument("--limit", type=int, default=10)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        args.fn(args)
    except sqlite3.IntegrityError as exc:
        raise SystemExit(f"error: constraint — {exc}")
    except sqlite3.OperationalError as exc:
        raise SystemExit(f"error: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
