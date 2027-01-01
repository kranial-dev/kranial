"""kranial.db — SQLite ledger core: connection, migrations, lease/fence guards."""
import hashlib
import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .timeutil import SGT, now_sgt, now_utc_dt, resolve_tz


SQL_DIR = Path(__file__).resolve().parent / "migrations"

MIGRATIONS = [(1, SQL_DIR / "schema_v1.sql"),
              (2, SQL_DIR / "0002_fts5_rag.sql"),
              (3, SQL_DIR / "0003_caretaker.sql"),
              (4, SQL_DIR / "0004_leases_checkpoints.sql"),
              (5, SQL_DIR / "0005_agents_stack.sql"),
              (6, SQL_DIR / "0006_layered_stack.sql"),
              (7, SQL_DIR / "0007_gatekeeper_profile.sql"),
              (8, SQL_DIR / "0008_original_instructions.sql"),
              (9, SQL_DIR / "0009_marker_registry.sql"),
              (10, SQL_DIR / "0010_fencing.sql"),
              (11, SQL_DIR / "0011_cleanup.sql"),
              (12, SQL_DIR / "0012_structure.sql"),
              (13, SQL_DIR / "0013_dependencies_inspector.sql")]



SQLITE_HEADER = b"SQLite format 3\x00"



def _check_db_header(db: Path) -> None:
    """Guard an existing DB file before sqlite3 ever opens it.

    A non-empty file without the SQLite header is not a database:
    refuse with one actionable line, leave the file byte-for-byte
    unchanged, and never let sqlite3 create/truncate/repair it. A
    zero-byte file is a fresh empty database (sqlite default)."""
    try:
        size = db.stat().st_size
    except OSError:
        return
    if size == 0:
        return
    with open(db, "rb") as fh:
        header = fh.read(len(SQLITE_HEADER))
    if header != SQLITE_HEADER:
        raise SystemExit(
            f"error: {db} is not a SQLite database "
            f"(expected header {SQLITE_HEADER!r}, found {header!r}); "
            f"file left unchanged — check --db / $KRANIAL_DB / config db "
            f"points at a Kranial SQLite file, back it up, then run "
            f"`migrate` on a fresh path if it was meant to be new")



def connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    existed = db.exists()
    _check_db_header(db)
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    if existed:
        # Integrity before any pragma that can write: a corrupt file
        # must fail cleanly here, never as a traceback from a later
        # statement, and the file is only read up to this point.
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as exc:
            conn.close()
            raise SystemExit(
                f"error: {db} is a corrupt SQLite database "
                f"(integrity_check: {exc}); file left unchanged — "
                f"restore the latest backup from the backup dir "
                f"(see README: Database safety) before retrying")
        bad = [r[0] for r in rows if r and r[0] != "ok"]
        if bad:
            conn.close()
            raise SystemExit(
                f"error: {db} is a corrupt SQLite database "
                f"(integrity_check: {'; '.join(bad[:3])}); "
                f"file left unchanged — restore the latest backup "
                f"from the backup dir (see README: Database safety) "
                f"before retrying")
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
    """Filesystem-safe timestamp for backup/archive folder names,
    rendered in the configured timezone (KRANIAL_TIMEZONE > SGT fallback)."""
    return datetime.now(resolve_tz()).isoformat(timespec="seconds").replace(":", "-")



def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()



def _pending_migrations(conn) -> list[int]:
    current = user_version(conn)
    return [v for v, _ in MIGRATIONS if v > current]



