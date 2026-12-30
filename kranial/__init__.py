#!/usr/bin/env python3
"""kranial — alpha CLI: leases, checkpoints, resume over the SQLite ledger.

Stdlib only. Fresh-install layout (all overridable, see README
"Fresh install"): home ~/.kranial (Windows: %USERPROFILE%\\.kranial),
config.json pointer at the home root, DB at data/kranial.sqlite
(per-project data/<project>.sqlite), shared/jobs/YYYY-MM-DD/<ticket>/,
backups/ and archives/. DB path resolution: --db, else $KRANIAL_DB,
else $KRANIAL_PROJECT_DB (adopt an existing DB, e.g.
<home>/data/kranial.sqlite), else config "db", else
<home>/data/kranial.sqlite. No Kranial-specific fresh defaults.

    python kranial.py migrate
    python kranial.py add-ticket --ticket T-XXX --assignee alice
    python kranial.py claim --ticket T-XXX --holder alice
    python kranial.py heartbeat --ticket T-XXX --holder alice
    python kranial.py release --ticket T-XXX --holder alice
    python kranial.py close --ticket T-XXX --holder alice --outcome PASS
    python kranial.py checkpoint --ticket T-XXX --holder alice --state-json '{...}' [--require-lease]
    python kranial.py resume --ticket T-XXX
    python kranial.py evidence add --ticket T-XXX --path <p> --kind report
    python kranial.py gate --ticket T-XXX --gate HUMAN --outcome APPROVED
        # --inspector omitted on HUMAN gates: uses the configured gatekeeper
        # name (gatekeeper_profile > $KRANIAL_GATEKEEPER > config
        # gatekeeper_name > HUMAN); explicit --inspector always wins.
    python kranial.py gatekeeper show
    python kranial.py gatekeeper rename --name <name>  # on the fly, history unchanged
    python kranial.py precedents "<fts5 query>"
    python kranial.py detect [--json]
    python kranial.py project setup --home DIR [--name NAME]
    python kranial.py project run --home DIR -- <command...>
    python kranial.py project env --home DIR
    python kranial.py setup [--home DIR] [--force] [--dry-run]
    python kranial.py update [--confirm] [--dry-run] [--rollback] [--backup-dir DIR]
    python kranial.py archive [--out DIR] [--ticket T-XXX] [--dry-run]
    python kranial.py agent add --seat-id alice [--display-name ...] [--role ...]
    python kranial.py agent list [--json]
    python kranial.py agent show --seat-id alice
    python kranial.py stack capture [--json] [--home DIR]
    python kranial.py stack list [--json] [--limit N]
    python kranial.py stack show --id N
    python kranial.py dashboard [--out dashboard.html] [--json] [--limit N]
        [--heartbeat-threshold-minutes 30] [--age-threshold-hours 24] [--now ISO]
    python kranial.py dashboard serve [--port 8765] [--host 127.0.0.1]
        [--check] [--fallback] [--max-fallbacks 10] [--json]
        # canonical serve command; `dashboard --serve` is an identical alias;
        # port: --port > $KRANIAL_DASHBOARD_PORT > config dashboard_port > 8765;
        # host: --host > $KRANIAL_DASHBOARD_HOST > config dashboard_host >
        # 127.0.0.1; regenerates the dashboard read-only per request, POST
        # /cleanup releases expired leases only; --check probes only.
    python kranial.py uninstall [--confirm|--dry-run] [--purge-db]
        [--keep-config] [--soul PATH] [--json]
    python kranial.py roles list | roles show --role <role>
    python kranial.py roles topology --mode novice|veteran|solo|small|large|custom
    python kranial.py roles apply --mapping-json FILE [--dry-run | --confirm]
    python kranial.py ticket schema | ticket lint --file <ticket> [--json]

Lifecycle: detect reports hardware/stack (read-only), setup writes
defaults + migrates, update is gated (--confirm) and backs up before
migrating with rollback on failure, archive exports a verified snapshot.
v5 adds agent_profile (seat registry) and stack_snapshot (append-only
machine/stack captures reusing detect's read-only probes).
v6 adds the layered stack model (harness, runtime, endpoint, engine, model;
each name/version + provenance + confidence) to agent_profile and
stack_snapshot. Detection never infers an engine from a runtime binary:
unprobed layers stay 'unknown'.
v7 adds gatekeeper_profile (singleton: the configured final-gate person
name, default 'HUMAN') and relaxes ticket_gate: outcome gains REJECTED /
BLOCKED, inspector is free-form so `gate` can store the configured name.
History rows are copied verbatim; ticket rows are untouched.
v8 adds ticket.original_instructions / original_instructions_sha256:
the ticket's original instructions, stored verbatim by add-ticket and
surfaced (bounded, paged) only on explicit resume / trigger.
v9 adds the marker registry: registered seats and their managed
#kranial block versions, used by `marker setup/patch/migrate`.
v10 adds fencing tokens: a per-ticket monotonic high-water counter
and a fence column on lease/checkpoint/evidence/ticket_gate, issued
at claim and validated on every later write (0 = pre-v10 legacy).

Migrations live in migrations/ (v1..v10), applied forward-only and
idempotently by `migrate`, tracked in schema_migrations + PRAGMA user_version.
"""

import argparse
import getpass
import hashlib
import html
import json
import os
import platform
import re
import shutil
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
              (10, SQL_DIR / "0010_fencing.sql")]
# Default bound for original-instructions surfacing on resume (chars).
# Pages are requested with --instructions-offset / --instructions-limit;
# the full text is never dumped whole by default.
ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS = 2000
# Default page size for bounded checkpoint retrieval.
CHECKPOINT_PAGE_SIZE = 20
SGT = timezone(timedelta(hours=8))

LAYER_NAMES = ("harness", "runtime", "endpoint", "engine", "model")
LAYER_PROVENANCE = ("detected", "probed", "config", "user-confirmed", "unknown")
# Binary -> runtime layer name. A runtime binary never implies an engine.
RUNTIME_BINARIES = {"claude": "claude-code"}
PROBE_ROUTES = ("/health", "/models", "/v1/models")
PROBE_TIMEOUT_SECONDS = 2.0


def default_db_path() -> Path:
    """Fresh-install DB: generic data/kranial.sqlite under the home.
    $KRANIAL_PROJECT_DB is kept only as an adopt-existing override."""
    return Path(os.environ.get("KRANIAL_DB")
                or os.environ.get("KRANIAL_PROJECT_DB")
                or Path.home() / ".kranial" / "data" / "kranial.sqlite")


def now_sgt() -> str:
    return datetime.now(SGT).isoformat(timespec="seconds")


def _fmt_iso(dt):
    return dt.astimezone(SGT).isoformat(timespec="seconds")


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
    """Filesystem-safe SGT timestamp for backup/archive folder names."""
    return now_sgt().replace(":", "-")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _config_home(home=None, env=None) -> Path:
    """Home resolution: CLI --home > $KRANIAL_HOME > ~/.kranial
    (Windows: %USERPROFILE%\\.kranial)."""
    env = os.environ if env is None else env
    return Path(home) if home else Path(env.get("KRANIAL_HOME")
                                        or Path.home() / ".kranial")


def project_db_path(home, project: str) -> Path:
    """Per-project DB under <home>/data/<project>.sqlite. Project names
    are reduced to a single safe path segment."""
    if Path(project).name != project or project in ("", ".", ".."):
        raise ValueError(f"invalid project name: {project!r}")
    name = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in project).strip("-_.")
    if not name:
        raise ValueError(f"invalid project name: {project!r}")
    return _config_home(home) / "data" / f"{name}.sqlite"


def _default_holder() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


def layout_dirs(home: Path, db: Path) -> dict[str, Path]:
    """Directories a fresh install scaffolds. The DB's parent (data/ for
    the default, or an adopted DB's own folder) is included so setup can
    create it without moving anything."""
    home = Path(home)
    shared = home / "shared"
    return {
        "home": home,
        "data": Path(db).parent,
        "shared": shared,
        "jobs": shared / "jobs",
        "jobs_today": shared / "jobs" / now_sgt()[:10],
        "backups": home / "backups",
        "archives": home / "archives",
    }


def load_config(home=None, env=None) -> dict:
    """<home>/config.json as a dict; {} when absent or unparseable."""
    path = _config_home(home, env) / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def default_config(home: Path, db: Path) -> dict:
    """Generic fresh-install defaults. No project-specific paths: the DB
    is <home>/data/kranial.sqlite unless --db/env/config adopts another
    (e.g. <home>/data/kranial.sqlite via $KRANIAL_PROJECT_DB)."""
    home = Path(home)
    return {
        "version": 1,
        "home": str(home),
        "db": str(db),
        "data_dir": str(Path(db).parent),
        "shared_dir": str(home / "shared"),
        "jobs_dir": str(home / "shared" / "jobs"),
        "backup_dir": str(home / "backups"),
        "archive_dir": str(home / "archives"),
        "default_holder": _default_holder(),
        "lease_ttl_seconds": 900,
        "heartbeat_threshold_minutes": 30,
        "age_threshold_hours": 24,
        "dashboard_out": str(home / "dashboard.html"),
        "dashboard_port": 8765,
        "dashboard_host": "127.0.0.1",
        "gate": "HUMAN",
        "gatekeeper_name": "HUMAN",
        "python_min": "3.10",
    }


def resolve_setting(name, explicit=None, env_name=None, config=None, default=None,
                    env=None, cast=None):
    """Precedence: explicit CLI arg > env var > config key > built-in default.
    Empty strings count as unset; cast failures fall through to the next source."""
    env = os.environ if env is None else env
    for value in (explicit,
                  env.get(env_name) if env_name else None,
                  (config or {}).get(name)):
        if value is None or value == "":
            continue
        if cast is not None:
            try:
                return cast(value)
            except (TypeError, ValueError):
                continue
        return value
    return default


def _config_for_args(args) -> dict:
    return load_config(getattr(args, "home", None))


def _resolve_db(args) -> Path:
    """DB resolution: --db > $KRANIAL_DB > $KRANIAL_PROJECT_DB > config "db"
    > <home>/data/kranial.sqlite (fresh, generic)."""
    home = _config_home(getattr(args, "home", None))
    value = resolve_setting("db", explicit=getattr(args, "db", None),
                            env_name="KRANIAL_DB", config={})
    if value:
        return Path(value)
    # $KRANIAL_PROJECT_DB kept as adopt-existing override only.
    if os.environ.get("KRANIAL_PROJECT_DB"):
        return Path(os.environ["KRANIAL_PROJECT_DB"])
    value = load_config(home).get("db")
    return Path(value) if value else home / "data" / "kranial.sqlite"


def detect_stack(db=None, home=None, which=shutil.which, fetcher=None,
                 basalt_config_path=None, env=None) -> dict:
    db = Path(db) if db else default_db_path()
    parent = db.parent
    disk = None
    try:
        disk = {"free_bytes": shutil.disk_usage(str(parent)).free}
    except OSError:
        disk = None
    layers, probes = _detect_layers(which=which, fetcher=fetcher or _probe_http,
                                    basalt_config_path=basalt_config_path, env=env)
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
            "disk": disk, "layers": layers, "probes": probes}


# ---------------------------------------------------------------- layered stack

def _layer(name="", version=None, provenance="unknown", confidence=0.0, **extra):
    layer = {"name": name, "version": version, "provenance": provenance,
             "confidence": confidence}
    layer.update(extra)
    return layer


def _human_bytes(n):
    """Human RAM/VRAM, e.g. '16.0 GiB'; None stays None ('not captured')."""
    if n is None:
        return None
    try:
        value = float(n)
    except (TypeError, ValueError):
        return None
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"


def _probe_http(url, timeout=PROBE_TIMEOUT_SECONDS):
    """Read-only GET. Returns {status, body} (body parsed JSON or short text)
    or None on any failure. Never sends headers/keys: no secret values leak."""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw[:500]
            return {"status": resp.status, "body": body}
    except urllib.error.HTTPError as exc:  # 401/404 etc.: server is reachable
        try:
            raw = exc.read(65536).decode("utf-8", errors="replace")
            body = json.loads(raw)
        except Exception:
            body = None
        return {"status": exc.code, "body": body}
    except (OSError, ValueError):
        return None


def _default_basalt_config() -> Path:
    override = os.environ.get("KRANIAL_BASALT_CONFIG")
    if override:
        return Path(override)
    if sys.platform == "win32":
        return Path("C:/basalt/basalt_config.json")
    return Path.home() / ".basalt" / "basalt_config.json"


def _read_basalt_config(path=None) -> dict:
    """Read-only parse of basalt_config.json; {} when absent/unparseable.
    Extracts only engine/server/model hints — never dumps the raw file."""
    path = Path(path) if path else _default_basalt_config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    hints = {}
    server = data.get("server")
    if isinstance(server, dict) and server.get("port"):
        hints["server_port"] = server["port"]
    models = data.get("models")
    if isinstance(models, list) and models and isinstance(models[0], dict):
        hints["first_model_alias"] = models[0].get("alias") or models[0].get("name")
    hints["config_path"] = str(path)
    return hints


def _detect_runtimes(which=shutil.which):
    """PATH binaries -> runtime layers. Never infers an engine from these."""
    found = []
    for binary, runtime_name in RUNTIME_BINARIES.items():
        path = which(binary)
        if not path:
            continue
        version = None
        try:
            out = subprocess.run([path, "--version"], capture_output=True,
                                 text=True, timeout=10, check=True).stdout.strip()
            version = out.splitlines()[0] if out else None
        except (OSError, subprocess.SubprocessError):
            pass
        found.append({"name": runtime_name, "version": version, "path": path})
    return found


def _endpoint_candidates(env=None):
    env = os.environ if env is None else env
    candidates = []
    for var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"):
        value = env.get(var)
        if value:
            candidates.append(value.rstrip("/"))
    for host in ("http://localhost:8080", "http://127.0.0.1:8080"):
        if host not in candidates:
            candidates.append(host)
    return candidates


def _detect_layers(which=shutil.which, fetcher=_probe_http, env=None,
                   basalt_config_path=None) -> tuple[dict, dict]:
    """Build the 5-layer stack + probe evidence. Read-only, short timeouts.
    Precedence: probed > detected/config > unknown; overrides applied by
    capture_stack afterwards. Env vars are read by NAME only for *_BASE_URL;
    *_API_KEY / *_AUTH_TOKEN values are never read into the result."""
    env = os.environ if env is None else env
    probes = {"env_base_urls": [v for v in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL")
                                if env.get(v)],
              "endpoints": [], "runtimes": [], "basalt_config": {}}
    layers = {name: _layer() for name in LAYER_NAMES}

    runtimes = _detect_runtimes(which)
    probes["runtimes"] = runtimes
    if runtimes:
        first = runtimes[0]
        layers["runtime"] = _layer(first["name"], first.get("version"),
                                   "detected", 0.95, path=first["path"])

    basalt = _read_basalt_config(basalt_config_path)
    probes["basalt_config"] = basalt

    health = None
    for base in _endpoint_candidates(env):
        for route in PROBE_ROUTES:
            result = fetcher(base + route)
            if result is None:
                continue
            probes["endpoints"].append({"url": base + route,
                                        "status": result["status"]})
            if 200 <= result["status"] < 300 and isinstance(result.get("body"), dict):
                health = (base, route, result["body"])
                break
            if result["status"] not in (401, 403):  # reachable, but keep looking
                break
        if health:
            break
    if health:
        base, _route, body = health
        parsed = urllib.parse.urlparse(base)
        layers["endpoint"] = _layer(base, None, "probed", 0.9,
                                    protocol=parsed.scheme or "http")
        if isinstance(body.get("service"), str) and body["service"]:
            layers["engine"] = _layer(body["service"], None, "probed", 0.9)
        if isinstance(body.get("model"), str) and body["model"]:
            layers["model"] = _layer(body["model"], None, "probed", 0.9)
    elif probes["env_base_urls"]:
        base = _endpoint_candidates(env)[0]
        layers["endpoint"] = _layer(base, None, "config", 0.5,
                                    protocol=urllib.parse.urlparse(base).scheme or "http")
    if layers["engine"]["provenance"] == "unknown" and basalt:
        layers["engine"] = _layer("Basalt", None, "config", 0.8)
    if layers["model"]["provenance"] == "unknown" and basalt.get("first_model_alias"):
        layers["model"] = _layer(basalt["first_model_alias"], None, "config", 0.7)
    return layers, probes


def cmd_detect(args):
    info = detect_stack(db=_resolve_db(args), home=args.home)
    if args.json:
        print(json.dumps(info, indent=2))
    else:
        for key in ("python", "platform", "platform_release", "machine",
                    "cpu_count", "sqlite_version", "git", "home",
                    "db_path", "db_exists"):
            print(f"{key}: {info[key]}")
        print(f"disk_free_bytes: {info['disk']['free_bytes'] if info['disk'] else 'unknown'}")
        print("layers:")
        for name in LAYER_NAMES:
            layer = info["layers"][name]
            print(f"  {name}: {layer['name'] or 'unknown'}"
                  f" version={layer['version'] or '-'}"
                  f" provenance={layer['provenance']} confidence={layer['confidence']}")
        print(f"ok: {info['ok']}")
    if not info["ok"]:
        raise SystemExit("error: Python 3.10+ required")


# ---------------------------------------------------------------- setup recipes
# Guided fresh-user setup: hardware/OS -> engine decision -> prerequisite
# checks -> gated install plan (size/source/hash/rollback per step) ->
# VRAM-sized default model -> harness/runtime wiring -> seed profiles ->
# smoke ticket. `setup --plan` (and `--dry-run`) print the plan and touch
# nothing; no install/download runs unless a later gated step says so.
# Hashes/digests are pinned by *release identity* here; the exact value is
# verified against the release asset at install time (recorded in the plan
# step's `pin` note) — never fabricated. AMD recipes are marked
# "untested-on-AMD here — community evidence needed": this machine has no
# AMD GPU, so AMD validation provenance is community evidence, not probed.

RECIPE_VERSION = "1"

# VRAM budget tiers (bytes) -> default model family. Preview models are
# labelled, never the default.
VRAM_TIERS = [  # (min_vram_bytes, default_model, quant, approx_bytes)
    (20 * 2**30, "Qwen3-32B", "Q4_K_M", 20 * 2**30),
    (12 * 2**30, "Qwen3-14B", "Q4_K_M", 9 * 2**30),
    (6 * 2**30, "Qwen3-8B", "Q4_K_M", 5 * 2**30),
    (0, "MiniCPM5-2B", "Q4_K_M", int(3.04 * 2**30)),
]


def _gpu_vendor(name):
    n = (name or "").lower()
    if "amd" in n or "radeon" in n or "rx " in n or "rx7" in n or "rx9" in n:
        return "AMD"
    if "nvidia" in n or "geforce" in n or "rtx" in n or "gtx" in n:
        return "NVIDIA"
    return "unknown"


def _is_blackwell(name):
    n = (name or "").lower()
    return bool(re.search(r"rtx\s*5[0-9]{2}|sm\s*12|blackwell", n))


def _is_rdna4(name):
    n = (name or "").lower()
    return bool(re.search(r"rx\s*9[0-9]{2}|r9700|strix", n))


def _is_rdna3(name):
    n = (name or "").lower()
    return bool(re.search(r"rx\s*7[0-9]{2}|rx\s*7900|rx\s*7800|rx\s*7700|rx\s*7600", n))


def _parse_version_int(text):
    m = re.search(r"(\d+)", str(text or ""))
    return int(m.group(1)) if m else None


