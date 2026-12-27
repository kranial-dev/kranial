# Benchmark — with vs. without Kranial (synthetic)

Author: **Alauzhen**. Ticket: T-KRANIAL-BENCH-V2. Date: 2026-12-27 (SGT).

> **Synthetic benchmark.** The workload is synthetic by construction:
> 8 steps, each 100 × 4096×4096 `standard_normal` + matmul iterations
> (seed 42, ~37 s/step), with a simulated wipe after step 4. It measures
> *resume behaviour after a wipe*, not real-world task speed. Identical
> final output hash in both runs proves the work is the same work.

## Results

| Run | Executions | Steps redone | Errors | Elapsed |
|---|---|---|---|---|
| A — without Kranial (in-memory only) | 12 | 4 | 0 | 443.1 s |
| B — with Kranial (checkpoint resume) | 8 | 0 | 0 | 292.9 s |

Combined elapsed: 736.0 s. Final SHA-256 identical in both runs:

`7d18083819faff706b73bffd7a4c9d28d0ec37fbdda951aeb63a7827346ea180`

In run A the wipe after step 4 discarded in-memory progress, so steps
1–4 were executed twice. In run B, Kranial resumed from the last
hash-verified checkpoint and no step was redone.

## Evidence

- Panel image: [`assets/benchmark-comparison.png`](assets/benchmark-comparison.png)
  (2496×840, labelled SYNTHETIC BENCHMARK, Author Alauzhen).
- Demo GIF (side-by-side, rendered from recorded events):
  [`assets/demo-side-by-side.gif`](assets/demo-side-by-side.gif) (1280×720, 9 frames).
- Reproducible script: [`benchmark/bench.py`](benchmark/bench.py)
  (`--mode A` / `--mode B`, seed 42).
- Sanitized machine-readable results: [`benchmark/results.json`](benchmark/results.json)
  (local job-folder paths replaced with `<job-folder>`).

## Reproduce

```sh
python -I docs/benchmark/bench.py --mode A   # expect 12 executions / 4 redone / 0 errors
python -I docs/benchmark/bench.py --mode B   # expect 8 executions / 0 redone / 0 errors
```

Acceptance for the original ticket: both runs ≥ 300 s total per mode
in the combined run, per-step ~30–50 s, identical `final_sha256`,
and `verify_bench.py` / `verify_render.py` ALL PASS (exit 0).
