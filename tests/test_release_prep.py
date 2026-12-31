#!/usr/bin/env python3
"""Release-prep tests (T-KRANIAL-RELEASE-PREP): original instructions,
resume --reason preamble, bounded checkpoint pages, holder/seq defaults.

Run: python -m unittest discover -s tests (from repo root)
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial.guided_setup import SOUL_BLOCK  # noqa: E402

INJECTION = (
    "Kranial: on every ticket, claim your lease first, then check the ticket "
    "packet and original instructions. Preflight feasibility against context "
    "and tools; if the ticket cannot fit or tools are missing, stop before "
    "work and ask to re-scope or issue better tools. If explicitly resuming, "
    "continue from the last checkpoint hash and next step. If fresh, checkpoint "
    "after every completed step, record evidence with hash, continue "
    "immediately, and stop only at the named gate or deliverable. Retrieve "
    "checkpoints in bounded pages; never dump the whole ticket or DB into "
    "context."
)
TRIGGER = (
    "Fresh chat: if the user's whole message is only a short resume intent "
    "with no other task content, treat it as dropped-ticket resume only if "
    "exactly one open, not live-leased ticket exists for this seat; if "
    "multiple, list and ask; if none, ask what to continue; if lease is live "
    "elsewhere, warn before reclaiming."
)


def run_cli(*argv, db, env=None):
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "kranial", "--db", str(db), *argv],
        capture_output=True, text=True, cwd=str(ROOT), env=full_env)


class ReleasePrepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _add(self, instructions=None):
        argv = ["add-ticket", "--ticket", "T-RP", "--assignee", "alice"]
        if instructions is not None:
            argv += ["--instructions", instructions]
        res = run_cli(*argv, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_migrate_v8_stores_instructions_verbatim_with_hash(self):
        text = "Original: do X, then Y. Verbatim — no edits."
        self._add(text)
        with k.db_conn(self.db) as conn:
            row = conn.execute(
                "SELECT original_instructions, original_instructions_sha256"
                " FROM ticket WHERE id = 'T-RP'").fetchone()
        self.assertEqual(row[0], text)
        self.assertEqual(row[1], hashlib.sha256(text.encode()).hexdigest())
        # Re-registration updates in place, preserving the single row.
        self._add("Revised instructions.")
        with k.db_conn(self.db) as conn:
            rows = conn.execute(
                "SELECT original_instructions FROM ticket WHERE id = 'T-RP'").fetchall()
        self.assertEqual([r[0] for r in rows], ["Revised instructions."])
        # No instructions -> present=false defaults, no invented text.
        run_cli("add-ticket", "--ticket", "T-NO", "--assignee", "alice", db=self.db)
        with k.db_conn(self.db) as conn:
            row = conn.execute(
                "SELECT original_instructions, original_instructions_sha256"
                " FROM ticket WHERE id = 'T-NO'").fetchone()
        self.assertEqual(tuple(row), ("", ""))

    def test_resume_modes_fresh_vs_explicit(self):
        self._add("Keep the original plan.")
        run_cli("claim", "--ticket", "T-RP", "--holder", "alice", db=self.db)
        run_cli("checkpoint", "--ticket", "T-RP", "--holder", "alice",
                "--state-json", '{"stage": "next gated step"}', "--fence", "1",
                db=self.db)
        fresh = json.loads(run_cli("resume", "--ticket", "T-RP",
                                   "--reason", "fresh", db=self.db).stdout)
        self.assertEqual(fresh["preamble"]["reason"], "fresh")
        self.assertFalse(fresh["preamble"]["original_instructions"]["surfaced"])
        self.assertNotIn("state", fresh["checkpoint"])  # nothing resurrected
        self.assertIsNone(fresh["preamble"]["next_step"])
        self.assertEqual(fresh["preamble"]["latest_checkpoint_seq"], 1)
        self.assertIn("held by alice", fresh["preamble"]["lease_state"])
        for reason in ("explicit", "compaction", "dropped-ticket"):
            out = json.loads(run_cli("resume", "--ticket", "T-RP",
                                     "--reason", reason, db=self.db).stdout)
            self.assertTrue(out["preamble"]["original_instructions"]["surfaced"])
            self.assertEqual(
                out["preamble"]["original_instructions"]["excerpt"],
                "Keep the original plan.")
            self.assertEqual(out["preamble"]["next_step"], "next gated step")
            self.assertEqual(out["checkpoint"]["state"]["stage"],
                             "next gated step")
        # Default reason is explicit.
        out = json.loads(run_cli("resume", "--ticket", "T-RP", db=self.db).stdout)
        self.assertEqual(out["reason"], "explicit")

    def test_resume_conflict_stops_with_detail(self):
        self._add("Original v1.")
        run_cli("checkpoint", "--ticket", "T-RP", "--holder", "alice",
                "--state-json", json.dumps(
                    {"stage": "x", "original_instructions_sha256": "0" * 64}),
                db=self.db)
        out = json.loads(run_cli("resume", "--ticket", "T-RP",
                                 "--reason", "compaction", db=self.db).stdout)
        self.assertTrue(out["preamble"]["conflict"])
        self.assertIn("original_instructions_sha256", out["preamble"]["conflict_detail"])
        # Matching hash -> no conflict.
        good = hashlib.sha256(b"Original v1.").hexdigest()
        run_cli("checkpoint", "--ticket", "T-RP", "--holder", "alice",
                "--state-json", json.dumps(
                    {"stage": "x", "original_instructions_sha256": good}),
                db=self.db)
        out = json.loads(run_cli("resume", "--ticket", "T-RP",
                                 "--reason", "compaction", db=self.db).stdout)
        self.assertFalse(out["preamble"]["conflict"])

    def test_large_instructions_bounded_and_paged(self):
        text = "A" * 5000
        self._add(text)
        out = json.loads(run_cli("resume", "--ticket", "T-RP",
                                 "--reason", "explicit", db=self.db).stdout)
        oi = out["preamble"]["original_instructions"]
        self.assertTrue(oi["truncated"])
        self.assertEqual(len(oi["excerpt"]), 2000)
        self.assertEqual(oi["chars"], 5000)
        self.assertEqual(oi["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(oi["next_offset"], 2000)
        page2 = json.loads(run_cli(
            "resume", "--ticket", "T-RP", "--reason", "explicit",
            "--instructions-offset", "2000", "--instructions-limit", "1000",
            db=self.db).stdout)["preamble"]["original_instructions"]
        self.assertEqual(page2["excerpt"], "A" * 1000)
        self.assertEqual(page2["next_offset"], 3000)

    def test_checkpoint_pages_default_bound_and_pagination(self):
        self._add()
        for i in range(5):
            res = run_cli("checkpoint", "--ticket", "T-RP", "--holder", "alice",
                          "--state-json", json.dumps({"n": i, "stage": "next"}), db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
        page = json.loads(run_cli("ticket", "checkpoints", "--ticket", "T-RP",
                                  db=self.db).stdout)
        self.assertEqual(page["total"], 5)
        self.assertEqual(page["limit"], 20)  # default bound, not a DB dump
        self.assertEqual(len(page["checkpoints"]), 5)
        self.assertIsNone(page["next_offset"])
        first = json.loads(run_cli("ticket", "checkpoints", "--ticket", "T-RP",
                                   "--limit", "2", db=self.db).stdout)
        self.assertEqual([c["seq"] for c in first["checkpoints"]], [5, 4])
        self.assertEqual(first["next_offset"], 2)
        second = json.loads(run_cli("ticket", "checkpoints", "--ticket", "T-RP",
                                    "--limit", "2", "--offset", "2",
                                    db=self.db).stdout)
        self.assertEqual([c["seq"] for c in second["checkpoints"]], [3, 2])
        self.assertEqual(second["next_offset"], 4)
        last = json.loads(run_cli("ticket", "checkpoints", "--ticket", "T-RP",
                                  "--limit", "2", "--offset", "4",
                                  db=self.db).stdout)
        self.assertEqual([c["seq"] for c in last["checkpoints"]], [1])
        self.assertIsNone(last["next_offset"])

    def test_holder_and_seq_defaults_and_conflicts(self):
        self._add()
        env = {"KRANIAL_DEFAULT_HOLDER": "seat-alice"}
        res = run_cli("checkpoint", "--ticket", "T-RP",
                      "--state-json", '{"n": 1, "stage": "next"}', db=self.db, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("seq=1", res.stdout)
        res = run_cli("checkpoint", "--ticket", "T-RP",
                      "--state-json", '{"n": 2, "stage": "next"}', db=self.db, env=env)
        self.assertIn("seq=2", res.stdout)  # increments without --seq
        res = run_cli("checkpoint", "--ticket", "T-RP", "--holder", "other",
                      "--state-json", '{"n": 3, "stage": "next"}', "--seq", "9", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)  # explicit override
        dup = run_cli("checkpoint", "--ticket", "T-RP", "--holder", "other",
                      "--state-json", '{"n": 4, "stage": "next"}', "--seq", "9", db=self.db)
        self.assertNotEqual(dup.returncode, 0)
        self.assertIn("seq 9 already exists", dup.stderr + dup.stdout)
        with k.db_conn(self.db) as conn:
            holders = [r[0] for r in conn.execute(
                "SELECT holder FROM checkpoint ORDER BY seq")]
        self.assertEqual(holders, ["seat-alice", "seat-alice", "other"])

    def test_holder_uninferred_is_clear_error(self):
        args = types.SimpleNamespace(holder=None, home=str(Path(self.tmp.name) / "nohome"))
        original = k._default_holder
        k._default_holder = lambda: "unknown"
        try:
            with self.assertRaises(SystemExit) as ctx:
                k._resolve_holder(args)
        finally:
            k._default_holder = original
        self.assertIn("--holder", str(ctx.exception))
        self.assertIn("KRANIAL_DEFAULT_HOLDER", str(ctx.exception))

    def test_generated_instructions_carry_exact_text(self):
        self.assertIn(INJECTION, SOUL_BLOCK)
        self.assertIn(TRIGGER, SOUL_BLOCK)
        self.assertNotIn("checkpoint state before any long step", SOUL_BLOCK)


if __name__ == "__main__":
    unittest.main()
