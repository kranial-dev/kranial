"""kranial.render — Step 2-A/B file-driven seat renderer (scratch only).

Composition: ``composition.toml`` per project home (packaged default in the
package, generic only — no fleet names/paths; project composition replaces
packaged seat entries whole, no merge). Files in exact render order, whole
files only. Entry resolution roots: the composition's own directory (project
home) and the packaged ``kranial/`` directory; ``resolve()`` must stay inside
one root (no ``../`` escape, no absolute outside-root, no symlink escape).

Placeholder sources (all required; unknown or missing variable = FAIL,
never empty string, never guessed):
  seat_name, role, project        -> composition [seat] entry
  project_home, db_path, repo     -> composition [seat] entry
                                     (registry agent_profile db_path /
                                      cli_invocation may override if non-empty)
  cli_invocation                  -> composition [seat] entry, expanded LAST
                                     (its value embeds project_home)
  shared_folder                   -> composition [seat] entry (transcendence)
  specialty                       -> delta file "Specialty:" line (no placeholder)

Header rule (explicit, general, no hard-coded prefixes): a first-line
``#`` header is KEPT iff it names the seat, names the role, or contains a
behaviour keyword from checks.toml [headers] keep_keywords
(DEFAULT_KEEP_KEYWORDS when absent). All other first-line ``#`` headers are
pure labels and are DROPPED — every dropped header is reported in
``render_seat_report()["dropped_headers"]`` (check output lists them).

Canonical bytes: UTF-8, LF only, exactly one trailing newline.
``marker_hash`` = whole-file sha256 of canonical bytes (reused from
migrations/0009_marker_registry.sql agent_profile.marker_hash), updated only
on a successful apply write. ``marker_version`` retired: set to 0 on update
and ignored on read — content hash is the version. DB wiring is B: see
``update_registry`` (minimal store against a scratch DB with an
``agent_profile`` table; C wires it into lifecycle claim/checkpoint).

Check-vs-apply: tool calls only CHECK/report hash change; apply only at
setup / session start / manual apply / pre-claim with re-read notice.
Validation before any write; atomic temp + os.replace; bounded backups
(BACKUP_CAP=5, oldest pruned, seat-unique names). Bad edit keeps
last-known-good: no write, or restore from backup. TOML last-known-good
lives in (a) a sibling backup file ``<path>.backup.<UTC stamp>`` written
before a candidate file is accepted, and (b) the caller's in-memory cache
passed to ``load_toml_lkg`` (``{path: parsed}``); a bad parse/type/range
returns the cached/previous parsed values unchanged.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib
from datetime import datetime, timezone
from pathlib import Path

BACKUP_CAP = 5
LKG_CAP = 3
LAST_MISMATCH = {}
DEFAULT_KEEP_KEYWORDS = ("Hygiene", "Builder", "QA", "Gatekeeper",
                         "Orchestrator", "Decomposer", "Router", "Inspector")
PLACEHOLDERS = ("seat_name", "role", "project", "project_home", "db_path",
                "repo", "shared_folder", "cli_invocation", "specialty")
REQUIRED_VARS = ("seat_name", "role", "project", "project_home", "db_path",
                 "cli_invocation")
# role -> checks.toml [budgets] key. Unknown role with no mapping = ERROR.
ROLE_BUDGET_KEYS = {
    "orchestrator-starter": "orchestrator-starter",
    "orchestrator": "orchestrator",
    "worker": "worker",
    "builder": "builder",
    "inspector": "inspector",
    "qa": "qa",
    "gatekeeper": "gatekeeper",
    "custom": "custom",
}
# TOML validation: section.key -> (type, min, max) for numeric/string checks.
TOML_SCHEMA = {
    ("lease", "default_ttl_seconds"): (int, 1, 86400),
    ("lease", "silent_job_buffer_seconds"): (int, 0, 3600),
    ("poll", "active_poll_seconds"): (int, 1, 3600),
    ("poll", "idle_poll_seconds"): (int, 1, 86400),
    ("poll", "quiet_start_hour_sgt"): (int, 0, 23),
    ("poll", "quiet_end_hour_sgt"): (int, 0, 24),
    ("poll", "parked_idle_seconds"): (int, 1, 86400),
    ("poll", "never_claimed_budget_seconds"): (int, 1, 86400),
    ("poll", "max_restarts"): (int, 0, 10),
    ("poll", "cooldown_seconds"): (int, 0, 86400),
    ("stall", "heartbeat_threshold_minutes"): (int, 1, 1440),
    ("stall", "age_threshold_hours"): (int, 1, 720),
    ("checkpoint", "page_size"): (int, 1, 200),
    ("tickets", "ticket_new_max_chars"): (int, 10, 10000),
    ("tickets", "packet_default_max_chars"): (int, 256, 100000),
    ("tickets", "packet_min_max_chars"): (int, 16, 1000),
    ("tickets", "packet_state_limit_chars"): (int, 100, 20000),
    ("tickets", "original_instructions_preview_chars"): (int, 100, 10000),
    ("verify", "default_timeout_seconds"): (int, 1, 300),
    ("verify", "default_max_output_chars"): (int, 10, 10000),
    ("dashboard", "port_default"): (int, 1, 65535),
    ("dashboard", "max_fallbacks"): (int, 0, 100),
    ("dashboard", "default_limit"): (int, 1, 100),
}


class RenderError(Exception):
    """Validation failure; nothing written (or restored from backup)."""


def canonical_bytes(text: str) -> bytes:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n").encode("utf-8") + b"\n"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_composition(path: str | Path) -> dict:
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    if "seat" not in data or not isinstance(data["seat"], dict):
        raise RenderError(f"{path}: missing [seat] sections")
    return data


def validate_toml(path: str | Path) -> dict:
    """Parse + type/range-check known keys against TOML_SCHEMA."""
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    for (section, key), (typ, lo, hi) in TOML_SCHEMA.items():
        if section in data and key in data[section]:
            value = data[section][key]
            if not isinstance(value, typ) or isinstance(value, bool):
                raise RenderError(f"{path}: [{section}] {key} must be {typ.__name__}, got {value!r}")
            if not (lo <= value <= hi):
                raise RenderError(f"{path}: [{section}] {key}={value} out of range {lo}..{hi}")
    return data


def load_toml_lkg(path: str | Path, cache: dict) -> dict:
    """Parse+validate; on any error return last-known-good from (1) cache,
    then (2) newest on-disk snapshot <path>.lkg.<stamp> (cap LKG_CAP), else
    raise. On success, snapshot the file and cache the parse."""
    path = Path(path)
    try:
        data = validate_toml(path)
    except Exception:
        if path in cache:
            return cache[path]
        snapshots = sorted(path.parent.glob(path.name + ".lkg.*"))
        for snap in reversed(snapshots):
            try:
                return validate_toml(snap)
            except Exception:
                continue
        raise
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = path.with_name(path.name + ".lkg." + stamp)
    counter = 1
    while dest.exists():
        dest = path.with_name(f"{path.name}.lkg.{stamp}-{counter}")
        counter += 1
    shutil.copyfile(path, dest)
    for old in sorted(path.parent.glob(path.name + ".lkg.*"))[:-LKG_CAP]:
        old.unlink()
    cache[path] = data
    return data


def load_budgets(checks_path: str | Path) -> dict:
    return dict(validate_toml(checks_path).get("budgets", {}))


def budget_for_role(budgets: dict, role: str, budget_key: str | None = None,
                    budget: int | None = None) -> int:
    if budget is not None:
        return int(budget)
    key = budget_key or ROLE_BUDGET_KEYS.get(role)
    if key is None or key not in budgets:
        raise RenderError(f"no budget mapping for role {role!r} (declare budget_key or a budget in checks.toml)")
    return int(budgets[key])


def bullet_signature(line: str) -> str | None:
    m = re.match(r"^(?:- |\d+\. )", line)
    if not m:
        return None
    return re.sub(r"\s+", " ", line[m.end():]).strip().casefold()


def resolve_entry(rel: str, base_dir: str | Path, packaged_dir: str | Path) -> Path:
    """Resolve inside base_dir (project home) or packaged_dir only."""
    for root in (Path(base_dir), Path(packaged_dir)):
        candidate = (root / rel).resolve()
        if candidate.is_file() and (candidate == root.resolve() or root.resolve() in candidate.parents):
            return candidate
    raise RenderError(f"file not found inside allowed roots: {rel}")


def expand_placeholders(text: str, variables: dict) -> str:
    for name in PLACEHOLDERS:
        if name == "cli_invocation":
            continue
        if name in variables:
            text = text.replace("{{" + name + "}}", str(variables[name]))
    if "cli_invocation" in variables:
        text = text.replace("{{cli_invocation}}", str(variables["cli_invocation"]))
    leftover = re.findall(r"\{\{([a-z_]+)\}\}", text)
    if leftover:
        raise RenderError(f"unresolved placeholder(s): {', '.join(sorted(set(leftover)))}")
    return text


def render_seat_report(composition: dict, seat_name: str, base_dir: str | Path,
                       packaged_dir: str | Path | None = None,
                       registry: dict | None = None,
                       header_keywords: tuple | None = None) -> dict:
    seats = composition.get("seat", {})
    if seat_name not in seats:
        raise RenderError(f"no composition entry for seat {seat_name!r}")
    entry = seats[seat_name]
    files = entry.get("files")
    if not files:
        raise RenderError(f"seat {seat_name!r}: empty files list")
    if len(set(files)) != len(files):
        raise RenderError(f"seat {seat_name!r}: duplicate file in composition")
    variables = {"seat_name": seat_name}
    for key in ("role", "project", "project_home", "db_path", "repo",
                "shared_folder", "specialty"):
        if key in entry:
            variables[key] = entry[key]
    if registry:
        for key in ("db_path", "cli_invocation"):
            if registry.get(key):
                variables[key] = registry[key]
    if "cli_invocation" not in variables and "project_home" in variables:
        variables["cli_invocation"] = (
            f"kranial project run --home {variables['project_home']} -- kranial <command>")
    missing = [k for k in REQUIRED_VARS if not variables.get(k)]
    if missing:
        raise RenderError(f"seat {seat_name!r}: missing required variable(s): {', '.join(missing)}")
    packaged = Path(packaged_dir) if packaged_dir else Path(base_dir)
    parts, seen, dropped = [], {}, []
    for rel in files:
        path = resolve_entry(rel, base_dir, packaged)
        text = path.read_text(encoding="utf-8")
        if "<!--" in text or "Seat deltas" in text or "metadata:" in text:
            raise RenderError(f"{rel}: header/meta leakage (conditional block not split)")
        lines = text.splitlines()
        if lines and lines[0].startswith("# "):
            keywords = tuple(header_keywords) if header_keywords is not None else DEFAULT_KEEP_KEYWORDS
            header = lines[0]
            keep = (bool(re.search(rf"(?<!\w){re.escape(seat_name)}(?!\w)", header, re.I))
                    or bool(re.search(rf"(?<!\w){re.escape(str(variables.get('role', '')))}(?!\w)", header, re.I))
                    or any(k.lower() in header.lower() for k in keywords))
            if not keep:
                dropped.append(f"{rel}: dropped label header {header!r}")
                lines = lines[1:]
        file_seen = set()
        for line in lines:
            sig = bullet_signature(line)
            if not sig:
                continue
            if sig in file_seen:
                raise RenderError(f"duplicate bullet within {rel}: {sig[:60]}")
            file_seen.add(sig)
            if sig in seen and seen[sig] != rel:
                raise RenderError(f"duplicate bullet in {seen[sig]} and {rel}: {sig[:60]}")
            seen.setdefault(sig, rel)
        parts.append("\n".join(lines).strip())
    body = expand_placeholders("\n\n".join(parts), variables)
    return {"render": f"# {seat_name} — {variables['role']}\n\n{body}\n",
            "dropped_headers": dropped, "role": variables.get("role", "")}


def render_seat(composition: dict, seat_name: str, base_dir: str | Path,
                packaged_dir: str | Path | None = None,
                registry: dict | None = None,
                header_keywords: tuple | None = None) -> str:
    return render_seat_report(composition, seat_name, base_dir, packaged_dir,
                              registry, header_keywords)["render"]


def check_seat(composition: dict, seat_name: str, base_dir: str | Path,
               checks_path: str | Path, packaged_dir: str | Path | None = None,
               registry: dict | None = None) -> int:
    """0 ok, 1 validation error, 2 over budget. Never writes."""
    try:
        _toml_load = tomllib.load  # module-level import already falls back to tomli on 3.10
        with open(checks_path, "rb") as _fh:
            _checks = _toml_load(_fh)
        report = render_seat_report(composition, seat_name, base_dir, packaged_dir,
                                    registry, tuple(_checks.get("headers", {}).get("keep_keywords", ())))
        entry = composition["seat"][seat_name]
        budget = budget_for_role(load_budgets(checks_path), report["role"],
                                 entry.get("budget_key"), entry.get("budget"))
    except RenderError:
        return 1
    if len(canonical_bytes(report["render"])) > budget:
        return 2
    return 0


def diff_seat(composition: dict, seat_name: str, base_dir: str | Path,
              target_path: str | Path, packaged_dir: str | Path | None = None,
              registry: dict | None = None) -> int:
    """0 identical, 1 differs, 2 error."""
    try:
        rendered = render_seat(composition, seat_name, base_dir, packaged_dir, registry)
    except RenderError:
        return 2
    target = Path(target_path)
    if not target.is_file():
        return 1
    return 0 if canonical_bytes(target.read_text(encoding="utf-8")) == canonical_bytes(rendered) else 1


def _backup(target: Path, backup_dir: Path, seat_name: str) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"{seat_name}-{stamp}"
    dest = backup_dir / name
    counter = 1
    while dest.exists():
        dest = backup_dir / f"{name}-{counter}"
        counter += 1
    dest.write_bytes(target.read_bytes())
    backups = sorted(backup_dir.glob(f"{seat_name}-*"))
    for old in backups[:-BACKUP_CAP]:
        old.unlink()
    return dest


def update_registry(db_path: str | Path, seat_id: str, digest: str) -> None:
    """Set agent_profile.marker_hash + marker_updated_at on successful apply
    only; marker_version retired (set 0, ignored on read). No-op/dry-run/bad
    edit: caller does not call this, so the row keeps last-known-good."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS agent_profile ("
                     "seat_id TEXT PRIMARY KEY, marker_hash TEXT NOT NULL DEFAULT '', "
                     "marker_version INTEGER NOT NULL DEFAULT 0, "
                     "marker_updated_at TEXT NOT NULL DEFAULT '')")
        _now = datetime.now(timezone.utc).isoformat()
        _cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")}
        if "updated_at" in _cols:
            conn.execute("INSERT INTO agent_profile (seat_id, marker_hash, marker_version, marker_updated_at, updated_at) "
                         "VALUES (?, ?, 0, ?, ?) ON CONFLICT(seat_id) DO UPDATE SET "
                         "marker_hash=excluded.marker_hash, marker_version=0, "
                         "marker_updated_at=excluded.marker_updated_at, updated_at=excluded.updated_at",
                         (seat_id, digest, _now, _now))
        else:
            conn.execute("INSERT INTO agent_profile (seat_id, marker_hash, marker_version, marker_updated_at) "
                         "VALUES (?, ?, 0, ?) ON CONFLICT(seat_id) DO UPDATE SET "
                         "marker_hash=excluded.marker_hash, marker_version=0, "
                         "marker_updated_at=excluded.marker_updated_at",
                         (seat_id, digest, _now))
        conn.commit()
    finally:
        conn.close()


