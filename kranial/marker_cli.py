"""kranial.marker_cli — Thin CLI adapters over kranial.marker."""
import json
import sys
from pathlib import Path
from .timeutil import now_sgt
from .config import _resolve_db
from .db import _require_table, db_conn



# ---------------------------------------------------------------- marker
# Deterministic #kranial managed-block patcher. Registered seats only
# (agent_profile v9: db_path, cli_invocation, holder, marker_target_path)
# for updates; explicit --path patching requires --confirm or --dry-run.
# Auto-inject on registration happens only when every pinned local
# variable is present exactly; missing variables refuse, never guess.

def _marker_row(db, seat_id):
    with db_conn(db) as conn:
        _require_table(conn, "agent_profile")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
        if "marker_target_path" not in cols:
            raise SystemExit("error: marker registry needs migration v9 — run `migrate` first")
        row = conn.execute("SELECT * FROM agent_profile WHERE seat_id = ?",
                           (seat_id,)).fetchone()
    return dict(row) if row else None



def _marker_variables_from_row(row, overrides=None):
    overrides = overrides or {}
    values = {
        "db_path": row.get("db_path") or "",
        "cli_invocation": row.get("cli_invocation") or "",
        "holder": row.get("holder") or row.get("seat_id") or "",
        "seat_id": row.get("seat_id") or "",
        "target_path": row.get("marker_target_path") or "",
    }
    for key, flag in (("db_path", "kranial_db"), ("cli_invocation", "cli_invocation"),
                      ("holder", "holder"), ("target_path", "path")):
        if overrides.get(flag):
            values[key] = overrides[flag]
    return values



def _existing_block_role(path):
    """Role carried by the file's existing marker block, or None."""
    try:
        from . import marker as _marker
        if not path or not Path(path).is_file():
            return None
        return _marker.parse_block(Path(path).read_bytes()).get("role")
    except Exception:
        return None



def _resolve_marker_role(args, row, target_path=None):
    """Explicit --role > registered role > existing block role.
    Returns (role or None, source). None = undefined under rollout."""
    if getattr(args, "role", None):
        return args.role, "--role"
    if row and row.get("role"):
        return row["role"], "registry"
    existing = _existing_block_role(target_path or (row or {}).get("marker_target_path"))
    if existing:
        return existing, "existing-block"
    return None, None



def _save_marker_registry(db, seat_id, variables, role=None):
    """Record pinned variables + last-applied marker state (v9)."""
    with db_conn(db) as conn:
        _require_table(conn, "agent_profile")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
        if "marker_target_path" not in cols:
            raise SystemExit("error: marker registry needs migration v9 — run `migrate` first")
        conn.execute(
            "INSERT INTO agent_profile (seat_id, holder, db_path, cli_invocation,"
            " marker_target_path, marker_version, marker_hash, marker_updated_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(seat_id) DO UPDATE SET holder=excluded.holder,"
            " db_path=excluded.db_path, cli_invocation=excluded.cli_invocation,"
            " marker_target_path=excluded.marker_target_path,"
            " marker_version=excluded.marker_version, marker_hash=excluded.marker_hash,"
            " marker_updated_at=excluded.marker_updated_at, updated_at=excluded.updated_at",
            (seat_id, variables.get("holder", ""), variables.get("db_path", ""),
             variables.get("cli_invocation", ""), variables.get("target_path", ""),
             (1 if variables.get("_hash") else 0), variables.get("_hash", ""), now_sgt(), now_sgt()))
        conn.commit()
        if role is not None:
            conn.execute("UPDATE agent_profile SET role=? WHERE seat_id=?", (role, seat_id))
            conn.commit()



def _print_marker_result(result, json_mode=False):
    if json_mode:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"{result.get('status')}: {result.get('path')} "
              f"version={result.get('version')} hash={result.get('hash')}"
              + (f" role={result['role']} template={result.get('template_version')}"
                 if result.get('role') else ""))
        if result.get('template_from') is not None and result.get('template_from') != result.get('template_version'):
            print(f"  template: {result['template_from']} -> {result.get('template_version')} (migrated)")
        if result.get("reason"):
            print(f"  {result['reason']}")
        if result.get("legacy_variant"):
            print(f"  legacy_variant: {result['legacy_variant']}")
        if result.get("backup"):
            print(f"  backup: {result['backup']}")
        if result.get("diff"):
            print(result["diff"], end="" if result["diff"].endswith("\n") else "\n")
        if result.get("error"):
            print(f"  error: {result['error']}", file=sys.stderr)
        if result.get("missing"):
            print("  missing: " + ", ".join(result["missing"]))



