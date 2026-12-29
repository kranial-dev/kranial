# Benchmark reproduction kit — memory retention across compaction

Two arms read the same 52 synthetic chapters (two 26-chapter texts) and
write one summary row per chapter. Chad1 keeps everything in chat; Chad2
checkpoints each chapter with Kranial. Scoring is verbatim
chapter-local recall only — see `../../docs/benchmark-compaction.md`.

## Files

- `generator.py` — deterministic corpus generator. The seed is a
  holdout: set `SEED` privately before running. It writes the corpus
  files and `answer-key-holdout.csv` (keep the key private; only its
  hash is published).
- `prompt.md` — the exact prompt, identical for both arms.
- `instructions.md` — per-arm instructions (Chad1: prompt only;
  Chad2: prompt plus Kranial checkpoint-per-chapter procedure).
- `scorer.py` — verbatim re-score. Run from a directory laid out as
  `answer-key-holdout.csv`, `corpus/`, `chad1/`, `chad2/` (see its
  header). Writes `rescore-audit.md` and `rescore.json`.
- `manifest.json` — published sizes and SHA-256 values for the corpus,
  both finals, Chad2's database, and the holdout answer key (hash only).

## Method definitions

- **Verbatim hit:** any candidate in the submitted value appears in the
  correct chapter's text only (normalized headline; exact form also
  reported). A hit proves presence in the chapter, not selection of a
  main fact — decoys share the chapter by design.
- **Candidates:** name/place/item strings are split on `;`, `, ` and
  ` and `; years are 4-digit tokens; numbers are split on `;` / `, `
  with a leading-number parse. Chad1's dense lists therefore hit on
  many candidates (candidate-list caveat); Chad2 submitted a single
  value per field.
- **Prompt fairness:** the prompt never mentioned decoys, a selection
  rule, or a definition of "main". Selection criteria are undefined —
  this test measures retention, not judgement.
- **Warning:** manually stop non-Kranial models after the second
  compaction, or they may loop indefinitely.