def probe_gpus(env=None, which=shutil.which, runner=subprocess.run):
    """Best-effort GPU probe. $KRANIAL_GPU_JSON (list of {name,vram_bytes,
    driver}) wins; else `nvidia-smi` CSV. Never raises; [] = unknown."""
    env = os.environ if env is None else env
    raw = env.get("KRANIAL_GPU_JSON")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [g for g in data if isinstance(g, dict) and g.get("name")]
        except ValueError:
            pass
    nvidia = which("nvidia-smi")
    if nvidia:
        try:
            out = runner([nvidia, "--query-gpu=name,memory.total,driver_version",
                          "--format=csv,noheader"], capture_output=True,
                         text=True, timeout=10, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return []
        gpus = []
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3 and parts[0]:
                try:
                    vram = int(float(parts[1].replace("MiB", "").strip())) * 2**20
                except ValueError:
                    vram = None
                gpus.append({"name": parts[0], "vram_bytes": vram,
                             "driver": parts[2]})
        return gpus
    return []


def detect_hardware(platform_name=None, machine=None, env=None, gpus=None):
    """Read-only hardware/OS summary. `gpus` injectable for tests."""
    env = os.environ if env is None else env
    if gpus is None:
        gpus = probe_gpus(env=env)
    gpus = [dict(g) for g in gpus]
    for g in gpus:
        g.setdefault("vendor", _gpu_vendor(g.get("name")))
        g.setdefault("vram_bytes", None)
        g.setdefault("driver", None)
    return {"platform": platform_name if platform_name is not None
            else platform.system(),
            "platform_release": platform.release(),
            "machine": machine if machine is not None else platform.machine(),
            "python": sys.version.split()[0],
            "gpus": gpus,
            "os_version": env.get("KRANIAL_OS_VERSION")}


def decide_engine(hardware):
    """Decision table -> engine key + rationale + validation provenance."""
    os_name = (hardware.get("platform") or "").lower()
    gpus = hardware.get("gpus") or []
    if not gpus:
        return {"engine": "unknown", "rationale": "no GPU probed (probe or set "
                "$KRANIAL_GPU_JSON); no engine chosen", "provenance": "unknown"}
    gpu = gpus[0]
    name = gpu.get("name") or ""
    vendor = gpu.get("vendor") or _gpu_vendor(name)
    if vendor == "NVIDIA" and _is_blackwell(name):
        return {"engine": "basalt", "gpu": name,
                "rationale": "NVIDIA Blackwell (RTX 50-series / SM 12.0) on "
                f"{hardware.get('platform')}",
                "provenance": "probed (nvidia-smi / $KRANIAL_GPU_JSON)"}
    if vendor == "AMD" and _is_rdna4(name) and os_name.startswith("win"):
        return {"engine": "brilliance", "gpu": name,
                "rationale": "Windows AMD RDNA4 (R9700 / 9070 / 9060 XT)",
                "provenance": "untested-on-AMD here — community evidence needed"}
    if vendor == "AMD" and (_is_rdna3(name) or _is_rdna4(name)) and os_name.startswith("linux"):
        return {"engine": "radiance", "gpu": name,
                "rationale": "Linux AMD RDNA3/4 (incl. Strix) — ROCm 10.1 route",
                "provenance": "untested-on-AMD here — community evidence needed"}
    if vendor == "NVIDIA":
        return {"engine": "basalt", "gpu": name,
                "rationale": "NVIDIA (non-Blackwell) — Basalt supported, "
                "Blackwell-only kernels fall back",
                "provenance": "probed (nvidia-smi / $KRANIAL_GPU_JSON)"}
    if vendor == "AMD":
        return {"engine": "unknown", "gpu": name,
                "rationale": "AMD GPU but OS/series outside recipe table "
                "(Windows RDNA3 or Linux RDNA2 or older)",
                "provenance": "untested-on-AMD here — community evidence needed"}
    return {"engine": "unknown", "gpu": name,
            "rationale": f"unrecognised GPU: {name}", "provenance": "unknown"}


def default_model_for_vram(vram_bytes):
    """VRAM-sized default; None/unknown VRAM -> smallest safe default."""
    if not vram_bytes:
        return {"model": "MiniCPM5-2B", "quant": "Q4_K_M",
                "approx_bytes": int(3.04 * 2**30), "basis": "VRAM unknown — "
                "smallest safe default"}
    for minimum, model, quant, approx in VRAM_TIERS:
        if vram_bytes >= minimum:
            return {"model": model, "quant": quant, "approx_bytes": approx,
                    "basis": f"VRAM {_human_bytes(vram_bytes)} >= "
                             f"{_human_bytes(minimum)} tier"}
    return {"model": "MiniCPM5-2B", "quant": "Q4_K_M",
            "approx_bytes": int(3.04 * 2**30), "basis": "VRAM < 6 GiB tier"}


def _step(step_id, action, **kw):
    step = {"id": step_id, "action": action, "size": kw.get("size"),
            "source": kw.get("source"), "sha256": kw.get("sha256"),
            "digest": kw.get("digest"), "pin": kw.get("pin"),
            "rollback": kw.get("rollback"), "gated_by": kw.get("gated_by")}
    return step


def _prereq(name, check, minimum=None, **kw):
    return {"name": name, "check": check, "minimum": minimum, **kw}


def _recipe_basalt(hw, decision, vram):
    gpu = hw["gpus"][0] if hw.get("gpus") else {}
    driver = _parse_version_int(gpu.get("driver"))
    checks = [
        _prereq("nvidia-driver", "nvidia-smi --query-gpu=driver_version",
                "R580+", status= "pass" if driver and driver >= 580 else "unknown",
                observed= gpu.get("driver")),
        _prereq("cuda-13", "nvidia-smi / nvcc --version", "CUDA 13",
                status= "unknown"),
        _prereq("cublas", "bundled with CUDA 13 toolkit (cuBLAS)", "CUDA 13",
                status= "unknown"),
        _prereq("uv", "uv --version", "any", status= "unknown"),
        _prereq("basalt-doctor", "basalt doctor", "clean", status= "gated",
                note= "runs only after archive extraction"),
    ]
    steps = [
        _step("download-basalt", "download prebuilt Basalt release archive v0.11.0",
              size="release asset (see release page)",
              source="https://github.com/basalt/basalt/releases/tag/v0.11.0",
              sha256=None, pin="hash-pinned: record sha256 of the downloaded "
              "asset and verify before extraction (pin value from release)",
              rollback="delete extracted dir; nothing else written yet",
              gated_by="user confirms download"),
        _step("venv", "uv venv .venv && uv pip install -r requirements (pinned)",
              source="prebuilt archive requirements", rollback="rm -rf .venv",
              gated_by="user confirms install"),
        _step("doctor", "basalt doctor (CUDA 13 / cuBLAS / driver probe)",
              rollback="re-run after driver update", gated_by="archive extracted"),
        _step("model", f"pull default model {default_model_for_vram(vram)['model']} "
              f"({default_model_for_vram(vram)['quant']})",
              rollback="remove model cache entry", gated_by="doctor clean"),
    ]
    wiring = {"harness": "kranial (this CLI)", "runtime": "uv venv (.venv)",
              "endpoint": "http://localhost:8080 (Basalt server)",
              "engine": "Basalt v0.11.0", "model": default_model_for_vram(vram)["model"]}
    return checks, steps, wiring


def _recipe_radiance(hw, decision, vram):
    checks = [
        _prereq("amdgpu-driver", "amdgpu kernel module / lspci", "amdgpu (in-kernel)",
                status= "unknown"),
        _prereq("rocm", "rocminfo / rocm-smi", "ROCm 10.1", status= "unknown"),
        _prereq("docker", "docker --version", "any recent", status= "unknown"),
    ]
    steps = [
        _step("docker-pull", "docker pull stilldeadcode/radiance:2.13.0",
              source="https://codeberg.org/StillDeadcode/radiance (2.13.0)",
              digest=None, pin="digest-pinned: record `docker pull` digest "
              "(sha256:…) and pin it in compose before first run",
              rollback="docker rmi stilldeadcode/radiance:2.13.0",
              gated_by="user confirms download"),
        _step("compose-tp1", "docker compose up (tp1 profile)",
              source="compose file from StillDeadcode/radiance 2.13.0",
              rollback="docker compose down; remove compose file",
              gated_by="digest pinned"),
        _step("source-fallback", "source build: CMake + Ninja + ROCm 10.1",
              source="https://codeberg.org/StillDeadcode/radiance",
              rollback="rm -rf build/ install dir",
              gated_by="only if image unavailable"),
        _step("model", f"pull default model {default_model_for_vram(vram)['model']} "
              f"({default_model_for_vram(vram)['quant']})",
              rollback="remove model cache entry", gated_by="compose healthy"),
    ]
    wiring = {"harness": "kranial (this CLI)", "runtime": "Docker (compose tp1)",
              "endpoint": "http://localhost:8080 (Radiance container)",
              "engine": "Radiance 2.13.0", "model": default_model_for_vram(vram)["model"]}
    return checks, steps, wiring


def _recipe_brilliance(hw, decision, vram):
    name = decision.get("gpu") or ""
    tier = "supported" if re.search(r"r9700|rx\s*9700", name, re.I) else "preview"
    checks = [
        _prereq("windows", "winver", "Windows 11+", status= "unknown",
                observed= hw.get("platform_release")),
        _prereq("adrenalin", "AMD Software: Adrenalin Edition", "26.11.2",
                status= "unknown"),
        _prereq("gpu-support", "GPU support tier", tier,
                status= "pass" if tier == "supported" else "preview",
                note= "R9700 supported; 9070 / 9060 XT preview (labelled, "
                        "not the default)" if tier == "preview"
                        else "R9700 is the supported tier"),
    ]
    steps = [
        _step("download-brilliance", "download adamczhang/Brilliance "
              "2026.12.25 win64 zip",
              source="https://github.com/adamczhang/Brilliance/releases/tag/2026.12.25",
              sha256=None, pin="SHA256-pinned: verify zip sha256 against the "
              "release asset before extraction (pin value from release)",
              rollback="delete extracted dir", gated_by="user confirms download"),
        _step("model", "pull smoke model MiniCPM5-2B (3.04 GiB, Q4_K_M)",
              rollback="remove model cache entry", gated_by="zip verified"),
        _step("smoke", "run smoke ticket T-SMOKE-BRILLIANCE",
              rollback="n/a (read-only inference)", gated_by="model present"),
    ]
    wiring = {"harness": "kranial (this CLI)", "runtime": "Brilliance win64 "
              "(native, no Docker)", "endpoint": "http://localhost:8080",
              "engine": "Brilliance 2026.12.25", "model": "MiniCPM5-2B",
              "gpu_tier": tier}
    return checks, steps, wiring


def build_recipe_plan(hardware=None, gpus=None, platform_name=None):
    """Full gated plan. Pure: reads only `hardware` (or probes it) — writes
    nothing, downloads nothing, installs nothing."""
    hw = hardware or detect_hardware(platform_name=platform_name, gpus=gpus)
    decision = decide_engine(hw)
    gpu = (hw.get("gpus") or [{}])[0]
    vram = gpu.get("vram_bytes")
    engine = decision["engine"]
    if engine == "basalt":
        checks, steps, wiring = _recipe_basalt(hw, decision, vram)
    elif engine == "radiance":
        checks, steps, wiring = _recipe_radiance(hw, decision, vram)
    elif engine == "brilliance":
        checks, steps, wiring = _recipe_brilliance(hw, decision, vram)
    else:
        checks, steps, wiring = (
            [_prereq("gpu", "nvidia-smi / rocm-smi / lspci", "recognised GPU",
                     status= "unknown")],
            [_step("confirm-hardware", "confirm GPU + OS manually, then re-run "
                   "setup --plan", rollback="n/a", gated_by="user confirms hardware")],
            {"harness": "kranial (this CLI)", "runtime": "unknown",
             "endpoint": "unknown", "engine": "unknown",
             "model": default_model_for_vram(vram)["model"]})
    default = default_model_for_vram(vram)
    if engine == "brilliance":
        # Brilliance's only pinned profile is the MiniCPM5-2B smoke model;
        # VRAM tiers do not promote it until a larger model is proven.
        default = {"model": "MiniCPM5-2B", "quant": "Q4_K_M",
                   "approx_bytes": int(3.04 * 2**30),
                   "basis": "Brilliance smoke default (3.04 GiB) — only model "
                            "with a pinned profile; preview GPUs labelled, "
                            "never the default"}
    profiles = [
        {"name": "default", "engine": engine, "model": default["model"],
         "quant": default["quant"], "basis": default["basis"],
         "provenance": decision["provenance"]},
        {"name": "smoke", "engine": engine, "model": "MiniCPM5-2B",
         "quant": "Q4_K_M", "approx_bytes": int(3.04 * 2**30),
         "basis": "smoke profile (3.04 GiB) — always available, never the "
                  "default on larger VRAM", "provenance": decision["provenance"]},
    ]
    if engine == "brilliance" and wiring.get("gpu_tier") == "preview":
        profiles.append({"name": "preview-gpu", "engine": engine,
                         "model": "MiniCPM5-2B", "quant": "Q4_K_M",
                         "basis": "preview GPU tier — labelled, not the default",
                         "provenance": decision["provenance"]})
    smoke = {"ticket": f"T-SMOKE-{engine.upper()}", "steps": [
        "detect (read-only) confirms engine + VRAM",
        f"load smoke profile MiniCPM5-2B (3.04 GiB) via {wiring.get('endpoint')}",
        "prompt 'ping' -> expect a reply within 30 s",
        "record evidence + provenance in kranial (evidence add)"]}
    return {"recipe_version": RECIPE_VERSION, "mode": "plan (touches nothing)",
            "hardware": hw, "decision": decision, "prerequisites": checks,
            "steps": steps, "default_model": default, "wiring": wiring,
            "seed_profiles": profiles, "smoke_ticket": smoke,
            "provenance": decision["provenance"]}


def _render_plan(plan):
    lines = [f"setup --plan (recipe v{plan['recipe_version']}) — "
             f"{plan['mode']}", ""]
    hw = plan["hardware"]
    lines.append(f"hardware: {hw.get('platform')} {hw.get('platform_release') or ''} "
                 f"({hw.get('machine')}) python={hw.get('python')}")
    for g in hw.get("gpus") or []:
        lines.append(f"  gpu: {g.get('name')} vendor={g.get('vendor')} "
                     f"vram={_human_bytes(g.get('vram_bytes'))} driver={g.get('driver')}")
    if not hw.get("gpus"):
        lines.append("  gpu: none probed")
    d = plan["decision"]
    lines += ["", f"decision: engine={d['engine']} — {d['rationale']}",
              f"provenance: {plan['provenance']}"]
    lines.append("\nprerequisite checks (nothing run yet):")
    for c in plan["prerequisites"]:
        lines.append(f"  [{c['status']}] {c['name']}: {c['check']} "
                     f"(min: {c.get('minimum') or '-'})"
                     + (f" observed={c['observed']}" if c.get("observed") else "")
                     + (f" — {c['note']}" if c.get("note") else ""))
    lines.append("\ngated install plan (each step gated; rollback recorded):")
    for s in plan["steps"]:
        lines.append(f"  {s['id']}: {s['action']}"
                     + (f" [source: {s['source']}]" if s.get("source") else "")
                     + (f" [size: {s['size']}]" if s.get("size") else "")
                     + (f" [pin: {s['pin']}]" if s.get("pin") else "")
                     + (f" [sha256: {s['sha256']}]" if s.get("sha256") else "")
                     + (f" [digest: {s['digest']}]" if s.get("digest") else "")
                     + f" rollback: {s.get('rollback') or '-'}"
                     + f" gated_by: {s.get('gated_by') or '-'}")
    dm = plan["default_model"]
    lines += ["", f"default model: {dm['model']} {dm['quant']} "
              f"(~{_human_bytes(dm['approx_bytes'])}) — {dm['basis']}"]
    lines.append("wiring:")
    for k, v in plan["wiring"].items():
        lines.append(f"  {k}: {v}")
    lines.append("seed profiles:")
    for p in plan["seed_profiles"]:
        lines.append(f"  {p['name']}: {p['engine']}/{p['model']} {p['quant']} "
                     f"({p['basis']}) [{p['provenance']}]")
    st = plan["smoke_ticket"]
    lines += ["", f"smoke ticket {st['ticket']}:"]
    lines += [f"  - {s}" for s in st["steps"]]
    lines.append("\nPlan only: no files created, nothing downloaded/installed.")
    return "\n".join(lines)


def _load_hardware_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read --hardware-json {path}: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("gpus"), list):
        raise SystemExit("error: --hardware-json must be an object with a "
                         "'gpus' list")
    return data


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
          + (f"; gatekeeper={chosen_gatekeeper}" if chosen_gatekeeper else ""))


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


_KNOWN_TABLES = ("schema_migrations", "ticket", "ticket_gate", "evidence",
                 "pr_link", "cost_event", "job_folder", "retention_event",
                 "export_jsonl", "lease", "checkpoint", "episode", "decision",
                 "agent_profile", "stack_snapshot", "gatekeeper_profile")


def _table_counts(conn) -> dict[str, int]:
    existing = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in _KNOWN_TABLES if t in existing}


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
    now = at if at is not None else datetime.now(SGT)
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


# ---------------------------------------------------------------- agents

def _agent_layers_from_args(args) -> dict:
    """Layered stack for one seat. Flags present -> user-confirmed (1.0);
    absent -> unknown (0.0). --layers-json replaces the built record."""
    if getattr(args, "layers_json", None):
        try:
            parsed = json.loads(args.layers_json)
        except ValueError as exc:
            raise SystemExit(f"error: --layers-json is not JSON: {exc}")
        if not isinstance(parsed, dict):
            raise SystemExit("error: --layers-json must be a JSON object")
        return parsed
    values = {"harness": (args.harness, None),
              "runtime": (getattr(args, "runtime", None),
                          getattr(args, "runtime_version", None)),
              "endpoint": (getattr(args, "endpoint", None), None),
              "engine": (getattr(args, "engine", None),
                         getattr(args, "engine_version", None)),
              "model": (args.model, getattr(args, "model_version", None))}
    layers = {}
    for name in LAYER_NAMES:
        value, version = values.get(name, (None, None))
        if value:
            extra = {}
            if name == "endpoint" and "://" in str(value):
                extra["protocol"] = urllib.parse.urlparse(str(value)).scheme or "http"
            layers[name] = _layer(str(value), version or None, "user-confirmed", 1.0, **extra)
        else:
            layers[name] = _layer()
    return layers


def cmd_agent_add(args):
    layers = _agent_layers_from_args(args)
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        # Merge layers with any stored record: a flagless layer keeps the
        # previous entry; a provided (user-confirmed) layer replaces it.
        existing = conn.execute(
            "SELECT layers_json FROM agent_profile WHERE seat_id = ?",
            (args.seat_id,)).fetchone()
        if existing and existing["layers_json"] not in ("", "{}"):
            try:
                stored = json.loads(existing["layers_json"])
            except ValueError:
                stored = {}
            for name in LAYER_NAMES:
                if layers.get(name, {}).get("provenance") == "unknown" \
                        and name in stored:
                    layers[name] = stored[name]
        endpoint = layers.get("endpoint", {})
        # Preserve-on-partial: omitted flags keep the stored value instead of
        # blanking it (v5 overwrote unconditionally). Use NULLIF so only a
        # provided value replaces; an explicit re-add with values still wins.
        keep = ("COALESCE(NULLIF(excluded.{c}, ''), agent_profile.{c})")
        conn.execute(
            "INSERT INTO agent_profile (seat_id, display_name, role, harness, model,"
            " runtime, runtime_version, endpoint_url, endpoint_protocol, engine,"
            " engine_version, layers_json, soul_path, agents_path, db_path, "
            " cli_invocation, holder, marker_target_path, status, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(seat_id) DO UPDATE SET"
            " display_name=" + keep.format(c="display_name") + ","
            " role=" + keep.format(c="role") + ","
            " harness=" + keep.format(c="harness") + ","
            " model=" + keep.format(c="model") + ","
            " runtime=" + keep.format(c="runtime") + ","
            " runtime_version=" + keep.format(c="runtime_version") + ","
            " endpoint_url=" + keep.format(c="endpoint_url") + ","
            " endpoint_protocol=" + keep.format(c="endpoint_protocol") + ","
            " engine=" + keep.format(c="engine") + ","
            " engine_version=" + keep.format(c="engine_version") + ","
            " soul_path=" + keep.format(c="soul_path") + ","
            " agents_path=" + keep.format(c="agents_path") + ","
            " db_path=" + keep.format(c="db_path") + ","
            " cli_invocation=" + keep.format(c="cli_invocation") + ","
            " holder=" + keep.format(c="holder") + ","
            " marker_target_path=" + keep.format(c="marker_target_path") + ","
            " layers_json=CASE WHEN excluded.layers_json != '{}'"
            " THEN excluded.layers_json ELSE agent_profile.layers_json END,"
            " status=excluded.status, updated_at=excluded.updated_at",
            (args.seat_id, args.display_name or "", args.role or "",
             args.harness or "", args.model or "",
             getattr(args, "runtime", None) or "",
             getattr(args, "runtime_version", None) or "",
             getattr(args, "endpoint", None) or "",
             endpoint.get("protocol") or "",
             getattr(args, "engine", None) or "",
             getattr(args, "engine_version", None) or "",
             json.dumps(layers, ensure_ascii=False),
             args.soul_path or "", args.agents_path or "",
             getattr(args, "kranial_db", None) or "",
             getattr(args, "cli_invocation", None) or "",
             getattr(args, "holder", None) or "",
             getattr(args, "marker_target_path", None) or "",
             args.status, now_sgt()))
        conn.commit()
    print(f"agent {args.seat_id} saved")


def _agent_rows(conn):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM agent_profile ORDER BY seat_id")]


def cmd_agent_list(args):
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        rows = _agent_rows(conn)
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for r in rows:
            print(f"{r['seat_id']}\t{r['display_name']}\t{r['role']}\t"
                  f"{r['harness']}\t{r['model']}\t{r['status']}")
        if not rows:
            print("no agents recorded", file=sys.stderr)


def cmd_agent_show(args):
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        row = conn.execute("SELECT * FROM agent_profile WHERE seat_id = ?",
                           (args.seat_id,)).fetchone()
    if not row:
        raise SystemExit(f"error: unknown agent {args.seat_id!r}")
    print(json.dumps(dict(row), indent=2, ensure_ascii=False))


# ---------------------------------------------------------------- stack