def cmd_marker_show(args):
    from . import marker as _marker
    row = _marker_row(_resolve_db(args), args.seat_id)
    if not row:
        raise SystemExit(f"error: unknown registered seat {args.seat_id!r} — register it first (agent add / marker setup)")
    variables = _marker_variables_from_row(row)
    role, role_source = _resolve_marker_role(args, row)
    if role:
        variables = dict(variables, role=role)
    # Block-derived template version: what the seat's file actually
    # carries (None when there is no parseable block). Kept distinct
    # from the registry's marker_version (marker *format*, 1).
    _block_template_version = None
    try:
        _target = row.get("marker_target_path")
        if _target and Path(_target).is_file():
            _parsed = _marker.parse_block(Path(_target).read_bytes())
            if _parsed:
                _block_template_version = _parsed.get("template_version")
    except Exception:
        _block_template_version = None
    if _block_template_version is None:
        _upgrade = "unknown"
    elif _block_template_version == _marker.TEMPLATE_VERSION:
        _upgrade = "current"
    else:
        _upgrade = "stale"
    report = {"seat_id": args.seat_id, "registered": row,
              "role": role, "role_source": role_source,
              "role_kind": ("standard" if _marker.is_standard_role(role)
                            else "custom" if role else "undefined"),
              "template_version": _block_template_version,
              "template_current": _marker.TEMPLATE_VERSION if _marker.is_standard_role(role) else None,
              "upgrade": _upgrade,
              "template_hash": _marker.role_template_hash(role) if _marker.is_standard_role(role) else None,
              "variables": variables, "missing": [], "hash": None, "body": None}
    try:
        _marker.validate_variables(variables)
        if not role:
            report["hash"] = _marker.body_hash(_marker.canonical_body(variables))
            report["body"] = _marker.canonical_body(variables)
        elif _marker.is_standard_role(role):
            report["hash"] = _marker.body_hash(_marker.canonical_body(variables))
            report["body"] = _marker.canonical_body(variables)
        else:
            report["note"] = f"role {role!r} is custom — standardized rollout skips this seat; no standard template hash"
    except _marker.MarkerVariablesMissing as exc:
        report["missing"] = exc.missing
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"seat {args.seat_id}: target={row.get('marker_target_path') or '(unset)'} "
              f"marker_version={row.get('marker_version')} (format) hash={row.get('marker_hash') or '(none)'} "
              f"role={role or '(undefined)'} ({report['role_kind']}) "
              f"template: {report['template_version']}/{report['template_current']} {report['upgrade']}")
        if report["missing"]:
            print("missing pinned local variables: " + ", ".join(report["missing"])
                  + " — patch will refuse until supplied exactly")
        elif not role:
            print("role undefined under standardized rollout — patch will skip this seat, preserving any custom role/injection")
        elif not _marker.is_standard_role(role):
            print(f"role {role!r} is custom (veteran extension) — patch will skip this seat, preserving custom role/injection byte-for-byte")
        else:
            print(f"desired hash: {report['hash']} template_hash: {report['template_hash']}")



