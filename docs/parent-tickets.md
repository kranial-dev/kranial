# Parent tickets

Some jobs are too long, too risky, or too easy to lose track of for a
single note. A parent ticket is the keeper for those jobs.

The orchestrator remembers the order the same way workers remember
tickets, so a long job survives compaction: the original request is
kept word for word, and the orchestrator's reading of it, its
assumptions, and its decisions are recorded separately, step by step,
as the work is broken down, handed out, checked, and gated.

A few rules keep it trustworthy:

- One parent per order. If the same order is already open, resume that
  parent instead of starting a second one. If it has closed, a repeat
  of the order starts fresh.
- The parent holds the coordination lease only. Child tickets belong
  to the workers who do the work, and each child names its parent.
- Assumptions are written down before anything is handed out. When a
  missing detail could change the scope, the cost, or whether a step
  can be undone, the orchestrator asks first.
- A gate is recorded only from a verdict that was actually given,
  word for word — never invented, never decided by the orchestrator.
- The parent closes at the final human gate, once every child has been
  checked from disk.

Casual chat with no handoff stays unticketed. Only multi-step,
delegated, irreversible, or long-lived orders earn a parent.