def _ram_bytes():
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        pass
    if sys.platform == "win32":  # os.sysconf has no page keys on Windows
        import ctypes
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(stat)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys)
    return None


def _gpu_probe(which=shutil.which):
    """(gpu name, vram bytes) via nvidia-smi if present; (None, None) otherwise."""
    path = which("nvidia-smi")
    if not path:
        return None, None
    try:
        out = subprocess.run(
            [path, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True).stdout.strip()
        name, _, total_mib = out.splitlines()[0].partition(",")
        return name.strip(), int(float(total_mib.strip()) * 1024 * 1024)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None, None


def _engine_probe(which=shutil.which):
    """(name, version) for the `claude` CLI if on PATH; defaults when unset."""
    path = which("claude")
    if not path:
        return "unknown", None
    try:
        out = subprocess.run([path, "--version"], capture_output=True,
                             text=True, timeout=10, check=True).stdout.strip()
        return "claude-code", out.splitlines()[0] if out else None
    except (OSError, subprocess.SubprocessError):
        return "claude-code", None


def _kranial_version():
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent),
                              "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10, check=True)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def capture_stack(db=None, home=None, which=shutil.which, fetcher=None,
                  basalt_config_path=None, env=None, overrides=None) -> dict:
    """Read-only probes only (reuses detect_stack); never installs anything.
    Layered model: harness/runtime/endpoint/engine/model each carry
    name/version + provenance + confidence. Overrides (CLI flags) become
    user-confirmed layers at confidence 1.0 and win over probes."""
    db = Path(db) if db else default_db_path()
    info = detect_stack(db=db, home=home, which=which, fetcher=fetcher,
                        basalt_config_path=basalt_config_path, env=env)
    layers = {name: dict(layer) for name, layer in info["layers"].items()}
    for layer_name, value in (overrides or {}).items():
        if layer_name in layers and value:
            extra = {}
            if layer_name == "endpoint" and "://" in str(value):
                extra["protocol"] = urllib.parse.urlparse(str(value)).scheme or "http"
            layers[layer_name] = _layer(str(value), None, "user-confirmed", 1.0, **extra)
    gpu, vram = _gpu_probe(which)
    schema = None
    if db.exists():
        try:
            # `with` on a sqlite3.Connection commits, it does NOT close —
            # close explicitly or the file handle leaks on Windows.
            conn = _ro_conn(db)
            try:
                schema = user_version(conn)
            finally:
                conn.close()
        except SystemExit:
            schema = None
    config_text = "{}"
    config_path = _config_home(home) / "config.json"
    if config_path.exists():
        try:
            config_text = config_path.read_text(encoding="utf-8")
        except OSError:
            config_text = "{}"
    engine = layers["engine"]
    runtime = layers["runtime"]
    endpoint = layers["endpoint"]
    model = layers["model"]
    return {
        "captured_at": now_sgt(), "hostname": platform.node(),
        "os": f"{info['platform']} {info['platform_release']}",
        "cpu": f"{info['machine']} cpu_count={info['cpu_count']} "
               f"processor={platform.processor() or 'unknown'}",
        "ram_bytes": _ram_bytes(), "gpu": gpu, "vram_bytes": vram,
        "python_version": info["python"],
        "kranial_version": _kranial_version(), "kranial_schema": schema,
        "engine_name": engine["name"], "engine_version": engine.get("version"),
        "engine_model": model["name"] or None,
        "harness_name": layers["harness"]["name"],
        "harness_version": layers["harness"].get("version"),
        "runtime_name": runtime["name"], "runtime_version": runtime.get("version"),
        "endpoint_url": endpoint["name"],
        "endpoint_protocol": endpoint.get("protocol") or "",
        "model_name": model["name"],
        "layers": layers, "probes": info["probes"],
        "config_json": config_text, "source": "cli:stack capture"}


def cmd_stack_capture(args):
    overrides = {k: getattr(args, k) for k in
                 ("harness", "runtime", "endpoint", "engine", "model")}
    snap = capture_stack(db=_resolve_db(args), home=args.home, overrides=overrides)
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "stack_snapshot")
        cur = conn.execute(
            "INSERT INTO stack_snapshot (captured_at, hostname, os, cpu, ram_bytes,"
            " gpu, vram_bytes, python_version, kranial_version, kranial_schema,"
            " engine_name, engine_version, engine_model, harness_name,"
            " harness_version, runtime_name, runtime_version, endpoint_url,"
            " endpoint_protocol, model_name, layers_json, config_json, source)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?, ?)",
            (snap["captured_at"], snap["hostname"], snap["os"], snap["cpu"],
             snap["ram_bytes"], snap["gpu"], snap["vram_bytes"],
             snap["python_version"], snap["kranial_version"], snap["kranial_schema"],
             snap["engine_name"], snap["engine_version"], snap["engine_model"],
             snap["harness_name"], snap["harness_version"],
             snap["runtime_name"], snap["runtime_version"],
             snap["endpoint_url"], snap["endpoint_protocol"], snap["model_name"],
             json.dumps(snap["layers"], ensure_ascii=False),
             snap["config_json"], snap["source"]))
        conn.commit()
        snap["id"] = cur.lastrowid
    if args.json:
        print(json.dumps(snap, indent=2, ensure_ascii=False))
    else:
        print(f"stack snapshot {cur.lastrowid} captured at {snap['captured_at']} "
              f"({snap['hostname']} {snap['os']})")
        for name in LAYER_NAMES:
            layer = snap["layers"][name]
            print(f"  {name}: {layer['name'] or 'unknown'}"
                  f" version={layer['version'] or '-'}"
                  f" provenance={layer['provenance']} confidence={layer['confidence']}")


def cmd_stack_list(args):
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "stack_snapshot")
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM stack_snapshot ORDER BY id DESC LIMIT ?",
            (args.limit,))]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for r in rows:
            layers = {}
            try:
                layers = json.loads(r.get("layers_json") or "{}")
            except ValueError:
                pass
            summary = " ".join(
                f"{n}={layers.get(n, {}).get('name') or 'unknown'}"
                f"({layers.get(n, {}).get('provenance', 'unknown')})"
                for n in LAYER_NAMES)
            print(f"{r['id']}\t{r['captured_at']}\t{r['hostname']}\t{r['os']}\t"
                  f"gpu={r['gpu'] or '-'}\trgb={_human_bytes(r['ram_bytes']) or '-'}/"
                  f"{_human_bytes(r['vram_bytes']) or '-'}\t{summary}"
                  f"\tkranial={r['kranial_version']} schema={r['kranial_schema']}")
        if not rows:
            print("no stack snapshots recorded", file=sys.stderr)


def cmd_stack_show(args):
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "stack_snapshot")
        row = conn.execute("SELECT * FROM stack_snapshot WHERE id = ?",
                           (args.id,)).fetchone()
    if not row:
        raise SystemExit(f"error: unknown stack snapshot id {args.id}")
    print(json.dumps(dict(row), indent=2, ensure_ascii=False))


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


def _parse_iso(value):
    """Parse an ISO timestamp (naive values assumed SGT); None on failure."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=SGT)


def _age_str(now: datetime, then: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


def _dashboard_data(db: Path, limit: int = 20, heartbeat_threshold_minutes: int = 30,
                    age_threshold_hours: int = 24, now_iso: str | None = None) -> dict:
    now_dt = _parse_iso(now_iso) if now_iso else datetime.now(SGT)
    now = _fmt_iso(now_dt)
    with _ro_conn_ctx(db) as conn:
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

        # ---- v2: stalled / agents / stack (all read-only, thresholds configurable)
        # Stalled rules (each ticket may carry several reasons):
        #   1. active lease expired (expires_at <= now)
        #   2. heartbeat age > heartbeat_threshold_minutes (default 30m)
        #   3. OPEN/BLOCKED ticket created > age_threshold_hours ago
        #      (created_date is date-only, taken as 00:00 SGT that day)
        #   4. active lease (claimed) but no checkpoint rows for the ticket
        stalled = []
        if _has_table(conn, "ticket") and _has_table(conn, "lease"):
            by_ticket: dict[str, list[str]] = {}
            age_cutoff = now_dt - timedelta(hours=age_threshold_hours)
            hb_cutoff = now_dt - timedelta(minutes=heartbeat_threshold_minutes)
            for t in conn.execute(
                    "SELECT id, status, created_date, assignee FROM ticket"
                    " WHERE status IN ('OPEN', 'BLOCKED')"):
                created = _parse_iso(t["created_date"])
                if created and created < age_cutoff:
                    by_ticket.setdefault(t["id"], []).append(
                        f"OPEN/BLOCKED age {_age_str(now_dt, created)}"
                        f" > {age_threshold_hours}h (created {t['created_date']})")
            for lease in conn.execute(
                    "SELECT * FROM lease WHERE released_at IS NULL"):
                reasons = []
                exp, hb = _parse_iso(lease["expires_at"]), _parse_iso(lease["heartbeat_at"])
                if exp and exp <= now_dt:
                    reasons.append(f"lease expired {_age_str(now_dt, exp)} ago"
                                   f" (expires {lease['expires_at']})")
                if hb and hb < hb_cutoff:
                    reasons.append(f"heartbeat age {_age_str(now_dt, hb)}"
                                   f" > {heartbeat_threshold_minutes}m")
                if not conn.execute(
                        "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1",
                        (lease["ticket_id"],)).fetchone():
                    reasons.append("claimed, no checkpoint")
                if reasons:
                    by_ticket.setdefault(lease["ticket_id"], []).extend(
                        [f"{r} (holder {lease['holder']})" for r in reasons])
            stalled = [{"ticket_id": tid, "reasons": reasons}
                       for tid, reasons in sorted(by_ticket.items())]

        agents = []
        if _has_table(conn, "agent_profile"):
            for prof in conn.execute(
                    "SELECT * FROM agent_profile ORDER BY seat_id"):
                lease = conn.execute(
                    "SELECT * FROM lease WHERE released_at IS NULL"
                    " AND (holder = ? OR holder = ?) ORDER BY id DESC LIMIT 1",
                    (prof["seat_id"], prof["display_name"])).fetchone() \
                    if _has_table(conn, "lease") else None
                latest_cp = None
                if lease and _has_table(conn, "checkpoint"):
                    cp = conn.execute(
                        "SELECT * FROM checkpoint WHERE ticket_id = ?"
                        " ORDER BY seq DESC LIMIT 1", (lease["ticket_id"],)).fetchone()
                    if cp:
                        latest_cp = dict(cp)
                        latest_cp["sha256_ok"] = hashlib.sha256(
                            cp["state_json"].encode("utf-8")).hexdigest() \
                            == cp["state_sha256"]
                agents.append({"profile": dict(prof),
                               "active_lease": dict(lease) if lease else None,
                               "latest_checkpoint": latest_cp})

        stack_latest = None
        if _has_table(conn, "stack_snapshot"):
            row = conn.execute(
                "SELECT * FROM stack_snapshot ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                stack_latest = dict(row)
                captured = _parse_iso(row["captured_at"])
                stack_latest["captured_age"] = (
                    _age_str(now_dt, captured) if captured else None)
        # Polish (T-KRANIAL-DASHBOARD-POLISH): headline lifecycle metrics and
        # sweep findings, computed read-only with the same thresholds so the
        # page, `metrics`, and `sweep` never disagree.
        sweep = _sweep_findings(conn, now_dt,
                                age_threshold_hours=age_threshold_hours,
                                heartbeat_threshold_minutes=heartbeat_threshold_minutes)
    metrics = _metrics_data(db, now_iso=now)
    return {"generated_at": now, "db_path": str(db), "db_bytes": db.stat().st_size,
            "db_sha256": _sha256_file(db), "user_version": version,
            "integrity": integrity, "pending_migrations": pending,
            "python": sys.version.split()[0], "sqlite_version": sqlite3.sqlite_version,
            "table_counts": counts, "tickets": tickets, "leases": leases,
            "checkpoints": checkpoints, "gates": gates,
            "stalled": stalled, "agents": agents, "stack_latest": stack_latest,
            "metrics": metrics, "sweep": sweep,
            "stall_thresholds": {"heartbeat_minutes": heartbeat_threshold_minutes,
                                 "age_hours": age_threshold_hours}}


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def _table(headers, rows, min_width=900):
    if not rows:
        return '<p class="empty">None recorded.</p>'
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in row) + "</tr>"
                   for row in rows)
    # Scroll container: wide tables scroll inside their own box instead of
    # squeezing narrow columns (v1 wrapping defect). Layered Agents rows
    # need more room than the default, hence the min_width parameter.
    return (f'<div class="tbl-scroll"><table style="min-width:{min_width}px">'
            f"<thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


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
    stalled_rows = [[s["ticket_id"], "; ".join(s["reasons"])]
                    for s in data.get("stalled", [])]
    m = data.get("metrics") or {}
    mg, mc, me, ml, mcov = (m.get("gates", {}), m.get("checkpoints", {}),
                            m.get("evidence", {}), m.get("leases", {}),
                            m.get("coverage", {}))
    metrics_rows = [
        ["sendbacks (REJECTED gates)", mg.get("sendbacks", 0)],
        ["resumable tickets (latest checkpoint hash ok)", mc.get("resumable", 0)],
        ["checkpoints total / max seq", f"{mc.get('total', 0)} / {mc.get('max_seq', 0)}"],
        ["evidence total / bytes", f"{me.get('total', 0)} / {me.get('total_bytes', 0)}"],
        ["leases total / active / expired", f"{ml.get('total', 0)} / {ml.get('active', 0)} / {ml.get('expired_active', 0)}"],
        ["takeovers (tickets claimed >1x)", ml.get("takeovers", 0)],
        ["coverage complete (checkpoint+evidence+gate)",
         f"{mcov.get('complete', 0)}/{mcov.get('tickets', 0)} "
         f"({mcov.get('complete_fraction', 0):.1%})"],
    ]
    sw = data.get("sweep") or {}
    sweep_rows = [
        ["expired_leases", ", ".join(r["ticket_id"] for r in sw.get("expired_leases", [])) or "none"],
        ["stale_heartbeats", ", ".join(r["ticket_id"] for r in sw.get("stale_heartbeats", [])) or "none"],
        ["stale_tickets", ", ".join(r["id"] for r in sw.get("stale_tickets", [])) or "none"],
        ["claimed_no_checkpoint", ", ".join(r["ticket_id"] for r in sw.get("claimed_no_checkpoint", [])) or "none"],
    ]
    def _profile_layer(p, name):
        try:
            return json.loads(p.get("layers_json") or "{}").get(name, {})
        except ValueError:
            return {}

    agent_rows = []
    for a in data.get("agents", []):
        p, lease, cp = a["profile"], a["active_lease"], a["latest_checkpoint"]
        def _cell(col, layer_name, layer_key="name"):
            layer = _profile_layer(p, layer_name)
            if layer.get(layer_key):
                prov = layer.get("provenance", "unknown")
                return f"{layer[layer_key]} ({prov})"
            return p.get(col) or "-"
        agent_rows.append([
            p["seat_id"], p["display_name"], p["role"],
            _cell("harness", "harness"),
            _cell("runtime", "runtime"),
            _cell("endpoint_url", "endpoint"),
            _cell("engine", "engine"),
            _cell("model", "model"),
            p["status"], lease["ticket_id"] if lease else "-",
            lease["expires_at"] if lease else "-",
            f"seq {cp['seq']} @ {cp['created_at']} ok={cp['sha256_ok']}"
            if cp else "-"])
    stack = data.get("stack_latest")
    stack_layer_rows = []
    if stack:
        try:
            stack_layers = json.loads(stack.get("layers_json") or "{}")
        except ValueError:
            stack_layers = {}
        for layer_name in LAYER_NAMES:
            layer = stack_layers.get(layer_name, {})
            stack_layer_rows.append([
                layer_name, layer.get("name") or "unknown",
                layer.get("version") or "-", layer.get("provenance", "unknown"),
                layer.get("confidence", 0.0)])
        stack_rows = [
            ["captured_at", f"{stack['captured_at']} (age: {stack.get('captured_age') or 'unknown'})"],
            ["hostname", stack["hostname"]], ["os", stack["os"]],
            ["cpu", stack["cpu"]],
            ["ram", f"{_human_bytes(stack['ram_bytes']) or '-'}"
                    f" ({stack['ram_bytes']})" if stack.get("ram_bytes") is not None else "-"],
            ["gpu", stack["gpu"]],
            ["vram", f"{_human_bytes(stack['vram_bytes']) or '-'}"
                     f" ({stack['vram_bytes']})" if stack.get("vram_bytes") is not None else "-"],
            ["python_version", stack["python_version"]],
            ["kranial_version", stack["kranial_version"]],
            ["kranial_schema", stack["kranial_schema"]],
            ["engine (legacy flat)", f"{stack['engine_name']} {stack['engine_version'] or ''}"],
            ["harness (legacy flat)", f"{stack['harness_name']} {stack['harness_version'] or ''}"],
            ["source", stack["source"]]]
    else:
        stack_rows = []
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>kranial dashboard</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;line-height:1.45}}
h1{{font-size:1.5rem}} h2{{font-size:1.15rem;margin-top:2rem;border-bottom:1px solid #ccc;padding-bottom:.25rem}}
.tbl-scroll{{overflow-x:auto}} .tbl-scroll table{{border-collapse:collapse;width:100%;min-width:900px}}
th,td{{border:1px solid #ccc;padding:.35rem .5rem;text-align:left;vertical-align:top;overflow-wrap:anywhere;max-width:420px}}
th{{background:#eee;white-space:nowrap}} .empty{{color:#666;font-style:italic}}
.meta{{color:#555}} .bad{{color:#b00020;font-weight:600}}
button#cleanup-btn{{font:inherit;padding:.4rem .9rem;cursor:pointer}}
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

<h2>Metrics</h2>
<p>Headline lifecycle aggregates from <code>kranial metrics</code> (read-only,
same numbers as the command; <code>--baseline</code> diffs not shown here).</p>
{_table(["Metric", "Value"], metrics_rows)}

<h2>Sweep</h2>
<p>Findings from <code>kranial sweep</code> (dry-run view; nothing released by
generating this page, and no scheduler runs it for you — cleanup is lazy,
on demand only). Click <strong>Cleanup</strong> to release the expired
leases below now: served pages (<code>dashboard serve</code>, alias
<code>dashboard --serve</code>) apply it via <code>POST /cleanup</code>;
a static file shows the equivalent command instead.</p>
<p><button id="cleanup-btn" type="button"
  data-expired="{_esc(', '.join(r['ticket_id'] for r in sw.get('expired_leases', [])))}"
  data-command="kranial sweep --release-expired --json">Cleanup</button>
 <span id="cleanup-status" role="status"></span></p>
<p id="cleanup-command" hidden><code>kranial sweep --release-expired --json</code></p>
{_table(["Finding", "Tickets"], sweep_rows)}
<script>
document.getElementById("cleanup-btn").addEventListener("click", async () => {{
  const status = document.getElementById("cleanup-status");
  status.textContent = "cleaning up…";
  try {{
    const res = await fetch("/cleanup", {{method: "POST"}});
    if (!res.ok) throw new Error("HTTP " + res.status);
    const d = await res.json();
    status.textContent = "released: " +
      ((d.released || []).join(", ") || "[] (none expired)") +
      " — regenerate the page for fresh findings.";
  }} catch (err) {{
    document.getElementById("cleanup-command").hidden = false;
    status.textContent = "not served (static file): run the command above.";
  }}
}});
</script>

<h2>Stalled</h2>
<p>Thresholds: heartbeat age &gt; {_esc(data['stall_thresholds']['heartbeat_minutes'])}m,
OPEN/BLOCKED age &gt; {_esc(data['stall_thresholds']['age_hours'])}h, plus expired leases
and claimed tickets with no checkpoint. {_esc(len(data.get('stalled', [])))} stalled ticket(s).</p>
{_table(["Ticket", "Reasons (with age)"], stalled_rows)}

<h2>Agents</h2>
<p>Profile registry joined to the active lease (holder = seat_id or display_name)
and that ticket's latest checkpoint. Stack columns show the v6 layered model
(name with provenance in parentheses; 'unknown' when unconfirmed).</p>
{_table(["Seat", "Display name", "Role", "Harness", "Runtime", "Endpoint",
         "Engine", "Model", "Status",
         "Active ticket", "Lease expires", "Latest checkpoint"], agent_rows,
        min_width=1100)}

<h2>Stack</h2>
{"" if stack else '<p class="empty">not captured yet — run <code>python kranial.py stack capture</code>.</p>'}
<h3>Layers (v6)</h3>
{_table(["Layer", "Name", "Version", "Provenance", "Confidence"], stack_layer_rows) if stack else '<p class="empty">not captured yet</p>'}
<h3>Capture details</h3>
{_table(["Field", "Value"], stack_rows) if stack else ""}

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
<code>python kranial.py dashboard</code> (or regenerated per request by
<code>dashboard serve</code> / alias <code>dashboard --serve</code>, which
also powers the cleanup button); no background scheduler runs anything.</p>
</body></html>
"""