def cmd_marker_setup(args):
    from . import marker as _marker
    db = _resolve_db(args)
    # Registered seat variables are the default: an `agent add` with
    # --kranial-db / --cli-invocation / --holder / --marker-target-path
    # (and a stored --role) needs no repeats here. Explicit flags
    # override the registry; only a variable missing from both is
    # refused, by exact name. holder defaults to the seat id.
    row = _marker_row(db, args.seat_id) if Path(db).exists() else None
    variables = {"db_path": getattr(args, "kranial_db", None) or (row or {}).get("db_path") or "",
                 "cli_invocation": getattr(args, "cli_invocation", None) or (row or {}).get("cli_invocation") or "",
                 "holder": getattr(args, "holder", None) or (row or {}).get("holder") or args.seat_id,
                 "seat_id": args.seat_id,
                 "target_path": getattr(args, "path", None) or (row or {}).get("marker_target_path") or ""}
    try:
        _marker.validate_variables(variables)
    except _marker.MarkerVariablesMissing as exc:
        report = {"status": "missing-variables", "seat_id": args.seat_id,
                  "missing": exc.missing, "path": variables["target_path"] or None,
                  "setup_step": "supply each missing variable exactly "
                  "(--kranial-db, --cli-invocation, --holder, --path) "
                  "or register it first with `agent add`, and re-run marker setup"}
        _print_marker_result(report, args.json)
        raise SystemExit(1)
    if not args.dry_run and not args.confirm:
        print("marker setup gated: registers the seat and injects the block. "
              "Re-run with --confirm to apply, or --dry-run to preview.")
        raise SystemExit(2)
    role = getattr(args, "role", None) or (row or {}).get("role") or None
    if role:
        variables = dict(variables, role=role)
    if not role:
        # Undefined under standardized rollout: register variables, inject
        # nothing, preserve any existing custom role/injection.
        result = {"status": "skipped-undefined", "path": variables["target_path"], "dry_run": args.dry_run,
                  "version": _marker.MARKER_VERSION, "hash": None, "role": None,
                  "reason": f"skipped: seat {args.seat_id!r} role undefined "
                            "(no standard role template for this Kranial version) "
                            "— custom role/injection preserved, no write",
                  "changed": False}
        if not args.dry_run:
            _save_marker_registry(db, args.seat_id, variables)
        _print_marker_result(result, args.json)
        return
    if args.dry_run:
        try:
            result = _marker.patch_file(variables["target_path"], variables, dry_run=True)
        except _marker.MarkerError as exc:
            raise SystemExit(f"error: {exc}")
        _print_marker_result(result, args.json)
        return
    result = _marker.patch_file(variables["target_path"], variables, dry_run=False)
    if result.get("status") == "failed-restored":
        raise SystemExit(f"error: patch failed, restored from backup: {result.get('error')}")
    if result.get("status") == "skipped-custom":
        _save_marker_registry(db, args.seat_id, variables, role=role)
        _print_marker_result(result, args.json)
        return
    _save_marker_registry(db, args.seat_id, dict(variables, _hash=result["hash"]), role=role)
    _print_marker_result(result, args.json)



def cmd_marker_patch(args):
    from . import marker as _marker
    db = _resolve_db(args)
    explicit = bool(getattr(args, "path", None))
    if explicit and not args.dry_run and not args.confirm:
        print("explicit-path patch gated: unregistered files are patched only "
              "with --confirm (or --dry-run to preview). Nothing written.")
        raise SystemExit(2)
    seats = []
    if args.all_registered:
        with db_conn(db) as conn:
            _require_table(conn, "agent_profile")
            seats = [r[0] for r in conn.execute(
                "SELECT seat_id FROM agent_profile ORDER BY seat_id")]
    elif explicit:
        seats = [args.seat_id] if args.seat_id else []
        if not seats:
            raise SystemExit("error: explicit --path patch needs --seat-id (the pinned seat)")
    elif args.seat_id:
        seats = [args.seat_id]
    else:
        raise SystemExit("error: marker patch needs --seat-id, --all, or --path with --seat-id")
    results, failed = [], False
    for seat_id in seats:
        row = _marker_row(db, seat_id)
        if not row and not explicit:
            results.append({"status": "unregistered", "seat_id": seat_id,
                            "error": f"seat {seat_id!r} is not registered — no file patched"})
            failed = True
            continue
        variables = _marker_variables_from_row(row or {}, vars(args))
        if explicit:
            variables = dict(variables, seat_id=seat_id,
                             target_path=args.path,
                             db_path=args.kranial_db or variables["db_path"],
                             cli_invocation=args.cli_invocation or variables["cli_invocation"],
                             holder=args.holder or variables["holder"] or seat_id)
        role, _source = _resolve_marker_role(args, row, variables.get("target_path"))
        if not role:
            results.append({"status": "skipped-undefined", "seat_id": seat_id,
                            "path": variables.get("target_path") or None, "role": None,
                            "reason": f"skipped: seat {seat_id!r} role undefined "
                                      "(no standard role template for this Kranial version) "
                                      "— custom role/injection preserved, no write",
                            "changed": False})
            continue
        variables = dict(variables, role=role)
        try:
            _marker.validate_variables(variables)
        except _marker.MarkerVariablesMissing as exc:
            results.append({"status": "missing-variables", "seat_id": seat_id,
                            "path": variables.get("target_path") or None,
                            "missing": exc.missing,
                            "error": "refused: supply each missing variable exactly; nothing written"})
            failed = True
            continue
        try:
            result = _marker.patch_file(variables["target_path"], variables, dry_run=args.dry_run)
        except _marker.MarkerError as exc:
            results.append({"status": "refused", "seat_id": seat_id,
                            "path": variables.get("target_path"), "error": str(exc)})
            failed = True
            continue
        result = dict(result, seat_id=seat_id)
        if not args.dry_run and result.get("status") in ("injected", "patched"):
            _save_marker_registry(db, seat_id, dict(variables, _hash=result["hash"]), role=role)
        elif not args.dry_run and result.get("status") == "skipped-custom":
            _save_marker_registry(db, seat_id, variables, role=role)
        if result.get("status") == "failed-restored":
            failed = True
        results.append(result)
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for result in results:
            _print_marker_result(result, False)
    if failed:
        raise SystemExit(1)



