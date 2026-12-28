# Guided setup

Guided setup sits on top of `detect` and `setup --plan`. It installs and
writes nothing by itself: it classifies what the 5-layer stack is missing,
annotates every install step with a confirmation gate, a hash check and a
rollback, and injects the Kranial Soul pointer into a seat Soul safely.

Module: `kranial/guided_setup.py` (stdlib only, no third-party
dependencies). Origin: `T-KRANIAL-GUIDED-SETUP` (2026-12-28, job folder
`D:/Agents/Shared/jobs/2026-12-28/T-KRANIAL-GUIDED-SETUP/`), promoted by
`T-KRANIAL-GUIDED-PROMOTE`. The module file was verbatim from that ticket; it was sanitized by
T-KRANIAL-IDENTITY-REMOVE (public identity/email removed) — do not edit it
by hand; change it through a ticket.

## Three jobs

1. **`classify_gaps(detect, plan=None)`** — hardware + 5-layer stack gaps
   from `detect --json` (layers: harness / runtime / endpoint / engine /
   model). Pure: no I/O, no inference beyond the probes. A runtime binary
   never implies an engine, and `detect` never probes the harness — only
   `stack capture --harness <name>` sets it.
2. **`gated_install_plan(plan)`** — annotates each `setup --plan` step with
   a confirmation gate, a hash check (sha256/digest pin recorded at install
   time, never fabricated — an unpinned download reads `pin pending`), and
   a rollback using a pre-step hash snapshot (`snapshot_hashes` /
   `verify_snapshot`).
3. **`inject_soul_block(soul_path, ...)`** — marker-delimited
   (`<!-- kranial-seat-block:v1 -->`), idempotent, backup-first Soul
   injection per `T-KRANIAL-SOUL-SETUP`, verified after write and restored
   on failure. The injected block is the two pinned lines:

   > Kranial: on every ticket, claim your lease first, checkpoint state
   > before any long step or context compaction, record evidence with hash,
   > and stop at the named gate — a claim or checkpoint without its hash is
   > not done.
   > Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo
   > (kranial-dev/kranial, main) before your first claim — lifecycle
   > commands, checkpoint minimum, evidence/gate/close, contention, resume
   > drill. If the guide is missing, STOP and report; do not improvise the
   > lifecycle.

## Usage

```sh
# Self-test (gap matrix, hash-rollback round-trip, Soul injection smoke
# on a scratch Soul only; checks a configured git identity in --repo)
python -m kranial.guided_setup --self-test [--repo <repo>]

# Report from existing artifacts (writes nothing except --out)
python -m kranial.guided_setup --detect detect.json --plan plan.json [--out REPORT.md]
```

The report (as rendered by `render_report`) lists identity, the gaps with
`gated_by` / `hash_check`, and the gated installs with hash and rollback.
Example gap codes: `ENGINE_MODEL_NO_HARNESS` (high — engine and model
present, harness unknown; confirm it, never infer it), `HARNESS_MISSING`,
`HARNESS_NO_ENGINE` / `HARNESS_NO_ENGINE_CLOUD_API`, `RUNTIME_ONLY`,
`ENGINE_NO_MODEL`, `DB_MISSING`, `NO_GPU`, `PREREQ_*` (unprobed
prerequisites — verify manually, gated).

## Discipline

- **Plan/detect on scratch only.** Run `detect` / `setup --plan` against a
  scratch home/DB for a smoke check; never migrate the live DB for a
  smoke check. `setup` (without `--plan`/`--dry-run`) is the only step
  that writes config + migrates.
- **Confirm before each gated step.** Download, venv, doctor and model
  pull each wait for their own confirmation; the hash is recorded at
  download and verified before extraction — do not hardcode a pin that
  was not recorded.
- **Soul injection smoke on scratch Souls only.** Live Souls change only
  through the gated, backup-first injection above, verified after write.
- **Identity.** Commits use the git identity configured locally for the
  repo (`user.name` / `user.email`) — any configured identity passes, none
  is pinned in this repo, no trailer (T-KRANIAL-IDENTITY-REMOVE /
  T-KRANIAL-IDENTITY-SWEEP).

## Tests

```sh
python -m pytest tests -q          # includes tests/test_guided_setup.py
python -m kranial.guided_setup --self-test
```

`T-KRANIAL-GUIDED-SETUP` acceptance (2026-12-28): self-test PASS; kranial
suite 87 passed at that time. Re-run both after any change; the suite
count above is a point-in-time record, not a guarantee.