def cmd_dashboard(args):
    db = _resolve_db(args)
    config = _config_for_args(args)
    heartbeat_minutes = resolve_setting(
        "heartbeat_threshold_minutes",
        explicit=args.heartbeat_threshold_minutes,
        env_name="KRANIAL_HEARTBEAT_THRESHOLD_MINUTES", config=config,
        default=30, cast=int)
    age_hours = resolve_setting(
        "age_threshold_hours", explicit=args.age_threshold_hours,
        env_name="KRANIAL_AGE_THRESHOLD_HOURS", config=config,
        default=24, cast=int)
    if getattr(args, "serve", False):
        # Alias of `dashboard serve`: identical resolution, --check,
        # --fallback and server; only the entry point differs.
        _dashboard_serve(db, config, args)
        return
    data = _dashboard_data(
        db, limit=args.limit,
        heartbeat_threshold_minutes=heartbeat_minutes,
        age_threshold_hours=age_hours, now_iso=args.now)
    out = Path(resolve_setting("dashboard_out", explicit=args.out,
                               env_name="KRANIAL_DASHBOARD_OUT", config=config,
                               default="dashboard.html"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_render_dashboard(data), encoding="utf-8")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"dashboard written: {out}")


# ---------------------------------------------------------------- dashboard serve

DASHBOARD_PORT_MIN = 1
DASHBOARD_PORT_MAX = 65535
DASHBOARD_PORT_DEFAULT = 8765
DASHBOARD_HOST_DEFAULT = "127.0.0.1"


def resolve_dashboard_port(explicit=None, env_name="KRANIAL_DASHBOARD_PORT",
                           config=None, default=DASHBOARD_PORT_DEFAULT, env=None):
    """Port precedence: explicit --port > $KRANIAL_DASHBOARD_PORT > config
    'dashboard_port' > built-in default (8765). Raises SystemExit on a
    non-integer or out-of-range value from the winning source."""
    port = resolve_setting("dashboard_port", explicit=explicit, env_name=env_name,
                           config=config, default=default, env=env, cast=int)
    if not isinstance(port, int) or not DASHBOARD_PORT_MIN <= port <= DASHBOARD_PORT_MAX:
        raise SystemExit(
            f"error: invalid dashboard port {port!r} "
            f"(must be {DASHBOARD_PORT_MIN}..{DASHBOARD_PORT_MAX})")
    return port


def resolve_dashboard_host(explicit=None, env_name="KRANIAL_DASHBOARD_HOST",
                           config=None, default=DASHBOARD_HOST_DEFAULT, env=None):
    return resolve_setting("dashboard_host", explicit=explicit, env_name=env_name,
                           config=config, default=default, env=env)


