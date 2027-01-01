"""kranial.lifecycle — Ticket/lease lifecycle: claim, checkpoint, packet, verify, gates."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from .timeutil import SGT, _fmt_iso, fmt_in, now_sgt, now_utc_dt, parse_at, today_in
from .config import _config_for_args, _config_home, _default_holder, _resolve_db, _resolve_holder, configured_timezone, resolve_setting
from .db import _active_lease, _has_column, _has_table, _lease_fence, _require_table, _require_ticket, _ro_conn, _sha256_file, _validate_fence, db_conn, migrate, user_version
from .agents import _registered_seat_ids
from .roles import STRUCTURED_TICKET_KEYS, validate_structured_ticket

# Default bound for original-instructions surfacing on resume (chars).
# Pages are requested with --instructions-offset / --instructions-limit;
# the full text is never dumped whole by default.
ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS = 2000

# Default page size for bounded checkpoint retrieval.
CHECKPOINT_PAGE_SIZE = 20



# ---------------------------------------------------------------- gatekeeper
# The final-gate person name lives in DB (gatekeeper_profile, v7) and is
# mirrored in config.json as "gatekeeper_name". Renaming is on the fly:
# one profile row + optional config mirror — ticket_gate history and
# in-flight ticket rows are never rewritten by a rename.

DEFAULT_GATEKEEPER = "HUMAN"



def _gatekeeper_from_db(conn):
    """Stored gatekeeper name from gatekeeper_profile, or None (pre-v7 /
    unmigrated DB / empty table)."""
    if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='gatekeeper_profile'").fetchone():
        return None
    row = conn.execute(
        "SELECT name FROM gatekeeper_profile WHERE id = 1").fetchone()
    return row[0] if row and row[0] else None



def _store_gatekeeper_profile(conn, name):
    """Upsert the singleton profile row (id=1)."""
    conn.execute(
        "INSERT INTO gatekeeper_profile (id, name, updated_at) VALUES (1, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET name = excluded.name,"
        " updated_at = excluded.updated_at",
        (name, now_sgt()))
    conn.commit()



def resolve_gatekeeper_name(explicit=None, conn=None, config=None, env=None):
    """Precedence: explicit > $KRANIAL_GATEKEEPER > DB gatekeeper_profile >
    config gatekeeper_name > 'HUMAN'. Empty strings count as unset."""
    env = os.environ if env is None else env
    for value in (explicit, env.get("KRANIAL_GATEKEEPER"),
                  _gatekeeper_from_db(conn) if conn is not None else None,
                  (config or {}).get("gatekeeper_name")):
        if value and str(value).strip():
            return str(value).strip()
    return DEFAULT_GATEKEEPER



def _ask_gatekeeper_name(input_fn=input, isatty=None):
    """Interactive setup prompt; default HUMAN on empty input. Only called
    when stdin is a tty and no --gatekeeper flag was given."""
    if isatty is None:
        isatty = sys.stdin.isatty()
    if not isatty:
        return DEFAULT_GATEKEEPER
    try:
        answer = input_fn(f"Gatekeeper name [{DEFAULT_GATEKEEPER}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    return answer or DEFAULT_GATEKEEPER



def cmd_gatekeeper_show(args):
    db = _resolve_db(args)
    with db_conn(db) as conn:
        stored = _gatekeeper_from_db(conn)
    config = _config_for_args(args)
    print(f"gatekeeper: {resolve_gatekeeper_name(conn=None, config=config)}"
          + (f" (db: {stored})" if stored else " (db: not set — run migrate)"))



def cmd_gatekeeper_rename(args):
    name = (args.name or "").strip()
    if not name:
        raise SystemExit("error: --name must be a non-empty gatekeeper name")
    db = _resolve_db(args)
    with db_conn(db) as conn:
        if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='gatekeeper_profile'").fetchone():
            raise SystemExit("error: gatekeeper_profile missing — run migrate first")
        _store_gatekeeper_profile(conn, name)
    # Mirror into config.json when one exists (DB stays the authority for
    # `gate`; the mirror keeps fresh `setup` / status views consistent).
    home = _config_home(getattr(args, "home", None))
    config_path = home / "config.json"
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                cfg["gatekeeper_name"] = name
                config_path.write_text(json.dumps(cfg, indent=2) + "\n",
                                       encoding="utf-8")
                print(f"gatekeeper renamed to {name} (db + {config_path})")
                return
        except (OSError, ValueError):
            pass
    print(f"gatekeeper renamed to {name} (db; no config.json to mirror)")



def _package_version():
    """Version from pyproject.toml (single source of truth), else fallback."""
    try:
        import re
        text = Path(__file__).resolve().parent.parent.joinpath(
            "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "0.1.0a23"


# ---------------------------------------------------------------- structure 2A
# Reference implementations only; no lifecycle code change in 2A.
# `derived_status` is the single definition shared with the 2B packet
# helper: CLAIMED when an unexpired active lease exists regardless of
# stage, REVIEW when no active lease and the latest checkpoint stage is
# done or handover and no APPROVED gate row exists, otherwise OPEN.
# Stored status, derived status, and named gate + latest gate outcome
# are three separate dimensions — never merged into one field.

def derived_status(conn, ticket_id, *, now=None):
    """Derived status (CLAIMED / REVIEW / OPEN) from lease, latest
    checkpoint stage/handover, and gate rows only."""
    if now is None:
        now = now_utc_dt()
    if _has_table(conn, "lease"):
        lease = _active_lease(conn, ticket_id)
        if lease:
            try:
                if datetime.fromisoformat(lease["expires_at"]) > now:
                    return "CLAIMED"
            except (ValueError, TypeError):
                pass
    if _has_table(conn, "checkpoint"):
        row = conn.execute(
            "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
            "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
        if row:
            try:
                state = json.loads(row["state_json"])
            except (ValueError, TypeError):
                state = {}
            if isinstance(state, dict) and (
                    state.get("stage") == "done"
                    or state.get("handover") is True):
                if _has_table(conn, "ticket_gate") and conn.execute(
                        "SELECT 1 FROM ticket_gate WHERE ticket_id = ? "
                        "AND outcome = 'APPROVED' LIMIT 1",
                        (ticket_id,)).fetchone():
                    return "OPEN"
                return "REVIEW"
    return "OPEN"


def status_dimensions(conn, ticket_id, *, now=None):
    """The three separate status dimensions for one ticket."""
    if not _has_table(conn, "ticket"):
        raise SystemExit("error: table ticket missing — run migrate first")
    trow = conn.execute("SELECT * FROM ticket WHERE id = ?",
                        (ticket_id,)).fetchone()
    if trow is None:
        raise SystemExit(f"error: unknown ticket {ticket_id!r} (add-ticket first)")
    latest_gate = None
    if _has_table(conn, "ticket_gate"):
        grow = conn.execute(
            "SELECT * FROM ticket_gate WHERE ticket_id = ? "
            "ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
        if grow:
            latest_gate = {"gate": grow["gate"],
                           "outcome": grow["outcome"],
                           "inspector": grow["inspector"], "at": grow["at"]}
    return {
        "ticket": ticket_id,
        "stored_status": trow["status"] if "status" in trow.keys() else None,
        "derived_status": derived_status(conn, ticket_id, now=now),
        "named_gate": (trow["gate"] if "gate" in trow.keys()
                       and trow["gate"] else "NONE"),
        "latest_gate": latest_gate,
        "latest_gate_outcome": latest_gate["outcome"] if latest_gate else None,
    }


_PROFILE_SAFE_CONFIG_KEYS = (
    "version", "project_name", "home", "db", "data_dir", "shared_dir",
    "jobs_dir", "backup_dir", "archive_dir", "default_holder",
    "lease_ttl_seconds", "heartbeat_threshold_minutes",
    "age_threshold_hours", "dashboard_out", "dashboard_port",
    "dashboard_host", "gate", "gatekeeper_name", "timezone", "python_min")


def _secret_config_keys(config):
    """Names only of config keys that look secret-bearing — values are
    never printed, stored, or included in the profile."""
    return sorted(key for key in config
                  if any(marker in str(key).lower() for marker in
                         ("secret", "token", "password", "passwd",
                          "api_key", "apikey", "credential")))


def _load_hygiene_rules():
    """Hygiene bullets from kranial/hygiene.md (Step 2-C); [] if absent."""
    import pathlib as _pl
    _p = _pl.Path(__file__).with_name("hygiene.md")
    if not _p.is_file():
        return []
    return [ln[2:].strip() for ln in _p.read_text(encoding="utf-8").splitlines() if ln.startswith("- ")]


HYGIENE_RULES = _load_hygiene_rules()


def build_profile(conn, *, config=None, db_path=None, now=None):
    """Read-only profile aggregation: config, agent_profile,
    gatekeeper_profile, and version, plus hygiene / signing / no-secret
    references and the three status dimensions. Writes nothing."""
    config = config or {}
    agents = []
    if _has_table(conn, "agent_profile"):
        agents = [dict(r) for r in conn.execute(
            "SELECT * FROM agent_profile ORDER BY seat_id")]
    db_gatekeeper = _gatekeeper_from_db(conn)
    env_gatekeeper = (os.environ.get("KRANIAL_GATEKEEPER") or "").strip()
    config_gatekeeper = (config.get("gatekeeper_name") or "").strip()
    if env_gatekeeper:
        gatekeeper_name, gatekeeper_source = env_gatekeeper, "env"
    elif db_gatekeeper:
        gatekeeper_name, gatekeeper_source = db_gatekeeper, "db"
    elif config_gatekeeper:
        gatekeeper_name, gatekeeper_source = config_gatekeeper, "config"
    else:
        gatekeeper_name, gatekeeper_source = DEFAULT_GATEKEEPER, "default"
    dimensions = []
    if _has_table(conn, "ticket"):
        for row in conn.execute("SELECT id FROM ticket ORDER BY id"):
            dimensions.append(status_dimensions(conn, row["id"], now=now))
    secret_keys = _secret_config_keys(config)
    return {
        "version": _package_version(),
        "db": str(db_path) if db_path is not None else None,
        "schema_version": user_version(conn),
        "config": {key: config[key] for key in _PROFILE_SAFE_CONFIG_KEYS
                   if key in config},
        "secret_keys_present": secret_keys,
        "agents": agents,
        "agent_count": len(agents),
        "gatekeeper": {"name": gatekeeper_name,
                       "source": gatekeeper_source,
                       "db_name": db_gatekeeper,
                       "config_name": config_gatekeeper or None},
        "hygiene": {"read_only": True, "writes_nothing": True,
                    "no_secret_values": True,
                    "secret_keys_present": secret_keys,
                    "rules": HYGIENE_RULES,
                    "note": "profile show opens the DB read-only and "
                            "prints no environment variable or secret value; "
                            "presence is reported by key name only."},
        "signing": {"mode": "reference-only", "key": None,
                    "evidence_hash": "sha256",
                    "note": "Reference only: no signing key is stored in "
                            "the DB or config. Evidence identity is the "
                            "SHA-256 of the file bytes, computed by the CLI."},
        "no_secret": {"reference": "No secret values are printed or stored "
                                   "in the profile: environment variables "
                                   "and secret-bearing config keys are "
                                   "reported by presence/length only, "
                                   "values redacted.",
                      "secret_keys_present": secret_keys},
        "status_definition": (
            "CLAIMED when an unexpired active lease exists regardless of "
            "stage; REVIEW when no active lease and the latest checkpoint "
            "stage is done or handover and no APPROVED gate row exists; "
            "otherwise OPEN."),
        "status_dimensions_by_ticket": dimensions,
    }


def cmd_profile_show(args):
    db = _resolve_db(args)
    if not db.exists():
        raise SystemExit(f"error: db missing: {db} — run migrate first")
    config = _config_for_args(args)
    conn = _ro_conn(db)
    try:
        profile = build_profile(conn, config=config, db_path=db)
    finally:
        conn.close()
    if getattr(args, "ticket", None):
        dims = next((d for d in profile["status_dimensions_by_ticket"]
                     if d["ticket"] == args.ticket), None)
        if dims is None:
            raise SystemExit(
                f"error: unknown ticket {args.ticket!r} (add-ticket first)")
        profile = {**profile, "status_dimensions": dims}
    if getattr(args, "json", False):
        print(json.dumps(profile, ensure_ascii=False, indent=2,
                         sort_keys=True))
        return
    print(f"version: {profile['version']}  db: {profile['db']}  "
          f"schema: {profile['schema_version']}")
    print(f"gatekeeper: {profile['gatekeeper']['name']} "
          f"(source: {profile['gatekeeper']['source']}; "
          f"db: {profile['gatekeeper']['db_name']})")
    print(f"agents ({profile['agent_count']}): "
          + ", ".join(a['seat_id'] for a in profile['agents']))
    print(f"hygiene: read-only, writes nothing, no secret values "
          f"(secret keys present: "
          f"{', '.join(profile['secret_keys_present']) or 'none'})")
    print("hygiene rules (authoritative; Kranial hygiene, commit and "
          "publish rules):")
    for rule in profile["hygiene"]["rules"]:
        print(f"  - {rule}")
    print("signing: reference-only (no signing key stored; evidence "
          "identity is SHA-256 of file bytes)")
    print(f"no-secret: {profile['no_secret']['reference']}")
    print(f"status definition: {profile['status_definition']}")
    rows = ([profile["status_dimensions"]] if "status_dimensions" in profile
            else profile["status_dimensions_by_ticket"])
    for d in rows:
        print(f"ticket {d['ticket']}: stored_status: {d['stored_status']}  "
              f"derived_status: {d['derived_status']}  "
              f"named_gate: {d['named_gate']}  "
              f"latest_gate_outcome: {d['latest_gate_outcome'] or 'none'}")


TICKET_NEW_MAX_CHARS = 800


def cmd_ticket_new(args):
    """Reference-only ticket skeleton: parent id, kind, deliverable path
    and acceptance command. Emits text only — no DB write, and no
    instructions are accepted or re-quoted."""
    if args.kind not in STRUCTURE_KINDS:
        raise SystemExit(f"error: --kind {args.kind!r} — expected one of "
                         f"{', '.join(STRUCTURE_KINDS)}")
    for name in ("ticket", "parent_id", "deliverable", "acceptance"):
        value = getattr(args, name, None)
        if not value or not str(value).strip():
            raise SystemExit(f"error: --{name.replace('_', '-')} must be "
                             "non-empty")
    lines = [
        f"[{args.ticket}] [Assignee: {args.assignee or '<assignee>'}]",
        "- Attempt: v1",
        f"- Parent: {args.parent_id}",
        f"- Kind: {args.kind}",
        f"- Deliverable: {args.deliverable}",
        f"- Acceptance Check: {args.acceptance}",
        f"- Instructions: reference only — see parent ticket "
        f"{args.parent_id}; no instructions re-quoted.",
    ]
    skeleton = "\n".join(lines)
    if len(skeleton) > TICKET_NEW_MAX_CHARS:
        raise SystemExit(
            f"error: ticket new skeleton is {len(skeleton)} chars "
            f"(> {TICKET_NEW_MAX_CHARS}) — shorten the deliverable path "
            "or acceptance command")
    print(skeleton)


def cmd_migrate(args):
    applied = migrate(_resolve_db(args))
    print(f"migrated: {applied}" if applied else "already up to date")



def cmd_status(args):
    db = _resolve_db(args)
    if not db.exists():
        print(f"db: {db} (missing — run migrate)")
        return
    with db_conn(db) as conn:
        print(f"db: {db}")
        print(f"user_version: {user_version(conn)}")
        for table in ("ticket", "lease", "checkpoint", "evidence", "ticket_gate",
                      "agent_profile", "stack_snapshot", "gatekeeper_profile"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone():
                print(f"  {table}: {conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]} rows")



def _bound_instructions(text, limit=ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS,
                        offset=0):
    """Bounded, paged view of stored original instructions. Returns the
    full verbatim text only when it fits the limit; otherwise a slice with
    hash/char counts and a next_offset for the following page."""
    text = text or ""
    limit = max(1, int(limit))
    offset = max(0, int(offset))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    excerpt = text[offset:offset + limit]
    nxt = offset + len(excerpt) if offset + len(excerpt) < len(text) else None
    return {"present": bool(text), "sha256": digest, "chars": len(text),
            "surfaced": True, "truncated": bool(text) and len(text) > limit,
            "offset": offset, "limit": limit, "next_offset": nxt,
            "excerpt": excerpt}



def _instructions_conflict(stored_text, stored_hash, state):
    """Conflict = latest checkpoint disagrees with the stored original
    instructions. Recognised checkpoint markers: a stored hash under
    original_instructions_sha256 / instructions_sha256, or verbatim text
    under original_instructions / instructions. Returns (bool, detail)."""
    if not isinstance(state, dict) or not stored_text:
        return False, ""
    for key in ("original_instructions_sha256", "instructions_sha256"):
        value = state.get(key)
        if value and stored_hash and str(value).lower() != stored_hash.lower():
            return True, (f"checkpoint {key}={value} != stored "
                          f"original_instructions_sha256={stored_hash}")
    for key in ("original_instructions", "instructions"):
        value = state.get(key)
        if isinstance(value, str) and value and value != stored_text:
            return True, (f"checkpoint {key} differs from stored "
                          "original instructions (verbatim)")
    return False, ""



# Schema v12 structure fields (CLI flags only; --ticket-json stays
# flat-string-only, so these never come from JSON).
STRUCTURE_KINDS = ("task", "parent", "instance", "qa", "publish", "standing")


def _structure_values(args):
    """Validated v12 add-ticket fields, explicit flags only.

    Returns {column: value} for flags given (None = not given, so a
    re-register keeps the existing value). depends_on must be a JSON
    array of non-empty ticket id strings; stored canonically as JSON.
    Validation raises before any write."""
    values = {}
    if getattr(args, "parent_id", None) is not None:
        values["parent_id"] = args.parent_id
    if getattr(args, "kind", None) is not None:
        if args.kind not in STRUCTURE_KINDS:
            raise SystemExit(f"error: --kind {args.kind!r} — expected one of "
                             f"{', '.join(STRUCTURE_KINDS)}")
        values["kind"] = args.kind
    if getattr(args, "depends_on", None) is not None:
        try:
            parsed = json.loads(args.depends_on)
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"error: --depends-on: invalid JSON array: {exc} "
                             "(expected e.g. '[\"T-A\"]')")
        if not isinstance(parsed, list) or any(
                not isinstance(item, str) or not item.strip() for item in parsed):
            raise SystemExit("error: --depends-on: expected a JSON array of "
                             "non-empty ticket id strings")
        if len(set(parsed)) != len(parsed):
            raise SystemExit("error: --depends-on: duplicate ticket ids")
        values["depends_on"] = json.dumps(parsed)
    if getattr(args, "deliverable", None) is not None:
        values["deliverable"] = args.deliverable
    if getattr(args, "auto_close", None) is not None:
        if isinstance(args.auto_close, bool) or args.auto_close not in (0, 1):
            raise SystemExit(f"error: --auto-close {args.auto_close!r} — "
                             "expected 0 or 1")
        values["auto_close"] = args.auto_close
    if getattr(args, "supersedes", None) is not None:
        values["supersedes"] = args.supersedes
    if getattr(args, "schedule_routine_id", None) is not None:
        values["schedule_routine_id"] = args.schedule_routine_id
    return values


# ---------------------------------------------------------------- structure 1B
# Claim / close / children / rollup enforcement over the v12 storage only
# (0012_structure.sql, 1A): no schema change, no add-ticket surface change.
# A child is a direct parent_id link; "derived done" means a terminal
# status (PASS/FAIL/BLOCKED) whose latest checkpoint stage is "done"
# (or the child has no checkpoint at all).

def _parse_depends_on(raw, ticket_id):
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"error: {ticket_id}: depends_on is not valid JSON: {exc}")
    if not isinstance(parsed, list) or any(
            not isinstance(item, str) or not item.strip() for item in parsed):
        raise SystemExit(f"error: {ticket_id}: depends_on must be a JSON array "
                         "of non-empty ticket id strings")
    return parsed


def _dependency_graph(conn, override_ticket=None, override_deps=None):
    """Adjacency {ticket_id: [depends_on, ...]}.

    ticket_dependency is the source of truth when present (v13);
    pre-v13 DBs fall back to the depends_on JSON, tolerantly (invalid
    JSON / non-array / non-string entries contribute no edges)."""
    graph = {}
    if _has_table(conn, "ticket_dependency"):
        for r in conn.execute(
                "SELECT ticket_id, depends_on FROM ticket_dependency "
                "ORDER BY ticket_id, depends_on"):
            graph.setdefault(r["ticket_id"], []).append(r["depends_on"])
    elif _has_column(conn, "ticket", "depends_on"):
        for r in conn.execute("SELECT id, depends_on FROM ticket"):
            try:
                parsed = json.loads(r["depends_on"] or "[]")
            except (TypeError, ValueError):
                parsed = []
            if isinstance(parsed, list) and all(
                    isinstance(x, str) and x.strip() for x in parsed):
                graph[r["id"]] = list(parsed)
    if override_ticket is not None:
        graph[override_ticket] = list(override_deps or [])
    return graph


def _find_dependency_cycle(graph, start):
    """DFS cycle reachable from start; returns the cycle path or None."""
    stack, on_stack, visited = [], set(), set()

    def visit(node):
        if node in on_stack:
            return stack[stack.index(node):] + [node]
        if node in visited:
            return None
        visited.add(node)
        stack.append(node)
        on_stack.add(node)
        for dep in graph.get(node, []):
            found = visit(dep)
            if found:
                return found
        stack.pop()
        on_stack.discard(node)
        return None

    return visit(start)


def _validate_dependency_edges(conn, ticket_id, deps):
    """Reject self-dependency, unknown ids, and cycles (DFS over the
    table with this ticket's prospective edges). Raises before writes."""
    if ticket_id in deps:
        raise SystemExit(
            f"error: --depends-on cycle: {ticket_id} depends on itself")
    for dep in deps:
        if not conn.execute("SELECT 1 FROM ticket WHERE id = ?",
                            (dep,)).fetchone():
            raise SystemExit(
                f"error: --depends-on {dep!r} is not an existing ticket "
                f"(add-ticket it first)")
    graph = _dependency_graph(conn, override_ticket=ticket_id,
                              override_deps=deps)
    cycle = _find_dependency_cycle(graph, ticket_id)
    if cycle:
        raise SystemExit(
            f"error: --depends-on cycle: {' -> '.join(cycle)}")


def _sync_ticket_dependencies(conn, ticket_id, deps):
    """Replace ticket_dependency rows for one ticket to match deps."""
    if not _has_table(conn, "ticket_dependency"):
        return
    conn.execute("DELETE FROM ticket_dependency WHERE ticket_id = ?",
                 (ticket_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO ticket_dependency (ticket_id, depends_on)"
        " VALUES (?, ?)", [(ticket_id, d) for d in deps])


def _unmet_dependencies(conn, ticket_id):
    """[(dep_id, status-or-None)] for every dependency not PASS.

    Source of truth is ticket_dependency (v13); PASS is the stored
    status only — a latest gate APPROVED alone is not PASS. Unknown
    ids (no ticket row) are unmet."""
    if _has_table(conn, "ticket_dependency"):
        deps = [r[0] for r in conn.execute(
            "SELECT depends_on FROM ticket_dependency "
            "WHERE ticket_id = ? ORDER BY depends_on", (ticket_id,))]
    elif _has_column(conn, "ticket", "depends_on"):
        row = conn.execute("SELECT depends_on FROM ticket WHERE id = ?",
                           (ticket_id,)).fetchone()
        if not row:
            return []
        try:
            deps = _parse_depends_on(row["depends_on"], ticket_id)
        except SystemExit:
            return []
    else:
        return []
    unmet = []
    for dep in deps:
        dep_row = conn.execute("SELECT status FROM ticket WHERE id = ?",
                               (dep,)).fetchone()
        if not dep_row or dep_row["status"] != "PASS":
            unmet.append((dep, dep_row["status"] if dep_row else None))
    return unmet


def _resolve_inspector_id(conn, inspector):
    """Seat_id for an inspector string, via agent_profile seat_id or
    display_name; None when unmapped."""
    if not _has_table(conn, "agent_profile"):
        return None
    for clause in ("seat_id = ?", "display_name = ?",
                   "seat_id = ? COLLATE NOCASE",
                   "display_name = ? COLLATE NOCASE"):
        row = conn.execute(
            f"SELECT seat_id FROM agent_profile WHERE {clause} LIMIT 1",
            (inspector,)).fetchone()
        if row:
            return row["seat_id"]
    return None


def _latest_checkpoint_state(conn, ticket_id):
    if not _has_table(conn, "checkpoint"):
        return None
    row = conn.execute(
        "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
        "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
    if not row:
        return None
    try:
        state = json.loads(row["state_json"])
    except (ValueError, TypeError):
        return None
    return state if isinstance(state, dict) else None


def _inspector_id_nullable(conn):
    for r in conn.execute("PRAGMA table_info(ticket_gate)"):
        if r[1] == "inspector_id":
            return not r[3]
    return False


def _direct_children(conn, parent_id):
    if not _has_column(conn, "ticket", "parent_id"):
        return []
    return conn.execute(
        "SELECT * FROM ticket WHERE parent_id = ? ORDER BY id",
        (parent_id,)).fetchall()


def _latest_checkpoint_stage(conn, ticket_id):
    if not _has_table(conn, "checkpoint"):
        return None
    row = conn.execute(
        "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
        "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
    if not row:
        return None
    try:
        state = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    return state.get("stage") if isinstance(state, dict) else None


def _latest_evidence_by_path(conn, ticket_id):
    """(all evidence rows id-ASC, {path: latest row}) — latest is the
    highest evidence.id for (ticket_id, path); earlier rows supersede."""
    rows = conn.execute(
        "SELECT * FROM evidence WHERE ticket_id = ? ORDER BY id ASC",
        (ticket_id,)).fetchall() if _has_table(conn, "evidence") else []
    latest = {}
    for row in rows:
        latest[row["path"]] = row
    return rows, latest


def _evidence_rehash_failure(conn, ticket_id):
    """First latest-per-path evidence re-hash failure as (row, reason),
    or None when every latest row re-hashes. Superseded rows are never
    checked, and a failing latest row never falls back to them.
    Read-only: writes nothing."""
    _, latest = _latest_evidence_by_path(conn, ticket_id)
    for row in sorted(latest.values(), key=lambda r: r["id"]):
        path = Path(row["path"])
        if not path.is_file():
            return row, f"{row['path']}: missing file"
        if row["sha256"] is None:
            return row, f"{row['path']}: no recorded sha256"
        try:
            actual_bytes, actual_sha = path.stat().st_size, _sha256_file(path)
        except OSError as exc:
            return row, f"{row['path']}: {exc}"
        if actual_sha.lower() != str(row["sha256"]).lower():
            return row, (f"{row['path']}: sha256 mismatch "
                         f"(recorded {row['sha256']}, computed {actual_sha})")
        if row["bytes"] is not None and actual_bytes != row["bytes"]:
            return row, (f"{row['path']}: bytes mismatch "
                         f"(recorded {row['bytes']}, computed {actual_bytes})")
    return None


def _ticket_auto_close(conn, ticket_id):
    if not _has_column(conn, "ticket", "auto_close"):
        return False
    row = conn.execute("SELECT auto_close FROM ticket WHERE id = ?",
                       (ticket_id,)).fetchone()
    return bool(row and row["auto_close"] == 1)


def _child_blocker_reason(conn, row):
    """Why a child blocks its parent's close, or None when it does not."""
    if row["status"] in ("OPEN", "HOLD"):
        return row["status"]
    stage = _latest_checkpoint_stage(conn, row["id"])
    if stage is not None and stage != "done":
        return "derived-not-done"
    return None


def _parent_close_blockers(conn, parent_id):
    out = []
    for child in _direct_children(conn, parent_id):
        reason = _child_blocker_reason(conn, child)
        if reason:
            out.append({"id": child["id"], "status": child["status"],
                        "reason": reason})
    return out


def _is_prior_failure(conn, ticket_id):
    row = conn.execute("SELECT status FROM ticket WHERE id = ?",
                       (ticket_id,)).fetchone()
    if not row:
        return False
    if row["status"] in ("FAIL", "BLOCKED"):
        return True
    gate = conn.execute(
        "SELECT outcome FROM ticket_gate WHERE ticket_id = ? "
        "ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()
    return bool(gate and gate["outcome"] in ("REJECTED", "FAIL", "BLOCKED"))


def _validate_supersedes(conn, supersedes):
    """A supersedes link must name an existing prior failure."""
    if not supersedes:
        return
    if not conn.execute("SELECT 1 FROM ticket WHERE id = ?",
                        (supersedes,)).fetchone():
        raise SystemExit(f"error: --supersedes {supersedes!r} is not an "
                         "existing ticket (add-ticket it first)")
    if not _is_prior_failure(conn, supersedes):
        raise SystemExit(
            f"error: --supersedes {supersedes!r} is not a prior failure "
            "(status must be FAIL/BLOCKED or latest gate REJECTED/FAIL/BLOCKED)")


def _child_summary(conn, row):
    summary = {"id": row["id"], "assignee": row["assignee"],
               "attempt": row["attempt"], "status": row["status"],
               "closed_date": row["closed_date"]}
    if _has_column(conn, "ticket", "parent_id"):
        summary["parent_id"] = row["parent_id"]
    if _has_column(conn, "ticket", "kind"):
        summary["kind"] = row["kind"]
    if _has_column(conn, "ticket", "supersedes"):
        summary["supersedes"] = row["supersedes"]
    if _has_column(conn, "ticket", "depends_on"):
        try:
            summary["depends_on"] = json.loads(row["depends_on"] or "[]")
        except ValueError:
            summary["depends_on"] = row["depends_on"]
    stage = _latest_checkpoint_stage(conn, row["id"])
    summary["latest_checkpoint_stage"] = stage
    summary["derived_done"] = row["status"] in ("PASS", "FAIL", "BLOCKED") \
        and (stage is None or stage == "done")
    summary["blocker"] = _child_blocker_reason(conn, row)
    if _has_table(conn, "lease"):
        lease = _active_lease(conn, row["id"])
        summary["active_lease"] = ({"holder": lease["holder"],
                                    "fence": _lease_fence(lease)}
                                   if lease else None)
    return summary


def seat_check_report(seat_name, home=None, root=None):
    """Check/report only (never rewrites). Returns 'seat file current (<hash>)'
    or 'seat file changed: desired <h> vs current <h> — re-read if mid-session'.
    Stubbed for live: no composition at a live home yet (Step 2-C scratch only)."""
    try:
        from pathlib import Path as _P
        from .render import load_composition as _lc, diff_seat as _diff, render_seat as _rs
        home = _P(home or os.environ.get("KRANIAL_HOME", "."))
        root = _P(root or home.parent.parent)
        comp = _lc(home / "composition.toml")
        target = _P(os.environ.get("KRANIAL_AGENTS_PATH", home / "AGENTS.md"))
        code = _diff(comp, seat_name, home, target, root)
        if code == 0:
            return f"seat file current for {seat_name}"
        if code == 1:
            return f"seat file changed for {seat_name} — re-read if mid-session"
        return f"seat render check failed for {seat_name}"
    except Exception as exc:  # check/report must never break the tool call
        return f"seat render check skipped ({exc})"


def seat_apply_pre_claim(seat_name, target_path, home=None, root=None, db_path=None):
    """Apply at pre-claim only (setup/session start/manual). Returns apply code."""
    from pathlib import Path as _P
    from .render import load_composition as _lc, apply_seat as _apply
    home = _P(home or os.environ.get("KRANIAL_HOME", "."))
    root = _P(root or home.parent.parent)
    comp = _lc(home / "composition.toml")
    return _apply(comp, seat_name, home, _P(target_path),
                  root / "kranial" / "checks.toml", home / "backups",
                  packaged_dir=root, db_path=db_path)


def cmd_add_ticket(args):
    # Single row per ticket id (design §2.1): re-registration updates the
    # attempt progression in place — never a second row, never a duplicate
    # error. created_date/assignee of the first registration stand; an
    # explicit --attempt advances the row, an explicit --status updates it.
    # --ticket-json supplies the same flat fields as JSON (explicit flags
    # win); nested/malformed shape, unknown keys, and invented
    # hash/evidence fields are rejected before any write.
    json_data = None
    if getattr(args, "ticket_json", None):
        try:
            json_data = json.loads(
                Path(args.ticket_json).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"error: --ticket-json: cannot read/parse "
                             f"{args.ticket_json}: {exc} (expected a flat "
                             f"JSON object with string fields "
                             f"{list(STRUCTURED_TICKET_KEYS)})")
        checked = validate_structured_ticket(json_data)
        if not checked["ok"]:
            raise SystemExit("error: --ticket-json: " + "; ".join(checked["errors"]))
    if json_data:
        args.ticket = getattr(args, "ticket", None) or json_data.get("ticket")
        args.assignee = getattr(args, "assignee", None) or json_data.get("assignee")
        args.attempt = getattr(args, "attempt", None) or json_data.get("attempt")
        args.status = getattr(args, "status", None) or json_data.get("status")
        args.created_date = getattr(args, "created_date", None) or json_data.get("created_date")
    if not getattr(args, "ticket", None) or not getattr(args, "assignee", None):
        raise SystemExit("error: add-ticket needs --ticket and --assignee "
                         "(or --ticket-json with string fields 'ticket' "
                         "and 'assignee')")
    instructions = getattr(args, "instructions", None)
    if json_data and instructions is None:
        instructions = json_data.get("instructions")
    if getattr(args, "instructions_file", None):
        instructions = Path(args.instructions_file).read_text(encoding="utf-8")
    if instructions is not None:
        instructions_hash = hashlib.sha256(
            instructions.encode("utf-8")).hexdigest()
    else:
        instructions_hash = None
    structure = _structure_values(args)
    _deps = None
    if "depends_on" in structure:
        try:
            _deps = json.loads(structure["depends_on"])
        except (TypeError, ValueError):
            _deps = None
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "ticket")
        if _deps is not None and _has_column(conn, "ticket", "depends_on"):
            _validate_dependency_edges(conn, args.ticket, _deps)
        known = _registered_seat_ids(conn)
        if (not conn.execute("SELECT 1 FROM ticket WHERE id = ?",
                             (args.ticket,)).fetchone()
                and known and args.assignee not in known):
            raise SystemExit(f"error: assignee {args.assignee!r} is not a "
                             f"registered seat (known seats: "
                             f"{', '.join(sorted(known))}); expected a "
                             f"seat_id from `agent list` / `agent add`")
        if conn.execute("SELECT 1 FROM ticket WHERE id = ?", (args.ticket,)).fetchone():
            sets, params = [], []
            if args.attempt is not None:
                sets.append("attempt = ?"); params.append(args.attempt)
            if args.status is not None:
                sets.append("status = ?"); params.append(args.status)
            if instructions is not None:
                sets.append("original_instructions = ?"); params.append(instructions)
                sets.append("original_instructions_sha256 = ?")
                params.append(instructions_hash)
            # v12 structure: explicit flags only; pre-v12 DBs have no
            # such columns, so write none and error on none.
            for column, value in structure.items():
                if _has_column(conn, "ticket", column):
                    sets.append(f"{column} = ?"); params.append(value)
            if sets:
                conn.execute(f"UPDATE ticket SET {', '.join(sets)} WHERE id = ?",
                             (*params, args.ticket))
                if _deps is not None:
                    _sync_ticket_dependencies(conn, args.ticket, _deps)
                conn.commit()
                print(f"updated ticket {args.ticket} (single row): "
                      f"""{', '.join(f'{s.split(" = ")[0]}={v}' for s, v in zip(sets, params))}""")
            else:
                print(f"ticket {args.ticket} already exists (single row, unchanged)")
            return
        columns = ["id", "created_date", "assignee", "attempt", "status"]
        values = [args.ticket,
                  args.created_date or today_in(configured_timezone(args)),
                  args.assignee, args.attempt or "v1", args.status or "OPEN"]
        if instructions is not None:
            columns += ["original_instructions", "original_instructions_sha256"]
            values += [instructions, instructions_hash]
        # v12 structure: guarded so a pre-v12 DB writes no new columns.
        for column, value in structure.items():
            if _has_column(conn, "ticket", column):
                columns.append(column); values.append(value)
        conn.execute(
            f"INSERT INTO ticket ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})", values)
        if _deps is not None:
            _sync_ticket_dependencies(conn, args.ticket, _deps)
        conn.commit()
    print(f"added ticket {args.ticket} for {args.assignee}")



def cmd_claim(args):
    at = parse_at(args.at, tz=configured_timezone(args)) if args.at else now_utc_dt()
    holder = args.holder or resolve_setting(
        "default_holder", env_name="KRANIAL_DEFAULT_HOLDER",
        config=_config_for_args(args), default=_default_holder())
    ttl = resolve_setting("lease_ttl_seconds", explicit=args.ttl_seconds,
                          env_name="KRANIAL_LEASE_TTL_SECONDS",
                          config=_config_for_args(args), default=900, cast=int)
    expires = _fmt_iso(at + timedelta(seconds=ttl))
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass  # already inside a transaction
        cycle = _find_dependency_cycle(_dependency_graph(conn), args.ticket)
        if cycle:
            conn.rollback()
            raise SystemExit(
                f"error: {args.ticket} dependency cycle: "
                + " -> ".join(cycle))
        unmet = _unmet_dependencies(conn, args.ticket)
        if unmet:
            conn.rollback()
            raise SystemExit(
                f"error: {args.ticket} blocked by depends_on not PASS: "
                + ", ".join(f"{dep}={status or 'missing'}" for dep, status in unmet))
        cur = _active_lease(conn, args.ticket)
        if cur and datetime.fromisoformat(cur["expires_at"]) > at and cur["holder"] != holder:
            conn.rollback()
            raise SystemExit(
                f"error: {args.ticket} leased by {cur['holder']} until {cur['expires_at']}")
        if cur:
            conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                         (_fmt_iso(at), cur["id"]))
        # Fencing (v10): every claim — first, handover, expiry reclaim,
        # or same-holder re-claim — increments the per-ticket high-water
        # and issues it as this lease's fence. Never reset on release.
        fence = 0
        if _has_column(conn, "ticket", "fence_high_water") and _has_column(conn, "lease", "fence"):
            conn.execute(
                "UPDATE ticket SET fence_high_water = fence_high_water + 1 WHERE id = ?",
                (args.ticket,))
            fence = conn.execute(
                "SELECT fence_high_water FROM ticket WHERE id = ?",
                (args.ticket,)).fetchone()[0]
        if fence:
            conn.execute(
                "INSERT INTO lease (ticket_id, holder, acquired_at, heartbeat_at, expires_at, fence)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (args.ticket, holder, _fmt_iso(at), _fmt_iso(at), expires, fence))
        else:
            conn.execute(
                "INSERT INTO lease (ticket_id, holder, acquired_at, heartbeat_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (args.ticket, holder, _fmt_iso(at), _fmt_iso(at), expires))
        conn.commit()
    print(f"claimed {args.ticket} for {holder} fence={fence} until {expires}")



def cmd_heartbeat(args):
    at = parse_at(args.at, tz=configured_timezone(args)) if args.at else now_utc_dt()
    args.holder = args.holder or resolve_setting(
        "default_holder", env_name="KRANIAL_DEFAULT_HOLDER",
        config=_config_for_args(args), default=_default_holder())
    args.ttl_seconds = resolve_setting(
        "lease_ttl_seconds", explicit=args.ttl_seconds,
        env_name="KRANIAL_LEASE_TTL_SECONDS", config=_config_for_args(args),
        default=900, cast=int)
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        cur = _active_lease(conn, args.ticket)
        if not cur or cur["holder"] != args.holder:
            raise SystemExit(f"error: {args.ticket} not leased by {args.holder}")
        if datetime.fromisoformat(cur["expires_at"]) <= at:
            raise SystemExit(f"error: lease for {args.ticket} expired at {cur['expires_at']}")
        if getattr(args, "fence", None) is not None and _has_column(conn, "lease", "fence") \
                and args.fence != _lease_fence(cur):
            raise SystemExit(
                f"error: --fence {args.fence} != active fence {_lease_fence(cur)} "
                f"for {args.ticket} (held by {cur['holder']} until "
                f"{cur['expires_at']}) — stale heartbeat rejected, "
                "reclaim before writing again")
        expires = _fmt_iso(at + timedelta(seconds=args.ttl_seconds))
        conn.execute("UPDATE lease SET heartbeat_at = ?, expires_at = ? WHERE id = ?",
                     (_fmt_iso(at), expires, cur["id"]))
        conn.commit()
    print(f"heartbeat {args.ticket} for {args.holder} until {expires}")



def _write_checkpoint(conn, ticket_id, holder, parsed, seq=None, fence=0):
    """Insert one canonical, hashed checkpoint row; returns (seq, digest).
    seq defaults to next = MAX(seq)+1 computed under BEGIN IMMEDIATE so
    concurrent writers cannot pick the same seq; an explicit seq that is
    already taken is a clear conflict error, not a silent overwrite."""
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if seq is None:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            pass  # already inside a transaction (e.g. close)
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM checkpoint WHERE ticket_id = ?",
            (ticket_id,)).fetchone()[0]
    else:
        if seq < 1:
            raise SystemExit(f"error: --seq must be >= 1, got {seq}")
        if conn.execute(
                "SELECT 1 FROM checkpoint WHERE ticket_id = ? AND seq = ?",
                (ticket_id, seq)).fetchone():
            raise SystemExit(
                f"error: seq {seq} already exists for {ticket_id} — "
                "omit --seq for the next seq, or pick a free one")
    if _has_column(conn, "checkpoint", "fence"):
        conn.execute(
            "INSERT INTO checkpoint (ticket_id, holder, seq, state_json, state_sha256,"
            " created_at, fence) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, holder, seq, canonical, digest, now_sgt(), fence))
    else:
        conn.execute(
            "INSERT INTO checkpoint (ticket_id, holder, seq, state_json, state_sha256,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (ticket_id, holder, seq, canonical, digest, now_sgt()))
    return seq, digest



def cmd_release(args):
    args.holder = _resolve_holder(args)
    at = parse_at(args.at, tz=configured_timezone(args)) if args.at else now_utc_dt()
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        cur = _active_lease(conn, args.ticket)
        if not cur or cur["holder"] != args.holder:
            raise SystemExit(f"error: {args.ticket} not leased by {args.holder}")
        conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                     (_fmt_iso(at), cur["id"]))
        conn.commit()
    print(f"released {args.ticket} by {args.holder} at {_fmt_iso(at)}")



def cmd_close(args):
    """Atomic close (design §2.6): final 'done' checkpoint + ticket status/
    gate/closed_date update + lease release, in one transaction.
    Guards: holder must hold an unexpired lease, a checkpoint must already
    exist, and at least one gate row must be recorded."""
    args.holder = _resolve_holder(args)
    at = parse_at(args.at, tz=configured_timezone(args)) if args.at else now_utc_dt()
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        _require_table(conn, "checkpoint")
        cur = _active_lease(conn, args.ticket)
        if not cur or cur["holder"] != args.holder:
            raise SystemExit(f"error: {args.ticket} not leased by {args.holder}")
        if datetime.fromisoformat(cur["expires_at"]) <= at:
            raise SystemExit(f"error: lease for {args.ticket} expired at {cur['expires_at']}")
        # Fence validated before any write; the lease release below is
        # part of this same transaction (auto-release on close).
        fence = _validate_fence(conn, args.ticket, getattr(args, "fence", None),
                                holder=args.holder, check_holder=True, at=at)
        if not conn.execute("SELECT 1 FROM checkpoint WHERE ticket_id = ?",
                            (args.ticket,)).fetchone():
            raise SystemExit(f"error: {args.ticket} has no checkpoint — checkpoint first")
        last_gate = conn.execute(
            "SELECT gate, outcome FROM ticket_gate WHERE ticket_id = ? "
            "ORDER BY id DESC LIMIT 1", (args.ticket,)).fetchone()
        if not last_gate:
            raise SystemExit(f"error: {args.ticket} has no gate row — record a gate first")
        override = bool(getattr(args, "override", False))
        override_verbatim = (getattr(args, "override_verbatim", None) or "").strip()
        if override != bool(override_verbatim):
            raise SystemExit("error: --override and --override-verbatim are required together "
                             "(verbatim text is the audit trail)")
        if args.outcome == "PASS" and last_gate["outcome"] != "APPROVED" \
                and not (override and last_gate["outcome"] in ("REJECTED", "BLOCKED")):
            raise SystemExit(
                f"error: latest gate for {args.ticket} is {last_gate['outcome']} — "
                "close --outcome PASS requires latest gate APPROVED, or "
                "--override with --override-verbatim for REJECTED/BLOCKED only")
        _supplied_state = not (bool(args.state_file) == bool(args.state_json))
        if bool(args.state_file) == bool(args.state_json):
            state = {"stage": "done", "outcome": args.outcome, "holder": args.holder}
        else:
            raw = (Path(args.state_file).read_text(encoding="utf-8")
                   if args.state_file else args.state_json)
            try:
                state = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"error: state is not JSON: {exc}")
        # Stage-done honesty: the checkpoint being closed on must already
        # be done — prior latest checkpoint or a caller-supplied state
        # with stage done. --override bypasses REJECTED/BLOCKED gates
        # only, never this requirement.
        _prior_state = _latest_checkpoint_state(conn, args.ticket)
        if not ((_supplied_state and isinstance(state, dict)
                 and state.get("stage") == "done")
                or isinstance(_prior_state, dict)
                and _prior_state.get("stage") == "done"):
            raise SystemExit(
                f"error: latest checkpoint for {args.ticket} is not stage "
                "done — checkpoint stage done before close (--override "
                "never bypasses the stage-done requirement)")
        # Carry forward durable fields from the latest checkpoint so the
        # final 'done' state does not erase them (acceptance in particular:
        # build_verify reads the latest checkpoint only). Caller-supplied
        # state wins on conflict; close owns stage/outcome. Stale
        # lease_expires_at/fence/next_step are not carried — they describe
        # the pre-close lease. A non-JSON/non-dict prior state merges nothing.
        _prior = conn.execute(
            "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
            "ORDER BY seq DESC LIMIT 1", (args.ticket,)).fetchone()
        if _prior:
            try:
                _prior_state = json.loads(_prior[0])
            except (ValueError, TypeError):
                _prior_state = None
            if isinstance(_prior_state, dict):
                for _key in ("acceptance_check", "acceptance_checks", "policy",
                             "policy_reason", "inputs", "outputs_so_far",
                             "must_remain_unchanged"):
                    if _key in _prior_state and _key not in state:
                        state[_key] = _prior_state[_key]
        # Parent close (1B): blocked while any direct child is OPEN/HOLD
        # or derived-not-done, unless a force-orphan exception is given
        # verbatim (--force-orphan + --force-orphan-verbatim, or both in
        # the closing state) and recorded in this closing checkpoint.
        blockers = _parent_close_blockers(conn, args.ticket)
        _force_orphan = bool(getattr(args, "force_orphan", False)) \
            or state.get("force_orphan") is True
        _force_verbatim = ((getattr(args, "force_orphan_verbatim", None) or "")
                           or (state.get("force_orphan_verbatim") or ""))
        if not isinstance(_force_verbatim, str):
            _force_verbatim = ""
        _force_verbatim = _force_verbatim.strip()
        if blockers and not (_force_orphan and _force_verbatim):
            raise SystemExit(
                f"error: {args.ticket} has unfinished children: "
                + ", ".join(f"{b['id']}={b['reason']}" for b in blockers)
                + " — close children first, or pass --force-orphan with "
                  "--force-orphan-verbatim (recorded in the closing checkpoint)")
        if _force_orphan and _force_verbatim:
            state["force_orphan"] = True
            state["force_orphan_verbatim"] = _force_verbatim
            state["force_orphan_children"] = [b["id"] for b in blockers]
        # auto_close (2C): same latest-per-path rehash guard, before any
        # write — failure leaves checkpoint, status and lease untouched.
        if _ticket_auto_close(conn, args.ticket):
            _bad = _evidence_rehash_failure(conn, args.ticket)
            if _bad:
                raise SystemExit(
                    f"error: auto_close rehash failed for {args.ticket}: "
                    f"evidence:{_bad[0]['id']} {_bad[1]} — close aborted")
        state["stage"] = "done"
        state["outcome"] = args.outcome
        if override:
            state["override"] = True
            state["override_verbatim"] = override_verbatim
        seq, digest = _write_checkpoint(conn, args.ticket, args.holder, state,
                                        fence=fence)
        conn.execute(
            "UPDATE ticket SET status = ?, gate = ?, closed_date = ? WHERE id = ?",
            (args.outcome, last_gate["gate"], fmt_in(at, configured_timezone(args))[:10], args.ticket))
        conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                     (_fmt_iso(at), cur["id"]))
        conn.commit()
    print(f"closed {args.ticket} outcome={args.outcome} gate={last_gate['gate']} "
          f"checkpoint seq={seq} sha256={digest} fence={fence} lease released")



# Checkpoint policy (no schema change): the worker chooses the level at
# preflight, after inspecting the work; it lives in the checkpoint state
# itself (`policy`, or --policy), never in a new column. Absent policy =
# "standard"; uncertain also defaults to "standard". Record the choice
# and its reason (`policy`, `policy_reason`) in the first checkpoint.
#   light    - trivial/short: checkpoint only at end / milestones
#              (`milestone: true` or stage "done"); evidence optional.
#   batch    - large but non-critical, many micro-steps: record several
#              completed micro-steps per checkpoint (state `steps` or
#              --batch-steps); evidence only when worth proving.
#   standard - important/precise/risky/irreversible/handoff-likely:
#              checkpoint each completed step; --evidence-file only when
#              a completed step produced an artifact worth proving.
POLICY_LEVELS = ("light", "batch", "standard")

DEFAULT_POLICY = "standard"



def normalize_policy(value):
    """Return the canonical policy level, or raise ValueError."""
    if not isinstance(value, str) or value.strip().lower() not in POLICY_LEVELS:
        raise ValueError(f"invalid policy {value!r}: expected one of "
                         f"{', '.join(POLICY_LEVELS)}")
    return value.strip().lower()



def validate_policy(value):
    """Public alias for normalize_policy (tests / callers)."""
    return normalize_policy(value)



def validate_batch_steps(steps):
    """Validate completed micro-step records for one atomic checkpoint.

    Every record must be a completed step only (never mid-step): a
    dict with a non-empty string `id` and `status == "done"`.
    Duplicate ids are rejected. Returns a defensive copy, in order."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("batch steps must be a non-empty JSON array of "
                         "completed step records")
    seen = []
    out = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"batch step {i}: expected an object with "
                             f"'id' and 'status', got {type(step).__name__}")
        sid = step.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError(f"batch step {i}: missing non-empty string 'id'")
        if sid in seen:
            raise ValueError(f"batch step {i}: duplicate id {sid!r}")
        if step.get("status") != "done":
            raise ValueError(f"batch step {sid!r}: status must be 'done' "
                             f"(completed steps only, never mid-step), "
                             f"got {step.get('status')!r}")
        seen.append(sid)
        out.append(dict(step))
    return out



def cmd_checkpoint(args):
    args.holder = _resolve_holder(args)
    if bool(args.state_file) == bool(args.state_json):
        raise SystemExit("error: exactly one of --state-file / --state-json is required")
    raw = (Path(args.state_file).read_text(encoding="utf-8")
           if args.state_file else args.state_json)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"error: state is not JSON: {exc}")
    # Worker-chosen policy + batched micro-steps: validate policy and
    # every completed step before opening the DB, so a bad policy or
    # a mid-step record writes nothing. Batch steps merge into the
    # state under `steps` and are hashed with it by _write_checkpoint.
    batch_steps = None
    _batch_src = [getattr(args, "batch_steps_file", None),
                  getattr(args, "batch_steps_json", None)]
    if bool(_batch_src[0]) == bool(_batch_src[1]):
        if _batch_src[0] or _batch_src[1]:
            raise SystemExit("error: exactly one of --batch-steps-file / "
                             "--batch-steps-json is required")
    else:
        try:
            _raw_steps = (Path(_batch_src[0]).read_text(encoding="utf-8")
                          if _batch_src[0] else _batch_src[1])
            batch_steps = validate_batch_steps(json.loads(_raw_steps))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"error: batch steps are not JSON: {exc}")
        except OSError as exc:
            raise SystemExit(f"error: --batch-steps-file: {exc}")
        except ValueError as exc:
            raise SystemExit(f"error: {exc}")
    if not isinstance(parsed, dict) and batch_steps is not None:
        raise SystemExit("error: --batch-steps requires a JSON object "
                         "state (to record `steps` and the next `stage`)")
    steps_in_state = None
    policy = DEFAULT_POLICY
    if isinstance(parsed, dict):
        _cli_policy = getattr(args, "policy", None)
        if "policy" in parsed and _cli_policy is not None:
            try:
                if normalize_policy(parsed["policy"]) != normalize_policy(_cli_policy):
                    raise SystemExit("error: --policy and state 'policy' "
                                     "disagree; use one")
            except ValueError as exc:
                raise SystemExit(f"error: {exc}")
        _raw_policy = _cli_policy if _cli_policy is not None else parsed.get("policy")
        if _raw_policy is not None:
            try:
                policy = normalize_policy(_raw_policy)
            except ValueError as exc:
                raise SystemExit(f"error: {exc}")
            parsed = dict(parsed, policy=policy)
        steps_in_state = batch_steps
        if batch_steps is not None and "steps" in parsed:
            raise SystemExit("error: --batch-steps and state 'steps' both "
                             "given; use one source for completed steps")
        if batch_steps is not None:
            parsed = dict(parsed, steps=batch_steps)
        elif "steps" in parsed:
            try:
                steps_in_state = validate_batch_steps(parsed["steps"])
            except ValueError as exc:
                raise SystemExit(f"error: {exc}")
            parsed = dict(parsed, steps=steps_in_state)
        if policy == "light" and not (parsed.get("milestone") is True
                                       or parsed.get("stage") == "done"
                                       or parsed.get("next_step") == "done"):
            raise SystemExit("error: policy 'light' checkpoints only at "
                             "end/milestones: set \"milestone\": true or "
                             "terminal \"stage\": \"done\" / \"next_step\": "
                             "\"done\"; re-issue the same call plus "
                             "\"milestone\": true, never drop --policy")
        # Every checkpoint (all policies) must name the next gated step:
        # a real `next_step` field wins, legacy `stage` is the fallback.
        _ns = parsed.get("next_step")
        if not (isinstance(_ns, str) and _ns.strip()) and not (isinstance(parsed.get("stage"), str) and parsed.get("stage").strip()):
            raise SystemExit("error: checkpoint requires 'next_step' (preferred) "
                             "or 'stage' naming the next gated step")
        if "policy_reason" in parsed:
            _reason = parsed["policy_reason"]
            if not isinstance(_reason, str) or not _reason.strip():
                raise SystemExit("error: 'policy_reason' must be a "
                                 "non-empty string when given")
            parsed = dict(parsed, policy_reason=_reason.strip())
        if policy == "batch" and not steps_in_state:
            raise SystemExit("error: policy 'batch' requires completed "
                             "steps (state 'steps' or --batch-steps)")
        if (batch_steps is not None or policy != DEFAULT_POLICY) and not (parsed.get("next_step") or parsed.get("stage")):
            # Resume must stay unambiguous: the next step is next_step/stage.
            raise SystemExit("error: policy/batch checkpoint requires "
                             "'next_step' or 'stage' naming the next step (resume next_step)")
    # One-call form: hash every --evidence-file before opening the DB,
    # so a missing file is a clean error with no checkpoint/evidence
    # row written. Hashes are computed from the file bytes only.
    evidence_files = list(getattr(args, "evidence_file", None) or [])
    evidence_kind = getattr(args, "evidence_kind", None) or "report"
    if evidence_files and evidence_kind not in (
            "raw", "extract", "atlas", "qa-capture", "report", "log", "meta"):
        raise SystemExit(f"error: --evidence-kind {evidence_kind!r} not in "
                         "raw, extract, atlas, qa-capture, report, log, meta")
    evidence = []
    for ev_path in evidence_files:
        path = Path(ev_path)
        if not path.is_file():
            raise SystemExit(f"error: evidence path is not a file: {ev_path}")
        evidence.append({"path": ev_path, "bytes": path.stat().st_size,
                         "sha256": _sha256_file(path), "kind": evidence_kind})
    at = now_utc_dt()
    renewed_expires = None
    handover = isinstance(parsed, dict) and parsed.get("handover") is True
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "checkpoint")
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if _has_table(conn, "lease"):
                # Fence boundary (v10, tightened): whenever a lease table
                # exists, always validate. An active fenced lease (>0)
                # requires the matching --fence even on a plain checkpoint;
                # fence 0 is preserved only where there is no lease or
                # the lease is a pre-v10 legacy fence-0 lease.
                fence = _validate_fence(conn, args.ticket, getattr(args, "fence", None),
                                        holder=args.holder,
                                        check_holder=bool(args.require_lease
                                                          or getattr(args, "fence", None) is not None),
                                        require_lease=args.require_lease, at=at)
            else:
                fence = 0
            if evidence:
                _require_table(conn, "evidence")
            seq, digest = _write_checkpoint(conn, args.ticket, args.holder, parsed,
                                            seq=args.seq, fence=fence)
            if evidence:
                if _has_column(conn, "evidence", "fence"):
                    conn.executemany(
                        "INSERT INTO evidence (ticket_id, path, kind, bytes, sha256,"
                        " width, height, opaque, bbox, in_repo, committed_sha, fence)"
                        " VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, NULL, ?)",
                        [(args.ticket, e["path"], e["kind"], e["bytes"],
                          e["sha256"], fence) for e in evidence])
                else:
                    conn.executemany(
                        "INSERT INTO evidence (ticket_id, path, kind, bytes, sha256,"
                        " width, height, opaque, bbox, in_repo, committed_sha)"
                        " VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, NULL)",
                        [(args.ticket, e["path"], e["kind"], e["bytes"],
                          e["sha256"]) for e in evidence])
            # Heartbeat renewal in the same transaction: a checkpoint is
            # proof of life, so every checkpoint renews an unexpired
            # active lease (evidence-attached or plain); fence preserved.
            if _has_table(conn, "lease") and not handover:
                cur = _active_lease(conn, args.ticket)
                if cur and datetime.fromisoformat(cur["expires_at"]) > at:
                    ttl = resolve_setting(
                        "lease_ttl_seconds", explicit=getattr(args, "ttl_seconds", None),
                        env_name="KRANIAL_LEASE_TTL_SECONDS",
                        config=_config_for_args(args), default=900, cast=int)
                    renewed_expires = _fmt_iso(at + timedelta(seconds=ttl))
                    conn.execute(
                        "UPDATE lease SET heartbeat_at = ?, expires_at = ? WHERE id = ?",
                        (_fmt_iso(at), renewed_expires, cur["id"]))
            if handover and _has_table(conn, "lease"):
                # Mechanism A: a final checkpoint ("handover": true,
                # fence already validated above) releases the holder's
                # lease in this same transaction. Ticket status/gate
                # are untouched; the next claim issues a higher fence.
                cur = _active_lease(conn, args.ticket)
                if cur and cur["holder"] == args.holder:
                    conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                                 (_fmt_iso(at), cur["id"]))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if getattr(args, "json", False):
        print(json.dumps({"ticket": args.ticket, "seq": seq, "sha256": digest,
                          "fence": fence, "evidence": evidence,
                          "handover": bool(handover), "policy": policy,
                          "policy_reason": parsed.get("policy_reason") if isinstance(parsed, dict) else None,
                          "batch_steps": len(steps_in_state or []),
                          "lease_expires_at": renewed_expires}, ensure_ascii=False))
        return
    print(f"checkpoint seq={seq} for {args.ticket} sha256={digest} fence={fence} policy={policy}" + (f" batch_steps={len(steps_in_state)}" if steps_in_state else "") + (" handover: lease released" if handover else ""))
    for e in evidence:
        print(f"evidence recorded for {args.ticket}: {e['path']} "
              f"bytes={e['bytes']} sha256={e['sha256']} fence={fence}")
    if renewed_expires:
        print(f"heartbeat {args.ticket} for {args.holder} until {renewed_expires}")



def cmd_resume(args):
    reason = getattr(args, "reason", None) or "explicit"
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "checkpoint")
        ticket_row = conn.execute(
            "SELECT original_instructions, original_instructions_sha256"
            " FROM ticket WHERE id = ?", (args.ticket,)).fetchone()
        stored_text = ticket_row["original_instructions"] if ticket_row else ""
        stored_hash = ticket_row["original_instructions_sha256"] if ticket_row else ""
        lease = _active_lease(conn, args.ticket)
        row = conn.execute(
            "SELECT * FROM checkpoint WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (args.ticket,)).fetchone()
        if lease:
            lease_state = (f"held by {lease['holder']} until {lease['expires_at']}"
                           if datetime.fromisoformat(lease['expires_at']) > now_utc_dt()
                           else f"expired: held by {lease['holder']} until {lease['expires_at']}")
        else:
            lease_state = "none"
        preamble = {"reason": reason, "ticket": args.ticket,
                    "lease_state": lease_state, "conflict": False,
                    "conflict_detail": "", "next_step": None,
                    "latest_checkpoint_seq": None,
                    "latest_checkpoint_sha256": None,
                    "fence": _lease_fence(lease) if lease else None,
                    "fence_status": "none",
                    "latest_checkpoint_fence": None,
                    "original_instructions": None}
        out = {"ticket": args.ticket, "reason": reason, "preamble": preamble,
               "lease": dict(lease) if lease else None, "checkpoint": None}
        if row:
            preamble["latest_checkpoint_seq"] = row["seq"]
            preamble["latest_checkpoint_sha256"] = row["state_sha256"]
            if "fence" in row.keys():
                preamble["latest_checkpoint_fence"] = int(row["fence"])
                if lease and preamble["latest_checkpoint_fence"] == _lease_fence(lease):
                    preamble["fence_status"] = "current"
                elif lease:
                    preamble["fence_status"] = "stale"
            ok = hashlib.sha256(row["state_json"].encode("utf-8")).hexdigest() == row["state_sha256"]
            if not ok:
                print(f"warning: checkpoint seq={row['seq']} sha256 mismatch", file=sys.stderr)
            if reason == "fresh":
                # Fresh chat, no resume trigger: report seq/hash + lease
                # only. Do not resurrect prior state or original
                # instructions into context.
                preamble["original_instructions"] = {
                    "present": bool(stored_text), "sha256": stored_hash,
                    "chars": len(stored_text), "surfaced": False}
                out["checkpoint"] = {"id": row["id"], "holder": row["holder"],
                                     "seq": row["seq"],
                                     "created_at": row["created_at"],
                                     "sha256_ok": ok}
            else:
                state = json.loads(row["state_json"])
                conflict, detail = _instructions_conflict(stored_text, stored_hash, state)
                preamble["conflict"] = conflict
                preamble["conflict_detail"] = detail
                if conflict:
                    print(f"CONFLICT: {detail} — stop and ask", file=sys.stderr)
                preamble["next_step"] = _checkpoint_next_step(state) if isinstance(state, dict) else None
                preamble["original_instructions"] = _bound_instructions(
                    stored_text, limit=getattr(args, "instructions_limit", None)
                    or ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS,
                    offset=getattr(args, "instructions_offset", 0) or 0)
                out["checkpoint"] = {"id": row["id"], "holder": row["holder"], "seq": row["seq"],
                                     "created_at": row["created_at"], "sha256_ok": ok,
                                     "state": state}
        else:
            if reason == "fresh":
                preamble["original_instructions"] = {
                    "present": bool(stored_text), "sha256": stored_hash,
                    "chars": len(stored_text), "surfaced": False}
            else:
                preamble["original_instructions"] = _bound_instructions(
                    stored_text,
                    limit=getattr(args, "instructions_limit", None)
                    or ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS,
                    offset=getattr(args, "instructions_offset", 0) or 0)
        print(json.dumps(out, ensure_ascii=False, indent=2))



PACKET_STATE_LIMIT_CHARS = 4000


def _checkpoint_next_step(state):
    """Real `next_step` field wins; legacy `stage` is the fallback."""
    if not isinstance(state, dict):
        return None
    for key in ("next_step", "stage"):
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _bounded_packet_state(state, limit=PACKET_STATE_LIMIT_CHARS):
    """Return (state, truncated): full dict if its canonical JSON fits
    `limit`, else a reduced dict (largest keys dropped first, keeping
    next_step/stage/child_ticket_ids/policy) that fits the budget."""
    if not isinstance(state, dict):
        return {}, False
    def _size(d):
        return len(json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    if _size(state) <= limit:
        return dict(state), False
    keep = {k: state[k] for k in ("next_step", "stage", "child_ticket_ids", "policy") if k in state}
    rest = {k: v for k, v in state.items() if k not in keep}
    for key in sorted(rest, key=lambda k: _size({k: rest[k]}), reverse=True):
        candidate = dict(keep); candidate.update(rest)
        if _size(candidate) <= limit:
            return candidate, True
        rest.pop(key)
    candidate = dict(keep)
    # Still over budget: a single kept value is oversized — truncate it.
    for key in list(candidate):
        if isinstance(candidate[key], str) and len(candidate[key]) > limit:
            candidate[key] = candidate[key][:max(0, limit - 32)] + "…[truncated]"
    return candidate, True


PACKET_DEFAULT_MAX_CHARS = 8000

PACKET_MIN_MAX_CHARS = 256



def _packet_next_commands(cli, ticket_id, lease, fence_status):
    """Exact next-command forms. The holder is the active lease holder
    when one exists, else a placeholder; the fence is pinned when an
    active fenced lease exists, else a placeholder from claim."""
    holder = lease["holder"] if lease else "<holder>"
    if lease and _lease_fence(lease):
        fence_part = f" --fence {_lease_fence(lease)}"
    else:
        fence_part = " --fence <fence from claim>"
    return [
        f"{cli} claim --ticket {ticket_id} --holder {holder}",
        f"{cli} checkpoint --ticket {ticket_id} --holder {holder} "
        f"--require-lease{fence_part} --state-file <state.json>",
        f"{cli} evidence add --ticket {ticket_id} --path <exact path> "
        f"--kind report{fence_part}",
        f"{cli} packet --ticket {ticket_id} --json",
        f"{cli} verify --ticket {ticket_id}",
    ]



def build_packet(conn, ticket_id, *, max_chars=PACKET_DEFAULT_MAX_CHARS,
                 instructions_limit=None, instructions_offset=0,
                 db_path=None, cli=None):
    """Deterministic, bounded ticket packet (no schema change).

    Reuses the ticket row, latest checkpoint, active lease, evidence
    and gate rows, and _bound_instructions from resume. No timestamps
    are generated: every value comes from stored rows, so the same DB
    state renders byte-identical output. Evidence is refs only
    (path/kind/bytes/sha256), never contents; checkpoints beyond the
    latest one and history are never included."""
    max_chars = max(PACKET_MIN_MAX_CHARS, int(max_chars))
    if not _has_table(conn, "ticket"):
        raise SystemExit("error: table ticket missing — run migrate first")
    trow = conn.execute("SELECT * FROM ticket WHERE id = ?",
                        (ticket_id,)).fetchone()
    if trow is None:
        raise SystemExit(f"error: unknown ticket {ticket_id!r} (add-ticket first)")
    ticket = dict(trow)
    stored_text = ticket.get("original_instructions") or ""
    stored_hash = ticket.get("original_instructions_sha256") or ""
    db_str = str(db_path) if db_path is not None else ""
    cli_prefix = cli or (f"kranial --db {db_str}" if db_str else "kranial")

    lease = _active_lease(conn, ticket_id) if _has_table(conn, "lease") else None
    lease_dict = None
    fence_status = "none"
    if lease:
        lease_dict = dict(lease)
        lease_dict["state"] = ("held" if datetime.fromisoformat(
            lease["expires_at"]) > now_utc_dt() else "expired")
    checkpoint = None
    if _has_table(conn, "checkpoint"):
        row = conn.execute(
            "SELECT * FROM checkpoint WHERE ticket_id = ? "
            "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
        if row:
            try:
                state = json.loads(row["state_json"])
            except (ValueError, TypeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            cp_fence = int(row["fence"]) if "fence" in row.keys() else 0
            if lease:
                fence_status = ("current" if cp_fence == _lease_fence(lease)
                                else "stale")
            policy = state.get("policy")
            if policy not in POLICY_LEVELS:
                policy = DEFAULT_POLICY
            conflict, detail = _instructions_conflict(
                stored_text, stored_hash, state)
            _cp_state, _cp_state_truncated = _bounded_packet_state(state)
            checkpoint = {
                "seq": row["seq"], "sha256": row["state_sha256"],
                "sha256_ok": hashlib.sha256(
                    row["state_json"].encode("utf-8")).hexdigest()
                    == row["state_sha256"],
                "holder": row["holder"], "created_at": row["created_at"],
                "fence": cp_fence, "next_step": _checkpoint_next_step(state),
                "state": _cp_state, "state_truncated": _cp_state_truncated,
                "policy": policy,
                "acceptance_check": state.get("acceptance_check"),
                "must_remain_unchanged": state.get("must_remain_unchanged"),
                "conflict": conflict, "conflict_detail": detail,
            }
    if lease_dict is not None:
        lease_dict["fence_status"] = fence_status

    evidence = []
    if _has_table(conn, "evidence"):
        for r in conn.execute(
                "SELECT * FROM evidence WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,)):
            evidence.append({
                "id": r["id"], "path": r["path"], "kind": r["kind"],
                "bytes": r["bytes"], "sha256": r["sha256"],
                "fence": int(r["fence"]) if "fence" in r.keys() else 0,
                "in_repo": bool(r["in_repo"]),
                "committed_sha": r["committed_sha"]})
    gates = []
    if _has_table(conn, "ticket_gate"):
        for r in conn.execute(
                "SELECT * FROM ticket_gate WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,)):
            gates.append({
                "id": r["id"], "gate": r["gate"], "inspector": r["inspector"],
                "outcome": r["outcome"], "at": r["at"],
                "verbatim": r["verbatim"],
                "decision_md_anchor": r["decision_md_anchor"],
                "fence": int(r["fence"]) if "fence" in r.keys() else 0,
                "inspector_id": r["inspector_id"]
                if "inspector_id" in r.keys() else None})
    named_gate = ticket.get("gate") or "NONE"
    if named_gate in ("", "NONE"):
        named_gate = gates[-1]["gate"] if gates else None
    packet = {
        # 2A shared helper: three separate status dimensions (stored,
        # derived, named gate + latest gate outcome).
        "derived_status": derived_status(conn, ticket_id),
        "status_dimensions": status_dimensions(conn, ticket_id),
        "stored_status": ticket.get("status"),
        "latest_gate_outcome": gates[-1]["outcome"] if gates else None,
        "ticket": ticket_id,
        "assignee": ticket.get("assignee"),
        "attempt": ticket.get("attempt"),
        "status": ticket.get("status"),
        "policy": checkpoint["policy"] if checkpoint else DEFAULT_POLICY,
        "named_gate": named_gate,
        "db": db_str or None,
        "cli": cli_prefix,
        "max_chars": max_chars,
        "truncated": False,
        "instructions": _bound_instructions(
            stored_text,
            limit=instructions_limit or ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS,
            offset=instructions_offset or 0),
        "latest_checkpoint": checkpoint,
        "lease": lease_dict,
        "evidence": evidence,
        "evidence_total": len(evidence),
        "evidence_truncated": False,
        "gates": gates,
        "gates_total": len(gates),
        "gates_truncated": False,
        "next_commands": _packet_next_commands(
            cli_prefix, ticket_id, lease, fence_status),
    }
    # Bound the rendered JSON by shrinking the instructions excerpt,
    # then dropping evidence/gate refs from the end (newest first in
    # list order is oldest-first, so pop() drops the newest ref).
    # Every cut is flagged; hashes/counts stay exact.
    def _render(p):
        return json.dumps(p, ensure_ascii=False, indent=2, sort_keys=True)
    while len(_render(packet)) > max_chars:
        excerpt = packet["instructions"].get("excerpt") or ""
        if excerpt:
            packet["instructions"]["excerpt"] = excerpt[:len(excerpt) // 2]
            packet["instructions"]["truncated"] = True
            packet["truncated"] = True
        elif packet.get("latest_checkpoint") and packet["latest_checkpoint"].get("state") and not packet["latest_checkpoint"].get("state_truncated"):
            _cp = packet["latest_checkpoint"]
            _cp["state"] = {k: _cp["state"][k] for k in ("next_step", "stage", "child_ticket_ids", "policy") if k in _cp["state"]}
            _cp["state_truncated"] = True
            packet["truncated"] = True
        elif packet["evidence"]:
            packet["evidence"].pop()
            packet["evidence_truncated"] = True
            packet["truncated"] = True
        elif packet["gates"]:
            packet["gates"].pop()
            packet["gates_truncated"] = True
            packet["truncated"] = True
        elif "status_dimensions" in packet:
            # Fixed 2A dimensions are derivable from stored/lease/gate
            # rows; drop the bundle (derived_status stays) when tight.
            del packet["status_dimensions"]
            packet["truncated"] = True
        elif len(packet["next_commands"]) > 1:
            # Keep claim + checkpoint (the essentials) until only claim
            # remains; drop verify/evidence first.
            packet["next_commands"].pop()
            packet["truncated"] = True
        elif packet.get("latest_checkpoint") and packet["latest_checkpoint"].get("state"):
            packet["latest_checkpoint"]["state"] = {}
            packet["latest_checkpoint"]["state_truncated"] = True
            packet["truncated"] = True
        elif packet["instructions"].get("excerpt"):
            packet["instructions"]["excerpt"] = ""
            packet["instructions"]["truncated"] = True
            packet["truncated"] = True
        else:
            break
    return packet



def _render_packet_text(packet):
    lines = [
        f"packet {packet['ticket']} "
        f"(truncated: {'yes' if packet['truncated'] else 'no'}, "
        f"max_chars={packet['max_chars']})",
        f"ticket: {packet['ticket']}",
        f"assignee: {packet['assignee']}",
        f"attempt: {packet['attempt']}  status: {packet['status']}  "
        f"policy: {packet['policy']}  named_gate: {packet['named_gate']}",
        f"stored_status: {packet.get('stored_status')}  "
        f"derived_status: {packet.get('derived_status')}  "
        f"named_gate: {packet['named_gate']}  "
        f"latest_gate_outcome: {packet.get('latest_gate_outcome') or 'none'}",
        f"db: {packet['db']}  cli: {packet['cli']}",
    ]
    ins = packet["instructions"]
    lines.append(
        f"instructions: present={ins['present']} sha256={ins['sha256']} "
        f"chars={ins['chars']} truncated={ins['truncated']} "
        f"offset={ins['offset']} limit={ins['limit']} "
        f"next_offset={ins['next_offset']}")
    if ins.get("excerpt"):
        lines.append(f"instructions excerpt: {ins['excerpt']}")
    cp = packet["latest_checkpoint"]
    if cp:
        lines.append(
            f"latest_checkpoint: seq={cp['seq']} sha256={cp['sha256']} "
            f"sha256_ok={cp['sha256_ok']} holder={cp['holder']} "
            f"fence={cp['fence']} policy={cp['policy']} next_step={cp['next_step']} "
            f"state_truncated={cp.get('state_truncated')} "
            f"conflict={cp['conflict']}")
        if cp.get("acceptance_check"):
            lines.append(f"acceptance_check: {cp['acceptance_check']}")
        if cp.get("must_remain_unchanged"):
            lines.append(f"must_remain_unchanged: {cp['must_remain_unchanged']}")
    else:
        lines.append("latest_checkpoint: none")
    lease = packet["lease"]
    if lease:
        lines.append(
            f"lease: {lease['state']} holder={lease['holder']} "
            f"fence={lease['fence']} fence_status={lease.get('fence_status')} "
            f"expires_at={lease['expires_at']}")
    else:
        lines.append("lease: none")
    lines.append(f"evidence ({len(packet['evidence'])}/"
                 f"{packet['evidence_total']}, "
                 f"truncated={packet['evidence_truncated']}):")
    for e in packet["evidence"]:
        lines.append(f"  - {e['path']} kind={e['kind']} bytes={e['bytes']} "
                     f"sha256={e['sha256']} fence={e['fence']}")
    lines.append(f"gates ({len(packet['gates'])}/{packet['gates_total']}, "
                 f"truncated={packet['gates_truncated']}):")
    for g in packet["gates"]:
        lines.append(f"  - {g['gate']} outcome={g['outcome']} "
                     f"inspector={g['inspector']} at={g['at']} fence={g['fence']}")
    lines.append("next_commands:")
    for cmd in packet["next_commands"]:
        lines.append(f"  $ {cmd}")
    return "\n".join(lines)



def cmd_packet(args):
    max_chars = getattr(args, "max_chars", None) or PACKET_DEFAULT_MAX_CHARS
    if int(max_chars) < PACKET_MIN_MAX_CHARS:
        raise SystemExit(f"error: --max-chars must be >= {PACKET_MIN_MAX_CHARS}, "
                         f"got {max_chars}")
    db_path = _resolve_db(args)
    with db_conn(db_path) as conn:
        packet = build_packet(
            conn, args.ticket, max_chars=int(max_chars),
            instructions_limit=getattr(args, "instructions_limit", None),
            instructions_offset=getattr(args, "instructions_offset", 0) or 0,
            db_path=db_path)
    if getattr(args, "json", False):
        rendered = json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True)
        if len(rendered) + 1 > int(max_chars):  # +1: print()'s newline
            # Last resort: compact JSON (still valid, same keys/order).
            packet["truncated"] = True
            rendered = json.dumps(packet, ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":"))
            if len(rendered) + 1 > int(max_chars):
                rendered = rendered[:max(0, int(max_chars) - 1)]
        print(rendered)
        return
    text = _render_packet_text(packet)
    if len(text) > int(max_chars):
        marker = "\n... [packet truncated: use --max-chars to widen]"
        text = text[:max(0, int(max_chars) - 1 - len(marker))] + marker
    print(text)



VERIFY_DEFAULT_TIMEOUT_SECONDS = 30

VERIFY_DEFAULT_MAX_OUTPUT = 500



def _verify_check(name, ok, detail=None, status=None):
    if status is None:
        status = "pass" if ok else "fail"
    check = {"name": name, "status": status}
    if detail is not None and status != "pass":
        check["detail"] = str(detail)
    return check



def _acceptance_commands(conn, ticket_id):
    """Recorded acceptance commands only, in a fixed order.

    Sources: the ticket row's `acceptance` column, then the latest
    checkpoint state's `acceptance_check` (string) or
    `acceptance_checks` (list of strings). No other field is ever
    treated as a command — see the trust boundary on build_verify."""
    commands = []
    row = conn.execute("SELECT acceptance FROM ticket WHERE id = ?",
                       (ticket_id,)).fetchone()
    if row and isinstance(row["acceptance"], str) and row["acceptance"].strip():
        commands.append(row["acceptance"].strip())
    if _has_table(conn, "checkpoint"):
        cp = conn.execute(
            "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
            "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
        if cp:
            try:
                state = json.loads(cp["state_json"])
            except (ValueError, TypeError):
                state = {}
            if isinstance(state, dict):
                single = state.get("acceptance_check")
                if isinstance(single, str) and single.strip():
                    commands.append(single.strip())
                many = state.get("acceptance_checks")
                if isinstance(many, list):
                    for item in many:
                        if isinstance(item, str) and item.strip():
                            commands.append(item.strip())
    seen, unique = set(), []
    for cmd in commands:
        if cmd not in seen:
            seen.add(cmd)
            unique.append(cmd)
    return unique



def build_verify(conn, ticket_id, *, run_checks=False,
                 timeout=VERIFY_DEFAULT_TIMEOUT_SECONDS,
                 max_output=VERIFY_DEFAULT_MAX_OUTPUT):
    """Deterministic, read-only ticket verification (no schema change).

    Re-hashes every evidence file against its recorded bytes/sha256,
    re-checks the checkpoint seq chain and every stored state hash,
    sanity-checks lease/fence state against the fence high-water mark,
    requires at least one APPROVED gate row (a no-gate ticket reports
    the gate check as pending but does not count toward ok), and (with
    --run-checks) runs only commands explicitly recorded as acceptance
    checks.

    Trust boundary: acceptance commands come solely from
    ticket.acceptance and the latest checkpoint state's
    acceptance_check / acceptance_checks — never from evidence paths,
    summaries, instructions, or any other untrusted field. They run
    via the shell in the caller's working directory, so only record
    commands from sources already trusted to write the ticket row or
    the latest checkpoint. Without --run-checks nothing is executed.
    Writes nothing: verify never mutates the DB or the lease."""
    if int(timeout) < 1:
        raise SystemExit(f"error: --timeout must be >= 1, got {timeout}")
    if int(max_output) < 0:
        raise SystemExit(f"error: --max-output must be >= 0, got {max_output}")
    checks = []
    trow = conn.execute("SELECT * FROM ticket WHERE id = ?",
                        (ticket_id,)).fetchone() if _has_table(conn, "ticket") else None
    if trow is None:
        checks.append(_verify_check("ticket", False,
                                    f"unknown ticket {ticket_id!r} (add-ticket first)"))
        return {"ticket": ticket_id, "ok": False, "checks": checks}
    checks.append(_verify_check("ticket", True))

    # Latest checkpoint state (policy lives here, no schema change):
    # reused for the light-policy evidence exception and the gate check.
    _latest_state = {}
    if _has_table(conn, "checkpoint"):
        _cp = conn.execute(
            "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
            "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
        if _cp:
            try:
                _parsed = json.loads(_cp[0])
                if isinstance(_parsed, dict):
                    _latest_state = _parsed
            except (ValueError, TypeError):
                _latest_state = {}
    if _has_table(conn, "evidence"):
        rows = conn.execute(
            "SELECT * FROM evidence WHERE ticket_id = ? ORDER BY id ASC",
            (ticket_id,)).fetchall()
        if not rows:
            if _latest_state.get("policy") == "light":
                # Light policy: evidence optional (guide §2.3). Pass
                # explicitly — not silently — so consumers can see why.
                _ev = _verify_check("evidence", True)
                _ev["detail"] = "evidence optional under light policy"
                checks.append(_ev)
            else:
                checks.append(_verify_check("evidence", False, "no evidence recorded"))
        _latest_ids = {r["path"]: r["id"] for r in rows}
        for r in rows:
            if r["id"] != _latest_ids[r["path"]]:
                _sup = _verify_check(f"evidence:{r['id']}", True)
                _sup["detail"] = (f"superseded by evidence:"
                                  f"{_latest_ids[r['path']]}")
                checks.append(_sup)
                continue
            path = Path(r["path"])
            if not path.is_file():
                checks.append(_verify_check(
                    f"evidence:{r['id']}", False,
                    f"{r['path']}: missing file"))
                continue
            if r["sha256"] is None:
                checks.append(_verify_check(
                    f"evidence:{r['id']}", False,
                    f"{r['path']}: no recorded sha256"))
                continue
            try:
                actual_bytes, actual_sha = path.stat().st_size, _sha256_file(path)
            except OSError as exc:
                checks.append(_verify_check(
                    f"evidence:{r['id']}", False, f"{r['path']}: {exc}"))
                continue
            if actual_sha.lower() != str(r["sha256"]).lower():
                checks.append(_verify_check(
                    f"evidence:{r['id']}", False,
                    f"{r['path']}: sha256 mismatch (recorded {r['sha256']}, "
                    f"computed {actual_sha})"))
            elif r["bytes"] is not None and actual_bytes != r["bytes"]:
                checks.append(_verify_check(
                    f"evidence:{r['id']}", False,
                    f"{r['path']}: bytes mismatch (recorded {r['bytes']}, "
                    f"computed {actual_bytes})"))
            else:
                checks.append(_verify_check(f"evidence:{r['id']}", True))
    else:
        checks.append(_verify_check("evidence", False, "table evidence missing"))

    if _has_table(conn, "checkpoint"):
        rows = conn.execute(
            "SELECT * FROM checkpoint WHERE ticket_id = ? ORDER BY seq ASC",
            (ticket_id,)).fetchall()
        if not rows:
            checks.append(_verify_check("checkpoint_chain", False,
                                        "no checkpoints recorded"))
        else:
            problems = []
            expected = 1
            for r in rows:
                if r["seq"] != expected:
                    problems.append(f"seq gap: expected {expected}, found {r['seq']}")
                    expected = int(r["seq"]) + 1
                    continue
                expected += 1
                if hashlib.sha256(r["state_json"].encode("utf-8")).hexdigest() != r["state_sha256"]:
                    problems.append(f"seq={r['seq']}: state_sha256 mismatch")
            if problems:
                checks.append(_verify_check("checkpoint_chain", False,
                                            "; ".join(problems)))
            else:
                checks.append(_verify_check("checkpoint_chain", True))
    else:
        checks.append(_verify_check("checkpoint_chain", False,
                                    "table checkpoint missing"))

    lease = _active_lease(conn, ticket_id) if _has_table(conn, "lease") else None
    lease_ok, lease_detail = True, None
    if lease is not None:
        if datetime.fromisoformat(lease["expires_at"]) <= now_utc_dt():
            lease_ok, lease_detail = False, (
                f"active lease expired: held by {lease['holder']} "
                f"until {lease['expires_at']}")
        elif _has_table(conn, "checkpoint") and _has_column(conn, "lease", "fence"):
            latest = conn.execute(
                "SELECT fence FROM checkpoint WHERE ticket_id = ? "
                "ORDER BY seq DESC LIMIT 1", (ticket_id,)).fetchone()
            if latest and "fence" in latest.keys() and int(latest["fence"]) != _lease_fence(lease):
                lease_ok, lease_detail = False, (
                    f"latest checkpoint fence {int(latest['fence'])} != "
                    f"active fence {_lease_fence(lease)} (held by "
                    f"{lease['holder']} until {lease['expires_at']})")
    if lease_ok and _has_column(conn, "ticket", "fence_high_water"):
        high_water = trow["fence_high_water"] if "fence_high_water" in trow.keys() else 0
        fences = []
        if lease is not None and "fence" in lease.keys():
            fences.append(int(lease["fence"]))
        for table in ("checkpoint", "evidence", "ticket_gate"):
            if _has_table(conn, table) and _has_column(conn, table, "fence"):
                for r in conn.execute(
                        f"SELECT fence FROM {table} WHERE ticket_id = ?", (ticket_id,)):
                    fences.append(int(r["fence"]))
        over = [f for f in fences if f > high_water]
        if over:
            lease_ok, lease_detail = False, (
                f"fence {max(over)} exceeds fence_high_water {high_water}")
    checks.append(_verify_check("lease_fence", lease_ok, lease_detail))

    gate_state = None
    if _has_table(conn, "ticket_gate"):
        gate_rows = conn.execute(
            "SELECT * FROM ticket_gate WHERE ticket_id = ? ORDER BY id ASC",
            (ticket_id,)).fetchall()
        latest_cp_state = _latest_state
        named = trow["gate"] if "gate" in trow.keys() else "NONE"
        if gate_rows:
            latest = gate_rows[-1]
            outcome = latest["outcome"]
            extra = {"gate_state": None, "outcome": outcome,
                     "inspector": latest["inspector"]}
            if outcome == "APPROVED":
                extra["gate_state"] = "passed"
                check = _verify_check("gate", True)
            elif outcome == "BLOCKED":
                extra["gate_state"] = "blocked"
                check = _verify_check("gate", False, "latest gate outcome BLOCKED",
                                      status="fail")
            elif outcome in ("REJECTED", "FAIL"):
                extra["gate_state"] = "failed"
                check = _verify_check("gate", False,
                                      f"latest gate outcome {outcome}", status="fail")
            else:
                extra["gate_state"] = "failed"
                check = _verify_check("gate", False,
                                      f"latest gate outcome {outcome}", status="fail")
            check.update(extra)
            gate_state = extra["gate_state"]
        elif latest_cp_state.get("stage") == "done":
            gate_state = "failed"
            check = _verify_check(
                "gate", False,
                "latest checkpoint stage is done but no APPROVED gate row recorded",
                status="fail")
            check["gate_state"] = "failed"
        else:
            gate_state = "pending"
            check = _verify_check(
                "gate", False,
                f"no gate row recorded (named gate: {named or 'NONE'}) — pending",
                status="pending")
            check["gate_state"] = "pending"
        checks.append(check)
    else:
        checks.append(_verify_check("gate", False, "table ticket_gate missing"))

    commands = _acceptance_commands(conn, ticket_id)
    if not commands:
        checks.append(_verify_check("acceptance", False,
                                    "no acceptance check recorded"))
    elif not run_checks:
        checks.append(_verify_check("acceptance", True))
    else:
        for idx, cmd in enumerate(commands, start=1):
            name = "acceptance" if len(commands) == 1 else f"acceptance:{idx}"
            try:
                proc = subprocess.run(cmd, shell=True, capture_output=True,
                                      text=True, timeout=int(timeout))
            except subprocess.TimeoutExpired as exc:
                tail = ((exc.stdout or "") + (exc.stderr or ""))[-int(max_output):]
                checks.append(_verify_check(
                    name, False,
                    f"timeout after {int(timeout)}s: {cmd}" + (f" tail: {tail}" if tail else "")))
                continue
            except OSError as exc:
                checks.append(_verify_check(name, False, f"{exc}: {cmd}"))
                continue
            if proc.returncode == 0:
                checks.append(_verify_check(name, True))
            else:
                tail = (proc.stdout + proc.stderr)[-int(max_output):]
                checks.append(_verify_check(
                    name, False,
                    f"exit={proc.returncode}: {cmd}" + (f" tail: {tail}" if tail else "")))
    # pending is a machine-consumer status only: it does NOT count
    # toward ok (a no-gate ticket must not read as PASS / exit 0).
    result = {"ticket": ticket_id,
              "ok": all(c["status"] == "pass" for c in checks),
              "checks": checks}
    if gate_state is not None:
        result["gate_state"] = gate_state
    return result



def cmd_verify(args):
    with db_conn(_resolve_db(args)) as conn:
        result = build_verify(
            conn, args.ticket, run_checks=bool(getattr(args, "run_checks", False)),
            timeout=getattr(args, "timeout", None) or VERIFY_DEFAULT_TIMEOUT_SECONDS,
            max_output=getattr(args, "max_output", None) if getattr(args, "max_output", None) is not None else VERIFY_DEFAULT_MAX_OUTPUT)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for c in result["checks"]:
            if c["status"] == "pass":
                print(f"PASS {c['name']}")
            elif c["status"] == "pending":
                suffix = f" gate_state={c['gate_state']}" if c.get("gate_state") else ""
                print(f"PENDING {c['name']}: {c.get('detail', '')}{suffix}")
            else:
                print(f"FAIL {c['name']}: {c.get('detail', '')}")
        passed = sum(1 for c in result["checks"] if c["status"] == "pass")
        _word = ("PASS" if result["ok"]
                 else "PENDING" if any(c["status"] == "pending" for c in result["checks"])
                      and not any(c["status"] == "fail" for c in result["checks"])
                 else "FAIL")
        print(f"verify {result['ticket']}: "
              f"{_word} "
              f"({passed}/{len(result['checks'])} checks passed)")
    raise SystemExit(0 if result["ok"] else 1)



def cmd_ticket_list(args):
    """Read-only ticket enumeration: `ticket list [--assignee <seat>]
    [--status OPEN] [--json]`. No write path: opens the DB read-only and
    returns id, status, original_instructions_sha256 and closed_date per
    ticket, plus the latest checkpoint's ticket_kind when one exists
    (null when the ticket has no checkpoint yet). Used for the
    open-parent duplicate check / resume enumeration."""
    where, params = [], []
    if getattr(args, "assignee", None):
        where.append("assignee = ?"); params.append(args.assignee)
    if getattr(args, "status", None):
        where.append("status = ?"); params.append(args.status)
    query = ("SELECT id, assignee, attempt, status, created_date, "
             "closed_date, original_instructions_sha256 FROM ticket")
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY id"
    conn = _ro_conn(_resolve_db(args))
    try:
        _require_table(conn, "ticket")
        rows = conn.execute(query, params).fetchall()
        has_cp = _has_table(conn, "checkpoint")
        out = []
        for r in rows:
            kind = None
            if has_cp:
                cp = conn.execute(
                    "SELECT state_json FROM checkpoint WHERE ticket_id = ? "
                    "ORDER BY seq DESC LIMIT 1", (r["id"],)).fetchone()
                if cp:
                    try:
                        kind = json.loads(cp[0]).get("ticket_kind")
                    except (ValueError, AttributeError):
                        kind = None
            out.append({"id": r["id"], "assignee": r["assignee"],
                        "attempt": r["attempt"], "status": r["status"],
                        "created_date": r["created_date"],
                        "closed_date": r["closed_date"],
                        "original_instructions_sha256":
                            r["original_instructions_sha256"],
                        "latest_checkpoint_ticket_kind": kind})
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps({"tickets": out}, ensure_ascii=False, indent=2))
    else:
        for t in out:
            print(f"{t['id']} status={t['status']} assignee={t['assignee']} "
                  f"hash={t['original_instructions_sha256']} "
                  f"closed_date={t['closed_date']} "
                  f"ticket_kind={t['latest_checkpoint_ticket_kind']}")
        if not out:
            print("no tickets")


def cmd_ticket_checkpoints(args):
    """Bounded checkpoint retrieval: newest first, --limit/--offset pages.
    Never dumps the whole ticket/DB by default (page size 20)."""
    limit = max(1, int(getattr(args, "limit", None) or CHECKPOINT_PAGE_SIZE))
    offset = max(0, int(getattr(args, "offset", 0) or 0))
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "checkpoint")
        total = conn.execute(
            "SELECT COUNT(*) FROM checkpoint WHERE ticket_id = ?",
            (args.ticket,)).fetchone()[0]
        rows = conn.execute(
            "SELECT seq, holder, created_at, state_sha256, state_json"
            " FROM checkpoint WHERE ticket_id = ? ORDER BY seq DESC"
            " LIMIT ? OFFSET ?", (args.ticket, limit, offset)).fetchall()
    out = {"ticket": args.ticket, "total": total, "limit": limit,
           "offset": offset,
           "next_offset": offset + len(rows) if offset + len(rows) < total else None,
           "checkpoints": []}
    for r in rows:
        out["checkpoints"].append({
            "seq": r["seq"], "holder": r["holder"], "created_at": r["created_at"],
            "sha256": r["state_sha256"],
            "sha256_ok": hashlib.sha256(r["state_json"].encode("utf-8")).hexdigest()
                         == r["state_sha256"],
            "state": json.loads(r["state_json"])})
    print(json.dumps(out, ensure_ascii=False, indent=2))



def cmd_ticket_children(args):
    """Read-only: direct children (parent_id) of a ticket, by id."""
    conn = _ro_conn(_resolve_db(args))
    try:
        _require_table(conn, "ticket")
        _require_ticket(conn, args.ticket)
        children = [_child_summary(conn, r)
                    for r in _direct_children(conn, args.ticket)]
    finally:
        conn.close()
    if getattr(args, "json", False):
        print(json.dumps({"ticket": args.ticket, "children": children},
                         ensure_ascii=False, indent=2))
    else:
        for c in children:
            print(f"{c['id']} status={c['status']} kind={c.get('kind')} "
                  f"derived_done={c['derived_done']} blocker={c['blocker']}")
        if not children:
            print("no children")


def cmd_parent_rollup(args):
    """Read-only derived status of a parent from its direct children."""
    conn = _ro_conn(_resolve_db(args))
    try:
        _require_table(conn, "ticket")
        _require_ticket(conn, args.ticket)
        parent = conn.execute("SELECT * FROM ticket WHERE id = ?",
                              (args.ticket,)).fetchone()
        parent_kind = parent["kind"] if _has_column(conn, "ticket", "kind") else None
        children = [_child_summary(conn, r)
                    for r in _direct_children(conn, args.ticket)]
    finally:
        conn.close()
    by_status = {}
    for c in children:
        by_status[c["status"]] = by_status.get(c["status"], 0) + 1
    done = sum(1 for c in children if c["derived_done"])
    blockers = [{"id": c["id"], "status": c["status"], "reason": c["blocker"]}
                for c in children if c["blocker"]]
    out = {"ticket": args.ticket, "parent": {"id": parent["id"],
            "status": parent["status"], "kind": parent_kind},
           "total": len(children), "open": by_status.get("OPEN", 0),
           "done": done, "not_done": len(children) - done,
           "by_status": by_status, "blockers": blockers,
           "derived_status": "empty" if not children else
                             ("done" if not blockers else "not-done"),
           "can_close": not blockers, "children": children}
    if getattr(args, "json", False):
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"rollup {args.ticket}: total={out['total']} open={out['open']} "
              f"done={out['done']} derived_status={out['derived_status']} "
              f"can_close={out['can_close']}")
        for b in blockers:
            print(f"  blocker {b['id']} status={b['status']} reason={b['reason']}")


def cmd_ticket_retry(args):
    """Create a retry ticket superseding a prior failure (attempt advanced)."""
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "ticket")
        _validate_supersedes(conn, args.supersedes)
        prior = conn.execute("SELECT attempt FROM ticket WHERE id = ?",
                             (args.supersedes,)).fetchone()
    attempt = getattr(args, "attempt", None)
    if not attempt:
        attempt = {"v1": "v2", "v2": "v3", "v3": "v4"}.get(
            prior["attempt"] if prior else None, prior["attempt"] if prior else "v1")
    ns = SimpleNamespace(
        ticket=args.ticket, assignee=args.assignee, attempt=attempt,
        status=None, created_date=None, instructions=getattr(args, "instructions", None),
        instructions_file=getattr(args, "instructions_file", None),
        parent_id=getattr(args, "parent_id", None), kind=getattr(args, "kind", None),
        depends_on=getattr(args, "depends_on", None),
        deliverable=getattr(args, "deliverable", None),
        auto_close=getattr(args, "auto_close", None),
        supersedes=args.supersedes,
        schedule_routine_id=getattr(args, "schedule_routine_id", None),
        ticket_json=None, db=getattr(args, "db", None),
        home=getattr(args, "home", None))
    cmd_add_ticket(ns)
    print(f"retry {args.ticket} supersedes {args.supersedes} "
          f"(prior failure linked, attempt {attempt})")


def cmd_ticket_cancel(args):
    """Standing parent cancel: close+release every OPEN child first, then
    record the parent gate. The parent itself stays OPEN and leased."""
    args.holder = _resolve_holder(args)
    at = parse_at(args.at, tz=configured_timezone(args)) if args.at else now_utc_dt()
    outcome = getattr(args, "outcome", None) or "BLOCKED"
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        _require_table(conn, "lease")
        row = conn.execute("SELECT * FROM ticket WHERE id = ?",
                           (args.ticket,)).fetchone()
        if _has_column(conn, "ticket", "kind") and row["kind"] != "standing":
            raise SystemExit(
                f"error: {args.ticket} kind={row['kind']!r} — cancel is for "
                "standing parents only")
        cur = _active_lease(conn, args.ticket)
        if not cur or cur["holder"] != args.holder:
            raise SystemExit(f"error: {args.ticket} not leased by {args.holder}")
        if datetime.fromisoformat(cur["expires_at"]) <= at:
            raise SystemExit(f"error: lease for {args.ticket} expired at {cur['expires_at']}")
        fence = _lease_fence(cur) if _has_column(conn, "lease", "fence") else None
        closed = []
        for child in _direct_children(conn, args.ticket):
            if child["status"] != "OPEN":
                continue
            lease = _active_lease(conn, child["id"])
            if lease:
                conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                             (_fmt_iso(at), lease["id"]))
            conn.execute(
                "UPDATE ticket SET status = ?, closed_date = ? WHERE id = ?",
                (outcome, fmt_in(at, configured_timezone(args))[:10], child["id"]))
            closed.append(child["id"])
        conn.commit()
    gate_ns = SimpleNamespace(
        ticket=args.ticket, gate=getattr(args, "gate", None) or "LEAD",
        inspector=getattr(args, "inspector", None), outcome=outcome,
        at=getattr(args, "at", None), verbatim=getattr(args, "verbatim", None),
        decision_md_anchor=None, fence=fence, db=getattr(args, "db", None),
        home=getattr(args, "home", None))
    cmd_gate(gate_ns)
    print(f"cancelled standing parent {args.ticket}: closed/released "
          f"{len(closed)} open instance(s) "
          f"({', '.join(closed) or 'none'}), then parent gate {outcome}")


def cmd_evidence_add(args):
    # bytes/sha256 are computed from the file itself (design §2.4); caller-
    # supplied values, when given, are validated against the computed ones.
    path = Path(args.path)
    if not path.is_file():
        raise SystemExit(f"error: evidence path is not a file: {args.path}")
    computed_bytes = path.stat().st_size
    computed_sha = _sha256_file(path)
    if args.bytes is not None and args.bytes != computed_bytes:
        raise SystemExit(
            f"error: --bytes {args.bytes} != computed {computed_bytes} for {args.path}")
    if args.sha256 is not None and args.sha256.lower() != computed_sha:
        raise SystemExit(
            f"error: --sha256 {args.sha256} != computed {computed_sha} for {args.path}")
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        holder = getattr(args, "holder", None) or None
        if getattr(args, "fence", None) is not None or holder:
            _require_table(conn, "lease")
            fence = _validate_fence(conn, args.ticket, getattr(args, "fence", None),
                                    holder=holder, check_holder=bool(holder))
        else:
            # Back-compat: no --fence/--holder still validates against a
            # fenced active lease (missing fence is then a stale-write error).
            fence = _validate_fence(conn, args.ticket, None) if _has_table(conn, "lease") else 0
        if _has_column(conn, "evidence", "fence"):
            conn.execute(
                "INSERT INTO evidence (ticket_id, path, kind, bytes, sha256, width, height,"
                " opaque, bbox, in_repo, committed_sha, fence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.path, args.kind, computed_bytes, computed_sha,
                 args.width, args.height, args.opaque, args.bbox,
                 1 if args.in_repo else 0, args.committed_sha, fence))
        else:
            conn.execute(
                "INSERT INTO evidence (ticket_id, path, kind, bytes, sha256, width, height,"
                " opaque, bbox, in_repo, committed_sha) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.path, args.kind, computed_bytes, computed_sha,
                 args.width, args.height, args.opaque, args.bbox,
                 1 if args.in_repo else 0, args.committed_sha))
        conn.commit()
    print(f"evidence recorded for {args.ticket}: {args.path} "
          f"bytes={computed_bytes} sha256={computed_sha} fence={fence}")



def cmd_gate(args):
    with db_conn(_resolve_db(args)) as conn:
        _require_ticket(conn, args.ticket)
        # Inspector gate (v10): validate fence + unexpired lease, NOT
        # holder — the inspector is a separate seat from the claim holder.
        # No active lease and no --fence keeps the pre-v10 legacy path.
        fence = _validate_fence(conn, args.ticket, getattr(args, "fence", None)) \
            if _has_table(conn, "lease") else 0
        inspector_explicit = bool((getattr(args, "inspector", None) or "").strip())
        inspector = (getattr(args, "inspector", None) or "").strip()
        if not inspector:
            if args.gate == "HUMAN":
                # Configured gatekeeper name: DB profile > env > config >
                # HUMAN (explicit --inspector above always wins).
                inspector = resolve_gatekeeper_name(
                    conn=conn, config=_config_for_args(args))
            else:
                # Non-HUMAN gates keep the historical lowercase labels.
                inspector = {"REVIEWER": "reviewer", "LEAD": "lead"}.get(
                    args.gate, "human")
        # Inspector separation (handover): --inspector is a recorded
        # claim, not authentication — no identity proof exists beyond
        # the string. With an active lease, an APPROVED gate for any of
        # HUMAN/REVIEWER/LEAD requires an explicit --inspector that
        # differs (stripped, both sides) from the claim holder: the
        # default configured-gatekeeper name must not count as a
        # distinct person. Non-APPROVED outcomes and the legacy
        # no-lease path are unchanged; the holder may still gate after
        # claiming (inspector-string != lease-holder-string is the rule,
        # not "holder never gates").
        _lease = _active_lease(conn, args.ticket) \
            if _has_table(conn, "lease") else None
        _kind_row = conn.execute("SELECT kind FROM ticket WHERE id = ?",
                                 (args.ticket,)).fetchone() \
            if _has_column(conn, "ticket", "kind") else None
        _kind = _kind_row["kind"] if _kind_row else None
        has_iid = _has_column(conn, "ticket_gate", "inspector_id")
        inspector_id = _resolve_inspector_id(conn, inspector) if has_iid else None
        _self_gate = bool(getattr(args, "self_gate", False))
        _holder_id = _resolve_inspector_id(conn, _lease["holder"]) \
            if _lease else None
        _is_self = bool(_lease and (inspector.strip() == _lease["holder"].strip()
                                    or (inspector_id and _holder_id
                                        and inspector_id == _holder_id)))
        if _lease and _kind == "instance" and args.gate == "LEAD" \
                and _is_self and not _self_gate:
            raise SystemExit(
                f"error: instance LEAD self-gate for {args.ticket} requires "
                "explicit --self-gate")
        if _lease and args.outcome == "APPROVED" and args.gate in ("HUMAN", "REVIEWER", "LEAD"):
            _instance_self = (_kind == "instance" and args.gate == "LEAD"
                              and _self_gate)
            if not inspector_explicit:
                raise SystemExit(
                    f"error: {args.gate} APPROVED for {args.ticket} with an active "
                    f"lease requires an explicit --inspector (a recorded claim, "
                    "not authentication) distinct from claim holder "
                    f"{_lease['holder']!r} — the default inspector does not count")
            if _is_self and not _instance_self:
                raise SystemExit(f"error: {args.gate} inspector {inspector!r} is the "
                                 f"claim holder for {args.ticket} — inspector must differ from holder")
            # Mapped / evidence honesty applies once seats are registered;
            # legacy unregistered flows keep the name-only rule.
            if _has_table(conn, "agent_profile") and conn.execute(
                    "SELECT 1 FROM agent_profile LIMIT 1").fetchone():
                if inspector_id is None:
                    raise SystemExit(
                        f"error: {args.gate} APPROVED inspector {inspector!r} is not "
                        "mapped to agent_profile (seat_id or display_name) for "
                        f"{args.ticket}")
                if _has_table(conn, "evidence") and not conn.execute(
                        "SELECT 1 FROM evidence WHERE ticket_id = ? LIMIT 1",
                        (args.ticket,)).fetchone():
                    _latest = _latest_checkpoint_state(conn, args.ticket)
                    if not (_latest and _latest.get("policy") == "light"):
                        raise SystemExit(
                            f"error: {args.gate} APPROVED for {args.ticket} requires "
                            "at least one evidence row (explicit light-policy "
                            "latest checkpoint is evidence-optional)")
        _iid_value = inspector_id if _inspector_id_nullable(conn) \
            else (inspector_id or "")
        _at = _fmt_iso(parse_at(args.at, tz=configured_timezone(args))) \
            if args.at else now_sgt()
        # auto_close (2C): an APPROVED gate re-hashes every latest-per-path
        # evidence file BEFORE any gate insert, in the same transaction
        # as the gate. A failure raises here — no gate row, ticket open.
        _auto_close = _ticket_auto_close(conn, args.ticket)
        _stage_done = _latest_checkpoint_stage(conn, args.ticket) == "done"
        if _auto_close and args.outcome == "APPROVED":
            _bad = _evidence_rehash_failure(conn, args.ticket)
            if _bad:
                raise SystemExit(
                    f"error: auto_close rehash failed for {args.ticket}: "
                    f"evidence:{_bad[0]['id']} {_bad[1]} — no gate recorded")
        if _has_column(conn, "ticket_gate", "fence") and has_iid:
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor, fence, inspector_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome, _at,
                 args.verbatim, args.decision_md_anchor, fence, _iid_value))
        elif _has_column(conn, "ticket_gate", "fence"):
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor, fence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome, _at,
                 args.verbatim, args.decision_md_anchor, fence))
        elif has_iid:
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor, inspector_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome, _at,
                 args.verbatim, args.decision_md_anchor, _iid_value))
        else:
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome, _at,
                 args.verbatim, args.decision_md_anchor))
        # auto_close: stage done + rehash passed (checked above) closes
        # in this same transaction; stage not done records the gate and
        # stays open — not an error. auto_close=0 is untouched.
        _auto_closed = False
        if _auto_close and args.outcome == "APPROVED" and _stage_done:
            conn.execute(
                "UPDATE ticket SET status = 'PASS', gate = ?, "
                "closed_date = ? WHERE id = ?",
                (args.gate,
                 fmt_in(datetime.fromisoformat(_at),
                        configured_timezone(args))[:10], args.ticket))
            if _lease:
                conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                             (_at, _lease["id"]))
            _auto_closed = True
        conn.commit()
    print(f"gate {args.outcome} recorded for {args.ticket} "
          f"(gate={args.gate} inspector={inspector} fence={fence})"
          + (" auto-closed" if _auto_closed else ""))



def _fts_query(query: str) -> str:
    if any(c in query for c in '"*:^') or any(
            t in ("AND", "OR", "NOT", "NEAR") for t in query.split()):
        return query
    return " ".join(f'"{t}"' for t in query.split())



def cmd_precedents(args):
    kinds = ("episode", "decision") if args.kind == "all" else (args.kind,)
    hits = []
    with db_conn(_resolve_db(args)) as conn:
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

