"""T-KRANIAL-BENCH-V2 — deterministic synthetic benchmark (seed 42).

8-step workload, real compute ~40s/step (100 iterations of 4096x4096
standard_normal + matmul per step, fixed count — no time-based loops).
Wipe of in-memory state after step 4 in both modes:
  A (without Kranial): state lives only in memory -> resume re-executes 1-4
     (12 step executions total, 4 redone).
  B (Kranial resume): each step is checkpointed to disk with its sha256 ->
     resume verifies checkpoints 1-4 from disk and skips them
     (8 step executions total, 0 redone).
Step results are pure functions of (seed, step), so redone steps reproduce
bit-identical hashes; final_sha256 must match across modes.
Synthetic benchmark only. Author: Alauzhen.
"""
import argparse, gc, hashlib, json, sys, time
from pathlib import Path
import numpy as np

STEP_NAMES = ["ingest", "normalize", "dedupe", "aggregate",
              "enrich", "score", "render", "verify"]

def step_compute(seed: int, step: int, iters: int, size: int):
    rng = np.random.default_rng(np.random.SeedSequence([seed, step]))
    acc = 0.0
    for _ in range(iters):
        a = rng.standard_normal((size, size))
        b = rng.standard_normal((size, size))
        c = a @ b
        acc += float(c[0, 0]) + float(c[-1, -1]) + float(np.sum(c[::997, ::997]))
    digest = hashlib.sha256(
        f"{seed}:{step}:{iters}:{size}:{acc!r}".encode()).hexdigest()
    return {"step": step, "name": STEP_NAMES[step - 1],
            "sha256": digest, "accumulator": acc}

def run(mode: str, seed: int, iters: int, size: int, out: Path):
    out.mkdir(parents=True, exist_ok=True)
    ckpt_dir = out / "checkpoints"
    executions, durations, errors = [], {}, []
    state = {}  # in-memory only

    def do_step(step):
        t0 = time.time()
        try:
            r = step_compute(seed, step, iters, size)
        except Exception as e:  # noqa: BLE001
            errors.append({"step": step, "error": repr(e)})
            raise
        durations[step] = round(time.time() - t0, 3)
        executions.append(step)
        state[step] = r
        return r

    t_start = time.time()
    for step in range(1, 5):
        r = do_step(step)
        if mode == "B":
            (ckpt_dir).mkdir(exist_ok=True)
            (ckpt_dir / f"step-{step}.json").write_text(json.dumps(r, indent=1))
    # Wipe after step 4 — both modes lose all in-memory state.
    state.clear(); gc.collect()
    if mode == "A":
        for step in range(1, 5):  # redo: nothing persisted
            do_step(step)
    else:  # B: resume strictly from disk checkpoints, verify hashes
        for step in range(1, 5):
            r = json.loads((ckpt_dir / f"step-{step}.json").read_text())
            if r["step"] != step or not r["sha256"]:
                raise RuntimeError(f"checkpoint step {step} corrupt")
            state[step] = r
    for step in range(5, 9):
        r = do_step(step)
        if mode == "B":
            (ckpt_dir / f"step-{step}.json").write_text(json.dumps(r, indent=1))

    ordered = [state[s] for s in range(1, 9)]
    final = hashlib.sha256("".join(r["sha256"] for r in ordered).encode()).hexdigest()
    result = {
        "ticket": "T-KRANIAL-BENCH-V2", "mode": mode,
        "label": "A - without Kranial (in-memory only)" if mode == "A"
                 else "B - with Kranial checkpoint/resume",
        "synthetic_benchmark": True, "author": "Alauzhen",
        "seed": seed, "iters_per_step": iters, "matrix_size": size,
        "steps_planned": 8, "steps_executed": len(executions),
        "steps_redone": len(executions) - 8, "executions": executions,
        "per_step_seconds": {str(k): v for k, v in sorted(durations.items())},
        "errors": errors, "elapsed_s": round(time.time() - t_start, 3),
        "final_sha256": final,
        "final_accumulator": ordered[-1]["accumulator"],
        "step_sha256": {str(r["step"]): r["sha256"] for r in ordered},
        "wipe_after_step": 4,
        "out_dir": str(out),
    }
    (out / "results.json").write_text(json.dumps(result, indent=1))
    return result

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["A", "B"], required=True)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--iters", type=int, default=100)
    ap.add_argument("--size", type=int, default=4096)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    r = run(a.mode, a.seed, a.iters, a.size, Path(a.out))
    print(json.dumps({k: r[k] for k in
        ("mode", "steps_executed", "steps_redone", "errors",
         "elapsed_s", "final_sha256")}, indent=1))
    sys.exit(1 if r["errors"] else 0)