def _port_available(host, port):
    """Bind probe: True when (host, port) can be bound right now."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
        return True
    except OSError:
        return False


def check_dashboard_port(host, port, max_fallbacks=0):
    """Dynamic port check: report whether the resolved port is free; with
    max_fallbacks > 0, walk upward from the requested port to the first
    free one instead of failing on a busy port. Returns a dict with the
    requested/resolved/final ports, availability, and every attempt."""
    attempts = []
    for candidate in range(port, min(port + max_fallbacks + 1, DASHBOARD_PORT_MAX + 1)):
        free = _port_available(host, candidate)
        attempts.append({"port": candidate, "available": free})
        if free:
            return {"host": host, "requested_port": port,
                    "resolved_port": candidate, "available": True,
                    "fallback_used": candidate != port, "attempts": attempts}
    return {"host": host, "requested_port": port,
            "resolved_port": None, "available": False,
            "fallback_used": False, "attempts": attempts}


def _dashboard_handler(render_html, render_json, cleanup=None):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path in ("/", "/index.html"):
                body, ctype = render_html(), "text/html; charset=utf-8"
            elif self.path == "/dashboard.json":
                body, ctype = render_json(), "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):  # noqa: N802
            # Cleanup button: only on a served page, releases expired
            # leases only (lazy sweep --release-expired).
            if cleanup is not None and self.path == "/cleanup":
                payload = json.dumps(cleanup(), indent=2,
                                     ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_error(404)

        def log_message(self, *args):  # keep stdout clean
            pass

    return DashboardHandler


def dashboard_server(host, port, render_html, render_json, cleanup=None):
    """ThreadingHTTPServer bound to (host, port); port 0 picks an ephemeral
    port (server_address then reports the real one)."""
    return ThreadingHTTPServer(
        (host, port), _dashboard_handler(render_html, render_json, cleanup))


def _dashboard_serve(db, config, args):
    """One serve implementation behind both entry points: the canonical
    `dashboard serve` and the `dashboard --serve` alias. Host/port resolve
    --flag > env > config > default (port 8765, host 127.0.0.1); --check
    probes and exits; --fallback walks upward from a busy port; the startup
    banner prints the actual bound URL."""
    host = resolve_dashboard_host(explicit=args.host, config=config)
    if args.port == 0 and not args.check:
        # Explicit ephemeral bind (tests/scripts): skip resolution/probe;
        # the banner below still prints the actual bound URL.
        port = 0
    else:
        requested = resolve_dashboard_port(explicit=args.port, config=config)
        check = check_dashboard_port(
            host, requested,
            max_fallbacks=args.max_fallbacks if args.fallback else 0)
        if args.check:
            if args.json:
                print(json.dumps(check, indent=2, ensure_ascii=False))
            else:
                print(f"dashboard port check: {host}:{check['requested_port']} "
                      f"available={check['available']} "
                      f"resolved={check['resolved_port']}")
            raise SystemExit(0 if check["available"] else 1)
        if not check["available"]:
            raise SystemExit(
                f"error: no free dashboard port from {requested} "
                f"({len(check['attempts'])} attempt(s) on {host}) — "
                "pass --fallback or set a free --port")
        port = check["resolved_port"]
    thresholds = {
        "heartbeat_threshold_minutes": resolve_setting(
            "heartbeat_threshold_minutes",
            explicit=args.heartbeat_threshold_minutes,
            env_name="KRANIAL_HEARTBEAT_THRESHOLD_MINUTES", config=config,
            default=30, cast=int),
        "age_threshold_hours": resolve_setting(
            "age_threshold_hours", explicit=args.age_threshold_hours,
            env_name="KRANIAL_AGE_THRESHOLD_HOURS", config=config,
            default=24, cast=int)}

    def _data():
        return _dashboard_data(db, limit=args.limit, now_iso=args.now, **thresholds)

    def render_html():
        return _render_dashboard(_data())

    def render_json():
        return json.dumps(_data(), indent=2, ensure_ascii=False)

    def cleanup():
        now_dt = _parse_iso(args.now) if args.now else datetime.now(SGT)
        return _do_sweep(db, now_dt, release_expired=True, **thresholds)

    server = dashboard_server(host, port, render_html, render_json, cleanup)
    print(f"dashboard serving: http://{host}:{server.server_address[1]} "
          f"(db={db}, GET / read-only; POST /cleanup = lazy sweep "
          f"--release-expired; regenerated per request) — Ctrl+C to stop",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def cmd_dashboard_serve(args):
    _dashboard_serve(_resolve_db(args), _config_for_args(args), args)


# ---------------------------------------------------------------- metrics
def _metrics_data(db: Path, now_iso: str | None = None) -> dict:
    """Read-only lifecycle aggregates: sendbacks, resume coverage, takeover
    signals, and gate/evidence/checkpoint coverage vs a comparable baseline.

    Pure aggregation over the existing tables — no writes, no new schema.
    `coverage` is the fraction of tickets that have all three lifecycle
    artefacts (a checkpoint, evidence, and a gate row); `resumable` counts
    tickets whose latest checkpoint hash verifies and whose lease state is
    known (active, or released after a close)."""
    now_dt = _parse_iso(now_iso) if now_iso else datetime.now(SGT)
    with _ro_conn_ctx(db) as conn:
        def grouped(sql):
            return [{"key": r[0], "count": r[1]} for r in conn.execute(sql)]

        tickets = {"by_status": [], "by_assignee": [], "total": 0}
        if _has_table(conn, "ticket"):
            tickets["by_status"] = grouped(
                "SELECT status, COUNT(*) FROM ticket GROUP BY status ORDER BY 2 DESC, 1")
            tickets["by_assignee"] = grouped(
                "SELECT assignee, COUNT(*) FROM ticket GROUP BY assignee ORDER BY 2 DESC, 1")
            tickets["total"] = conn.execute(
                "SELECT COUNT(*) FROM ticket").fetchone()[0]

        gates = {"by_outcome": [], "sendbacks": 0, "sendback_tickets": []}
        if _has_table(conn, "ticket_gate"):
            gates["by_outcome"] = grouped(
                "SELECT outcome, COUNT(*) FROM ticket_gate GROUP BY outcome ORDER BY 2 DESC, 1")
            gates["sendbacks"] = conn.execute(
                "SELECT COUNT(*) FROM ticket_gate WHERE outcome = 'REJECTED'").fetchone()[0]
            gates["sendback_tickets"] = [
                {"ticket_id": r[0], "rejections": r[1]} for r in conn.execute(
                    "SELECT ticket_id, COUNT(*) FROM ticket_gate"
                    " WHERE outcome = 'REJECTED' GROUP BY ticket_id ORDER BY 2 DESC, 1")]

        checkpoints = {"total": 0, "max_seq": 0, "resumable": 0, "hash_ok": 0}
        if _has_table(conn, "checkpoint"):
            checkpoints["total"] = conn.execute(
                "SELECT COUNT(*) FROM checkpoint").fetchone()[0]
            checkpoints["max_seq"] = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM checkpoint").fetchone()[0]
            for r in conn.execute(
                    "SELECT ticket_id, state_json, state_sha256 FROM checkpoint"
                    " WHERE id IN (SELECT MAX(id) FROM checkpoint GROUP BY ticket_id)"):
                if hashlib.sha256(r["state_json"].encode("utf-8")).hexdigest() == r["state_sha256"]:
                    checkpoints["hash_ok"] += 1
                    checkpoints["resumable"] += 1

        evidence = {"total": 0, "total_bytes": 0, "by_kind": []}
        if _has_table(conn, "evidence"):
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM evidence").fetchone()
            evidence["total"], evidence["total_bytes"] = row[0], row[1]
            evidence["by_kind"] = grouped(
                "SELECT kind, COUNT(*) FROM evidence GROUP BY kind ORDER BY 2 DESC, 1")

        leases = {"total": 0, "active": 0, "expired_active": 0, "takeovers": 0,
                  "reclaimed_tickets": []}
        if _has_table(conn, "lease"):
            leases["total"] = conn.execute("SELECT COUNT(*) FROM lease").fetchone()[0]
            active = [dict(r) for r in conn.execute(
                "SELECT * FROM lease WHERE released_at IS NULL")]
            leases["active"] = len(active)
            leases["expired_active"] = sum(
                1 for r in active if r["expires_at"] and r["expires_at"] <= _fmt_iso(now_dt))
            # A takeover/reclaim: a ticket claimed more than once — either a
            # second holder, or the same holder re-claiming after expiry.
            for tid, n, holders in conn.execute(
                    "SELECT ticket_id, COUNT(*), COUNT(DISTINCT holder) FROM lease"
                    " GROUP BY ticket_id HAVING COUNT(*) > 1 ORDER BY 2 DESC, 1"):
                leases["reclaimed_tickets"].append(
                    {"ticket_id": tid, "claims": n, "distinct_holders": holders})
            leases["takeovers"] = len(leases["reclaimed_tickets"])

        coverage = {"tickets": tickets["total"], "with_checkpoint": 0,
                    "with_evidence": 0, "with_gate": 0, "complete": 0,
                    "complete_fraction": 0.0}
        if _has_table(conn, "ticket"):
            for tid in [r[0] for r in conn.execute("SELECT id FROM ticket")]:
                has_cp = _has_table(conn, "checkpoint") and bool(conn.execute(
                    "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                has_ev = _has_table(conn, "evidence") and bool(conn.execute(
                    "SELECT 1 FROM evidence WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                has_gt = _has_table(conn, "ticket_gate") and bool(conn.execute(
                    "SELECT 1 FROM ticket_gate WHERE ticket_id = ? LIMIT 1", (tid,)).fetchone())
                coverage["with_checkpoint"] += has_cp
                coverage["with_evidence"] += has_ev
                coverage["with_gate"] += has_gt
                coverage["complete"] += has_cp and has_ev and has_gt
            if coverage["tickets"]:
                coverage["complete_fraction"] = round(
                    coverage["complete"] / coverage["tickets"], 4)
    return {"generated_at": _fmt_iso(now_dt), "db_path": str(db),
            "db_bytes": db.stat().st_size, "db_sha256": _sha256_file(db),
            "user_version": None,  # filled by cmd_metrics via a read-only open
            "tickets": tickets, "gates": gates, "checkpoints": checkpoints,
            "evidence": evidence, "leases": leases, "coverage": coverage}


def _metrics_diff(current: dict, baseline: dict) -> dict:
    """Delta of headline counters vs a baseline `metrics --json` snapshot."""
    def pick(d, *path):
        for p in path:
            d = d.get(p, {}) if isinstance(d, dict) else {}
        return d
    keys = [("tickets_total", ("tickets", "total")),
            ("sendbacks", ("gates", "sendbacks")),
            ("checkpoints_total", ("checkpoints", "total")),
            ("checkpoints_max_seq", ("checkpoints", "max_seq")),
            ("resumable", ("checkpoints", "resumable")),
            ("evidence_total", ("evidence", "total")),
            ("evidence_total_bytes", ("evidence", "total_bytes")),
            ("leases_total", ("leases", "total")),
            ("leases_active", ("leases", "active")),
            ("takeovers", ("leases", "takeovers")),
            ("coverage_complete", ("coverage", "complete")),
            ("coverage_complete_fraction", ("coverage", "complete_fraction"))]
    out = {}
    for name, path in keys:
        cur, base = pick(current, *path), pick(baseline, *path)
        if isinstance(cur, (int, float)) and isinstance(base, (int, float)):
            out[name] = {"baseline": base, "current": cur, "delta": round(cur - base, 4)}
    return out


def _render_metrics(data: dict, diff: dict | None = None) -> str:
    lines = [f"kranial metrics — {data['generated_at']}  db={data['db_path']} "
             f"({data['db_bytes']} bytes, sha256={data['db_sha256'][:16]}…)"]
    t, g, c, e, l, cov = (data["tickets"], data["gates"], data["checkpoints"],
                          data["evidence"], data["leases"], data["coverage"])
    lines.append(f"tickets: {t['total']}  by_status={ {r['key']: r['count'] for r in t['by_status']} }")
    lines.append(f"gates: sendbacks(REJECTED)={g['sendbacks']}  "
                 f"by_outcome={ {r['key']: r['count'] for r in g['by_outcome']} }")
    lines.append(f"checkpoints: total={c['total']} max_seq={c['max_seq']} "
                 f"latest_hash_ok={c['hash_ok']} resumable={c['resumable']}")
    lines.append(f"evidence: total={e['total']} bytes={e['total_bytes']} "
                 f"by_kind={ {r['key']: r['count'] for r in e['by_kind']} }")
    lines.append(f"leases: total={l['total']} active={l['active']} "
                 f"expired_active={l['expired_active']} takeovers(reclaimed)={l['takeovers']}")
    lines.append(f"coverage: complete(checkpoint+evidence+gate)={cov['complete']}/"
                 f"{cov['tickets']} = {cov['complete_fraction']:.1%} "
                 f"(checkpoint {cov['with_checkpoint']}, evidence {cov['with_evidence']}, "
                 f"gate {cov['with_gate']})")
    if diff:
        lines.append("vs baseline:")
        for k, v in diff.items():
            lines.append(f"  {k}: {v['baseline']} -> {v['current']} ({v['delta']:+})")
    return "\n".join(lines)


def cmd_metrics(args):
    db = _resolve_db(args)
    data = _metrics_data(db, now_iso=args.now)
    # user_version needs a connection; fill it without mutating the DB.
    try:
        with _ro_conn(db) as conn:
            data["user_version"] = user_version(conn)
    except sqlite3.Error:
        data["user_version"] = None
    diff = None
    if args.baseline:
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        diff = _metrics_diff(data, baseline)
        if args.json:
            data["baseline"] = args.baseline
            data["diff"] = diff
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(_render_metrics(data, diff))


# ---------------------------------------------------------------- sweep
def _sweep_findings(conn, now_dt, age_threshold_hours: int = 24,
                    heartbeat_threshold_minutes: int = 30) -> dict:
    """Findings for sweep: expired unreleased leases (reclaimable), active
    leases with stale heartbeats, OPEN/BLOCKED tickets older than the age
    threshold, and claimed tickets with no checkpoint (checkpoint lost).
    Read-only; the caller decides whether to apply the release action."""
    now = _fmt_iso(now_dt)
    findings = {"expired_leases": [], "stale_heartbeats": [], "stale_tickets": [],
                "claimed_no_checkpoint": []}
    if _has_table(conn, "lease"):
        hb_cutoff = now_dt - timedelta(minutes=heartbeat_threshold_minutes)
        for r in conn.execute("SELECT * FROM lease WHERE released_at IS NULL"):
            row = dict(r)
            exp, hb = _parse_iso(row["expires_at"]), _parse_iso(row["heartbeat_at"])
            if exp and exp <= now_dt:
                findings["expired_leases"].append(row)
            elif hb and hb < hb_cutoff:
                findings["stale_heartbeats"].append(row)
            if _has_table(conn, "checkpoint") and not conn.execute(
                    "SELECT 1 FROM checkpoint WHERE ticket_id = ? LIMIT 1",
                    (row["ticket_id"],)).fetchone():
                findings["claimed_no_checkpoint"].append(row)
    if _has_table(conn, "ticket"):
        age_cutoff = now_dt - timedelta(hours=age_threshold_hours)
        for t in conn.execute(
                "SELECT id, status, created_date, assignee FROM ticket"
                " WHERE status IN ('OPEN', 'BLOCKED')"):
            created = _parse_iso(t["created_date"])
            if created and created < age_cutoff:
                findings["stale_tickets"].append(dict(t))
    return findings


def _do_sweep(db: Path, now_dt: datetime, age_threshold_hours: int = 24,
              heartbeat_threshold_minutes: int = 30,
              release_expired: bool = False) -> dict:
    """One sweep pass. Findings are always computed first (read-only);
    expired leases are released only when `release_expired` — the lazy
    cleanup path used by `sweep --release-expired` and the dashboard
    cleanup button (POST /cleanup), never at dashboard generation."""
    with _ro_conn(db) as conn:
        findings = _sweep_findings(conn, now_dt,
                                   age_threshold_hours=age_threshold_hours,
                                   heartbeat_threshold_minutes=heartbeat_threshold_minutes)
    released = []
    if release_expired and findings["expired_leases"]:
        with db_conn(db) as conn:
            for lease in findings["expired_leases"]:
                conn.execute("UPDATE lease SET released_at = ? WHERE id = ?",
                             (_fmt_iso(now_dt), lease["id"]))
                released.append(lease["ticket_id"])
            conn.commit()
    return {"generated_at": _fmt_iso(now_dt), "db_path": str(db),
            "dry_run": not release_expired,
            "age_threshold_hours": age_threshold_hours,
            "heartbeat_threshold_minutes": heartbeat_threshold_minutes,
            "findings": findings, "released": released}


def cmd_sweep(args):
    now_dt = _parse_iso(args.now) if args.now else datetime.now(SGT)
    result = _do_sweep(_resolve_db(args), now_dt,
                       age_threshold_hours=args.age_threshold_hours,
                       heartbeat_threshold_minutes=args.heartbeat_threshold_minutes,
                       release_expired=args.release_expired)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        f = result["findings"]
        print(f"sweep — {result['generated_at']}  dry_run={result['dry_run']}")
        print(f"expired_leases: {[r['ticket_id'] for r in f['expired_leases']]}")
        print(f"stale_heartbeats: {[r['ticket_id'] for r in f['stale_heartbeats']]}")
        print(f"stale_tickets: {[r['id'] for r in f['stale_tickets']]}")
        print(f"claimed_no_checkpoint: {[r['ticket_id'] for r in f['claimed_no_checkpoint']]}")
        if result["released"]:
            print(f"released: {result['released']}")
        elif args.release_expired:
            print("released: [] (none expired)")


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


# ---------------------------------------------------------------- guide
def _guide_source() -> Path:
    """Bundled KRANIAL_SEAT_GUIDE.md (package data next to __init__.py)."""
    return Path(__file__).resolve().parent / "KRANIAL_SEAT_GUIDE.md"


def _guide_dest(home) -> Path:
    return _config_home(home) / "KRANIAL_SEAT_GUIDE.md"


def cmd_guide_install(args):
    src = _guide_source()
    if not src.is_file():
        raise SystemExit(f"error: bundled guide not found: {src}")
    dest = _guide_dest(args.home)
    if dest.exists() and not args.force:
        print(f"guide already installed (use --force to overwrite): {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    dest.write_bytes(data)
    print(f"guide installed: {dest} ({len(data)} bytes, sha256={hashlib.sha256(data).hexdigest()})")


def cmd_guide_show(args):
    src = _guide_source()
    if not src.is_file():
        raise SystemExit(f"error: bundled guide not found: {src}")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(src.read_text(encoding="utf-8"))


def cmd_guide_path(args):
    print(f"source: {_guide_source()}")
    print(f"destination: {_guide_dest(args.home)}")


def _resolve_holder(args):
    """Holder default: explicit --holder > $KRANIAL_DEFAULT_HOLDER > config
    default_holder > OS user. A resolution that lands on 'unknown' is not
    safe to checkpoint under, so fail with how to set it."""
    holder = (getattr(args, "holder", None) or "").strip()
    if holder:
        return holder
    resolved = resolve_setting(
        "default_holder", env_name="KRANIAL_DEFAULT_HOLDER",
        config=_config_for_args(args), default=_default_holder())
    if not resolved or resolved == "unknown":
        raise SystemExit(
            "error: holder could not be inferred safely — pass --holder "
            "<seat>, set $KRANIAL_DEFAULT_HOLDER, or set config default_holder")
    return resolved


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
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "ticket")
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
            if sets:
                conn.execute(f"UPDATE ticket SET {', '.join(sets)} WHERE id = ?",
                             (*params, args.ticket))
                conn.commit()
                print(f"updated ticket {args.ticket} (single row): "
                      f"{', '.join(f'{s.split(' = ')[0]}={v}' for s, v in zip(sets, params))}")
            else:
                print(f"ticket {args.ticket} already exists (single row, unchanged)")
            return
        if instructions is not None:
            conn.execute(
                "INSERT INTO ticket (id, created_date, assignee, attempt, status,"
                " original_instructions, original_instructions_sha256)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.created_date or now_sgt()[:10],
                 args.assignee, args.attempt or "v1", args.status or "OPEN",
                 instructions, instructions_hash))
        else:
            conn.execute(
                "INSERT INTO ticket (id, created_date, assignee, attempt, status)"
                " VALUES (?, ?, ?, ?, ?)",
                (args.ticket, args.created_date or now_sgt()[:10],
                 args.assignee, args.attempt or "v1", args.status or "OPEN"))
        conn.commit()
    print(f"added ticket {args.ticket} for {args.assignee}")


def cmd_claim(args):
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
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
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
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
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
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
    at = datetime.fromisoformat(args.at) if args.at else datetime.now(SGT)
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
            "SELECT gate FROM ticket_gate WHERE ticket_id = ? ORDER BY id DESC LIMIT 1",
            (args.ticket,)).fetchone()
        if not last_gate:
            raise SystemExit(f"error: {args.ticket} has no gate row — record a gate first")
        if bool(args.state_file) == bool(args.state_json):
            state = {"stage": "done", "outcome": args.outcome, "holder": args.holder}
        else:
            raw = (Path(args.state_file).read_text(encoding="utf-8")
                   if args.state_file else args.state_json)
            try:
                state = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"error: state is not JSON: {exc}")
            state.setdefault("stage", "done")
            state.setdefault("outcome", args.outcome)
        seq, digest = _write_checkpoint(conn, args.ticket, args.holder, state,
                                        fence=fence)
        conn.execute(
            "UPDATE ticket SET status = ?, gate = ?, closed_date = ? WHERE id = ?",
            (args.outcome, last_gate["gate"], _fmt_iso(at)[:10], args.ticket))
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
                                       or parsed.get("stage") == "done"):
            raise SystemExit("error: policy 'light' checkpoints only at "
                             "end/milestones: set \"milestone\": true or "
                             "\"stage\": \"done\"")
        if "policy_reason" in parsed:
            _reason = parsed["policy_reason"]
            if not isinstance(_reason, str) or not _reason.strip():
                raise SystemExit("error: 'policy_reason' must be a "
                                 "non-empty string when given")
            parsed = dict(parsed, policy_reason=_reason.strip())
        if policy == "batch" and not steps_in_state:
            raise SystemExit("error: policy 'batch' requires completed "
                             "steps (state 'steps' or --batch-steps)")
        if (batch_steps is not None or policy != DEFAULT_POLICY) and not parsed.get("stage"):
            # Resume must stay unambiguous: the next step is `stage`.
            raise SystemExit("error: policy/batch checkpoint requires "
                             "'stage' naming the next step (resume next_step)")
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
    at = datetime.now(SGT)
    renewed_expires = None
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
                # Heartbeat renewal in the same transaction: only an
                # unexpired active lease is renewed; fence is preserved.
                if _has_table(conn, "lease"):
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
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if getattr(args, "json", False):
        print(json.dumps({"ticket": args.ticket, "seq": seq, "sha256": digest,
                          "fence": fence, "evidence": evidence,
                          "policy": policy,
                          "policy_reason": parsed.get("policy_reason") if isinstance(parsed, dict) else None,
                          "batch_steps": len(steps_in_state or []),
                          "lease_expires_at": renewed_expires}, ensure_ascii=False))
        return
    print(f"checkpoint seq={seq} for {args.ticket} sha256={digest} fence={fence} policy={policy}" + (f" batch_steps={len(steps_in_state)}" if steps_in_state else ""))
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
                           if datetime.fromisoformat(lease['expires_at']) > datetime.now(SGT)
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
                preamble["next_step"] = state.get("stage") if isinstance(state, dict) else None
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
            lease["expires_at"]) > datetime.now(SGT) else "expired")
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
            checkpoint = {
                "seq": row["seq"], "sha256": row["state_sha256"],
                "sha256_ok": hashlib.sha256(
                    row["state_json"].encode("utf-8")).hexdigest()
                    == row["state_sha256"],
                "holder": row["holder"], "created_at": row["created_at"],
                "fence": cp_fence, "next_step": state.get("stage"),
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
                "fence": int(r["fence"]) if "fence" in r.keys() else 0})
    named_gate = ticket.get("gate") or "NONE"
    if named_gate in ("", "NONE"):
        named_gate = gates[-1]["gate"] if gates else None
    packet = {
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
        elif packet["evidence"]:
            packet["evidence"].pop()
            packet["evidence_truncated"] = True
            packet["truncated"] = True
        elif packet["gates"]:
            packet["gates"].pop()
            packet["gates_truncated"] = True
            packet["truncated"] = True
        elif len(packet["next_commands"]) > 1:
            # Keep claim + checkpoint (the essentials) until only claim
            # remains; drop verify/evidence first.
            packet["next_commands"].pop()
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


def _verify_check(name, ok, detail=None):
    check = {"name": name, "status": "pass" if ok else "fail"}
    if not ok and detail is not None:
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
    requires at least one gate row, and (with --run-checks) runs only
    commands explicitly recorded as acceptance checks.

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

    if _has_table(conn, "evidence"):
        rows = conn.execute(
            "SELECT * FROM evidence WHERE ticket_id = ? ORDER BY id ASC",
            (ticket_id,)).fetchall()
        if not rows:
            checks.append(_verify_check("evidence", False, "no evidence recorded"))
        for r in rows:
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
        if datetime.fromisoformat(lease["expires_at"]) <= datetime.now(SGT):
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

    if _has_table(conn, "ticket_gate"):
        gates = conn.execute(
            "SELECT COUNT(*) FROM ticket_gate WHERE ticket_id = ?",
            (ticket_id,)).fetchone()[0]
        if gates:
            checks.append(_verify_check("gate", True))
        else:
            named = trow["gate"] if "gate" in trow.keys() else "NONE"
            checks.append(_verify_check(
                "gate", False, f"no gate row recorded (named gate: {named or 'NONE'})"))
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
    return {"ticket": ticket_id,
            "ok": all(c["status"] == "pass" for c in checks), "checks": checks}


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
            else:
                print(f"FAIL {c['name']}: {c.get('detail', '')}")
        passed = sum(1 for c in result["checks"] if c["status"] == "pass")
        print(f"verify {result['ticket']}: "
              f"{'PASS' if result['ok'] else 'FAIL'} "
              f"({passed}/{len(result['checks'])} checks passed)")
    raise SystemExit(0 if result["ok"] else 1)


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
        if _has_column(conn, "ticket_gate", "fence"):
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor, fence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome,
                 args.at or now_sgt(), args.verbatim, args.decision_md_anchor, fence))
        else:
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (args.ticket, args.gate, inspector, args.outcome,
                 args.at or now_sgt(), args.verbatim, args.decision_md_anchor))
        conn.commit()
    print(f"gate {args.outcome} recorded for {args.ticket} "
          f"(gate={args.gate} inspector={inspector} fence={fence})")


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


# ---------------------------------------------------------------- roles
# Role contracts (T-KRANIAL-ROLES-TOPOLOGY): roles are contracts, not
# required seats. One seat may wear several roles on different passes, and
# several seats may share one role; a seat is only ever required to be
# registered (`agent add`) and to claim/checkpoint under its current role.
# Gate separation is structural: the worker who produced evidence never
# records the gate that accepts it, and the human final gate is never
# recorded by a seat on its own authority.

ROLE_CONTRACTS = {
    "decomposer": {
        "optional": False,
        "summary": "Splits intent into one-deliverable atomic tickets; "
                   "owns scope, acceptance checks, must-remain-unchanged.",
        "does": ["Write tickets with exact inputs, deliverable, "
                 "constraints, acceptance check, named gate",
                 "Keep each ticket to one gated step",
                 "Route each ticket to exactly one named worker"],
        "does_not": ["Execute production work or fix code",
                     "Approve its own decomposition at a gate it also passes"],
        "inputs": ["Producer intent / approved method and canon"],
        "outputs": ["Atomic ticket (AGENTS.md section 5 format)"],
        "gates": ["REVIEWER inspection before dispatch"],
        "lifecycle": ["ticket schema", "ticket lint --file <ticket>"],
        "soul_block": "Decomposer: 1. Take producer intent and the approved method and canon. 2. Split into one-deliverable atomic tickets per `kranial ticket schema`. 3. Run `kranial ticket lint --file <ticket>` until ok:true. 4. Route each ticket to exactly one named worker; no production work, self-approval, or merges. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "worker": {
        "optional": False,
        "summary": "Executes exactly one self-contained ticket as written; "
                   "returns evidence, not approval.",
        "does": ["Choose checkpoint policy (light/batch/standard) at "
                 "preflight; checkpoint per that policy (never "
                 "mid-step, never before compaction)",
                 "Produce deliverable + hash-recorded evidence",
                 "Stop at the named gate; return to inspection"],
        "does_not": ["Record its own acceptance gate",
                     "Change method, recipe, source, or destination",
                     "Use retries to evade inspection or the gate"],
        "inputs": ["One self-contained ticket naming exact paths"],
        "outputs": ["Deliverable + evidence rows (bytes/sha256 by CLI)"],
        "gates": ["None by worker — REVIEWER first, then named gate"],
        "lifecycle": ["packet/claim -> checkpoint --require-lease "
                      "(+ --evidence-file) -> stop at named gate"],
        "soul_block": "Worker: 1. Preflight feasibility; stop and ask to re-scope or issue better tools if the ticket cannot fit. Choose the checkpoint policy at preflight, after inspecting the work: `light` (trivial/short; checkpoint at end/milestones only, evidence optional), `batch` (large but non-critical, many micro-steps; record several completed micro-steps per checkpoint with `--batch-steps-json`/`--batch-steps-file`), or `standard` (important/precise/risky/irreversible/handoff-likely; checkpoint each completed step, `--evidence-file` only when a completed step produced an artifact worth proving). Uncertain: default `standard`. Record the chosen policy and reason (`policy`, `policy_reason` in the state) in the first checkpoint. 2. Fresh ticket: claim first: `kranial claim --ticket <id> --holder <seat>` (record expiry and fence). Resume: `kranial packet --ticket <id> --json` or `kranial resume --ticket <id> --reason compaction|dropped-ticket|explicit`. 3. Execute the ticket as written, one deliverable. 4. Checkpoint per the chosen policy, never mid-step and never before compaction, in one call: `kranial checkpoint --ticket <id> --holder <seat> --require-lease --fence <token> --state-file <state.json> --policy light|batch|standard [--evidence-file <path>] [--batch-steps-json <json>|--batch-steps-file <file>]` (hashes computed, lease renewed). Off-checkpoint only: `kranial evidence add --ticket <id> --path <path> --kind <kind> --fence <token>`. Use the fence returned by claim on every write; a stale fence is rejected with no row written, so reclaim and resume first. 5. Stop at the named gate and return for inspection; record no acceptance gate; change no method, recipe, source, or destination. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "inspector": {
        "optional": False,
        "summary": "Checks files, hashes, diffs, tests, captures vs "
                   "the ticket; worker claims/self-QA are evidence, not approval.",
        "does": ["Verify ticket-named evidence, not the worker's summary",
                 "Record REVIEWER gate; REJECTED names the exact failed check",
                 "Dispatch ticketed surgical retries (default 3), naming "
                 "what must stay unchanged"],
        "does_not": ["Fix code, assets, or method in an inspection",
                     "Approve on a same-model checker without independent value"],
        "inputs": ["Ticket, evidence paths, acceptance check"],
        "outputs": ["REVIEWER gate row + defect list with reproduction"],
        "gates": ["REVIEWER (first gate)"],
        "lifecycle": ["packet -> verify evidence hashes -> gate "
                      "--gate REVIEWER"],
        "soul_block": "Inspector: 1. Read the ticket and `kranial packet --ticket <id> --json`; bounded `kranial ticket checkpoints --ticket <id> --limit N` pages. 2. Verify evidence from disk: open each named file, check bytes/sha256 vs its evidence row, run the acceptance check, inspect diffs, tests, and captures; claim is not evidence. 3. Record the gate only: `kranial gate --ticket <id> --gate REVIEWER --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --fence <token from active claim>`; REJECTED names the exact failed check. The gate validates the fence and an unexpired lease, not the claim holder; a stale fence is rejected with no row written. 4. Return fixes to the named worker; fix nothing in an inspection; no same-model approval without independent value. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "gatekeeper": {
        "optional": False,
        "summary": "Human final gate: canon, method, visual approval, "
                   "batch, promotion, spending, merge — never self-recorded.",
        "does": ["Decide the named final gate from inspected evidence",
                 "Record HUMAN gate, decision verbatim (word-for-word, dated)",
                 "Hold batch/promotion/wiring until it passes"],
        "does_not": ["Produce or inspect its own work; be replaced by a bot",
                     "Approve by chat alone (chat-only decisions did not happen)"],
        "inputs": ["Inspected evidence + gate rows"],
        "outputs": ["HUMAN gate row with --verbatim decision"],
        "gates": ["HUMAN (last, where reserved); LEAD: method sign-off / before-v4"],
        "lifecycle": ["gate --gate HUMAN --verbatim \"<decision>\""],
        "soul_block": "Gatekeeper (human final gate): 1. Decide the named final gate (canon, method, visual approval, batch, promotion, spending, merge) from inspected evidence only. 2. Record it with `kranial gate --ticket <id> --gate HUMAN --inspector <name> --outcome APPROVED|REJECTED|BLOCKED --verbatim \"<decision, word-for-word, dated>\" [--fence <token from active claim>]`; LEAD only for method sign-off or before a v4 attempt. 3. Hold batch, promotion, and wiring until passed; chat-only decisions did not happen. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Consult mode (read-only): method/QA only - tickets, leases, checkpoints via pinned CLI/DB; preflight, challenge assumptions early, never claim a lease or commit unless ticketed; stop at the named gate."
    },
    "router": {
        "optional": True,
        "summary": "Optional pass-through: one named worker, verbatim; "
                   "result returned faithfully. No judgement or work.",
        "does": ["Delegate each ticket verbatim to the named worker",
                 "Escalate ambiguity, approval, spending, conflicts",
                 "Separate worker claim from independent inspection"],
        "does_not": ["Substitute a bot, edit, test, judge, approve, or merge",
                     "Create follow-up tickets on its own"],
        "inputs": ["Ticket addressed to a named worker"],
        "outputs": ["Worker result, faithfully returned"],
        "gates": ["None — routing is not a gate"],
        "lifecycle": ["receive -> delegate verbatim -> return "
                      "(claim vs verification)"],
        "soul_block": "Router (optional): 1. One named worker only. 2. Delegate verbatim, changing nothing. 3. Return faithfully, separating the worker's claim from independent verification. Escalate ambiguity, approvals, spending, and conflicts instead of deciding them; routing is not a gate. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.",
    },
    "orchestrator": {
        "optional": True,
        "summary": "Optional dispatch/return-check (not router): checks "
                   "the atomic packet, dispatches to one named worker or "
                   "decomposer, verifies returns from disk. No lease, no gate. "
                   "Ticket-control-only advanced profile; "
                   "orchestrator-starter is the recommended multi-seat default.",
        "does": ["Check the ticket packet first; run ticket lint + "
                 "feasibility (context/tools), stop before dispatch if "
                 "it cannot fit or tools are missing",
                 "Dispatch ready tickets to exactly one named worker or "
                 "decomposer, never substituting",
                 "Verify returns from disk (hashes, diffs, tests) vs "
                 "acceptance check; separate claim from verification",
                 "Retry ticketed surgical retries (default 3), naming "
                 "failed check + unchanged parts, then escalate"],
        "does_not": ["Claim a worker lease, execute work, edit files, "
                     "generate, test, or invent inputs",
                     "Record an acceptance gate; decide canon/method, "
                     "spending, batch, promotion, merge, or visuals",
                     "Follow router rules by default — router is an "
                     "optional layer only, not a forced sub-pass"],
        "inputs": ["Ready atomic tickets (packet + verbatim instructions)"],
        "outputs": ["Dispatched ticket + verified return"],
        "gates": ["None by orchestrator — REVIEWER first, then named gate"],
        "lifecycle": ["lint + feasibility -> dispatch to one assignee -> "
                      "verify return from disk -> stop at named gate"],
        "soul_block": "Orchestrator: 1. Check the atomic packet first (fields per `kranial ticket schema`). 2. Run `kranial ticket lint --file <ticket>` and a feasibility check against context and tools; stop before dispatch if the ticket cannot fit or tools are missing. 3. Create or confirm the ticket with `kranial add-ticket --ticket <id> --assignee <named seat> [--instructions \"<verbatim>\"]`, then dispatch to exactly one named worker or decomposer. 4. Verify the return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, evidence, hashes, diffs, and tests against the acceptance check - separate claim from independent verification. 5. Retry at most the ticketed surgical retries (default 3 after the initial attempt, each naming the failed check and what must stay unchanged), then escalate a repeated defect, canon, method, spending, batch, promotion, merge, visual approval, ambiguity, conflict, or secret upward. Stop at the named gate: inspector records REVIEWER first and the human records the final gate; the orchestrator records no gate, dispatch and return-check are not a gate, and no production work is executed here. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing. Single marker block, role=orchestrator: router is an optional layer only for complex multi-channel/department setups, not a forced sub-pass; a router records the routing flow in the DB, and the harness transports the ticket."
    },
    "orchestrator-starter": {
        "optional": True,
        "summary": "Recommended multi-seat default: project-home-first "
                   "starter that decomposes into atomic one-deliverable "
                   "tickets, dispatches to exactly one named worker, "
                   "verifies returns from disk, and escalates to the "
                   "human final gate.",
        "does": ["Set the project home via project run --home and put "
                 "project_name/project_home in every packet; never use a "
                 "bare or legacy DB",
                 "Decompose into atomic one-deliverable tickets; ticket "
                 "lint + feasibility before dispatch",
                 "Select exactly one named worker by skill/folder access; "
                 "dependents only after dependencies verified, parallel "
                 "only when independent",
                 "Verify returns from disk (packet, bounded checkpoints, "
                 "verify, evidence hashes/diffs/tests; byte-exact = byte "
                 "count + tool-computed sha256)",
                 "Recommend a checkpoint policy (light/batch/standard, "
                 "uncertain=standard) for the worker's first checkpoint",
                 "Escalate canon/method/batches/spending/merges/publishing/"
                 "visual-canary/DB migration/splitting/seat changes/"
                 "ambiguity/conflict/secrets; surgical retries only"],
        "does_not": ["Decide canon, method, spending, batches, merges, "
                     "publishing, visuals, migration, or seats",
                     "Claim a worker lease, execute work, edit files, or "
                     "record a gate (worker never approves its own evidence)",
                     "Dispatch a dependent before its dependency is "
                     "verified, or parallelise dependent tickets"],
        "inputs": ["Intent + project_name/project_home; ready atomic "
                   "tickets (packet + verbatim instructions)"],
        "outputs": ["Atomic tickets dispatched to one named worker each "
                    "+ verified return"],
        "gates": ["None by orchestrator-starter \u2014 REVIEWER first, "
                  "then the named gate; final gate human"],
        "lifecycle": ["project run --home -> ticket schema/lint + "
                      "feasibility -> dispatch one named worker -> verify "
                      "return from disk -> stop at named gate"],
        "soul_block": 'Orchestrator-starter: 1. Set the project home first: every command runs as `kranial project run --home <project-home> -- kranial <command>` with the project DB under <project-home>/data/kranial.sqlite; put project_name and project_home in every ticket packet, and never use a bare or legacy DB. 2. Decompose intent into atomic, one-deliverable tickets per `kranial ticket schema` (assignee, attempt, working folder, exact inputs, deliverable, constraints, prior failures, must-remain-unchanged, acceptance check, named gate); run `kranial ticket lint --file <ticket>` until ok:true and a feasibility check against context and tools, stopping before dispatch if it cannot fit or tools are missing. 3. Select exactly one named worker seat by skill and folder access, never substituting and never inventing a seat; dispatch dependents only after their dependencies are verified, and run tickets in parallel only when they are independent (distinct tickets, files, and resources). 4. Verify every return from disk: `kranial packet --ticket <id> --json`, bounded `kranial ticket checkpoints --ticket <id> --limit N`, `kranial verify --ticket <id>`, and evidence hashes, diffs, and tests against the acceptance check; a byte-exact check means byte count plus a tool-computed sha256 when the spec pins format, hash, or size. A worker never approves its own evidence; separate claim from independent verification. 5. Recommend a checkpoint policy to each worker at dispatch - `light` (trivial/short), `batch` (large, non-critical, many micro-steps), or `standard` (important/precise/risky/irreversible/handoff-likely) - uncertain means `standard`; the worker records policy and policy_reason in its first checkpoint. 6. Escalate, deciding nothing yourself: canon, method, batches, spending, merges, publishing, visual/canary approval, DB migration or splitting, seat creation or removal, ambiguity, conflict, and secrets. Stop at the named gate: the inspector records REVIEWER first and the final gate is human; record no gate yourself. Retry only ticketed surgical retries (default 3 after the initial attempt), each naming the failed check and what must stay unchanged. Invent nothing: omit or use null for unknown hash, path, or evidence values; hashes come only from tools that compute them from file bytes; acceptance is a check or criterion unless a source hash is pinned from evidence; escalate when a required tool is missing.',
    },
}

# Atomic ticket format (AGENTS.md section 5). Label -> expected shape.
TICKET_FIELDS = [
    ("Assignee", r"\[Assignee:\s*\S[^\]]*\]"),
    ("Attempt", r"-\s*Attempt:\s*\S+"),
    ("Working folder", r"-\s*Working folder:\s*\S+"),
    ("Inputs", r"-\s*Inputs:\s*\S+"),
    ("Deliverable", r"-\s*Deliverable:\s*\S+"),
    ("Constraints", r"-\s*Constraints:\s*.+"),
    ("Prior failures", r"-\s*Prior failures:\s*.+"),
    ("Must remain unchanged", r"-\s*Must remain unchanged:\s*.+"),
    ("Acceptance Check", r"-\s*Acceptance Check:\s*\S+"),
    ("Gate", r"-\s*Gate:\s*.+"),
]
TICKET_HEADER_RE = re.compile(r"\[T-[A-Za-z0-9][A-Za-z0-9_-]*\]")


STRUCTURED_TICKET_KEYS = ("ticket", "assignee", "attempt", "status",
                          "created_date", "instructions")
STRUCTURED_TICKET_INVENTED_KEYS = ("hash", "sha256", "evidence",
                                   "evidence_hash", "evidence_sha256",
                                   "bytes", "fence", "checkpoint")


def validate_structured_ticket(data, known_assignees=None):
    """Validate one structured (JSON) ticket object for `add-ticket`.

    Shape only: a flat object of string fields. Nested objects/arrays,
    unknown keys, invented hash/evidence fields, and wrong/unknown
    assignees (when a seat registry is known) are errors naming the
    field and the expected shape. Returns {ok, errors, fields_found}."""
    errors, found = [], []
    if not isinstance(data, dict):
        return {"ok": False,
                "errors": [f"ticket: expected a JSON object with string "
                           f"fields {list(STRUCTURED_TICKET_KEYS)}, "
                           f"got {type(data).__name__}"],
                "fields_found": []}
    for key in sorted(set(data) - set(STRUCTURED_TICKET_KEYS)):
        if key in STRUCTURED_TICKET_INVENTED_KEYS:
            errors.append(f"field '{key}': invented hash/evidence — omit "
                          f"'{key}'; hashes are tool-computed from file "
                          f"bytes by `evidence add`, never written into "
                          f"a ticket in advance")
        else:
            errors.append(f"field '{key}': unknown field — expected one of "
                          f"{list(STRUCTURED_TICKET_KEYS)} (flat string "
                          f"fields only)")
    for key in STRUCTURED_TICKET_KEYS:
        if key not in data:
            if key in ("ticket", "assignee"):
                errors.append(f"field '{key}': missing — expected a "
                              f"non-empty string")
            continue
        found.append(key)
        value = data[key]
        if not isinstance(value, str) or not value.strip():
            errors.append(f"field '{key}': expected a non-empty string, "
                          f"got {type(value).__name__} {value!r} — "
                          f"nested objects/arrays are not allowed")
            continue
        if key == "attempt" and value not in ("v1", "v2", "v3", "v4"):
            errors.append(f"field 'attempt': {value!r} — expected one of "
                          f"v1, v2, v3, v4")
        if key == "status" and value not in ("OPEN", "PASS", "FAIL",
                                             "BLOCKED", "HOLD"):
            errors.append(f"field 'status': {value!r} — expected one of "
                          f"OPEN, PASS, FAIL, BLOCKED, HOLD")
        if key == "assignee" and known_assignees and value not in known_assignees:
            errors.append(f"Assignee: {value!r} is not a registered seat "
                          f"(known seats: {', '.join(sorted(known_assignees))}); "
                          f"expected a seat_id from `agent list` / `agent add`")
    return {"ok": not errors, "errors": errors, "warnings": [],
            "fields_found": found}


def _registered_seat_ids(conn):
    """Seat ids from agent_profile, or None when no registry is known
    (no table or no rows — then assignee checks are skipped, not guessed)."""
    if not _has_table(conn, "agent_profile"):
        return None
    rows = conn.execute("SELECT seat_id FROM agent_profile").fetchall()
    return [r[0] for r in rows] or None


def lint_ticket_text(text, known_assignees=None):
    """Lint one atomic ticket (AGENTS.md section 5) for weak orchestrators.

    Returns {ok, errors, warnings, fields_found}. Missing or empty labelled
    fields and a missing [T-XXX] header are errors; nothing here approves
    scope, method, or gate — lint is scaffolding, not a gate. A text
    that parses as a JSON object is linted as a structured ticket
    instead. Ordinary prose mentioning hashes/evidence is not a field:
    only labelled bullet fields (`- Hash:`, `- Evidence:`) and JSON
    keys count as invented hash/evidence."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError as exc:
            return {"ok": False,
                    "errors": [f"malformed structured ticket: not valid "
                               f"JSON ({exc}) — expected a flat JSON object "
                               f"with string fields "
                               f"{list(STRUCTURED_TICKET_KEYS)}"],
                    "warnings": [], "fields_found": []}
        if isinstance(data, dict):
            return validate_structured_ticket(data, known_assignees)
    errors, found = [], []
    if not TICKET_HEADER_RE.search(text):
        errors.append("missing [T-XXX] ticket header")
    for label, pattern in TICKET_FIELDS:
        if re.search(pattern, text, flags=re.IGNORECASE | re.MULTILINE):
            found.append(label)
        else:
            errors.append(f"missing or empty field: {label}")
    if known_assignees:
        m = re.search(r"\[Assignee:\s*([^\]]+)\]", text)
        if m and m.group(1).strip() not in known_assignees:
            errors.append(f"Assignee: {m.group(1).strip()!r} is not a "
                          f"registered seat (known seats: "
                          f"{', '.join(sorted(known_assignees))}); "
                          f"expected a seat_id from `agent list` / `agent add`")
    for m in re.finditer(
            r"^\s*[-*]?\s*(Hash|SHA-256|SHA256|Evidence hash|Evidence sha256|"
            r"Evidence bytes|Evidence)\s*:\s*(\S.*)$", text,
            flags=re.IGNORECASE | re.MULTILINE):
        label = m.group(1)
        if label.lower() == "evidence":
            errors.append(f"field 'Evidence': invented evidence — omit "
                          f"'Evidence'; a ticket names a deliverable, and "
                          f"evidence is recorded after the file exists "
                          f"with `evidence add` (hashes tool-computed)")
        else:
            errors.append(f"field '{label}': invented hash — omit "
                          f"'{label}'; hashes are tool-computed from file "
                          f"bytes by `evidence add` / checkpoint, never "
                          f"written into a ticket in advance")
    warnings = []
    if re.search(r"visual|sprite|art", text, re.IGNORECASE) and \
            not re.search(r"recipe|prompt verbatim|denoise", text, re.IGNORECASE):
        warnings.append("visual-asset ticket without a recipe block "
                        "(prompt verbatim, method, template, denoise, seed, refs)")
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "fields_found": found}