def cmd_marker_migrate(args):
    from . import marker as _marker
    variables = {"db_path": args.kranial_db or "",
                 "cli_invocation": args.cli_invocation or "",
                 "holder": args.holder or args.seat_id,
                 "seat_id": args.seat_id, "target_path": args.path or ""}
    db = _resolve_db(args)
    try:
        _marker.validate_variables(variables)
    except _marker.MarkerVariablesMissing as exc:
        report = {"status": "missing-variables", "seat_id": args.seat_id,
                  "missing": exc.missing, "path": args.path or None,
                  "setup_step": "supply each missing variable exactly "
                  "(--kranial-db, --cli-invocation, --holder, --path) and re-run marker migrate"}
        _print_marker_result(report, args.json)
        raise SystemExit(1)
    if not args.dry_run and not args.confirm:
        print("marker migrate gated: replaces only an exact standard legacy "
              "boilerplate segment. Re-run with --confirm to apply, or "
              "--dry-run to preview.")
        raise SystemExit(2)
    role = getattr(args, "role", None) or None
    if role:
        variables = dict(variables, role=role)
    try:
        result = _marker.migrate_legacy_file(args.path, variables, dry_run=args.dry_run)
    except _marker.MarkerError as exc:
        raise SystemExit(f"error: {exc}")
    if result.get("status") == "failed-restored":
        raise SystemExit(f"error: migrate failed, restored from backup: {result.get('error')}")
    if not args.dry_run and result.get("status") in ("migrated", "marker-no-op", "patched"):
        _save_marker_registry(db, args.seat_id, dict(variables, _hash=result["hash"]), role=role)
    elif not args.dry_run and result.get("status") == "skipped-custom" and role:
        _save_marker_registry(db, args.seat_id, variables, role=role)
    _print_marker_result(result, args.json)



def cmd_marker_uninstall(args):
    from . import marker as _marker
    db = _resolve_db(args)
    if not args.dry_run and not args.confirm:
        print("marker uninstall gated: removes exactly the managed block "
              "(backup + manifest written; database kept). "
              "Re-run with --confirm to apply, or --dry-run to preview.")
        raise SystemExit(2)
    if getattr(args, "path", None):
        targets = [args.path]
    elif args.seat_id:
        row = _marker_row(db, args.seat_id)
        if not row or not row.get("marker_target_path"):
            raise SystemExit(f"error: seat {args.seat_id!r} has no registered marker_target_path")
        targets = [row["marker_target_path"]]
    else:
        raise SystemExit("error: marker uninstall needs --seat-id or --path")
    results = []
    for target in targets:
        try:
            result = _marker.remove_file(target, dry_run=args.dry_run)
        except _marker.MarkerError as exc:
            result = {"status": "refused", "path": target, "error": str(exc), "dry_run": args.dry_run}
        results.append(result)
        if not args.dry_run and result.get("status") == "removed" and args.seat_id and not args.path:
            with db_conn(db) as conn:
                conn.execute("UPDATE agent_profile SET marker_version=0, marker_hash='',"
                             " marker_updated_at=? WHERE seat_id=?", (now_sgt(), args.seat_id))
                conn.commit()
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for result in results:
            _print_marker_result(result, False)

