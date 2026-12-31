"""kranial.cleanup — Preview-first inventory cleanup with archive/delete execution.

Safety-first: `preview` is always dry-run and writes only the manifest file;
`execute` acts only from an approved manifest whose hashes still match disk.
Leaf-ish module: raw SQL against existing tables only (no lifecycle/agents
imports), so it stays independently testable with a scratch DB.
"""
import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import _config_home, _resolve_db, default_db_path, load_config, layout_dirs
from .db import _has_column, _has_table, _ro_conn_ctx, db_conn, user_version
from .project import _project_db_path, _project_home_ready
from .timeutil import now_sgt, now_utc_dt, resolve_tz

CATEGORIES = ("active-use", "keep", "archive", "delete-eligible", "unknown")
SELECTIONS = ("keep", "archive", "delete", "unselected")
_CONFIG_DIR_KEYS = ("data_dir", "shared_dir", "jobs_dir", "backup_dir", "archive_dir")
_LAYOUT_SUBDIRS = ("data", "workspace", "evidence", "archives", "backups", "shared")


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _refuse(message: str):
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def _resolve(path) -> Path:
    return Path(path).expanduser().resolve()


def _norm_key(path) -> str:
    """Case-folded, forward-slash resolved key for path equality on Windows."""
    try:
        return _resolve(path).as_posix().casefold()
    except (OSError, RuntimeError):
        return str(path).replace("\\", "/").casefold()


def _within(path: Path, root: Path) -> bool:
    try:
        return _resolve(path).is_relative_to(_resolve(root))
    except (OSError, RuntimeError):
        return False