def novice_topology():
    """Default setup for a novice: ONE seat, ONE model, roles worn as
    passes. Gate separation is by pass, not by seat count: the worker
    pass never records the gate that accepts its own evidence, and the
    human final gate is a person, never the seat."""
    return {
        "mode": "novice",
        "seats": 1,
        "models": 1,
        "topology": "single-model: one seat, one model, roles as passes "
                    "(decomposer -> worker -> inspector -> human "
                    "gatekeeper; router and orchestrator omitted)",
        "roles": ["decomposer", "worker", "inspector", "gatekeeper"],
        "optional_roles_omitted": ["router", "orchestrator",
                                     "orchestrator-starter"],
        "gate_separation": [
            "Worker pass produces evidence only; it never records a gate.",
            "Inspector pass re-checks the actual files/hashes and records "
            "the REVIEWER gate — a different pass, even on the same model.",
            "Human final gate (HUMAN) is a person; no seat self-approves.",
            "Same-model self-checking is evidence, not a gate.",
        ],
        "human_final_gate": True,
        "setup_steps": [
            "1. python kranial.py setup --plan  (detect hardware, choose "
            "engine; touches nothing)",
            "2. python kranial.py setup  (scaffold home, write defaults, "
            "migrate)",
            "3. python kranial.py agent add --seat-id <you> "
            "--display-name \"<You>\" --model <single-model> "
            "--role worker",
            "4. Paste the Soul blocks from `roles show --role <role>` "
            "into that one seat's Soul (decomposer, worker, inspector, "
            "gatekeeper) — one seat, four role blocks, worn as passes",
            "5. python kranial.py roles topology --mode novice  "
            "(re-read this plan before the first ticket)",
            "6. Write the first ticket from `ticket schema`; run "
            "`ticket lint --file <ticket>` until ok:true",
            "7. add-ticket -> claim -> checkpoint --require-lease -> "
            "evidence add -> gate REVIEWER -> stop at the human final gate",
        ],
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    }


# Guided setup presets (T-KRANIAL-ROLES-TOPOLOGY amendment): the ladder
# between the novice single-model default and the veteran free mapping.
# A preset is guidance only — it writes nothing. Applying one means
# `agent add` for new seats, `roles apply --confirm` for role changes,
# and pasting the listed Soul blocks; the DB schema, ticket history,
# checkpoints, evidence, and gate rows are never rewritten (see
# UPGRADE_NO_LOSS). Model tiers below are the VRAM_TIERS defaults chosen
# by `default_model_for_vram`; `setup --plan` / `decide_engine` pick the
# engine from probed hardware before any model is chosen.
UPGRADE_NO_LOSS = (
    "No data loss: upgrades only ADD agent_profile rows (`agent add`) and "
    "change the role column (`roles apply --confirm`, dry-run first). "
    "Schema stays v6 — roles live in agent_profile.role, no migration, "
    "no new table. Tickets, checkpoints, evidence, and gate rows are "
    "append-only and are never rewritten; `add-ticket` re-registration "
    "updates in place. Downgrades map roles back the same way and leave "
    "extra seats registered but unclaimed — never delete a seat, ticket, "
    "or evidence row to shrink a preset."
)

# VRAM-tier shorthand shared by the preset hardware/model guidance.
_MODEL_TIERS = {
    ">=20 GiB": "Qwen3-32B Q4_K_M (VRAM_TIERS top tier)",
    "12-20 GiB": "Qwen3-14B Q4_K_M",
    "6-12 GiB": "Qwen3-8B Q4_K_M",
    "<6 GiB / unknown": "MiniCPM5-2B Q4_K_M (smallest safe default)",
}

