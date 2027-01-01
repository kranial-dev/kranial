"""kranial.setup — Install/update/archive/uninstall lifecycle."""
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from .timeutil import now_sgt
from .config import _config_for_args, _config_home, _resolve_db, default_config, layout_dirs, load_config, resolve_setting
from .db import _backup_db, _integrity, _latest_backup, _pending_migrations, _require_ticket, _restore_backup, _sha256_file, _stamp, _table_counts, db_conn, migrate, user_version
from .detect import _load_hardware_json, _render_plan, build_recipe_plan, detect_hardware
from .lifecycle import DEFAULT_GATEKEEPER, _ask_gatekeeper_name, _store_gatekeeper_profile

# First-run TTL guidance: the built-in default (900 s) suits awake,
# interactive work. A project whose longest silent job (sleeping /
# generation wait where the agent cannot heartbeat) exceeds it should
# set lease_ttl_seconds above that duration — answer + buffer, never
# equal. Re-ask only when the job mix changes, not per ticket.
LEASE_TTL_BUFFER_SECONDS = 300


def _ask_longest_silent_job(input_fn=input, isatty=None):
    """First-run setup prompt: longest silent job, in seconds.

    Returns the project lease_ttl_seconds to store (answer + buffer),
    or None to keep the built-in default. Only called when stdin is a
    tty and no --lease-ttl-seconds flag was given; blank / 'none' /
    'unknown' keep the default. Non-interactive runs never block."""
    if isatty is None:
        isatty = sys.stdin.isatty()
    if not isatty:
        return None
    try:
        answer = input_fn(
            "Longest silent job this project runs (seconds; sleeping / "
            "generation wait where the agent cannot heartbeat) "
            f"[default 900, blank/none/unknown = keep 900]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not answer or answer.lower() in ("none", "unknown"):
        return None
    try:
        seconds = int(answer)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return seconds + LEASE_TTL_BUFFER_SECONDS



def cmd_setup(args):
    if getattr(args, "plan", False):
        raw = _load_hardware_json(args.hardware_json) if getattr(
            args, "hardware_json", None) else None
        hw = (detect_hardware(platform_name=raw.get("platform"),
                              gpus=raw.get("gpus")) if raw else None)
        plan = build_recipe_plan(hardware=hw)
        if getattr(args, "out", None):
            Path(args.out).write_text(json.dumps(plan, indent=2) + "\n",
                                      encoding="utf-8")
            print(f"plan written (only file touched): {args.out}")
        print(json.dumps(plan, indent=2) if getattr(args, "json", False)
              else _render_plan(plan))
        return
    home = _config_home(args.home)
    # --db / env / existing config all win over the fresh generic default;
    # setup never moves or renames an existing (adopted) DB.
    db = _resolve_db(args)
    dirs = layout_dirs(home, db)
    config_path = home / "config.json"
    existing = load_config(home) if config_path.exists() else {}
    defaults = default_config(home, db)
    # Gatekeeper name: --gatekeeper wins; otherwise ask on a tty (default
    # HUMAN); non-interactive runs keep an existing config value or the
    # HUMAN default — never block on stdin.
    gatekeeper_flag = (getattr(args, "gatekeeper", None) or "").strip()
    if gatekeeper_flag:
        chosen_gatekeeper = gatekeeper_flag
    elif args.dry_run:
        chosen_gatekeeper = None
    else:
        chosen_gatekeeper = _ask_gatekeeper_name()
    # Lease TTL: --lease-ttl-seconds wins; otherwise first-run tty ask
    # (longest silent job + buffer, above the answer, never equal);
    # non-interactive runs keep an existing config value or the 900
    # default — never block on stdin.
    ttl_flag = getattr(args, "lease_ttl_seconds", None)
    if ttl_flag:
        chosen_ttl = int(ttl_flag)
    elif args.dry_run or existing:
        chosen_ttl = None
    else:
        chosen_ttl = _ask_longest_silent_job()
    if args.force or not existing:
        merged = defaults
        action = "write" if not existing else "rewrite (--force)"
    else:
        # Idempotent: preserve every set key, fill only unset defaults.
        merged = {**defaults, **existing}
        merged["db"] = str(db)
        action = "fill missing defaults"
    if chosen_gatekeeper:
        merged["gatekeeper_name"] = chosen_gatekeeper
    if chosen_ttl:
        merged["lease_ttl_seconds"] = chosen_ttl
    filled = [k for k, v in defaults.items()
              if k not in existing and merged.get(k) == v] if not args.force else []
    if args.dry_run:
        for key, path in dirs.items():
            print(f"would create dir: {path} [{key}]"
                  + (" (exists)" if path.exists() else ""))
        print(f"would {action} config: {config_path} (db={db})"
              + (f" — fill: {', '.join(filled)}" if filled else ""))
        print(f"would ask gatekeeper name [{DEFAULT_GATEKEEPER}]"
              f" (or --gatekeeper NAME)"
              + (f" — given: {chosen_gatekeeper}"
                 if chosen_gatekeeper else ""))
        print("would ask longest silent job (seconds) for "
              f"lease_ttl_seconds [default 900; answer + "
              f"{LEASE_TTL_BUFFER_SECONDS}s buffer]"
              f" (or --lease-ttl-seconds N)"
              + (f" — given: {chosen_ttl}" if chosen_ttl else ""))
        print(f"would migrate db: {db} (adopted, no move)"
              if db.exists() else f"would migrate db: {db} (new)")
        print("\n" + _render_plan(build_recipe_plan()))
        return
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    if args.force or not config_path.exists():
        config_path.write_text(json.dumps(merged, indent=2) + "\n",
                               encoding="utf-8")
        print(f"wrote config: {config_path}")
    elif filled:
        config_path.write_text(json.dumps(merged, indent=2) + "\n",
                               encoding="utf-8")
        print(f"config updated (filled unset defaults: {', '.join(filled)}): "
              f"{config_path}")
    else:
        print(f"config exists, all defaults set: {config_path}")
    if args.no_migrate:
        print(f"setup ok: home={home} db={db} (no-migrate; adopted as-is)"
              + (f"; gatekeeper_name={merged['gatekeeper_name']} in config only"
                 if chosen_gatekeeper else ""))
        return
    applied = migrate(db)
    if chosen_gatekeeper:
        # v7+ DB: store the asked/given name in the DB profile too, so
        # `gate` uses it without a config lookup. Pre-v7/no table: config
        # alone carries it until `migrate` runs.
        try:
            with db_conn(db) as conn:
                if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='gatekeeper_profile'").fetchone():
                    _store_gatekeeper_profile(conn, chosen_gatekeeper)
        except sqlite3.Error:
            pass
    print(f"setup ok: db={db} migrated={applied if applied else 'already up to date'}"
          + (f"; gatekeeper={chosen_gatekeeper}" if chosen_gatekeeper else "")
          + (f"; lease_ttl_seconds={chosen_ttl}" if chosen_ttl else ""))
    # Session start: apply rendered seat files for registered seats (best-effort).
    try:
        from .render_cli import apply_all_seats
        for _name, _code in apply_all_seats(home, db):
            print(f"render apply {_name}: exit {_code}")
    except Exception as _exc:  # setup must not fail on render
        print(f"render apply skipped: {_exc}")



def cmd_update(args):
    db = _resolve_db(args)
    backup_dir = Path(resolve_setting(
        "backup_dir", explicit=args.backup_dir, env_name="KRANIAL_BACKUPS_DIR",
        config=_config_for_args(args), default=str(db.parent / "backup")))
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



def cmd_archive(args):
    db = _resolve_db(args)
    if not db.exists():
        raise SystemExit(f"error: db missing: {db} — run setup/migrate first")
    out_root = Path(resolve_setting(
        "archive_dir", explicit=args.out, env_name="KRANIAL_ARCHIVES_DIR",
        config=_config_for_args(args), default=str(db.parent / "archives")))
    dest = out_root / f"kranial-archive-{_stamp()}"
    if args.dry_run:
        print(f"would export {db} to {dest} (manifest, db copy, schema.sql, summary.json"
              + (f", ticket.json for {args.ticket}" if args.ticket else "") + ")")
        return
    if dest.exists() and not args.force:
        raise SystemExit(f"error: archive already exists: {dest} (use --force)")
    dest.mkdir(parents=True, exist_ok=True)
    backup_path = dest / db.name
    for suffix in ("", "-wal", "-shm"):
        Path(str(backup_path) + suffix).unlink(missing_ok=True)
    # Connection.backup() inside the open source scope, then recompute
    # every exported fact from the backup file so counts/dump/
    # ticket_rows describe the archived bytes, not a neighbouring instant.
    with db_conn(db) as source:
        dest_conn = sqlite3.connect(str(backup_path))
        try:
            source.backup(dest_conn)
        finally:
            dest_conn.close()
    with db_conn(backup_path) as conn:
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
    ok, _backup_version = _integrity(backup_path)
    if not ok:
        raise SystemExit(
            f"error: archive integrity_check failed: {backup_path} "
            "(no manifest written)")
    manifest = {"created_at": now_sgt(), "source_db": str(db), "file": db.name,
                "bytes": backup_path.stat().st_size,
                "sha256": _sha256_file(backup_path),
                "user_version": version, "tables": counts,
                "ticket": args.ticket}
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
        f"source db: {db}\ncreated_at (UTC): {manifest['created_at']}\n"
        f"user_version: {version}  sha256: {manifest['sha256']}\n\n"
        "Restore: copy the .sqlite file back over the live db, then\n"
        "  python kranial.py status   (verify user_version + row counts)\n"
        "  python kranial.py migrate  (only if a newer schema is needed)\n"
        "schema.sql is a full SQL dump; summary.json/manifest.json hold counts.\n",
        encoding="utf-8")
    # Manifest last: a manifest marks the archive complete.
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                        encoding="utf-8")
    print(f"archived {db} -> {dest} user_version={version} sha256={manifest['sha256']}")



