"""kranial.detect — Read-only hardware/stack detection and recipe planning."""
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from .config import _config_home, _resolve_db, default_db_path


LAYER_NAMES = ("harness", "runtime", "endpoint", "engine", "model")

LAYER_PROVENANCE = ("detected", "probed", "config", "user-confirmed", "unknown")

# Binary -> runtime layer name. A runtime binary never implies an engine.
RUNTIME_BINARIES = {"claude": "claude-code"}

PROBE_ROUTES = ("/health", "/models", "/v1/models")

PROBE_TIMEOUT_SECONDS = 2.0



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