PRESETS = {
    "solo": {
        "label": "Solo model worker",
        "seats": 1,
        "min_seats": 1,
        "models": 1,
        "topology": "One seat, one model. The seat is registered as "
                    "`worker`; decomposer and inspector are separate "
                    "passes by the same seat (fresh claim, evidence "
                    "re-read from disk) and the final gate is the human "
                    "person. Router omitted.",
        "seats_roles": [
            {"seat_id": "<you>", "role": "worker", "model_tier": "single",
             "notes": "Only seat. Wears decomposer/inspector passes in "
                      "separate claims; never records its own acceptance "
                      "gate."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person, not a seat — HUMAN, "
                      "word-for-word --verbatim."},
        ],
        "soul_blocks": ["worker", "decomposer", "inspector",
                        "gatekeeper (human only — paste into the human's "
                        "instructions, not the seat's)"],
        "gate_policy": [
            "Worker pass produces evidence only; it never records a gate.",
            "Inspector pass re-checks actual files/hashes from disk and "
            "records REVIEWER first — a different pass even on the same model; "
            "same-model self-checking is evidence, not a gate.",
            "Human final gate (HUMAN) is a person; no seat self-approves. "
            "LEAD method sign-off only before a v4 attempt.",
            "Stop at the named gate; one deliverable per ticket.",
        ],
        "hardware_model": {
            "guidance": "Start with `setup --plan` (detect hardware, "
                        "decide engine, touches nothing). Any single GPU "
                        "works, including <6 GiB / unknown VRAM.",
            "model": "One model only — the VRAM_TIERS default for the "
                     "probed GPU: " + "; ".join(
                         f"{k}: {v}" for k, v in _MODEL_TIERS.items()) + ".",
            "concurrency": "One model / one job at a time. If generation "
                           "runs, keep the single-runner VRAM hand-off "
                           "(unload before, free after) — never two "
                           "heavy jobs in one VRAM budget.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan (detect hardware/engine)",
            "2. python kranial.py setup",
            "3. python kranial.py agent add --seat-id <you> "
            "--display-name \"<You>\" --model <VRAM-tier default> "
            "--role worker",
            "4. Paste Soul blocks: roles show --role worker, then "
            "decomposer and inspector (worn as separate passes)",
            "5. python kranial.py roles topology --mode solo",
            "6. First ticket: ticket schema -> ticket lint until ok:true, "
            "then claim -> checkpoint --require-lease -> evidence add -> "
            "REVIEWER gate -> stop at the human final gate",
        ],
        "upgrade": {"to": "small", "how": "Keep the solo seat as `worker`; "
                    "`agent add` a decomposer (strongest model) and an "
                    "inspector (different/stronger model than the worker "
                    "if VRAM allows); `roles apply --confirm` only if the "
                    "solo seat's stored role needs changing. Paste the new "
                    "seats' Soul blocks. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "small": {
        "label": "Small orchestrated team",
        "seats": 3,
        "min_seats": 3,
        "models": "1-2 (sequential loading)",
        "topology": "Three seats plus the human: a decomposer lead, one "
                    "worker, one inspector. The router is optional — add "
                    "it only when a verbatim pass-through with no "
                    "judgement is genuinely needed.",
        "seats_roles": [
            {"seat_id": "<lead, e.g. lead>", "role": "decomposer",
             "model_tier": "strongest (12-20 GiB: Qwen3-14B; >=20 GiB: "
                           "Qwen3-32B)",
             "notes": "Decomposes intent into atomic tickets, signs off "
                      "method before v4. Executes no production work."},
            {"seat_id": "<worker>", "role": "worker",
             "model_tier": "mid (6-12 GiB: Qwen3-8B), or the lead's model "
                           "loaded sequentially",
             "notes": "Exactly one ticket at a time; evidence, not "
                      "approval."},
            {"seat_id": "<inspector, e.g. reviewer>", "role": "inspector",
             "model_tier": "different or stronger than the worker's "
                           "preferred; same model only with independent "
                           "evidence re-read",
             "notes": "Records REVIEWER first on every ticket; never fixes "
                      "inside an inspection."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person — HUMAN, word-for-word."},
        ],
        "soul_blocks": ["decomposer", "worker", "inspector",
                        "router (only if the router seat is added)",
                        "orchestrator (only if dispatch/return-check is "
                        "needed; optional, distinct from router)",
                        "gatekeeper (human only)"],
        "gate_policy": [
            "Gate separation by seat: the producing worker never records "
            "the gate that accepts its evidence.",
            "REVIEWER first — recorded by the inspector seat from actual "
            "files/hashes/diffs, not the worker's summary; REJECTED names "
            "the exact failed check (<=3 surgical retries).",
            "LEAD method sign-off before any v4 attempt; HUMAN final "
            "for canon, method, visual approval, batch, promotion, "
            "spending, merge. Human final gate is never self-recorded.",
            "Router, when present, records no gate — routing is not a "
            "gate; it delegates verbatim to exactly one named worker.",
        ],
        "hardware_model": {
            "guidance": "`setup --plan` first. 12 GiB+ VRAM preferred so "
                       "the decomposer/inspector tier fits alongside "
                       "sequential worker loading; <12 GiB still works "
                       "with one model loaded at a time.",
            "model": "Two tiers max: decomposer/inspector on the "
                     "12-20 GiB tier (Qwen3-14B Q4_K_M) or >=20 GiB "
                     "(Qwen3-32B Q4_K_M); worker on 6-12 GiB "
                     "(Qwen3-8B Q4_K_M) or the same model reloaded. "
                     "Unknown/<6 GiB: fall back to MiniCPM5-2B Q4_K_M "
                     "for the worker and keep decomposition human-led.",
            "concurrency": "Sequential model loading on one GPU; one "
                           "worker job at a time, with the single-runner "
                           "VRAM hand-off for generation.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan; then python kranial.py "
            "setup (if not already done)",
            "2. agent add the three seats above with their tier models "
            "and roles (decomposer, worker, inspector)",
            "3. Paste each seat's Soul block from `roles show --role "
            "<role>`; human gatekeeper block goes to the human, not a seat",
            "4. python kranial.py roles topology --mode small (re-read "
            "before the first ticket)",
            "5. First ticket: ticket schema -> ticket lint until "
            "ok:true; run claim -> checkpoint --require-lease -> "
            "evidence add -> REVIEWER (inspector) -> stop at HUMAN",
        ],
        "upgrade": {"to": "large", "how": "Keep all three seats and their "
                    "roles. Add a router seat (optional) and one "
                    "specialised `worker` seat per parallel lane (e.g. "
                    "art, sound, writing, design, QA) plus a second "
                    "inspector when lanes run concurrently; "
                    "`roles apply --confirm` for any role changes only. "
                    "Paste the new seats' Soul blocks. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "large": {
        "label": "Large parallel team",
        "seats": 6,
        "min_seats": 6,
        "models": "2-3 tiers",
        "topology": "A decomposer lead, an optional router, a pool of "
                    "specialised worker seats running in parallel on "
                    "distinct tickets, inspector(s) who never produced "
                    "the evidence they accept, and the human final "
                    "gatekeeper. Workers share the `worker` contract; "
                    "specialisation lives in the seat_id and its ticket "
                    "recipe, not in new roles.",
        "seats_roles": [
            {"seat_id": "<lead, e.g. lead>", "role": "decomposer",
             "model_tier": "strongest (>=20 GiB: Qwen3-32B Q4_K_M)",
             "notes": "Decomposition, method sign-off before v4, final "
                      "QA coordination. No bulk production work."},
            {"seat_id": "<router, optional>", "role": "router",
             "model_tier": "any (pass-through only)",
             "notes": "Delegates verbatim to exactly one named worker; "
                      "no judgement, no gate."},
            {"seat_id": "<worker-art / -sound / -writer / -designer / "
             "-qa ...>", "role": "worker",
             "model_tier": "mid (6-12 GiB: Qwen3-8B Q4_K_M) per lane, "
                           "scaled by VRAM_TIERS",
             "notes": "One lane, one ticket at a time; parallel lanes "
                      "only on distinct tickets, files, and VRAM "
                      "budgets."},
            {"seat_id": "<inspector, e.g. reviewer>", "role": "inspector",
             "model_tier": "different or stronger than each lane's worker",
             "notes": "Records REVIEWER first; never inspects its own lane's "
                      "output if it also works a lane."},
            {"seat_id": "<inspector-2, when lanes run concurrently>",
             "role": "inspector", "model_tier": "different or stronger "
             "than the lanes it checks",
             "notes": "Second inspector for parallel lanes; still never "
                      "the producer of the evidence it accepts."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person — HUMAN, word-for-word."},
        ],
        "soul_blocks": ["decomposer", "router (if the seat is added)",
                        "orchestrator-starter (recommended multi-seat "
                        "default; orchestrator is the ticket-control-only "
                        "advanced profile)",
                        "worker (paste into every worker lane seat)",
                        "inspector (paste into every inspector seat)",
                        "gatekeeper (human only)"],
        "gate_policy": [
            "Gate separation by seat and by evidence: the worker who "
            "produced evidence never records the gate that accepts it; "
            "an inspector never checks a lane it worked.",
            "REVIEWER first on every ticket, from actual files/hashes/diffs; "
            "checker bots on the same model as the lane worker are "
            "evidence, not gates.",
            "LEAD method sign-off before any v4 attempt; HUMAN final "
            "for canon, method, visual approval, batch, promotion, "
            "spending, merge — human final gate, never self-recorded.",
            "Parallelism is ticket-scoped: distinct tickets, distinct "
            "job folders/files, one claim per ticket; generation stays "
            "behind a single runner with VRAM hand-off (serialise "
            "heavy models even across lanes).",
        ],
        "hardware_model": {
            "guidance": "`setup --plan` first; size the pool to probed "
                       "VRAM/GPUs. 20 GiB+ or multi-GPU/multi-host "
                       "recommended; below that, run lanes sequentially "
                       "and treat the setup as `small` until hardware "
                       "allows true parallelism.",
            "model": "2-3 tiers: decomposer >=20 GiB (Qwen3-32B "
                     "Q4_K_M); inspectors 12-20 GiB (Qwen3-14B "
                     "Q4_K_M), different model from the lanes they "
                     "check; worker lanes 6-12 GiB (Qwen3-8B Q4_K_M) "
                     "per lane, MiniCPM5-2B Q4_K_M for lightweight "
                     "lanes. Unknown/<6 GiB: do not scale past solo.",
            "concurrency": "Parallel only where VRAM budgets are "
                           "disjoint; heavy generation serialised through "
                           "one runner with unload/free hand-off. "
                           "Heartbeat leases at least every TTL/2 during "
                           "long parallel runs.",
        },
        "setup_steps": [
            "1. python kranial.py setup --plan; confirm hardware fits "
            "the lanes (see hardware_model) or stay on `small`",
            "2. agent add decomposer, inspectors, and one worker seat "
            "per lane (all role=worker), router only if needed",
            "3. Paste Soul blocks per seat from `roles show --role "
            "<role>` (worker block into every lane; gatekeeper to the "
            "human only)",
            "4. python kranial.py roles topology --mode large",
            "5. First tickets: one per lane, ticket lint until "
            "ok:true; claim -> checkpoint --require-lease -> evidence "
            "add -> REVIEWER (non-producer inspector) -> stop at HUMAN",
        ],
        "upgrade": {"to": "custom", "how": "Freeze the large topology "
                    "and remap freely: `roles topology --mode custom` "
                    "detects the current seats, then `roles apply` "
                    "(dry-run first, --confirm to write). To shrink "
                    "instead: map lanes back to `worker`/`inspector` "
                    "and leave extra seats registered but unclaimed. "
                    + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
    "custom": {
        "label": "Custom / veteran mapping",
        "seats": "existing (detected, never invented)",
        "min_seats": 1,
        "models": "kept per seat",
        "topology": "The veteran path: detect existing agent_profile "
                    "seats, propose a role per seat by heuristic, report "
                    "uncovered non-optional roles as gaps, and apply "
                    "only a confirmed mapping. Multi-seat and router use "
                    "are opt-in; a seat is never created for a role.",
        "seats_roles": [
            {"seat_id": "<each detected seat>", "role": "(proposed by "
             "heuristic, then confirmed)",
             "model_tier": "unchanged — only the role column is proposed",
             "notes": "A stored role already naming a contract stands; "
                      "orchestrat* -> orchestrator, decomp* -> decomposer, inspect*/qa -> "
                      "inspector, gate*/human -> gatekeeper, rout* -> "
                      "router, otherwise worker."},
            {"seat_id": "(human person)", "role": "gatekeeper",
             "model_tier": "none",
             "notes": "Final gate is a person, even when a seat is "
                      "mapped gatekeeper for method sign-off passes."},
        ],
        "soul_blocks": ["decomposer", "worker", "inspector",
                        "gatekeeper (human only)", "router (only if "
                        "mapped)"],
        "gate_policy": [
            "Same structural gates as every preset: producer never "
            "records the accepting gate; REVIEWER first; LEAD before v4; "
            "human HUMAN final, word-for-word.",
            "Apply is gated: default / --dry-run prints the diff only; "
            "--confirm writes; --dry-run with --confirm is an error. "
            "The diff you confirm is the diff that is written, and the "
            "human who confirms it owns the override.",
        ],
        "hardware_model": {
            "guidance": "No hardware change: models stay as registered "
                       "per seat. Re-run `setup --plan` only when "
                       "hardware or engine changes.",
            "model": "Kept per seat; check each seat against VRAM_TIERS "
                     "(>=20 GiB Qwen3-32B, 12-20 GiB Qwen3-14B, "
                     "6-12 GiB Qwen3-8B, <6 GiB/unknown MiniCPM5-2B, "
                     "all Q4_K_M) when assigning a new lane.",
            "concurrency": "As the mapped seats allow; serialise heavy "
                           "generation through one runner with VRAM "
                           "hand-off regardless of seat count.",
        },
        "setup_steps": [
            "1. python kranial.py roles topology --mode custom "
            "(read-only detection + proposal + gaps)",
            "2. Edit the mapping ({\"Seat\": \"role\"} or a list of "
            "{seat_id, role}) — gaps stay gaps until a seat exists",
            "3. python kranial.py roles apply --mapping-json "
            "mapping.json (diff only), then --confirm",
            "4. Paste each changed seat's Soul block from `roles show "
            "--role <role>`",
        ],
        "upgrade": {"to": "custom", "how": "Custom is the top of the "
                    "ladder: solo -> small -> large -> custom, or jump "
                    "straight here from any preset by mapping the "
                    "existing seats. " + UPGRADE_NO_LOSS},
        "license": "Apache-2.0 (see LICENSE / NOTICE)",
    },
}

PRESET_ORDER = ["solo", "small", "large", "custom"]


def preset_topology(name):
    """Guided setup preset: seats/roles, Soul blocks, gate policy,
    hardware/model guidance, and the no-data-loss upgrade path.

    Pure guidance — writes nothing. `novice` remains the first-run
    single-model default and `veteran` the detection mode; presets are
    the named steps between them, `custom` being the veteran mapping
    with its ladder position made explicit."""
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r} "
                         f"(choices: {', '.join(PRESET_ORDER)})")
    data = json.loads(json.dumps(PRESETS[name]))  # copy, not the source
    data["mode"] = name
    data["human_final_gate"] = True
    return data


def _propose_role(row):
    """Heuristic seat -> role proposal from an existing agent_profile row.
    A role already naming a contract stands; otherwise keywords in the
    stored role/display_name suggest one. Unknown seats propose 'worker':
    a seat is never invented for a role, and a missing role is reported
    as a gap, not filled with a phantom seat."""
    current = (row.get("role") or "").strip()
    if current.lower() in ROLE_CONTRACTS:
        return current.lower()
    hay = f"{current} {row.get('display_name') or ''}".lower()
    if "starter" in hay:
        return "orchestrator-starter"
    if "orchestrat" in hay:
        return "orchestrator"
    if any(k in hay for k in ("decomp", "lead")):
        return "decomposer"
    if any(k in hay for k in ("inspect", "qa", "check")):
        return "inspector"
    if any(k in hay for k in ("gate", "human", "human")):
        return "gatekeeper"
    if "rout" in hay:
        return "router"
    return "worker"


def veteran_proposal(rows):
    """Detect an existing topology from agent_profile rows and propose a
    role mapping. Pure: reads only; applying is a separate, gated step
    (`roles apply`)."""
    proposal, diff = [], []
    for row in sorted(rows, key=lambda r: r.get("seat_id") or ""):
        current = (row.get("role") or "").strip()
        proposed = _propose_role(row)
        proposal.append({"seat_id": row.get("seat_id"), "current_role": current,
                         "proposed_role": proposed,
                         "model": row.get("model") or ""})
        if proposed != current:
            diff.append({"seat_id": row.get("seat_id"), "from": current,
                         "to": proposed})
    covered = {p["proposed_role"] for p in proposal}
    gaps = [r for r in ROLE_CONTRACTS if r not in covered
            and r not in ("router", "orchestrator",
                          "orchestrator-starter")]
    return {"mode": "veteran",
            "detected_seats": len(rows),
            "multi_seat": len(rows) > 1,
            "router_optional": True,
            "proposal": proposal,
            "diff": diff,
            "gaps": gaps,
            "note": "Proposal only — nothing is written until "
                    "`roles apply --confirm`. Override any mapping and "
                    "acknowledge it explicitly (see ROLES.md)."}


def cmd_roles_list(args):
    data = [{"role": name, "optional": c["optional"], "summary": c["summary"]}
            for name, c in ROLE_CONTRACTS.items()]
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        for d in data:
            print(f"{d['role']}{' (optional)' if d['optional'] else ''}\t{d['summary']}")


def cmd_roles_show(args):
    contract = ROLE_CONTRACTS.get(args.role)
    if not contract:
        raise SystemExit(f"error: unknown role {args.role!r} "
                         f"(choices: {', '.join(ROLE_CONTRACTS)})")
    data = {"role": args.role, **contract}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"# {args.role}" + (" (optional)" if contract["optional"] else ""))
        print(contract["summary"])
        for section in ("does", "does_not", "inputs", "outputs", "gates",
                        "lifecycle"):
            print(f"\n{section}:")
            for item in contract[section]:
                print(f"  - {item}")
        print(f"\nSoul block (paste-ready):\n{contract['soul_block']}")


def cmd_roles_topology(args):
    if args.mode == "novice":
        data = novice_topology()
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(data["topology"])
            print("\nGate separation:")
            for rule in data["gate_separation"]:
                print(f"  - {rule}")
            print("\nSetup, step by step:")
            for step in data["setup_steps"]:
                print(f"  {step}")
            print(f"\nHuman final gate: {data['human_final_gate']} "
                  f"| License: {data['license']}")
        return
    if args.mode in ("solo", "small", "large"):
        data = preset_topology(args.mode)
        if args.json:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(f"{data['label']}: {data['topology']}")
            print("\nSeats / roles:")
            for s in data["seats_roles"]:
                print(f"  {s['seat_id']}: {s['role']} "
                      f"(model tier: {s['model_tier']}) — {s['notes']}")
            print("\nSoul blocks (paste from `roles show --role <role>`):")
            for b in data["soul_blocks"]:
                print(f"  - {b}")
            print("\nGate policy:")
            for rule in data["gate_policy"]:
                print(f"  - {rule}")
            print("\nHardware / model guidance:")
            for key in ("guidance", "model", "concurrency"):
                print(f"  {key}: {data['hardware_model'][key]}")
            print(f"\nUpgrade -> {data['upgrade']['to']}: "
                  f"{data['upgrade']['how']}")
            print("\nSetup, step by step:")
            for step in data["setup_steps"]:
                print(f"  {step}")
            print(f"\nHuman final gate: {data['human_final_gate']} "
                  f"| License: {data['license']}")
        return
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        rows = [dict(r) for r in conn.execute(
            "SELECT seat_id, display_name, role, model FROM agent_profile")]
    data = veteran_proposal(rows)
    if args.mode == "custom":
        data["mode"] = "custom"
        data["preset"] = preset_topology("custom")
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"{args.mode}: {data['detected_seats']} seat(s) detected, "
              f"multi-seat={data['multi_seat']}, router optional")
        for p in data["proposal"]:
            print(f"  {p['seat_id']}: {p['current_role'] or '(none)'} "
                  f"-> {p['proposed_role']} (model: {p['model'] or 'unknown'})")
        print(f"diff: {len(data['diff'])} change(s); gaps: "
              f"{', '.join(data['gaps']) or 'none'}")
        print(data["note"])


def _load_mapping(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read mapping {path}: {exc}")
    if isinstance(data, dict):
        items = [{"seat_id": k, "role": v} for k, v in data.items()]
    elif isinstance(data, list):
        items = data
    else:
        raise SystemExit("error: mapping must be a JSON object "
                         "{seat_id: role} or a list of {seat_id, role}")
    for item in items:
        if not isinstance(item, dict) or not item.get("seat_id") \
                or item.get("role") not in ROLE_CONTRACTS:
            raise SystemExit(f"error: bad mapping entry {item!r} "
                             f"(role choices: {', '.join(ROLE_CONTRACTS)})")
    return items


def cmd_roles_apply(args):
    if args.dry_run and args.confirm:
        raise SystemExit("error: pass exactly one of --dry-run or --confirm")
    items = _load_mapping(args.mapping_json)
    with db_conn(_resolve_db(args)) as conn:
        _require_table(conn, "agent_profile")
        diff = []
        for item in items:
            row = conn.execute(
                "SELECT role FROM agent_profile WHERE seat_id = ?",
                (item["seat_id"],)).fetchone()
            if not row:
                raise SystemExit(f"error: unknown seat {item['seat_id']!r} "
                                 "(register with `agent add` first)")
            if row["role"] != item["role"]:
                diff.append({"seat_id": item["seat_id"], "from": row["role"],
                             "to": item["role"]})
        if not args.confirm:
            print("dry-run (default): no changes written")
            for d in diff:
                print(f"  {d['seat_id']}: {d['from'] or '(none)'} -> {d['to']}")
            print(f"{len(diff)} change(s) proposed")
            return
        for d in diff:
            conn.execute("UPDATE agent_profile SET role = ?, updated_at = ? "
                         "WHERE seat_id = ?", (d["to"], now_sgt(), d["seat_id"]))
        conn.commit()
    print(f"applied {len(diff)} role change(s)")
    for d in diff:
        print(f"  {d['seat_id']}: {d['from'] or '(none)'} -> {d['to']}")


def cmd_ticket_schema(args):
    template = ["[T-XXX] [Assignee: <seat>]",
                "- Attempt: <v1 initial | v2/v3 reviewer correction retry | "
                "v4 after lead method sign-off>",
                "- Working folder: <shared/jobs/YYYY-MM-DD/<ticket-id>/>",
                "- Inputs: <exact paths>",
                "- Deliverable: <exact file path(s)>",
                "- Constraints: <schema, method, scope rules>",
                "- Prior failures: <none, or exact failure modes + evidence paths>",
                "- Must remain unchanged: <approved parts, or none>",
                "- Acceptance Check: <exact CLI command or evidence>",
                "- Gate: <return to reviewer inspection | human gate | "
                "lead method sign-off | stop>"]
    data = {"fields": [label for label, _ in TICKET_FIELDS],
            "template": "\n".join(template)}
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(data["template"])


def cmd_ticket_lint(args):
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"error: cannot read ticket file: {exc}")
    known = None
    explicit = getattr(args, "known_assignees", None)
    if explicit:
        known = [s.strip() for s in explicit.split(",") if s.strip()] or None
    elif Path(_resolve_db(args)).exists():
        try:
            with db_conn(_resolve_db(args)) as conn:
                known = _registered_seat_ids(conn)
        except SystemExit:
            raise
        except Exception:
            known = None  # registry unreadable -> skip, never guess
    result = lint_ticket_text(text, known_assignees=known)
    result["file"] = args.file
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"ticket lint: {'OK' if result['ok'] else 'FAIL'} "
              f"({args.file})")
        for err in result["errors"]:
            print(f"  ERROR: {err}")
        for warn in result["warnings"]:
            print(f"  WARNING: {warn}")
        print(f"  fields found: {', '.join(result['fields_found'])}")
    if not result["ok"]:
        raise SystemExit(1)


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
    report = {"seat_id": args.seat_id, "registered": row,
              "role": role, "role_source": role_source,
              "role_kind": ("standard" if _marker.is_standard_role(role)
                            else "custom" if role else "undefined"),
              "template_version": _marker.TEMPLATE_VERSION if _marker.is_standard_role(role) else None,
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
              f"marker_version={row.get('marker_version')} hash={row.get('marker_hash') or '(none)'} "
              f"role={role or '(undefined)'} ({report['role_kind']}) template={report['template_version']}")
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


# ---------------------------------------------------------------- project tooling
# Project isolation lives here, in tooling: `project setup` scaffolds an
# isolated project home (home + data/kranial.sqlite + workspace/),
# `project run` injects KRANIAL_HOME/KRANIAL_DB into a child process so a
# bare `kranial` inside it resolves the project DB, and `project env`
# prints those two assignments. A test/benchmark arm is just a named
# project (e.g. --name test-arm-b). Production injection stays
# seamless/bare: nothing here changes how --db / $KRANIAL_DB /
# $KRANIAL_HOME resolve outside `project`.

def _project_home_resolved(raw) -> Path:
    home = Path(raw).expanduser().resolve()
    if home == Path(home.anchor) or home.parent == home:
        raise SystemExit(f"error: refused: {home} is the filesystem root")
    default_home = (Path.home() / ".kranial").resolve()
    if home == default_home or home.is_relative_to(default_home):
        raise SystemExit(
            f"error: refused: {home} is the default (production) home "
            f"{default_home} or inside it — pick a separate project home")
    return home


def _project_db_path(home: Path) -> Path:
    return home / "data" / "kranial.sqlite"


def _project_home_ready(raw) -> Path:
    """Resolve a project home for use; refuse missing / uninitialised / prod."""
    home = _project_home_resolved(raw)
    if not home.is_dir():
        raise SystemExit(f"error: project home not found: {home} — run `kranial project setup --home {home}` first")
    db = _project_db_path(home)
    if not db.is_file():
        raise SystemExit(
            f"error: project home uninitialised: {home} has no database at {db} "
            f"— run `kranial project setup --home {home}` first")
    return home


def cmd_project_setup(args):
    home = _project_home_resolved(args.home)
    db = _project_db_path(home)
    name = (getattr(args, "name", None) or "").strip()
    if getattr(args, "name", None) is not None and not name:
        raise SystemExit("error: refused: --name must be non-empty")
    # Validate everything before any write, so a refusal leaves no partial home.
    if home.exists():
        if not home.is_dir():
            raise SystemExit(f"error: refused: {home} exists and is not a directory")
        if (home / "config.json").exists() or db.exists():
            raise SystemExit(f"error: refused: {home} is already a kranial home (db: {db})")
        if any(home.iterdir()):
            raise SystemExit(f"error: refused: {home} exists and is not empty")
    (home / "data").mkdir(parents=True, exist_ok=True)
    (home / "workspace").mkdir(parents=True, exist_ok=True)
    applied = migrate(db)
    if name:
        (home / "config.json").write_text(
            json.dumps({"project_name": name}, indent=2) + "\n", encoding="utf-8")
    print(f"project setup ok: home={home} db={db} "
          f"migrated={applied if applied else 'already up to date'}"
          + (f" name={name}" if name else ""))
    print(f"created: {home}, {home / 'data'}, {home / 'workspace'}"
          + (f", {home / 'config.json'}" if name else ""))
    print(f"next: kranial project run --home {home} -- <command...>")
    print(f"next: kranial project env --home {home}  # KRANIAL_HOME / KRANIAL_DB")


def cmd_project_env(args):
    home = _project_home_ready(args.home)
    print(f"KRANIAL_HOME={home}")
    print(f"KRANIAL_DB={_project_db_path(home)}")


def cmd_project_run(args):
    home = _project_home_ready(args.home)
    command = list(args.command or [])
    if not command or command[0] != "--":
        raise SystemExit(
            f"error: usage: kranial project run --home {home} -- <command...> "
            "(command after -- is required)")
    command = command[1:]
    if not command:
        raise SystemExit(f"error: usage: kranial project run --home {home} -- <command...> (no command given)")
    child_env = dict(os.environ)
    child_env["KRANIAL_HOME"] = str(home)
    child_env["KRANIAL_DB"] = str(_project_db_path(home))
    try:
        result = subprocess.run(command, shell=False, env=child_env)
    except FileNotFoundError:
        raise SystemExit(f"error: command not found: {command[0]}") from None
    except OSError as exc:
        raise SystemExit(f"error: could not run {command[0]}: {exc}") from None
    if result.returncode:
        raise SystemExit(result.returncode)


def build_parser():
    p = argparse.ArgumentParser(description="kranial alpha CLI")
    p.add_argument("--db", default=None,
                   help="DB path (--db > $KRANIAL_DB > $KRANIAL_PROJECT_DB > config db "
                        "> <home>/data/kranial.sqlite)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    sub.add_parser("status").set_defaults(fn=cmd_status)

    a = sub.add_parser("detect"); a.set_defaults(fn=cmd_detect)
    a.add_argument("--json", action="store_true"); a.add_argument("--home")

    a = sub.add_parser("setup"); a.set_defaults(fn=cmd_setup)
    a.add_argument("--home"); a.add_argument("--force", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--no-migrate", action="store_true")
    a.add_argument("--plan", action="store_true",
                   help="print the guided setup recipe plan; touches nothing")
    a.add_argument("--json", action="store_true")
    a.add_argument("--hardware-json", help="hardware override JSON (gpus list)")
    a.add_argument("--out", help="with --plan: write plan JSON to this path only")
    a.add_argument("--gatekeeper",
                   help="final-gate person name stored in config + DB "
                        "profile (default: ask on a tty, else HUMAN)")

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
    a.add_argument("--out", default=None,
                   help="output HTML (default: $KRANIAL_DASHBOARD_OUT > config "
                        "dashboard_out > dashboard.html in cwd)")
    a.add_argument("--json", action="store_true")
    a.add_argument("--limit", type=int, default=20)
    a.add_argument("--heartbeat-threshold-minutes", type=int, default=None,
                   help="default: $KRANIAL_HEARTBEAT_THRESHOLD_MINUTES > config > 30")
    a.add_argument("--age-threshold-hours", type=int, default=None,
                   help="default: $KRANIAL_AGE_THRESHOLD_HOURS > config > 24")
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current SGT)")
    a.add_argument("--serve", action="store_true",
                   help="alias of `dashboard serve`: serve the page on a "
                        "loopback server instead of writing a file; enables "
                        "the cleanup button (POST /cleanup)")
    a.add_argument("--host", default=None,
                   help="with --serve (default: $KRANIAL_DASHBOARD_HOST > "
                        "config dashboard_host > 127.0.0.1)")
    a.add_argument("--port", type=int, default=None,
                   help="with --serve (default: $KRANIAL_DASHBOARD_PORT > "
                        "config dashboard_port > 8765)")
    a.add_argument("--check", action="store_true",
                   help="with --serve: resolve + probe the port, print the "
                        "result, exit (0 = free, 1 = busy/no free fallback)")
    a.add_argument("--fallback", action="store_true",
                   help="with --serve: if the resolved port is busy, use the "
                        "next free port")
    a.add_argument("--max-fallbacks", type=int, default=10,
                   help="ports to try upward when --serve --fallback "
                        "(default: 10)")
    dash_sub = a.add_subparsers(dest="dashboard_cmd")
    sv = dash_sub.add_parser("serve"); sv.set_defaults(fn=cmd_dashboard_serve)
    sv.add_argument("--port", type=int, default=None,
                    help="port (default: $KRANIAL_DASHBOARD_PORT > config "
                         "dashboard_port > 8765)")
    sv.add_argument("--host", default=None,
                    help="bind host (default: $KRANIAL_DASHBOARD_HOST > config "
                         "dashboard_host > 127.0.0.1)")
    sv.add_argument("--check", action="store_true",
                    help="resolve + probe the port, print the result, exit "
                         "(0 = free, 1 = busy/no free fallback)")
    sv.add_argument("--json", action="store_true", help="with --check: JSON report")
    sv.add_argument("--fallback", action="store_true",
                    help="if the resolved port is busy, use the next free port")
    sv.add_argument("--max-fallbacks", type=int, default=10,
                    help="ports to try upward when --fallback (default: 10)")
    sv.add_argument("--limit", type=int, default=20)
    sv.add_argument("--heartbeat-threshold-minutes", type=int, default=None,
                    help="default: $KRANIAL_HEARTBEAT_THRESHOLD_MINUTES > config > 30")
    sv.add_argument("--age-threshold-hours", type=int, default=None,
                    help="default: $KRANIAL_AGE_THRESHOLD_HOURS > config > 24")
    sv.add_argument("--now", help="ISO timestamp used as 'now' (default: current SGT)")

    a = sub.add_parser("metrics"); a.set_defaults(fn=cmd_metrics)
    a.add_argument("--json", action="store_true")
    a.add_argument("--baseline", help="path to a previous `metrics --json` snapshot to diff against")
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current SGT)")

    gd = sub.add_parser("guide")
    gd_sub = gd.add_subparsers(dest="guide_cmd", required=True)
    a = gd_sub.add_parser("install"); a.set_defaults(fn=cmd_guide_install)
    a.add_argument("--home"); a.add_argument("--force", action="store_true")
    a = gd_sub.add_parser("show"); a.set_defaults(fn=cmd_guide_show)
    a = gd_sub.add_parser("path"); a.set_defaults(fn=cmd_guide_path)
    a.add_argument("--home")

    a = sub.add_parser("sweep"); a.set_defaults(fn=cmd_sweep)
    a.add_argument("--json", action="store_true")
    a.add_argument("--release-expired", action="store_true",
                   help="release expired unreleased leases (default: dry-run, touch nothing)")
    a.add_argument("--age-threshold-hours", type=int, default=24)
    a.add_argument("--heartbeat-threshold-minutes", type=int, default=30)
    a.add_argument("--now", help="ISO timestamp used as 'now' (default: current SGT)")

    a = sub.add_parser("uninstall"); a.set_defaults(fn=cmd_uninstall)
    a.add_argument("--home")
    a.add_argument("--soul", action="append", default=[],
                   help="Soul file to clean (repeatable; agent_profile rows added)")
    a.add_argument("--confirm", action="store_true",
                   help="apply (default without --dry-run: gated, exit 2)")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--purge-db", action="store_true",
                   help="also delete the DB (default: DB kept — data, not config)")
    a.add_argument("--keep-config", action="store_true")
    a.add_argument("--json", action="store_true")

    ag = sub.add_parser("agent")
    ag_sub = ag.add_subparsers(dest="agent_cmd", required=True)
    a = ag_sub.add_parser("add"); a.set_defaults(fn=cmd_agent_add)
    a.add_argument("--seat-id", required=True); a.add_argument("--display-name")
    a.add_argument("--role"); a.add_argument("--harness"); a.add_argument("--model")
    a.add_argument("--runtime"); a.add_argument("--runtime-version")
    a.add_argument("--endpoint"); a.add_argument("--engine")
    a.add_argument("--engine-version"); a.add_argument("--model-version")
    a.add_argument("--layers-json")
    a.add_argument("--soul-path"); a.add_argument("--agents-path")
    a.add_argument("--kranial-db", help="pinned Kranial DB location (marker registry, v9)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command (marker registry, v9)")
    a.add_argument("--holder", help="pinned holder for this seat (marker registry, v9)")
    a.add_argument("--marker-target-path", help="Souls.md or AGENTS.md path the marker patcher manages (v9)")
    a.add_argument("--status", default="ACTIVE",
                   choices=["ACTIVE", "IDLE", "PAUSED", "ARCHIVED"])
    a = ag_sub.add_parser("list"); a.set_defaults(fn=cmd_agent_list)
    a.add_argument("--json", action="store_true")
    a = ag_sub.add_parser("show"); a.set_defaults(fn=cmd_agent_show)
    a.add_argument("--seat-id", required=True)

    st = sub.add_parser("stack")
    st_sub = st.add_subparsers(dest="stack_cmd", required=True)
    a = st_sub.add_parser("capture"); a.set_defaults(fn=cmd_stack_capture)
    a.add_argument("--json", action="store_true"); a.add_argument("--home")
    a.add_argument("--harness"); a.add_argument("--runtime")
    a.add_argument("--endpoint"); a.add_argument("--engine")
    a.add_argument("--model")
    a = st_sub.add_parser("list"); a.set_defaults(fn=cmd_stack_list)
    a.add_argument("--json", action="store_true")
    a.add_argument("--limit", type=int, default=20)
    a = st_sub.add_parser("show"); a.set_defaults(fn=cmd_stack_show)
    a.add_argument("--id", type=int, required=True)

    a = sub.add_parser("add-ticket"); a.set_defaults(fn=cmd_add_ticket)
    a.add_argument("--ticket"); a.add_argument("--assignee")
    a.add_argument("--ticket-json", help="flat JSON file with string fields "
                   "ticket, assignee, attempt, status, created_date, "
                   "instructions (explicit flags win; nested/unknown/" 
                   "hash/evidence fields are rejected)")
    a.add_argument("--created-date", help="YYYY-MM-DD (default: today, SGT)")
    a.add_argument("--attempt", choices=["v1", "v2", "v3", "v4"],
                   help="new ticket: default v1; re-registration: advance the single row")
    a.add_argument("--status",
                   choices=["OPEN", "PASS", "FAIL", "BLOCKED", "HOLD"],
                   help="new ticket: default OPEN; re-registration: update the single row")
    a.add_argument("--instructions",
                   help="original instructions, stored verbatim (surfaced "
                        "bounded only on explicit resume); re-registration updates them")
    a.add_argument("--instructions-file",
                   help="file with original instructions, stored verbatim "
                        "(wins over --instructions)")

    a = sub.add_parser("claim"); a.set_defaults(fn=cmd_claim)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="default: $KRANIAL_LEASE_TTL_SECONDS > config > 900")
    a.add_argument("--at")

    a = sub.add_parser("heartbeat"); a.set_defaults(fn=cmd_heartbeat)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="default: $KRANIAL_LEASE_TTL_SECONDS > config > 900")
    a.add_argument("--fence", type=int, default=None,
                   help="fence from claim; validated if given, never changed")
    a.add_argument("--at")

    a = sub.add_parser("release"); a.set_defaults(fn=cmd_release)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--at")

    a = sub.add_parser("close"); a.set_defaults(fn=cmd_close)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--outcome", required=True, choices=["PASS", "FAIL", "BLOCKED"])
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--state-file"); a.add_argument("--state-json"); a.add_argument("--at")

    a = sub.add_parser("checkpoint"); a.set_defaults(fn=cmd_checkpoint)
    a.add_argument("--ticket", required=True)
    a.add_argument("--holder", help="default: $KRANIAL_DEFAULT_HOLDER > config "
                                    "default_holder > OS user")
    a.add_argument("--state-file"); a.add_argument("--state-json"); a.add_argument("--seq", type=int)
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--require-lease", action="store_true")
    a.add_argument("--evidence-file", action="append", default=None, dest="evidence_file",
                   help="repeatable: record evidence for this file in the same "
                        "call (bytes/sha256 computed from the file); renews the lease")
    a.add_argument("--evidence-kind", default="report",
                   help="kind for all --evidence-file entries (default: report)")
    a.add_argument("--ttl-seconds", type=int, default=None,
                   help="lease renewal TTL when --evidence-file is given "
                        "(default: heartbeat default, 900)")
    a.add_argument("--json", action="store_true",
                   help="terse single-line JSON output")
    a.add_argument("--policy", choices=list(POLICY_LEVELS), default=None,
                   help="checkpoint policy, worker-chosen at preflight "
                        "(uncertain: standard): light (trivial/short; "
                        "end/milestones only, evidence optional), batch "
                        "(large but non-critical, many micro-steps; "
                        "several completed micro-steps per checkpoint via "
                        "--batch-steps-*), or standard (default; each "
                        "completed step, --evidence-file only when a step "
                        "produced an artifact worth proving); or set "
                        "'policy' (+ 'policy_reason') in the state JSON")
    a.add_argument("--batch-steps-file",
                   help="JSON file: array of completed step records "
                        "(each {'id': ..., 'status': 'done'}), recorded "
                        "atomically with this one checkpoint")
    a.add_argument("--batch-steps-json",
                   help="same as --batch-steps-file, inline JSON array")

    a = sub.add_parser("packet"); a.set_defaults(fn=cmd_packet)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true",
                   help="JSON output (deterministic: sorted keys, fixed order)")
    a.add_argument("--max-chars", type=int,
                   default=PACKET_DEFAULT_MAX_CHARS,
                   help=f"bound on rendered output chars "
                        f"(default: {PACKET_DEFAULT_MAX_CHARS}, "
                        f"min: {PACKET_MIN_MAX_CHARS}); cuts are flagged")
    a.add_argument("--instructions-limit", type=int, default=None,
                   help=f"original-instructions page size in chars "
                        f"(default: {ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS})")
    a.add_argument("--instructions-offset", type=int, default=0,
                   help="char offset into stored original instructions")

    a = sub.add_parser("verify"); a.set_defaults(fn=cmd_verify)
    a.add_argument("--ticket", required=True)
    a.add_argument("--json", action="store_true",
                   help="terse JSON: per-check name/status, detail only on fail")
    a.add_argument("--run-checks", action="store_true",
                   help="also execute commands explicitly recorded as "
                        "acceptance checks (default: verify hashes, chain, "
                        "lease/fence and gate only; nothing is executed)")
    a.add_argument("--timeout", type=int, default=VERIFY_DEFAULT_TIMEOUT_SECONDS,
                   help=f"per acceptance-check timeout in seconds "
                        f"(default: {VERIFY_DEFAULT_TIMEOUT_SECONDS})")
    a.add_argument("--max-output", type=int, default=VERIFY_DEFAULT_MAX_OUTPUT,
                   help=f"bounded output tail kept per failed check "
                        f"(default: {VERIFY_DEFAULT_MAX_OUTPUT} chars)")

    a = sub.add_parser("resume"); a.set_defaults(fn=cmd_resume)
    a.add_argument("--ticket", required=True)
    a.add_argument("--reason", choices=["fresh", "compaction", "dropped-ticket", "explicit"],
                   default=None, help="resume mode (default: explicit); fresh "
                   "surfaces no prior state or original instructions")
    a.add_argument("--instructions-limit", type=int, default=None,
                   help=f"original-instructions page size in chars "
                        f"(default: {ORIGINAL_INSTRUCTIONS_PREVIEW_CHARS})")
    a.add_argument("--instructions-offset", type=int, default=0,
                   help="char offset into stored original instructions")

    ev = sub.add_parser("evidence")
    ev_sub = ev.add_subparsers(dest="ev_cmd", required=True)
    a = ev_sub.add_parser("add"); a.set_defaults(fn=cmd_evidence_add)
    a.add_argument("--ticket", required=True); a.add_argument("--path", required=True)
    a.add_argument("--kind", required=True); a.add_argument("--bytes", type=int)
    a.add_argument("--sha256"); a.add_argument("--width", type=int)
    a.add_argument("--height", type=int); a.add_argument("--opaque", type=int)
    a.add_argument("--bbox"); a.add_argument("--in-repo", action="store_true")
    a.add_argument("--committed-sha")
    a.add_argument("--fence", type=int, default=None, help="fence from claim")
    a.add_argument("--holder", help="claim holder; checked only when given")

    a = sub.add_parser("gate"); a.set_defaults(fn=cmd_gate)
    a.add_argument("--ticket", required=True); a.add_argument("--gate", required=True)
    a.add_argument("--inspector",
                   help="defaults on HUMAN gates to the configured gatekeeper "
                        "name; REVIEWER/LEAD default to reviewer/lead")
    a.add_argument("--outcome", required=True)
    a.add_argument("--at"); a.add_argument("--verbatim"); a.add_argument("--decision-md-anchor")
    a.add_argument("--fence", type=int, default=None,
                   help="fence from claim; validates fence + unexpired lease, not holder")

    gk = sub.add_parser("gatekeeper")
    gk_sub = gk.add_subparsers(dest="gk_cmd", required=True)
    a = gk_sub.add_parser("show"); a.set_defaults(fn=cmd_gatekeeper_show)
    a.add_argument("--home")
    a = gk_sub.add_parser("rename"); a.set_defaults(fn=cmd_gatekeeper_rename)
    a.add_argument("--name", required=True); a.add_argument("--home")

    a = sub.add_parser("precedents"); a.set_defaults(fn=cmd_precedents)
    a.add_argument("query"); a.add_argument("--kind", default="all",
                                            choices=["all", "episode", "decision"])
    a.add_argument("--limit", type=int, default=10)

    rl = sub.add_parser("roles")
    rl_sub = rl.add_subparsers(dest="roles_cmd", required=True)
    a = rl_sub.add_parser("list"); a.set_defaults(fn=cmd_roles_list)
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("show"); a.set_defaults(fn=cmd_roles_show)
    a.add_argument("--role", required=True, choices=list(ROLE_CONTRACTS))
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("topology"); a.set_defaults(fn=cmd_roles_topology)
    a.add_argument("--mode", required=True,
                   choices=["novice", "veteran", "solo", "small", "large",
                            "custom"])
    a.add_argument("--json", action="store_true")
    a = rl_sub.add_parser("apply"); a.set_defaults(fn=cmd_roles_apply)
    a.add_argument("--mapping-json", required=True,
                   help='file with {"seat_id": "role", ...} or '
                        '[{"seat_id": ..., "role": ...}]')
    a.add_argument("--dry-run", action="store_true",
                   help="print the diff only (default when neither flag is given)")
    a.add_argument("--confirm", action="store_true",
                   help="write the proposed roles to agent_profile")

    mk = sub.add_parser("marker")
    mk_sub = mk.add_subparsers(dest="marker_cmd", required=True)
    a = mk_sub.add_parser("show"); a.set_defaults(fn=cmd_marker_show)
    a.add_argument("--seat-id", required=True); a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("setup"); a.set_defaults(fn=cmd_marker_setup)
    a.add_argument("--seat-id", required=True)
    a.add_argument("--path", help="target Souls.md or AGENTS.md path "
                   "(default: registered marker_target_path; missing -> refused, named)")
    a.add_argument("--kranial-db", help="pinned Kranial DB location "
                   "(default: registered db_path; missing -> refused, named)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command "
                   "(default: registered cli_invocation; missing -> refused, named)")
    a.add_argument("--holder", help="pinned holder (default: registered holder, else seat id)")
    a.add_argument("--role", help="standard role template (decomposer|worker|inspector|gatekeeper|router|orchestrator|orchestrator-starter); custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("patch"); a.set_defaults(fn=cmd_marker_patch)
    a.add_argument("--seat-id")
    a.add_argument("--all", dest="all_registered", action="store_true", help="patch every registered seat")
    a.add_argument("--path", help="explicit target path (needs --seat-id and --confirm or --dry-run)")
    a.add_argument("--kranial-db"); a.add_argument("--cli-invocation"); a.add_argument("--holder")
    a.add_argument("--role", help="standard role template override; custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("migrate"); a.set_defaults(fn=cmd_marker_migrate)
    a.add_argument("--seat-id", required=True)
    a.add_argument("--path", required=True, help="target Souls.md or AGENTS.md path")
    a.add_argument("--kranial-db", help="pinned Kranial DB location (missing -> refused, named)")
    a.add_argument("--cli-invocation", help="pinned CLI invocation/exe or module command (missing -> refused, named)")
    a.add_argument("--holder", help="pinned holder (default: seat id)")
    a.add_argument("--role", help="standard role template (decomposer|worker|inspector|gatekeeper|router|orchestrator|orchestrator-starter); custom roles are preserved/skipped")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")
    a = mk_sub.add_parser("uninstall"); a.set_defaults(fn=cmd_marker_uninstall)
    a.add_argument("--seat-id"); a.add_argument("--path")
    a.add_argument("--confirm", action="store_true")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--json", action="store_true")

    tk = sub.add_parser("ticket")
    tk_sub = tk.add_subparsers(dest="ticket_cmd", required=True)
    a = tk_sub.add_parser("schema"); a.set_defaults(fn=cmd_ticket_schema)
    a.add_argument("--json", action="store_true")
    a = tk_sub.add_parser("lint"); a.set_defaults(fn=cmd_ticket_lint)
    a.add_argument("--file", required=True)
    a.add_argument("--known-assignees", help="comma-separated registered seat ids "
                   "to validate [Assignee:] against (default: agent_profile "
                   "in the resolved DB, when it has rows)")
    a.add_argument("--json", action="store_true")
    pr = sub.add_parser("project", help="isolated project-home tooling (setup/run/env)")
    pr_sub = pr.add_subparsers(dest="project_cmd", required=True)
    a = pr_sub.add_parser("setup", help="create an isolated project home with a scratch DB")
    a.set_defaults(fn=cmd_project_setup)
    a.add_argument("--home", required=True,
                   help="new project home (refused if it exists non-empty, is "
                        "already a kranial home, is the default home or "
                        "inside it, or is the filesystem root)")
    a.add_argument("--name", default=None,
                   help="optional project name (e.g. test-arm-b), stored as "
                        "project_name in <home>/config.json; a test/benchmark "
                        "arm is just a named project")
    a = pr_sub.add_parser("run", help="run a command with KRANIAL_HOME/KRANIAL_DB pointed at a project home")
    a.set_defaults(fn=cmd_project_run)
    a.add_argument("--home", required=True, help="project home created by `kranial project setup`")
    a.add_argument("command", nargs=argparse.REMAINDER,
                   help="command after --, executed without a shell; "
                        "child exit code and stdout/stderr pass through")
    a = pr_sub.add_parser("env", help="print KRANIAL_HOME/KRANIAL_DB for a project home")
    a.set_defaults(fn=cmd_project_env)
    a.add_argument("--home", required=True, help="project home created by `kranial project setup`")

    a = tk_sub.add_parser("checkpoints"); a.set_defaults(fn=cmd_ticket_checkpoints)
    a.add_argument("--ticket", required=True)
    a.add_argument("--limit", type=int, default=None,
                   help=f"page size (default: {CHECKPOINT_PAGE_SIZE})")
    a.add_argument("--offset", type=int, default=0)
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