# ---------------------------------------------------------------- uninstall
def _known_soul_paths(db: Path, explicit=()):
    """Soul paths to clean on uninstall: explicit --soul flags first, then
    agent_profile.soul_path rows. Missing/empty DB -> explicit only."""
    paths, seen = [], set()
    for raw in explicit or ():
        key = str(Path(raw))
        if key not in seen:
            seen.add(key)
            paths.append(key)
    try:
        if db and Path(db).is_file():
            conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True)
            try:
                if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='agent_profile'").fetchone():
                    for (soul,) in conn.execute(
                            "SELECT soul_path FROM agent_profile "
                            "WHERE soul_path IS NOT NULL AND soul_path <> ''"):
                        key = str(Path(soul))
                        if key not in seen:
                            seen.add(key)
                            paths.append(key)
            finally:
                conn.close()
    except (OSError, ValueError):
        pass
    return paths



def _known_marker_paths(db: Path):
    """Registered marker_target_path rows (v9). Missing/old DB -> []."""
    paths = []
    try:
        if db and Path(db).is_file():
            conn = sqlite3.connect(f"{Path(db).resolve().as_uri()}?mode=ro", uri=True)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
                if "marker_target_path" in cols:
                    for (target,) in conn.execute(
                            "SELECT marker_target_path FROM agent_profile "
                            "WHERE marker_target_path IS NOT NULL "
                            "AND marker_target_path <> ''"):
                        if target not in paths:
                            paths.append(target)
            finally:
                conn.close()
    except (OSError, ValueError, sqlite3.Error):
        pass
    return paths