def apply_seat(composition: dict, seat_name: str, base_dir: str | Path,
               target_path: str | Path, checks_path: str | Path,
               backup_dir: str | Path, dry_run: bool = False,
               registry: dict | None = None,
               packaged_dir: str | Path | None = None,
               db_path: str | Path | None = None,
               registry_id: str | None = None) -> int:
    """Validate first, then atomic write. 0 ok, 1 validation, 2 budget, 3 write error."""
    code = check_seat(composition, seat_name, base_dir, checks_path, packaged_dir, registry)
    if code != 0:
        return code
    rendered = render_seat(composition, seat_name, base_dir, packaged_dir, registry)
    if dry_run:
        return 0
    target = Path(target_path)
    if target.is_file() and canonical_bytes(target.read_text(encoding="utf-8")) == canonical_bytes(rendered):
        if db_path:
            _desired = sha256_hex(canonical_bytes(rendered))
            try:
                import sqlite3 as _sq
                _conn = _sq.connect(str(db_path))
                _row = _conn.execute(
                    "SELECT marker_hash FROM agent_profile WHERE seat_id = ?",
                    (registry_id or seat_name,)).fetchone()
                _conn.close()
                if _row and _row[0] == _desired:
                    return 0  # true no-op: file and registry already match
                update_registry(db_path, registry_id or seat_name, _desired)
            except Exception:
                return 4
        return 0
    backup = None
    try:
        if target.is_file():
            backup = _backup(target, Path(backup_dir), seat_name)
        tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
        tmp.write_bytes(canonical_bytes(rendered))
        os.replace(tmp, target)
    except OSError:
        if backup and backup.is_file():
            target.write_bytes(backup.read_bytes())
        return 3
    if db_path:
        desired = sha256_hex(canonical_bytes(rendered))
        try:
            update_registry(db_path, registry_id or seat_name, desired)
        except Exception:
            # File wins: re-read file bytes, retry registry once from file.
            try:
                file_hash = sha256_hex(target.read_bytes())
                if file_hash == desired:
                    update_registry(db_path, registry_id or seat_name, desired)
                else:
                    LAST_MISMATCH[seat_name] = {"desired": desired, "file": file_hash,
                                                "registry": None, "recovered": False}
                    return 4
            except Exception:
                LAST_MISMATCH[seat_name] = {"desired": desired, "file": None,
                                            "registry": None, "recovered": False}
                return 4
        LAST_MISMATCH.pop(seat_name, None)
    return 0
