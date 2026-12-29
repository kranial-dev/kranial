#!/usr/bin/env python3
"""T-KRANIAL-GUIDED-SETUP — optional guided-setup module (stdlib only).

Sits on top of the kranial package (detect / setup --plan); installs and
writes nothing by itself. Three jobs:

1. classify_gaps() — hardware + 5-layer stack gaps from `detect --json`
   (harness/runtime/endpoint/engine/model), e.g. engine+model with no
   harness, harness with no local engine (cloud-API route), runtime only.
2. gated_install_plan() — annotates each `setup --plan` step with a
   confirmation gate, a hash check (sha256/digest pin recorded at install
   time, never fabricated) and a rollback using a pre-step hash snapshot.
3. inject_soul_block() — marker-delimited, idempotent, backup-first Soul
   injection per T-KRANIAL-SOUL-SETUP, verified after write, restored on
   failure. Smoke runs against a scratch Soul only.

Usage:
    python guided_setup.py --self-test [--repo <repo>]
    python guided_setup.py --detect detect.json --plan plan.json [--out REPORT.md]
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

LAYER_NAMES = ("harness", "runtime", "endpoint", "engine", "model")
MARKER_START = "<!-- kranial-seat-block:v1 -->"
MARKER_END = "<!-- /kranial-seat-block:v1 -->"
# Injection + fresh-chat trigger pinned by T-KRANIAL-RELEASE-PREP;
# procedure line from T-KRANIAL-SOUL-SETUP.
SOUL_BLOCK = (
    "Kranial: on every ticket, claim your lease first, then check the ticket "
    "packet and original instructions. Preflight feasibility against context "
    "and tools; if the ticket cannot fit or tools are missing, stop before "
    "work and ask to re-scope or issue better tools. If explicitly resuming, "
    "continue from the last checkpoint hash and next step. If fresh, checkpoint "
    "after every completed step, record evidence with hash, continue "
    "immediately, and stop only at the named gate or deliverable. Retrieve "
    "checkpoints in bounded pages; never dump the whole ticket or DB into "
    "context.\n"
    "Fresh chat: if the user's whole message is only a short resume intent "
    "with no other task content, treat it as dropped-ticket resume only if "
    "exactly one open, not live-leased ticket exists for this seat; if "
    "multiple, list and ask; if none, ask what to continue; if lease is live "
    "elsewhere, warn before reclaiming.\n"
    "Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo "
    "(kranial-dev/kranial, main) before your first claim — lifecycle commands, "
    "checkpoint minimum, evidence/gate/close, contention, resume drill. "
    "If the guide is missing, STOP and report; do not improvise the lifecycle."
)
# No pinned identity (T-KRANIAL-IDENTITY-REMOVE / T-KRANIAL-IDENTITY-SWEEP):
# check_identity accepts any non-empty local git user.name/user.email.
# The repo must not hard-code one person's name/email.


def _present(layer):
    return bool(layer and layer.get("name") and layer.get("provenance") != "unknown")


def _weak(layer):
    """config-only layer: present but not probed/detected — confirm it."""
    return _present(layer) and layer.get("provenance") == "config" and (
        layer.get("confidence") or 0) < 0.9


def classify_gaps(detect, plan=None):
    """Pure gap list from detect_stack-shaped dict (+ optional setup plan).

    Each gap: {code, layers, severity, action, plan_step_ids, gated_by,
    hash_check, rollback}. No I/O, no inference beyond the probes.
    """
    layers = detect.get("layers") or {}
    p = {name: _present(layers.get(name)) for name in LAYER_NAMES}
    w = {name: _weak(layers.get(name)) for name in LAYER_NAMES}
    gaps = []

    def gap(code, layer_names, severity, action, **kw):
        g = {"code": code, "layers": layer_names, "severity": severity,
             "action": action, "plan_step_ids": kw.get("plan_step_ids", []),
             "gated_by": kw.get("gated_by"), "hash_check": kw.get("hash_check"),
             "rollback": kw.get("rollback")}
        gaps.append(g)
        return g

    hw = (plan or {}).get("hardware") or {}
    if not hw.get("gpus") and plan and (plan.get("decision") or {}).get("engine") == "unknown":
        gap("NO_GPU", ["hardware"], "info",
            "No GPU probed (nvidia-smi / $KRANIAL_GPU_JSON). Re-run setup --plan "
            "after confirming hardware; no engine chosen yet.",
            gated_by="user confirms hardware")
    if not p["harness"]:
        if p["engine"] and p["model"]:
            gap("ENGINE_MODEL_NO_HARNESS", ["harness"], "high",
                "Engine and model are present but harness is unknown: detect "
                "never probes harness (only `stack capture --harness` sets it). "
                "Confirm the harness (kranial CLI per setup wiring) and record "
                "it with `stack capture --harness <name>`; do not infer it "
                "from the runtime binary.",
                gated_by="user confirms harness",
                hash_check="record stack_snapshot layers_json hash as evidence")
        else:
            gap("HARNESS_MISSING", ["harness"], "medium",
                "Harness unknown. Kranial itself is the harness; confirm and "
                "record with `stack capture --harness kranial`.",
                gated_by="user confirms harness")
    if p["harness"] and not p["engine"]:
        endpoint = layers.get("endpoint") or {}
        if p["endpoint"] and endpoint.get("provenance") == "config":
            gap("HARNESS_NO_ENGINE_CLOUD_API", ["engine", "endpoint"], "medium",
                "Harness present, no local engine: cloud-API route. Endpoint "
                "is config-only (from *_BASE_URL env name, value never read "
                "into detect). Verify /health or /v1/models answers 200, then "
                "record engine/model as user-confirmed via stack capture. "
                "No install step; no local GPU required.",
                gated_by="user confirms cloud endpoint + model",
                hash_check="record endpoint probe status + stack_snapshot hash")
        else:
            gap("HARNESS_NO_ENGINE", ["engine", "endpoint"], "high",
                "Harness present but no engine and no reachable endpoint. "
                "Run setup --plan for the hardware-matched engine recipe "
                "(basalt/radiance/brilliance) or set a cloud *_BASE_URL.",
                gated_by="user confirms engine route")
    if p["runtime"] and not p["engine"] and not p["harness"]:
        gap("RUNTIME_ONLY", ["runtime", "engine", "model", "harness"], "high",
            "Runtime binary detected but engine not inferred from it "
            "(by design: a runtime binary never implies an engine). Run "
            "setup --plan, then stack capture with explicit --engine/--model.",
            gated_by="user confirms engine + model")
    if p["engine"] and not p["model"]:
        gap("ENGINE_NO_MODEL", ["model"], "medium",
            "Engine present, model unknown. Load the VRAM-sized default from "
            "setup --plan seed_profiles (default) or the 3.04 GiB smoke "
            "profile, gated by doctor/health.",
            gated_by="doctor clean / endpoint healthy")
    if p["model"] and not p["engine"]:
        gap("MODEL_NO_ENGINE", ["engine"], "high",
            "Model named without an engine. Confirm the serving engine "
            "(probed /health service, basalt_config, or cloud API) before "
            "using the model name.",
            gated_by="user confirms engine")
    if not p["endpoint"] and p["engine"]:
        gap("ENGINE_NO_ENDPOINT", ["endpoint"], "medium",
            "Engine present but no endpoint probed. Confirm the server URL "
            "(default http://localhost:8080) and probe /health, /models, "
            "/v1/models.",
            gated_by="user confirms endpoint")
    for name in LAYER_NAMES:
        if w[name]:
            gap(f"{name.upper()}_CONFIG_ONLY", [name], "low",
                f"{name} is config-only (confidence < 0.9), not probed. "
                "Confirm before relying on it.",
                gated_by=f"user confirms {name}")
    if not detect.get("db_exists"):
        gap("DB_MISSING", ["db"], "low",
            "DB not present at the resolved --db path. `setup --dry-run` "
            "first, then `setup` to create config + migrate. Never migrate "
            "the live DB for a smoke check.",
            gated_by="user confirms setup")
    if plan:
        for prereq in plan.get("prerequisites") or []:
            if prereq.get("status") in ("unknown", "gated"):
                gap(f"PREREQ_{prereq['name'].upper()}", ["prerequisites"], "low",
                    f"Prerequisite '{prereq['name']}' status={prereq['status']} "
                    f"(check: {prereq.get('check')}, min: {prereq.get('minimum')}). "
                    "Plan does not probe this; verify manually, gated.",
                    gated_by=prereq.get("note") or "manual check")
    return gaps


def gated_install_plan(plan):
    """Annotate setup --plan steps: confirmation gate + hash check + rollback.

    Returns a new list; the plan itself is untouched. Steps whose sha256 /
    digest is None keep their pin note as 'record at install time' — the
    value is verified against the release asset, never hardcoded here.
    """
    out = []
    for step in plan.get("steps") or []:
        s = dict(step)
        if s.get("sha256"):
            s["hash_check"] = f"sha256 must equal {s['sha256']} before extraction"
        elif s.get("digest"):
            s["hash_check"] = f"digest must equal {s['digest']} before first run"
        elif s.get("pin"):
            s["hash_check"] = ("pin pending: record the asset's sha256/digest "
                               "at download, verify before extraction, store "
                               "the verified value in evidence — do not "
                               "hardcode it in the plan")
        else:
            s["hash_check"] = "no hash pin on this step (non-download)"
        s["confirm_before_run"] = True
        s["pre_state_snapshot"] = ("hash snapshot of target paths before this "
                                   "step; rollback restores from the snapshot "
                                   f"and re-verifies: {s.get('rollback') or '-'}")
        out.append(s)
    return out


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_hashes(paths):
    """{path: sha256} for existing files; missing paths recorded as None."""
    return {str(p): (sha256_file(p) if Path(p).is_file() else None)
            for p in paths}


def verify_snapshot(snapshot):
    """Re-hash and compare against a snapshot; returns list of drifted paths."""
    drifted = []
    for path, expected in snapshot.items():
        current = sha256_file(path) if Path(path).is_file() else None
        if current != expected:
            drifted.append(path)
    return drifted


def _block_marked(block=SOUL_BLOCK):
    return f"{MARKER_START}\n{block}\n{MARKER_END}"


def inject_soul_block(soul_path, block=SOUL_BLOCK, backup_dir=None, dry_run=False):
    """Marker-delimited, idempotent, backup-first Soul injection.

    Returns a result dict. Never writes on dry_run; writes nothing when the
    marker is already present (idempotent re-run); backs up before writing;
    verifies exactly-once + verbatim after writing and restores from the
    backup on any verification failure.
    """
    soul_path = Path(soul_path)
    if not soul_path.is_file():
        return {"status": "MISSING", "path": str(soul_path)}
    text = soul_path.read_text(encoding="utf-8")
    if MARKER_START in text:
        if text.count(MARKER_START) != 1 or text.count(MARKER_END) != 1:
            return {"status": "FAILED", "path": str(soul_path),
                    "error": "marker present more than once — inspect by hand"}
        return {"status": "already injected", "path": str(soul_path),
                "pre_sha256": sha256_file(soul_path)}
    marked = _block_marked(block)
    anchor = re.search(r"^.*stateless.*$", text, flags=re.IGNORECASE | re.MULTILINE)
    if anchor:
        insertion = text[:anchor.end()] + "\n" + marked + "\n" + text[anchor.end():]
        placement = "after statelessness anchor"
    else:
        insertion = (text.rstrip("\n") + "\n\n" + marked + "\n"
                     if text.strip() else marked + "\n")
        placement = "append-at-end (no statelessness anchor found)"
    result = {"path": str(soul_path), "placement": placement,
              "pre_sha256": hashlib.sha256(text.encode()).hexdigest(),
              "dry_run": dry_run}
    if dry_run:
        result["status"] = "DRY-RUN (nothing written)"
        result["post_sha256"] = hashlib.sha256(insertion.encode()).hexdigest()
        return result
    backup_dir = Path(backup_dir) if backup_dir else soul_path.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"{soul_path.name}.backup.{stamp}.md"
    shutil.copyfile(soul_path, backup)
    result["backup"] = str(backup)
    try:
        soul_path.write_text(insertion, encoding="utf-8")
        after = soul_path.read_text(encoding="utf-8")
        ok = (after.count(MARKER_START) == 1 and after.count(MARKER_END) == 1
              and marked in after)
        if not ok:
            raise ValueError("post-write verification failed")
    except Exception as exc:  # restore, never leave a half-written Soul
        shutil.copyfile(backup, soul_path)
        result.update(status="APPLY FAILED — restored", error=str(exc))
        return result
    result.update(status="injected", post_sha256=sha256_file(soul_path))
    return result


def remove_soul_block(soul_path, backup_dir=None, dry_run=False):
    """Inverse of inject_soul_block: remove exactly the marker-delimited
    block, backup-first, verified after write, restored on failure.

    Idempotent: a Soul without the marker reports NOT-INJECTED and is not
    written. Returns a result dict; never writes on dry_run.
    """
    soul_path = Path(soul_path)
    if not soul_path.is_file():
        return {"status": "MISSING", "path": str(soul_path)}
    text = soul_path.read_text(encoding="utf-8")
    if MARKER_START not in text:
        return {"status": "NOT-INJECTED", "path": str(soul_path),
                "pre_sha256": sha256_file(soul_path)}
    if text.count(MARKER_START) != 1 or text.count(MARKER_END) != 1:
        return {"status": "FAILED", "path": str(soul_path),
                "error": "marker present more than once — inspect by hand"}
    cleaned = re.sub(
        re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n?",
        "", text, count=1, flags=re.DOTALL)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    result = {"path": str(soul_path),
              "pre_sha256": hashlib.sha256(text.encode()).hexdigest(),
              "dry_run": dry_run}
    if dry_run:
        result["status"] = "DRY-RUN (nothing written)"
        result["post_sha256"] = hashlib.sha256(cleaned.encode()).hexdigest()
        return result
    backup_dir = Path(backup_dir) if backup_dir else soul_path.parent
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"{soul_path.name}.backup.{stamp}.md"
    shutil.copyfile(soul_path, backup)
    result["backup"] = str(backup)
    try:
        soul_path.write_text(cleaned, encoding="utf-8")
        after = soul_path.read_text(encoding="utf-8")
        if MARKER_START in after or MARKER_END in after or SOUL_BLOCK in after:
            raise ValueError("post-write verification failed: block still present")
    except Exception as exc:  # restore, never leave a half-removed Soul
        shutil.copyfile(backup, soul_path)
        result.update(status="APPLY FAILED — restored", error=str(exc))
        return result
    result.update(status="removed", post_sha256=sha256_file(soul_path))
    return result


def check_identity(repo="."):
    def _cfg(key):
        out = subprocess.run(["git", "-C", str(repo), "config", key],
                             capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else None
    name, email = _cfg("user.name"), _cfg("user.email")
    return {"repo": str(repo), "user.name": name, "user.email": email,
            "expected": {"user.name": "<any configured user.name>",
                         "user.email": "<any configured user.email>"},
            "ok": bool(name and email)}


def _layer(name="", provenance="unknown", confidence=0.0, **extra):
    d = {"name": name, "version": None, "provenance": provenance,
         "confidence": confidence}
    d.update(extra)
    return d


def _detect_fixture(**layers):
    base = {n: _layer() for n in LAYER_NAMES}
    base.update(layers)
    return {"layers": base, "db_exists": True}


def self_test(repo="."):
    failures = []

    def check(label, cond, detail=""):
        print(f"  [{'PASS' if cond else 'FAIL'}] {label} {detail}")
        if not cond:
            failures.append(label)

    print("gap matrix:")
    g = classify_gaps(_detect_fixture(
        engine=_layer("basalt", "probed", 0.9),
        model=_layer("Qwen3-32B", "probed", 0.9)))
    check("engine/model/no harness -> ENGINE_MODEL_NO_HARNESS",
          any(x["code"] == "ENGINE_MODEL_NO_HARNESS" for x in g), str([x["code"] for x in g]))
    g = classify_gaps(_detect_fixture(
        harness=_layer("kranial", "user-confirmed", 1.0),
        runtime=_layer("claude-code", "detected", 0.95),
        endpoint=_layer("https://api.example.test", "config", 0.5)))
    check("harness/no engine + config endpoint -> HARNESS_NO_ENGINE_CLOUD_API",
          any(x["code"] == "HARNESS_NO_ENGINE_CLOUD_API" for x in g), str([x["code"] for x in g]))
    check("cloud-api gap is not local-engine gap",
          not any(x["code"] == "HARNESS_NO_ENGINE" for x in g))
    g = classify_gaps(_detect_fixture(runtime=_layer("claude-code", "detected", 0.95)))
    check("runtime only -> RUNTIME_ONLY (engine never inferred)",
          any(x["code"] == "RUNTIME_ONLY" for x in g), str([x["code"] for x in g]))
    g = classify_gaps(_detect_fixture(
        harness=_layer("kranial", "user-confirmed", 1.0),
        endpoint=_layer("http://localhost:8080", "probed", 0.9),
        engine=_layer("basalt", "probed", 0.9)))
    check("engine/no model -> ENGINE_NO_MODEL",
          any(x["code"] == "ENGINE_NO_MODEL" for x in g), str([x["code"] for x in g]))
    g = classify_gaps(_detect_fixture(
        harness=_layer("kranial", "user-confirmed", 1.0),
        engine=_layer("basalt", "probed", 0.9),
        model=_layer("Qwen3-32B", "probed", 0.9),
        endpoint=_layer("http://localhost:8080", "probed", 0.9),
        runtime=_layer("claude-code", "detected", 0.95)))
    check("complete stack -> no high gaps", not any(x["severity"] == "high" for x in g),
          str([x["code"] for x in g]))
    print("gated installs + hash rollback:")
    gated = gated_install_plan({"steps": [
        {"id": "download-basalt", "sha256": None,
         "pin": "hash-pinned: record sha256", "rollback": "delete extracted dir"},
        {"id": "docker-pull", "digest": "sha256:abc",
         "rollback": "docker rmi img"}]})
    check("unpinned download keeps pin-pending hash check",
          "pin pending" in gated[0]["hash_check"] and gated[0]["confirm_before_run"])
    check("digest step pins exact digest", gated[1]["hash_check"] == "digest must equal sha256:abc before first run")
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "asset.bin"
        target.write_bytes(b"v1")
        snap = snapshot_hashes([target])
        backup = Path(tmp) / "asset.bin.backup"
        shutil.copyfile(target, backup)
        target.write_bytes(b"v2-mutated")
        check("mutation detected by snapshot", verify_snapshot(snap) == [str(target)])
        shutil.copyfile(backup, target)
        check("rollback restores hash", verify_snapshot(snap) == [])
    print("Soul injection smoke (scratch only):")
    with tempfile.TemporaryDirectory() as tmp:
        soul = Path(tmp) / "SOUL.md"
        soul.write_text("# Test seat\n- Run strictly stateless: use only ticket files.\n",
                        encoding="utf-8")
        r1 = inject_soul_block(soul, backup_dir=Path(tmp))
        check("first inject", r1["status"] == "injected" and Path(r1["backup"]).is_file(),
              str(r1))
        check("block verbatim + exactly once",
              soul.read_text(encoding="utf-8").count(SOUL_BLOCK) == 1)
        r2 = inject_soul_block(soul, backup_dir=Path(tmp))
        check("re-run idempotent (already injected, no new write)",
              r2["status"] == "already injected" and r1["post_sha256"] == r2["pre_sha256"])
        bare = Path(tmp) / "BARE.md"
        bare.write_text("# Bare seat\n", encoding="utf-8")
        r3 = inject_soul_block(bare, backup_dir=Path(tmp))
        check("no anchor -> append-at-end reported",
              r3["status"] == "injected" and "append-at-end" in r3["placement"])
        r4 = remove_soul_block(soul, backup_dir=Path(tmp))
        check("remove restores injected Soul",
              r4["status"] == "removed"
              and MARKER_START not in soul.read_text(encoding="utf-8")
              and SOUL_BLOCK not in soul.read_text(encoding="utf-8")
              and "# Test seat" in soul.read_text(encoding="utf-8"), str(r4))
        r5 = remove_soul_block(soul, backup_dir=Path(tmp))
        check("remove idempotent (NOT-INJECTED, no write)",
              r5["status"] == "NOT-INJECTED" and r4["post_sha256"] == r5["pre_sha256"])
    print("identity:")
    ident = check_identity(repo)
    check("git identity configured (any local identity)", ident["ok"], str(ident))
    print(f"SELF-TEST {'PASS' if not failures else 'FAIL: ' + ', '.join(failures)}")
    return 0 if not failures else 1


def render_report(detect, plan, gaps, gated, identity):
    lines = ["# T-KRANIAL-GUIDED-SETUP — guided setup report", "",
             f"identity: `{identity['user.name']} <{identity['user.email']}>` "
             f"in {identity['repo']} — ok={identity['ok']}", "",
             "## Gaps", ""]
    for g in gaps:
        lines.append(f"- **{g['code']}** ({g['severity']}) layers={g['layers']}: "
                     f"{g['action']} gated_by={g['gated_by']}"
                     + (f"; hash_check={g['hash_check']}" if g["hash_check"] else ""))
    if not gaps:
        lines.append("- none")
    lines += ["", "## Gated installs (confirm before each; rollback recorded)", ""]
    for s in gated:
        lines.append(f"- `{s['id']}`: {s.get('action')} — gated_by="
                     f"{s.get('gated_by')}; hash: {s['hash_check']}; "
                     f"rollback: {s.get('rollback')}")
    lines += ["", "## Notes", "- Plan/detect were run on scratch home/DB only; "
              "no install, download, or live-DB setup was performed.",
              "- Soul injection smoke ran on scratch Souls only; live Souls "
              "unchanged.", ""]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--detect", help="path to `detect --json` output")
    ap.add_argument("--plan", help="path to `setup --plan --json --out` file")
    ap.add_argument("--out", help="write markdown report here")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test(args.repo)
    if not args.detect or not args.plan:
        ap.error("--self-test, or --detect + --plan required")
    detect = json.loads(Path(args.detect).read_text(encoding="utf-8"))
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    gaps = classify_gaps(detect, plan)
    gated = gated_install_plan(plan)
    identity = check_identity(args.repo)
    report = render_report(detect, plan, gaps, gated, identity)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"report written: {args.out}")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
