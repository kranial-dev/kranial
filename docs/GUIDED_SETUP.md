# Guided setup

Guided setup sits on top of `detect` and `setup --plan`. It installs and
writes nothing by itself: it classifies what the 5-layer stack is missing,
annotates every install step with a confirmation gate, a hash check and a
rollback, and injects the Kranial Soul pointer into a seat Soul safely.

Module: `kranial/guided_setup.py` (stdlib only, no third-party
dependencies). Origin: `T-KRANIAL-GUIDED-SETUP` (2026-12-28), promoted by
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
   injection, verified after write and restored on failure. The injected
   block is the three pinned lines:

   > Kranial: on every ticket, claim your lease first, then check the
   > ticket packet and original instructions. Preflight feasibility against
   > context and tools; if the ticket cannot fit or tools are missing, stop
   > before work and ask to re-scope or issue better tools. If explicitly
   > resuming, continue from the last checkpoint hash and next step. If
   > fresh, checkpoint after every completed step, record evidence with
   > hash, continue immediately, and stop only at the named gate or
   > deliverable. Retrieve checkpoints in bounded pages; never dump the
   > whole ticket or DB into context.
   > Fresh chat: if the user's whole message is only a short resume intent
   > with no other task content, treat it as dropped-ticket resume only if
   > exactly one open, not live-leased ticket exists for this seat; if
   > multiple, list and ask; if none, ask what to continue; if lease is live
   > elsewhere, warn before reclaiming.
   > Procedure: read KRANIAL_SEAT_GUIDE.md in the kranial repo
   > (kranial-dev/kranial, main) before your first claim — lifecycle
   > commands, checkpoint minimum, evidence/gate/close, contention, resume
   > drill. If the guide is missing, STOP and report; do not improvise the
   > lifecycle.

## Deterministic `#kranial` marker patcher

Newer than the legacy `kranial-seat-block` injection above:
`kranial/marker.py` (stdlib only) manages one deterministic block in a
seat's `Souls.md` or `AGENTS.md`:

```text
<!-- #kranial:start version=1 [role=<standard> template=1 template_hash=<sha256>] hash=<sha256> -->
<injection + fresh-chat trigger + procedure [+ standard role template] + pinned local variables>
<!-- #kranial:end -->
```

Current behaviour is file-driven: `kranial render check|diff|apply`
assembles a seat file from `kranial/hygiene.md`, `kranial/roles/<role>.md`,
a direction file, and per-seat deltas, in the order listed in the project
home's `composition.toml`. The marker patcher below is the managed-block
form of the same idea. A standard block's start line carries
`role=`/`template=`/`template_hash=` (role-file SHA-256) in fixed order.
Seats with an undefined or custom role are skipped untouched
(`skipped-undefined` / `skipped-custom`): custom role/injection is
a veteran extension, preserved byte-for-byte, never overwritten by
the standard rollout.

The hash is SHA-256 of the canonical body only (three pinned lines plus
the pinned local variables in fixed order: `db_path`, `cli_invocation`,
`holder`, `seat_id`, `target_path`). `marker setup` registers a seat
(schema v9 `agent_profile` fields) and reuses registered variables
automatically (explicit flags override); it auto-injects only when
every local variable is present exactly from either source — missing
variables refuse, naming the exact missing list and the setup step,
with no guess and no injection.
`marker patch --seat-id …` updates registered seats only (explicit
`--path` needs `--seat-id` plus `--confirm` or `--dry-run`); only the
managed block's bytes change, outside content is preserved
byte-for-byte, and duplicate/missing-end/malformed blocks refuse with
no write. Current blocks are a no-op. `--dry-run` shows a diff and
writes nothing; real writes are backup-first and verified, restoring
the backup on failure. `marker uninstall` removes exactly the block,
writes a backup and a JSON manifest, and leaves user content, the
registry row and the database (database removal stays a user choice).
See `KRANIAL_SEAT_GUIDE.md` §7 and `tests/test_marker_patcher.py`.

Legacy a10 migration: `marker migrate --seat-id … --path …
--kranial-db … --cli-invocation … --role <standard> --confirm`
replaces only an exact standard legacy segment — the
marker-delimited a10 two-line form (guided_setup `SOUL_BLOCK` at
de8faec..7387572), the plain two-line quickstart paste
(README 27500ff / docs/index.html 9c2958e), or the release-prep
three-line marked form — with the current block, preserving all
outside bytes. A modified segment, no boilerplate, or a
custom/undefined role skips with a diff/reason and no write
(`skipped-modified` / `skipped-no-boilerplate` / `skipped-custom` /
`skipped-undefined`); missing variables refuse, never guess.
Gatekeeper consult mode is read-only text in `kranial/roles/gatekeeper.md`
(no custom overlay): `template_hash` covers the role file's bytes only,
while the body hash covers the full canonical body (role file, pinned
local variables).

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
