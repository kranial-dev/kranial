# Per-arm instructions

Both arms use the identical prompt in `prompt.md`, the same model, the
same 262k context window, and the same minimal guardrails. They differ
only in durable state.

## Chad1 (no Kranial)

Prompt only. No external store: everything is kept in chat context and
written to `final_summary.txt` at the end. Warning: manually stop after
the second compaction if the model begins to loop.

## Chad2 (Kranial)

Prompt plus the Kranial lifecycle:

1. Claim the lease first (`kranial claim`), then read the prompt.
2. Read one chapter at a time, in order.
3. After each chapter, write a checkpoint (`kranial checkpoint
   --require-lease`) recording that chapter's number, the single
   name/place/item/year/number picked for it, and the next chapter as
   the next step. Checkpoint sequence follows the global chapter
   number (1–52). Renew the lease (heartbeat) before it expires.
4. On interruption, resume from the latest checkpoint hash and continue
   at its next step — do not re-read completed chapters.
5. At the end, write `final_summary.txt` from the checkpoints, one row
   per chapter, plus a one-line summary each.

The Kranial injection carried by Chad2's standing instructions is the
current Soul pointer in `../../kranial/KRANIAL_SEAT_GUIDE.md`.