def _uninstall(home: Path, db: Path | None, *, soul_paths=(), dry_run=False,
               keep_config=False, purge_db=False, marker_paths=None) -> dict:
    """Remove injected Soul blocks + <home>/config.json. No scheduler is
    involved (T-KRANIAL-NO-CRON: cron is gone; cleanup is the dashboard
    button / `sweep --release-expired`). The DB is data, not config:
    kept unless --purge-db. dry_run writes nothing, anywhere."""
    from .guided_setup import remove_soul_block
    from . import marker as _marker

    report = {"home": str(home), "db": str(db) if db else None,
              "dry_run": dry_run, "souls": [], "markers": [], "config": None,
              "db_removed": False}
    for soul in soul_paths:
        report["souls"].append(remove_soul_block(soul, dry_run=dry_run))
    for target in (marker_paths if marker_paths is not None else _known_marker_paths(db)):
        if target in soul_paths:
            continue
        try:
            report["markers"].append(_marker.remove_file(target, dry_run=dry_run))
        except _marker.MarkerError as exc:
            report["markers"].append({"status": "refused", "path": str(target),
                                       "error": str(exc), "dry_run": dry_run})
    config = home / "config.json"
    if keep_config:
        report["config"] = "kept (--keep-config)"
    elif not config.is_file():
        report["config"] = "absent"
    elif dry_run:
        report["config"] = f"would remove: {config}"
    else:
        config.unlink()
        report["config"] = f"removed: {config}"
    if purge_db and db and Path(db).is_file():
        if dry_run:
            report["db_removed"] = "would remove"
        else:
            Path(db).unlink()
            for suffix in ("-wal", "-shm"):
                Path(str(db) + suffix).unlink(missing_ok=True)
            report["db_removed"] = True
    return report



def cmd_uninstall(args):
    home = _config_home(args.home)
    db = _resolve_db(args)
    souls = _known_soul_paths(db, explicit=getattr(args, "soul", None) or ())
    if not args.dry_run and not args.confirm:
        print("uninstall gated: removes injected Soul blocks and "
              f"{home / 'config.json'} (DB kept unless --purge-db). "
              "Re-run with --confirm to apply, or --dry-run to preview.")
        raise SystemExit(2)
    report = _uninstall(home, db, soul_paths=souls, dry_run=args.dry_run,
                        keep_config=args.keep_config, purge_db=args.purge_db)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"uninstall dry_run={report['dry_run']} home={home}")
        for soul in report["souls"]:
            print(f"  soul: {soul.get('status')} {soul.get('path')}")
        for item in report.get("markers", []):
            print(f"  marker: {item.get('status')} {item.get('path')}")
        print(f"  config: {report['config']}")
        if report["db_removed"]:
            print(f"  db: {report['db_removed']}")

