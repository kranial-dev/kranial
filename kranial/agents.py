"""kranial.agents — Seat registry and stack snapshots."""
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from .timeutil import now_sgt
from .config import _config_home, _resolve_db, default_db_path
from .db import _has_table, _require_table, _ro_conn, db_conn, user_version
from .detect import LAYER_NAMES, _human_bytes, _layer, detect_stack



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



def _registered_seat_ids(conn):
    """Seat ids from agent_profile, or None when no registry is known
    (no table or no rows — then assignee checks are skipped, not guessed)."""
    if not _has_table(conn, "agent_profile"):
        return None
    rows = conn.execute("SELECT seat_id FROM agent_profile").fetchall()
    return [r[0] for r in rows] or None