def _backup_db(db: Path, backup_dir: Path) -> Path:
    if not db.exists():
        raise SystemExit(f"error: db missing: {db} — nothing to back up")
    dest = backup_dir / _stamp()
    dest.mkdir(parents=True, exist_ok=True)
    backup_path = dest / db.name
    for suffix in ("", "-wal", "-shm"):
        Path(str(backup_path) + suffix).unlink(missing_ok=True)
    # Connection.backup() while the source stays open: a consistent
    # snapshot including uncheckpointed WAL frames. Plain sqlite3
    # destination (no db_conn/WAL) so the backup is a standalone file.
    with db_conn(db) as source:
        dest_conn = sqlite3.connect(str(backup_path))
        try:
            source.backup(dest_conn)
        finally:
            dest_conn.close()
    # Integrity-check the backup itself before manifesting; take every
    # manifest fact from the backup file only. No manifest on failure,
    # so _latest_backup never selects a bad backup.
    ok, version = _integrity(backup_path)
    if not ok:
        raise SystemExit(
            f"error: backup integrity_check failed: {backup_path} "
            "(no manifest written)")
    manifest = {"created_at": now_sgt(), "source": str(db), "file": db.name,
                "bytes": backup_path.stat().st_size,
                "sha256": _sha256_file(backup_path),
                "user_version": version,
                "user_version_before": version}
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
    source_path = backup / db.name
    if not source_path.exists():
        raise SystemExit(f"error: backup file missing: {source_path}")
    # Pre-verify against the manifest before touching the target.
    manifest_path = backup / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"error: backup manifest unreadable: {manifest_path} ({exc})")
        if manifest.get("bytes") != source_path.stat().st_size or \
                manifest.get("sha256") != _sha256_file(source_path):
            raise SystemExit(
                f"error: backup manifest mismatch for {source_path} "
                "(bytes/sha256 differ from backup file)")
    db.parent.mkdir(parents=True, exist_ok=True)
    # Deletion first: a stale -wal/-shm from the previous DB must not be
    # replayed onto the restored main file. Precondition: no live
    # connection holds the target open.
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    wal_path = Path(str(source_path) + "-wal")
    if wal_path.exists() and wal_path.stat().st_size > 0:
        # Backup is not standalone (e.g. old code): use backup() so its
        # own WAL frames are included, not a main-file-only copy.
        with db_conn(source_path) as source:
            dest_conn = sqlite3.connect(str(db))
            try:
                source.backup(dest_conn)
            finally:
                dest_conn.close()
    else:
        shutil.copyfile(source_path, db)
    ok, _version = _integrity(db)
    if not ok:
        raise SystemExit(f"error: restored db integrity_check failed: {db}")



def _integrity(db: Path) -> tuple[bool, int]:
    with db_conn(db) as conn:
        ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return ok, user_version(conn)



_KNOWN_TABLES = ("schema_migrations", "ticket", "ticket_gate", "ticket_dependency", "evidence",
                 "pr_link", "cost_event", "job_folder", "retention_event",
                 "export_jsonl", "lease", "checkpoint", "episode", "decision",
                 "agent_profile", "stack_snapshot", "gatekeeper_profile")



def _table_counts(conn) -> dict[str, int]:
    existing = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in _KNOWN_TABLES if t in existing}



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



def _has_column(conn, table, column):
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))



def _lease_fence(lease):
    return int(lease["fence"]) if lease and "fence" in lease.keys() else 0



def _validate_fence(conn, ticket_id, fence=None, *, holder=None,
                    check_holder=False, at=None, require_lease=False):
    """Validate a write's fence against the active lease (schema v10).

    Returns the effective fence to store (0 on a pre-v10 DB / legacy
    lease / no active lease). A fenced active lease (>0) requires
    --fence to equal it exactly; a legacy fence=0 lease accepts an
    omitted --fence or an explicit 0. When --fence is supplied, an
    active unexpired lease must exist and match. Holder is checked
    only when check_holder (checkpoint/close); gate/evidence do not
    require the writer to be the claim holder. No row is written by
    callers when this raises — it runs before the INSERT."""
    if not _has_column(conn, "lease", "fence"):
        return 0
    cur = _active_lease(conn, ticket_id)
    now = at if at is not None else now_utc_dt()
    if require_lease:
        if not cur or (check_holder and cur["holder"] != holder):
            raise SystemExit(
                f"error: --require-lease: {ticket_id} not leased by {holder}")
        if datetime.fromisoformat(cur["expires_at"]) <= now:
            raise SystemExit(
                f"error: --require-lease: lease for {ticket_id} "
                f"expired at {cur['expires_at']}")
    elif check_holder and cur is not None and cur["holder"] != holder:
        raise SystemExit(f"error: {ticket_id} not leased by {holder}")
    active_fence = _lease_fence(cur)
    if fence is None:
        if active_fence > 0:
            raise SystemExit(
                f"error: --fence missing != active fence {active_fence} "
                f"for {ticket_id} (held by {cur['holder']} until "
                f"{cur['expires_at']}) — stale write rejected, "
                "reclaim and resume before writing again")
        return 0
    if fence < 0:
        raise SystemExit(f"error: --fence must be >= 0, got {fence}")
    if not cur or datetime.fromisoformat(cur["expires_at"]) <= now:
        raise SystemExit(
            f"error: --fence {fence} for {ticket_id} but no unexpired "
            "active lease — reclaim and resume before writing again")
    if fence != active_fence:
        raise SystemExit(
            f"error: --fence {fence} != active fence {active_fence} "
            f"for {ticket_id} (held by {cur['holder']} until "
            f"{cur['expires_at']}) — stale write rejected, "
            "reclaim and resume before writing again")
    return fence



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



@contextmanager
def _ro_conn_ctx(db: Path):
    """Read-only connection that actually closes on exit (`with` on a
    sqlite3.Connection commits, it does NOT close — a bare `with` leaks
    the file handle on Windows, fatal in long-lived `dashboard serve`
    handler threads)."""
    conn = _ro_conn(db)
    try:
        yield conn
    finally:
        conn.close()