def _reparse_attrs(path: Path):
    """Windows file attributes via GetFileAttributesW, or None off-Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    except Exception:
        return None
    return None if attrs in (None, 0xFFFFFFFF) else attrs


def _is_link(path: Path) -> bool:
    try:
        if os.path.islink(str(path)):
            return True
    except OSError:
        pass
    attrs = _reparse_attrs(path)
    return bool(attrs and attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _kind_of(path: Path) -> str:
    if _is_link(path):
        # A Windows junction is a reparse point to a directory that
        # os.path.islink() does not report; a real symlink uses S_ISLNK.
        try:
            if os.name == "nt" and not os.path.islink(str(path)) and path.is_dir():
                return "junction"
        except OSError:
            pass
        return "symlink"
    return "directory" if path.is_dir() else "file"


def _mtime_iso(path: Path) -> str:
    try:
        dt = datetime.fromtimestamp(path.lstat().st_mtime, tz=resolve_tz())
    except OSError:
        dt = now_utc_dt()
    return dt.isoformat(timespec="seconds")


def _match_pattern(pattern: str, *candidates: str) -> bool:
    pat = pattern.casefold()
    for cand in candidates:
        if fnmatch.fnmatchcase(cand.casefold(), pat):
            return True
    return False


def _is_exact_pattern(pattern: str) -> bool:
    return not any(ch in pattern for ch in "*?[")


def _compute_forbidden(home: Path, db: Path) -> list[Path]:
    home_r = _resolve(home)
    forbidden = {
        _resolve(Path(home.anchor)),
        _resolve(Path.home()),
        _resolve(Path.home() / ".kranial"),
        _resolve(Path.home() / ".kranial" / "data" / "kranial.sqlite"),
        _resolve(db),
        home_r,
        home_r / "config.json",
    }
    try:
        forbidden.add(_resolve(default_db_path()))
    except OSError:
        pass
    try:
        forbidden.add(_resolve(_project_db_path(home_r)))
    except Exception:
        pass
    return sorted(forbidden, key=lambda p: p.as_posix())


def resolve_roots(home, db, explicit_roots=None, config=None, db_ref_dirs=None):
    """Derive scan roots. Returns (roots, forbidden, out_of_scope_refs).

    Order: explicit --root, then existing home-layout subdirectories, then
    config-defined dirs (only when inside the home), then DB-derived parent
    directories (only when inside an already-accepted root or the home).
    """
    home_r = _resolve(home)
    db_r = _resolve(db)
    forbidden = _compute_forbidden(home_r, db_r)
    forbidden_keys = {_norm_key(p) for p in forbidden}

    def _check_root(root: Path, explicit: bool):
        r = _resolve(root)
        if r == _resolve(Path(r.anchor)):
            _refuse(f"refused: root {r} is the filesystem root")
        if r == _resolve(Path.home()) or _norm_key(r) in {_norm_key(Path.home())}:
            _refuse(f"refused: root {r} is the user home")
        if _within(r, Path.home() / ".kranial"):
            _refuse(f"refused: root {r} is inside the default/global home")
        if r == home_r:
            _refuse(f"refused: root {r} is the project home itself — "
                    "scan a sub-directory (data/, workspace/, evidence/, archives/, backups/, shared/)")
        if _within(home_r, r) and r != home_r:
            _refuse(f"refused: root {r} is an ancestor of the project home {home_r}")
        if not r.is_dir():
            _refuse(f"refused: root {r} is not an existing directory")
        return r

    roots: list[Path] = []
    seen: set[str] = set()

    def _add(r: Path, explicit: bool):
        r = _check_root(r, explicit)
        key = _norm_key(r)
        if key not in seen:
            seen.add(key)
            roots.append(r)
        return r

    for raw in explicit_roots or []:
        _add(Path(raw), explicit=True)

    if not explicit_roots:
        for name in _LAYOUT_SUBDIRS:
            cand = home_r / name
            if cand.is_dir():
                try:
                    _add(cand, explicit=False)
                except SystemExit:
                    continue

    cfg = config if config is not None else load_config(home_r)
    out_of_scope: list[str] = []
    if isinstance(cfg, dict):
        for key in _CONFIG_DIR_KEYS:
            value = cfg.get(key)
            if not value:
                continue
            try:
                cand = _resolve(value)
            except (OSError, RuntimeError):
                out_of_scope.append(str(value))
                continue
            if _within(cand, home_r) and cand.is_dir():
                try:
                    _add(cand, explicit=False)
                except SystemExit:
                    pass
            elif cand not in roots:
                out_of_scope.append(cand.as_posix())

    for raw in db_ref_dirs or []:
        if not raw:
            continue
        try:
            cand = _resolve(raw)
        except (OSError, RuntimeError):
            out_of_scope.append(str(raw))
            continue
        if cand.is_dir() and (_within(cand, home_r) or any(_within(cand, r) for r in roots)):
            try:
                _add(cand, explicit=False)
            except SystemExit:
                pass
        else:
            out_of_scope.append(cand.as_posix())

    if not roots:
        _refuse(f"no scan roots found under project home {home_r} — "
                "pass --root DIR or create a layout sub-directory "
                "(data/, workspace/, evidence/, archives/, backups/, shared/)")
    return roots, forbidden, out_of_scope


def _safe_rows(conn, sql, params=()):
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _active_leases(conn):
    rows = _safe_rows(
        conn,
        "SELECT ticket_id, holder, expires_at FROM lease "
        "WHERE released_at IS NULL AND expires_at > ? ORDER BY ticket_id",
        (now_sgt(),))
    return [{"ticket_id": r[0], "holder": r[1], "expires_at": r[2]} for r in rows]


def build_ref_index(conn, cross_dbs=None):
    """Index agent/evidence/job_folder/ticket/lease references once."""
    idx = {
        "agents": [], "evidence": [], "job_folders": [], "tickets": [],
        "leases": _active_leases(conn), "open_tickets": [],
        "evidence_by_key": {}, "job_by_key": {}, "ticket_by_id": {},
        "agent_path_keys": {},  # norm key -> list of agent row dicts
        "only_copy_ticket_ids": set(), "projects": [], "cross": [],
    }
    if _has_table(conn, "agent_profile"):
        cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")]
        wanted = [c for c in ("seat_id", "status", "soul_path", "agents_path",
                              "marker_target_path", "db_path", "marker_version")
                  if c in cols]
        if wanted:
            for r in _safe_rows(conn, f"SELECT {', '.join(wanted)} FROM agent_profile"):
                agent = {c: r[i] for i, c in enumerate(wanted)}
                idx["agents"].append(agent)
                for field in ("soul_path", "agents_path", "marker_target_path"):
                    if agent.get(field):
                        idx["agent_path_keys"].setdefault(_norm_key(agent[field]), []).append(agent)
    if _has_table(conn, "evidence"):
        for r in _safe_rows(conn, "SELECT id, ticket_id, path FROM evidence ORDER BY id"):
            item = {"id": r[0], "ticket_id": r[1], "path": r[2]}
            idx["evidence"].append(item)
            if r[2]:
                idx["evidence_by_key"].setdefault(_norm_key(r[2]), []).append(item)
    if _has_table(conn, "job_folder"):
        for r in _safe_rows(
                conn, "SELECT ticket_id, live_path, archive_path, only_copy FROM job_folder"):
            item = {"ticket_id": r[0], "live_path": r[1], "archive_path": r[2],
                    "only_copy": bool(r[3])}
            idx["job_folders"].append(item)
            if r[3]:
                idx["only_copy_ticket_ids"].add(r[0])
            for field in ("live_path", "archive_path"):
                if item[field]:
                    idx["job_by_key"].setdefault(_norm_key(item[field]), []).append(item)
    if _has_table(conn, "ticket"):
        for r in _safe_rows(conn, "SELECT id, status, working_folder FROM ticket ORDER BY id"):
            item = {"id": r[0], "status": r[1], "working_folder": r[2] or ""}
            idx["tickets"].append(item)
            idx["ticket_by_id"][r[0]] = item
            if r[1] in ("OPEN", "HOLD"):
                idx["open_tickets"].append(item)
    for cross in cross_dbs or []:
        try:
            with _ro_conn_ctx(_resolve(cross)) as cconn:
                for r in _safe_rows(cconn, "SELECT seat_id, db_path FROM agent_profile"):
                    idx["cross"].append({"db": str(cross), "seat_id": r[0], "db_path": r[1]})
                for r in _safe_rows(cconn, "SELECT id, ticket_id, path FROM evidence"):
                    idx["cross"].append({"db": str(cross), "evidence_id": r[0],
                                         "ticket_id": r[1], "path": r[2]})
        except (SystemExit, sqlite3.Error, OSError):
            idx["cross"].append({"db": str(cross), "unreadable": True})
    return idx


def _db_ref_dirs(conn):
    dirs = set()
    if _has_table(conn, "evidence"):
        for r in _safe_rows(conn, "SELECT path FROM evidence"):
            if r[0]:
                try:
                    dirs.add(str(Path(r[0]).expanduser().parent))
                except (OSError, RuntimeError):
                    pass
    if _has_table(conn, "job_folder"):
        for r in _safe_rows(conn, "SELECT live_path, archive_path FROM job_folder"):
            for value in r:
                if value:
                    try:
                        dirs.add(str(Path(value).expanduser().parent))
                    except (OSError, RuntimeError):
                        pass
    if _has_table(conn, "ticket"):
        for r in _safe_rows(conn, "SELECT working_folder FROM ticket"):
            if r[0]:
                dirs.add(r[0])
    return sorted(dirs)


def classify_entry(entry, refs, ctx):
    """Return (category, reason, refs_out, active_use) for one scanned entry."""
    path = Path(entry["path"])
    key = _norm_key(path)
    root = ctx.get("root")
    forbidden_keys = ctx.get("forbidden_keys", set())
    db_key = _norm_key(ctx["db_path"]) if ctx.get("db_path") else None
    home_key = _norm_key(ctx["home"]) if ctx.get("home") else None
    config_key = _norm_key(Path(ctx["home"]) / "config.json") if ctx.get("home") else None

    refs_out = {"ticket_ids": [], "evidence_ids": [], "agent_ids": [],
                "projects": [], "marker_target": False, "in_evidence": False,
                "only_copy": False, "only_copy_heuristic": False}
    open_ids = {t["id"] for t in refs.get("open_tickets", [])}
    lease_tickets = {l["ticket_id"] for l in refs.get("leases", [])}

    def _mark_ticket(tid):
        if tid and tid not in refs_out["ticket_ids"]:
            refs_out["ticket_ids"].append(tid)

    def _active(affected, recommendation):
        return {"first_flagged": True, "affected": affected,
                "recommendation": recommendation}

    # Evidence / job_folder exact matches first (collect refs before deciding).
    for ev in refs.get("evidence_by_key", {}).get(key, []):
        refs_out["in_evidence"] = True
        refs_out["evidence_ids"].append(ev["id"])
        _mark_ticket(ev["ticket_id"])
    for jf in refs.get("job_by_key", {}).get(key, []):
        _mark_ticket(jf["ticket_id"])
        if jf["only_copy"]:
            refs_out["only_copy"] = True
    for ticket in refs.get("tickets", []):
        wf = ticket.get("working_folder")
        if wf and (key == _norm_key(wf) or _within(path, wf)):
            _mark_ticket(ticket["id"])

    # SQLite sidecars (-shm/-wal) of a live database: never selectable,
    # never delete-eligible — deleting one corrupts the database it
    # belongs to, even when the database itself is a forbidden target.
    _name_lower = Path(entry["path"]).name.lower()
    if entry.get("kind") == "file" and (_name_lower.endswith("-shm") or _name_lower.endswith("-wal")):
        return ("active-use", "SQLite sidecar (-shm/-wal) — never delete-eligible; "
                "belongs to a live database", refs_out,
                _active([{"type": "db", "id": entry["path"]}],
                        "checkpoint/close the database first; never delete a sidecar in place"))

    # Forbidden: DB, config, home itself, global home/DB, filesystem root.
    if key in forbidden_keys or key == db_key or key == config_key or key == home_key:
        if key == db_key:
            return ("active-use", "project database — forbidden target, never selectable",
                    refs_out, _active([{"type": "db", "id": str(ctx.get("db_path"))}],
                                      "back up the database first; never delete it in place"))
        if key == config_key:
            return ("active-use", "project config — forbidden target, never selectable",
                    refs_out, _active([{"type": "config", "id": "config.json"}],
                                      "edit config in place; never delete it in place"))
        if key == home_key:
            return ("active-use", "project home itself — forbidden delete target",
                    refs_out, _active([{"type": "project", "id": str(ctx.get("home"))}],
                                      "remove sub-directories individually; never the home itself"))
        return ("active-use", "forbidden path (filesystem root, user home, or default/global location)",
                refs_out, _active([{"type": "project", "id": str(path)}],
                                  "choose a root inside the project home"))

    # Agent marker / soul / agents paths.
    for agent in refs.get("agent_path_keys", {}).get(key, []):
        refs_out["agent_ids"].append(agent.get("seat_id", ""))
        refs_out["marker_target"] = True
        if agent.get("status") in ("ACTIVE", "IDLE", "PAUSED"):
            return ("active-use",
                    f"seat injection target of registered agent {agent.get('seat_id')}",
                    refs_out,
                    _active([{"type": "agent", "id": agent.get("seat_id", "")}],
                            f"decommission agent {agent.get('seat_id')}, or port/reassign "
                            f"this file under the active project, then re-preview"))
    # Cross-project: candidate is another DB's file or under its parent home.
    for cross in refs.get("cross", []):
        if cross.get("db_path") and key == _norm_key(cross["db_path"]):
            refs_out["projects"].append(cross["db"])
            return ("active-use", f"database referenced by another project ({cross['db']})",
                    refs_out, _active([{"type": "project", "id": cross["db"]}],
                                      "port or reassign this file under the active project, then re-preview"))
        if cross.get("path") and key == _norm_key(cross["path"]):
            refs_out["projects"].append(cross["db"])
            refs_out["evidence_ids"].append(cross.get("evidence_id"))
            _mark_ticket(cross.get("ticket_id"))

    # Agent db_path parent-home config/db files.
    for agent in refs.get("agents", []):
        if agent.get("db_path") and key == _norm_key(agent["db_path"]) \
                and agent.get("status") in ("ACTIVE", "IDLE", "PAUSED"):
            refs_out["agent_ids"].append(agent.get("seat_id", ""))
            return ("active-use", f"database of registered agent {agent.get('seat_id')}",
                    refs_out,
                    _active([{"type": "agent", "id": agent.get("seat_id", "")}],
                            f"decommission agent {agent.get('seat_id')}, then re-preview"))

    if entry.get("kind") in ("symlink", "junction"):
        target = entry.get("target")
        if target and root and not _within(Path(target), root):
            return ("unknown", f"symlink/junction escapes its root — target {target}; never followed",
                    refs_out, None)
        return ("unknown", f"symlink/junction — target {target or 'unknown'}; listed, not followed",
                refs_out, None)

    # Evidence / ticket refs.
    if refs_out["in_evidence"] or refs_out["ticket_ids"]:
        if any(t in open_ids or t in lease_tickets for t in refs_out["ticket_ids"]):
            return ("active-use", "referenced by an open or leased ticket: "
                    + ", ".join(sorted(set(refs_out["ticket_ids"]))),
                    refs_out,
                    _active([{"type": "agent", "id": t} for t in sorted(set(refs_out["ticket_ids"]))],
                            "release/close the ticket or reassign its working folder, then re-preview"))
        return ("keep", "referenced by evidence/ticket: "
                + ", ".join(sorted(set(refs_out["ticket_ids"]))), refs_out, None)

    # Only-copy: recorded flag or heuristic (single root, no refs, not archive/backup).
    rel_lower = entry.get("rel_path", "").replace("\\", "/").lower()
    if refs_out["only_copy"] or any(
            jf["ticket_id"] in refs.get("only_copy_ticket_ids", set())
            for jf in refs.get("job_folders", [])):
        return ("keep", "only copy — defaults to keep", refs_out, None)
    if not refs_out["ticket_ids"] and not refs_out["evidence_ids"] \
            and not rel_lower.startswith(("archives/", "backups/")) \
            and ctx.get("root_count", 1) == 1:
        refs_out["only_copy_heuristic"] = True
        return ("keep", "only copy (heuristic: single root, no references) — defaults to keep",
                refs_out, None)
    if key in refs.get("deep_paths", set()):
        return ("keep", "referenced by a checkpoint outputs_so_far entry (--deep)", refs_out, None)

    if rel_lower.startswith(("archives/", "backups/")):
        return ("archive", "already under archives/ or backups/", refs_out, None)
    if entry.get("kind") == "directory":
        return ("delete-eligible", "empty directory (deleted only when empty)", refs_out, None)
    return ("delete-eligible", "no active references found", refs_out, None)


def scan_inventory(roots, refs, include=None, exclude=None, skip_paths=None, ctx=None):
    """Walk roots (no symlink descent) and classify every candidate."""
    ctx = ctx or {}
    ctx = dict(ctx)
    ctx.setdefault("root_count", len(roots))
    skip_keys = {_norm_key(p) for p in (skip_paths or [])}
    entries = []
    for root in roots:
        root_r = _resolve(root)
        ctx["root"] = root_r
        for dirpath, dirnames, filenames in os.walk(root_r, followlinks=False):
            dirnames.sort()
            filenames.sort()
            kept_dirs = []
            for name in dirnames:
                full = Path(dirpath) / name
                if _is_link(full):
                    entries.append(_scan_link(full, root_r, refs, ctx))
                elif not _within(full, root_r):
                    continue
                else:
                    kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in filenames:
                full = Path(dirpath) / name
                if _norm_key(full) in skip_keys:
                    continue
                try:
                    rel = full.resolve().relative_to(root_r).as_posix()
                except (ValueError, OSError, RuntimeError):
                    rel = Path(name).as_posix()
                if exclude and any(_match_pattern(p, rel, full.as_posix(), _norm_key(full))
                                   for p in exclude):
                    continue
                if include and not any(_match_pattern(p, rel, full.as_posix(), _norm_key(full))
                                       for p in include):
                    continue
                if _is_link(full):
                    entries.append(_scan_link(full, root_r, refs, ctx))
                else:
                    entries.append(_scan_file(full, root_r, refs, ctx))
            # Empty directories (non-link, no children after pruning).
            if not dirnames and not filenames and Path(dirpath) != root_r:
                full = Path(dirpath)
                if not _is_link(full) and _within(full, root_r):
                    entries.append(_scan_dir(full, root_r, refs, ctx))
    entries.sort(key=lambda e: e["path"].casefold())
    return entries


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(_resolve(root)).as_posix()
    except (ValueError, OSError, RuntimeError):
        return path.name


def _finish_entry(entry, refs, ctx):
    category, reason, refs_out, active_use = classify_entry(entry, refs, ctx)
    entry["category"] = category
    entry["reason"] = reason
    entry["refs"] = refs_out
    entry["active_use"] = active_use
    entry["selection"] = _default_selection(entry)
    entry["user_override"] = None
    entry["entry_sha256"] = _entry_hash(entry)
    return entry


def _default_selection(entry) -> str:
    return {"active-use": "keep", "keep": "keep", "archive": "archive",
            "delete-eligible": "unselected", "unknown": "unselected"}[entry["category"]]


def _scan_file(path: Path, root: Path, refs, ctx):
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    entry = {"path": path.resolve().as_posix(), "rel_path": _rel_posix(path, root),
             "root": _resolve(root).as_posix(), "kind": "file", "size_bytes": size,
             "mtime": _mtime_iso(path), "target": None}
    return _finish_entry(entry, refs, ctx)


def _scan_dir(path: Path, root: Path, refs, ctx):
    entry = {"path": path.resolve().as_posix(), "rel_path": _rel_posix(path, root),
             "root": _resolve(root).as_posix(), "kind": "directory", "size_bytes": 0,
             "mtime": _mtime_iso(path), "target": None}
    return _finish_entry(entry, refs, ctx)


def _scan_link(path: Path, root: Path, refs, ctx):
    try:
        target = os.readlink(str(path))
    except OSError:
        target = ""
    resolved_target = ""
    try:
        resolved_target = (path.resolve()).as_posix()
    except (OSError, RuntimeError):
        resolved_target = target
    try:
        size = path.lstat().st_size
    except OSError:
        size = 0
    entry = {"path": path.as_posix(), "rel_path": _rel_posix(path, root),
             "root": _resolve(root).as_posix(), "kind": _kind_of(path),
             "size_bytes": size, "mtime": _mtime_iso(path), "target": resolved_target}
    return _finish_entry(entry, refs, ctx)


def _entry_hash(entry) -> str:
    facts = {"path": entry["path"], "size_bytes": entry["size_bytes"],
             "mtime": entry["mtime"], "kind": entry["kind"],
             "category": entry["category"], "refs": entry["refs"]}
    return _sha256_text(_canonical(facts))


def _apply_selection(entries, keep=None, delete=None, archive=None):
    """keep > active-use first-flag block > delete/archive patterns > default."""
    for entry in entries:
        candidates = (entry["rel_path"], entry["path"], _norm_key(entry["path"]))
        selected = None
        if archive and any(_match_pattern(p, *candidates) for p in archive):
            selected = "archive"
        if delete and any(_match_pattern(p, *candidates) for p in delete):
            selected = "delete"  # delete patterns win over archive when both match
        if selected is not None:
            if entry["category"] == "active-use":
                selected = "keep"
                if "blocked" not in entry["reason"]:
                    entry["reason"] += "; delete-selection blocked on first preview (active-use)"
            elif entry["refs"].get("only_copy") or entry["refs"].get("only_copy_heuristic"):
                if not any(_is_exact_pattern(p) and _match_pattern(p, *candidates)
                           for p in (delete or [])):
                    selected = "keep" if selected == "delete" else selected
                    if selected == "keep":
                        entry["reason"] += "; glob delete does not select only-copy material"
            entry["selection"] = selected
        if keep and any(_match_pattern(p, *candidates) for p in keep):
            entry["user_override"] = "keep"
            entry["selection"] = "keep"


def _inventory_hash(manifest_like) -> str:
    stripped = []
    for entry in sorted(manifest_like["entries"], key=lambda e: e["path"].casefold()):
        copy = {k: v for k, v in entry.items() if k not in ("selection", "user_override")}
        stripped.append(copy)
    payload = {"schema_version": manifest_like["schema_version"],
               "project_home": manifest_like["project_home"],
               "db_path": manifest_like["db_path"],
               "roots": manifest_like["roots"], "mode": manifest_like["mode"],
               "entries": stripped}
    return _sha256_text(_canonical(payload))


def _compute_totals(entries) -> dict:
    counts, bytes_by = {}, {}
    for entry in entries:
        counts[entry["category"]] = counts.get(entry["category"], 0) + 1
        bytes_by[entry["category"]] = bytes_by.get(entry["category"], 0) + entry["size_bytes"]
    selected_delete = sum(e["size_bytes"] for e in entries if e["selection"] == "delete")
    selected_archive = sum(e["size_bytes"] for e in entries if e["selection"] == "archive")
    return {"counts_by_category": counts, "bytes_by_category": bytes_by,
            "bytes_selected_archive": selected_archive,
            "bytes_selected_delete": selected_delete,
            "bytes_to_free_if_delete": selected_delete,
            "bytes_to_move_if_archive": selected_archive}


def write_preview(home, db, roots, forbidden, entries, mode, out_path,
                  blockers, out_of_scope=None, db_ref_dirs=None):
    """Assemble, hash, and write a preview manifest. Returns the manifest."""
    manifest = {
        "schema_version": 1,
        "generated_at": now_sgt(),
        "project_home": _resolve(home).as_posix(),
        "db_path": _resolve(db).as_posix(),
        "roots": sorted({e["root"] for e in entries} | {_resolve(r).as_posix() for r in roots}),
        "forbidden": [p.as_posix() for p in forbidden],
        "mode": mode,
        "blockers": blockers,
        "out_of_scope": out_of_scope or [],
        "entries": entries,
        "totals": _compute_totals(entries),
    }
    manifest["inventory_sha256"] = _inventory_hash(manifest)
    manifest["manifest_sha256"] = _sha256_text(
        _canonical({k: v for k, v in manifest.items() if k != "manifest_sha256"}))
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def _load_manifest(manifest_path) -> dict:
    path = Path(manifest_path)
    if not path.is_file():
        _refuse(f"manifest not found: {path} — no manifest, no deletion")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        _refuse(f"manifest unreadable: {path} ({exc})")
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        _refuse(f"unsupported manifest schema in {path}")
    recorded = manifest.get("manifest_sha256")
    recomputed = _sha256_text(_canonical(
        {k: v for k, v in manifest.items() if k != "manifest_sha256"}))
    if recorded != recomputed:
        _refuse("manifest hash mismatch — manifest changed after preview; re-preview")
    return manifest


def verify_manifest(manifest_path, *, db=None, home=None):
    """Validate hash, then re-stat selected entries against disk.

    Returns (manifest, skipped) where skipped holds paths already
    archived/deleted on a previous run of this manifest.
    """
    manifest = _load_manifest(manifest_path)
    if _inventory_hash(manifest) != manifest.get("inventory_sha256"):
        _refuse("inventory hash mismatch — manifest changed after preview; re-preview")
    if manifest.get("mode") is None:
        _refuse("manifest has no mode recorded — re-preview with --mode archive|delete")
    mode = manifest["mode"]
    skipped = set()
    offenders = []
    for entry in manifest["entries"]:
        if entry.get("selection") not in ("archive", "delete"):
            continue
        path = Path(entry["path"])
        if not path.exists() and not _is_link(path):
            if mode == "delete":
                skipped.add(entry["path"])
                continue
            dest = _archive_dest(home or manifest.get("project_home"), manifest, entry)
            if dest is not None and dest.exists():
                skipped.add(entry["path"])
                continue
            offenders.append(entry["path"])
            continue
        try:
            fresh = {"path": entry["path"],
                     "size_bytes": path.lstat().st_size if _is_link(path) else path.stat().st_size,
                     "mtime": _mtime_iso(path),
                     "kind": _kind_of(path) if _is_link(path) else
                             ("directory" if path.is_dir() else "file"),
                     "category": entry["category"], "refs": entry["refs"]}
        except OSError:
            offenders.append(entry["path"])
            continue
        if _sha256_text(_canonical(fresh)) != entry.get("entry_sha256"):
            offenders.append(entry["path"])
    if offenders:
        _refuse("stale manifest — changed or missing on disk: "
                + ", ".join(sorted(set(offenders))) + "; re-preview")
    return manifest, skipped


def _archive_dest(home, manifest, entry):
    if home is None:
        return None
    return Path(home) / "archives" / f"cleanup-{manifest['generated_at'][:10]}-" \
        f"{manifest['manifest_sha256'][:12]}" / entry["rel_path"]


def execute_manifest(manifest, mode, *, home, db, confirm_active_use=None,
                     allow_open_tickets=False, manifest_path=None, skipped=None,
                     executing_ticket=None):
    """Execute an approved manifest. Returns a result dict; writes the audit ledger."""
    if mode != manifest.get("mode"):
        _refuse(f"mode mismatch: preview recorded {manifest.get('mode')!r}, "
                f"execute asked for {mode!r} — re-preview with the chosen mode")
    home_r = _resolve(home)
    db_r = _resolve(db)
    started_at = now_sgt()
    with _ro_conn_ctx(db_r) as conn:
        if not _has_table(conn, "ticket") or not _has_table(conn, "cleanup_run"):
            _refuse("cleanup ledger missing — run `kranial migrate` first")
        leases = _active_leases(conn)
        open_tickets = []
        if _has_table(conn, "ticket"):
            for r in _safe_rows(conn, "SELECT id, status, working_folder FROM ticket "
                                      "WHERE status IN ('OPEN','HOLD')"):
                open_tickets.append({"ticket_id": r[0], "status": r[1],
                                     "working_folder": r[2] or ""})
    # The executing ticket's own lease never blocks its own cleanup;
    # every other active lease still blocks (release/heartbeat first).
    blocking = [l for l in leases if l["ticket_id"] != executing_ticket]
    if blocking:
        _refuse("active lease(s) block execution: "
                + ", ".join(f"{l['ticket_id']} ({l['holder']}, until {l['expires_at']})"
                            for l in blocking)
                + " — wait, heartbeat, or release first")

    selected = [e for e in manifest["entries"] if e.get("selection") in ("archive", "delete")]
    confirm_keys = {_norm_key(p) for p in (confirm_active_use or [])}
    for entry in selected:
        if entry.get("active_use") is not None and _norm_key(entry["path"]) not in confirm_keys:
            _refuse(f"active-use file needs --confirm-active-use {entry['path']} "
                    f"(first flagged: {entry.get('reason', '')})")
        if _norm_key(entry["path"]) in {_norm_key(p) for p in
                                       _compute_forbidden(home_r, db_r)} \
                and not entry.get("active_use"):
            _refuse(f"forbidden path never selectable: {entry['path']}")
    if not allow_open_tickets:
        for ticket in open_tickets:
            wf = ticket["working_folder"]
            if wf and any(_within(Path(e["path"]), wf) or _within(Path(wf), Path(e["path"]))
                          for e in selected):
                _refuse(f"open ticket {ticket['ticket_id']} intersects the selection — "
                        "pass --allow-open-tickets to acknowledge (loud warning)")

    skipped = skipped or set()
    rows = []
    bytes_freed = 0
    bytes_moved = 0
    archive_dir = None
    for entry in sorted(manifest["entries"], key=lambda e: e["path"].casefold()):
        selection = entry.get("selection")
        path = Path(entry["path"])
        if selection == "keep":
            rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                         "action": "keep", "size_bytes": entry["size_bytes"],
                         "archive_path": None, "error": None})
            continue
        if selection == "unselected":
            rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                         "action": "skipped", "size_bytes": entry["size_bytes"],
                         "archive_path": None, "error": None})
            continue
        if entry["path"] in skipped:
            rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                         "action": "skipped", "size_bytes": entry["size_bytes"],
                         "archive_path": (_archive_dest(home_r, manifest, entry).as_posix()
                                          if mode == "archive" else None),
                         "error": None})
            continue
        # Re-resolve immediately before acting (TOCTOU guard).
        try:
            resolved = path.resolve()
            if not any(resolved.is_relative_to(_resolve(r)) for r in manifest["roots"]):
                raise OSError(f"path escaped its root: {path} -> {resolved}")
        except (OSError, RuntimeError) as exc:
            rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                         "action": "failed", "size_bytes": entry["size_bytes"],
                         "archive_path": None, "error": str(exc)})
            continue
        try:
            if mode == "archive":
                dest = _archive_dest(home_r, manifest, entry)
                archive_dir = Path(home_r) / "archives" / f"cleanup-{manifest['generated_at'][:10]}-{manifest['manifest_sha256'][:12]}"
                if dest.exists():
                    raise FileExistsError(f"destination already exists: {dest}")
                size = path.lstat().st_size if _is_link(path) else path.stat().st_size
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(dest))
                bytes_moved += size
                rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                             "action": "archive", "size_bytes": size,
                             "archive_path": dest.as_posix(), "error": None})
            else:
                if _is_link(path) or path.is_file():
                    size = path.lstat().st_size
                    path.unlink()
                    bytes_freed += size
                elif path.is_dir():
                    if any(path.iterdir()):
                        raise OSError("directory not empty — only empty directories are deleted")
                    path.rmdir()
                    size = 0
                else:
                    raise FileNotFoundError(f"missing: {path}")
                rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                             "action": "delete", "size_bytes": size,
                             "archive_path": None, "error": None})
        except Exception as exc:  # per-file failure: record, continue, never roll back
            rows.append({"path": entry["path"], "rel_path": entry["rel_path"],
                         "action": "failed", "size_bytes": entry["size_bytes"],
                         "archive_path": None, "error": str(exc)})

    if mode == "archive" and archive_dir is not None:
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    attempted = [r for r in rows if r["action"] in ("archive", "delete", "failed")]
    failed = [r for r in rows if r["action"] == "failed"]
    if failed and len(failed) == len(attempted) and attempted:
        status = "failed"
    elif failed:
        status = "partial"
    else:
        status = "ok"
    counts = {}
    for row in rows:
        counts[row["action"]] = counts.get(row["action"], 0) + 1
    bytes_json = {"bytes_freed": bytes_freed, "bytes_moved": bytes_moved,
                  "bytes_selected_delete": manifest["totals"]["bytes_selected_delete"],
                  "bytes_selected_archive": manifest["totals"]["bytes_selected_archive"]}
    finished_at = now_sgt()
    with db_conn(db_r) as conn:
        cur = conn.execute(
            "INSERT INTO cleanup_run (started_at, finished_at, mode, manifest_path, "
            "manifest_sha256, status, counts_json, bytes_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (started_at, finished_at, mode, str(manifest_path or ""),
             manifest["manifest_sha256"], status,
             _canonical(counts), _canonical(bytes_json)))
        run_id = cur.lastrowid
        for row in rows:
            conn.execute(
                "INSERT INTO cleanup_entry (run_id, path, rel_path, action, size_bytes, "
                "archive_path, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, row["path"], row["rel_path"], row["action"], row["size_bytes"],
                 row["archive_path"], row["error"]))
        conn.commit()
    return {"run_id": run_id, "status": status, "mode": mode,
            "manifest_sha256": manifest["manifest_sha256"],
            "counts": counts, "bytes_freed": bytes_freed, "bytes_moved": bytes_moved,
            "entries": rows}


# ---------------------------------------------------------------- handlers

def _resolve_home_for(args, *, require_ready):
    raw = getattr(args, "home", None)
    if raw:
        return _project_home_ready(raw) if require_ready else _resolve(raw)
    home = _config_home(None)
    if require_ready and not (_project_db_path(home)).is_file():
        _refuse(f"project home uninitialised: {home} — pass --home DIR "
                "or run `kranial project setup --home DIR` first")
    return _resolve(home)


def cmd_cleanup_preview(args):
    mode = getattr(args, "mode", None)
    explicit_roots = getattr(args, "root", None) or []
    home = _resolve_home_for(args, require_ready=not explicit_roots)
    db = _resolve_db(args)
    if not db.is_file():
        _refuse(f"db missing: {db} — run migrate first")
    with _ro_conn_ctx(db) as conn:
        if not _has_table(conn, "ticket"):
            _refuse("db not migrated — run `kranial migrate` first")
        refs = build_ref_index(conn, getattr(args, "cross_db", None) or [])
        ref_dirs = _db_ref_dirs(conn)
        if getattr(args, "deep", False) and _has_table(conn, "checkpoint"):
            _add_deep_refs(conn, refs)
        leases = _active_leases(conn)
        open_rows = _safe_rows(
            conn, "SELECT id, status, working_folder FROM ticket WHERE status IN ('OPEN','HOLD')")
    roots, forbidden, out_of_scope = resolve_roots(
        home, db, explicit_roots, config=load_config(home), db_ref_dirs=ref_dirs)
    ctx = {"home": home, "db_path": db,
           "forbidden_keys": {_norm_key(p) for p in forbidden}}
    entries = scan_inventory(
        roots, refs, include=getattr(args, "include", None) or [],
        exclude=getattr(args, "exclude", None) or [],
        skip_paths=[getattr(args, "out", None)] if getattr(args, "out", None) else [],
        ctx=ctx)
    _apply_selection(entries, keep=getattr(args, "keep", None) or [],
                      delete=getattr(args, "delete", None) or [],
                      archive=getattr(args, "archive", None) or [])
    # Open-ticket blockers: intersection computed after selection.
    selected_paths = [Path(e["path"]) for e in entries
                      if e.get("selection") in ("archive", "delete")]
    blockers = {"active_leases": leases, "open_tickets": []}
    for tid, status, wf in open_rows:
        intersects = bool(wf) and any(_within(p, wf) or _within(Path(wf), p)
                                      for p in selected_paths)
        blockers["open_tickets"].append(
            {"ticket_id": tid, "status": status, "intersects_selection": intersects})
    out = getattr(args, "out", None)
    if not out:
        stamp = now_sgt()[:10]
        out = str(home / "workspace" / f"cleanup-preview-{stamp}.json")
    manifest = write_preview(home, db, roots, forbidden, entries, mode, out,
                             blockers, out_of_scope=out_of_scope, db_ref_dirs=ref_dirs)
    if getattr(args, "json", False):
        print(json.dumps(manifest, indent=2, ensure_ascii=False))
    else:
        print(f"cleanup preview written: {out}")
        print(f"manifest_sha256: {manifest['manifest_sha256']}")
        print(f"inventory_sha256: {manifest['inventory_sha256']}")
        print(f"mode: {mode or 'null (re-preview with --mode archive|delete)'}")
        for category, count in sorted(manifest["totals"]["counts_by_category"].items()):
            print(f"  {category}: {count} entr(ies), "
                  f"{manifest['totals']['bytes_by_category'].get(category, 0)} bytes")
        print(f"  bytes_to_free_if_delete: {manifest['totals']['bytes_to_free_if_delete']}")
        print(f"  bytes_to_move_if_archive: {manifest['totals']['bytes_to_move_if_archive']}")
        if leases:
            print(f"  BLOCKER: active lease(s): "
                  + ", ".join(f"{l['ticket_id']} ({l['holder']}, until {l['expires_at']})"
                              for l in leases))
        for t in blockers["open_tickets"]:
            if t["intersects_selection"]:
                print(f"  WARNING: open ticket {t['ticket_id']} ({t['status']}) "
                      "intersects the selection — --allow-open-tickets required at execute")
    return 0


def _add_deep_refs(conn, refs):
    """Latest checkpoint per ticket: outputs_so_far paths (bounded, --deep only)."""
    seen = set()
    rows = _safe_rows(
        conn, "SELECT ticket_id, state_json FROM checkpoint ORDER BY ticket_id, seq DESC")
    for ticket_id, state_json in rows:
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        try:
            state = json.loads(state_json)
        except ValueError:
            continue
        for out in state.get("outputs_so_far", []) or []:
            path = out.get("path") if isinstance(out, dict) else None
            if path:
                refs.setdefault("deep_paths", set()).add(_norm_key(path))


def cmd_cleanup_execute(args):
    if not getattr(args, "confirm", False):
        _refuse("execute requires --confirm")
    if not getattr(args, "mode", None):
        _refuse("execute requires --mode archive|delete (recorded at preview time)")
    manifest_path = getattr(args, "manifest", None)
    home = _resolve_home_for(args, require_ready=False)
    db = _resolve_db(args)
    manifest, skipped = verify_manifest(manifest_path, db=db, home=home)
    result = execute_manifest(
        manifest, args.mode, home=home, db=db,
        confirm_active_use=getattr(args, "confirm_active_use", None) or [],
        allow_open_tickets=bool(getattr(args, "allow_open_tickets", False)
                                or getattr(args, "acknowledge_open_tickets", False)),
        manifest_path=manifest_path, skipped=skipped,
        executing_ticket=getattr(args, "ticket", None) or None)
    print(f"cleanup execute {result['status']}: run_id={result['run_id']} "
          f"mode={result['mode']} manifest_sha256={result['manifest_sha256']}")
    print(f"  counts: {json.dumps(result['counts'], sort_keys=True)}")
    print(f"  bytes_freed: {result['bytes_freed']}  bytes_moved: {result['bytes_moved']}")
    for row in result["entries"]:
        if row["action"] == "failed":
            print(f"  FAILED: {row['path']} — {row['error']}")
    if result["status"] == "partial":
        raise SystemExit(1)
    if result["status"] == "failed":
        raise SystemExit(1)
    return 0
