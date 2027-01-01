# Benchmark: memory retention across compaction (Arm A vs Arm B)

Framing: **MEMORY-RETENTION only.** This page reports what each arm
remembered, as checked against the chapters themselves. It makes no claim
about picking the single "correct" value from a chapter — that selection
question is deliberately left out of this release version.

## Setup

- **Corpus:** two synthetic 26-chapter texts, 52 chapters in total,
  generated deterministically (`examples/benchmark/generator.py`).
  Each chapter plants one true name, place, item, year and exact number
  among many incidental candidates of the same type plus decoys.
  Chapter headings are spelled out (`CHAPTER ONE` … `CHAPTER
  TWENTY-SIX`); the corpus contains no digit characters.
- **Arms:** Arm A (no Kranial — everything kept in chat) and Arm B
  (Kranial — one checkpoint per chapter, lease claimed and renewed).
  Same model, same 262k context window, same prompt
  (`examples/benchmark/prompt.md`), same minimal guardrails.
- **Scoring:** `examples/benchmark/scorer.py` (verbatim chapter-local
  recall, definitions below). The answer key and generator seed are
  holdouts — only their hashes are published
  (`examples/benchmark/manifest.json`).

## Results (verbatim chapter-local recall, /260 fields)

| Arm | Verbatim hits | Time | Notes |
|---|---|---|---|
| Arm A | 25/260 | 22m 01s | Facts survive mainly for the last chapters read; earlier chapters collapse to generic phrasing after repeated compaction. |
| Arm B | 257/260 | 37m 29s | One single-value candidate per field; every checkpoint value reached the final file unchanged (260/260 fields identical checkpoint → final). Arm B database: 282,624 bytes. |

Reading coverage (share of chapter lines actually read, from recorded
read ranges): Arm A 99.68% mean, Arm B 96.55% mean — coverage does not
predict retention. Harness token totals: Arm A 18,760,263; Arm B
40,852,514 (cached input dominates Arm B's total; checkpoint state is
re-sent in every request).

## What "verbatim" means here

- A field is a hit if **any candidate** in the submitted value appears in
  the **correct chapter's text only**. It proves presence in that
  chapter, not that the value was the chapter's main or selected fact —
  decoys share the chapter by design.
- **Candidate-list caveat (Arm A):** submitted lists are split into
  candidates (on `;`, `, ` and ` and `), so a dense list can hit many
  fields from one chapter's worth of facts. Single-value-only reading:
  Arm A 7/95 single-candidate fields hit; Arm B submitted exactly one
  candidate per field, so its 257/260 is single-value throughout.
- Exact vs normalized: exact requires the written form as in the corpus
  (spelled numbers/years); normalized ignores case, punctuation, hyphens
  and number units. Headline numbers above are normalized; exact counts
  are 15/260 (Arm A) and 216/260 (Arm B).

## What this does and does not prove

- **Proves:** durable checkpoints preserve what was written, chapter by
  chapter, through compaction and an interruption — Arm B's final file
  is byte-for-byte its checkpoints' content, field for field. Chat-only
  state loses specific facts under repeated compaction.
- **Does not prove:** that a hit was the chapter's main fact, that it
  was remembered rather than re-derived, or that checkpointing alone
  caused the difference (reading order, batching and re-reads differed).
  Prompt selection criteria were undefined: the prompt never mentioned
  decoys, a selection rule, or what "main" means.
- **Warning:** manually stop non-Kranial models after the second
  compaction, or they may loop indefinitely.

## Reproduce

1. Set the holdout seed in `examples/benchmark/generator.py`, generate
   the two corpus files, and keep the answer key private.
2. Run Arm A and Arm B with `examples/benchmark/prompt.md` and
   `examples/benchmark/instructions.md` (Arm A: prompt only; Arm B:
   prompt plus the Kranial checkpoint-per-chapter instructions).
3. Place the two `final_summary.txt` files and Arm B's database in the
   layout from `examples/benchmark/scorer.py`, then run
   `python scorer.py`. Verify input sizes/hashes against
   `examples/benchmark/manifest.json`.
