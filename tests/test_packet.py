#!/usr/bin/env python3
"""Prebuilt ticket packets: `kranial packet --ticket T-X [--json]
[--max-chars N]`. Deterministic, bounded, refs-only. Scratch DBs only."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        self.ev1 = Path(self.tmp.name) / "ev1.txt"
        self.ev1.write_bytes(b"packet evidence one")
        self.ev2 = Path(self.tmp.name) / "ev2.txt"
        self.ev2.write_bytes(b"packet evidence two, longer contents")
        res = run_cli("add-ticket", "--ticket", "T-PKT", "--assignee", "alice",
                      "--attempt", "v1", "--status", "OPEN",
                      "--instructions", "Original instructions: do X, then Y.",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def _setup_claimed(self, instructions_limit=None):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-PKT", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = {"stage": "next gated step", "policy": "batch",
                 "policy_reason": "many non-critical micro-steps",
                 "acceptance_check": "pytest -q",
                 "must_remain_unchanged": ["none"],
                 "steps": [{"id": "s1", "status": "done"}]}
        res = run_cli("checkpoint", "--ticket", "T-PKT", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence),
                      "--evidence-file", str(self.ev1),
                      "--evidence-file", str(self.ev2), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return fence

    def _packet(self, *extra):
        res = run_cli("packet", "--ticket", "T-PKT", *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_contents_json(self):
        fence = self._setup_claimed()
        out = json.loads(self._packet("--json").stdout)
        self.assertEqual(out["ticket"], "T-PKT")
        self.assertEqual(out["assignee"], "alice")
        self.assertEqual(out["attempt"], "v1")
        self.assertEqual(out["status"], "OPEN")
        self.assertEqual(out["policy"], "batch")
        self.assertIsNone(out["named_gate"])
        self.assertFalse(out["truncated"])
        self.assertEqual(out["instructions"]["chars"],
                         len("Original instructions: do X, then Y."))
        self.assertEqual(out["instructions"]["sha256"], hashlib.sha256(
            b"Original instructions: do X, then Y.").hexdigest())
        self.assertEqual(out["instructions"]["excerpt"],
                         "Original instructions: do X, then Y.")
        cp = out["latest_checkpoint"]
        self.assertEqual(cp["seq"], 1)
        self.assertEqual(len(cp["sha256"]), 64)
        self.assertTrue(cp["sha256_ok"])
        self.assertEqual(cp["next_step"], "next gated step")
        self.assertEqual(cp["policy"], "batch")
        self.assertEqual(cp["acceptance_check"], "pytest -q")
        self.assertEqual(cp["fence"], fence)
        self.assertEqual(out["lease"]["holder"], "alice")
        self.assertEqual(out["lease"]["fence"], fence)
        self.assertEqual(out["lease"]["fence_status"], "current")
        self.assertEqual(out["lease"]["state"], "held")
        # Evidence refs only: path + tool-computed hash, never contents.
        self.assertEqual(out["evidence_total"], 2)
        self.assertEqual([e["path"] for e in out["evidence"]],
                         [str(self.ev1), str(self.ev2)])
        for entry, path in zip(out["evidence"], (self.ev1, self.ev2)):
            self.assertEqual(entry["sha256"],
                             hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(entry["bytes"], path.stat().st_size)
            self.assertNotIn("packet evidence", json.dumps(entry))
        self.assertIn("checkpoint", out["next_commands"][1])
        self.assertIn("--require-lease", out["next_commands"][1])
        self.assertIn(f"--fence {fence}", out["next_commands"][1])
        self.assertIn(str(self.db), out["cli"])

    def test_no_checkpoint_no_lease(self):
        out = json.loads(self._packet("--json").stdout)
        self.assertIsNone(out["latest_checkpoint"])
        self.assertIsNone(out["lease"])
        self.assertEqual(out["policy"], "standard")
        self.assertEqual(out["evidence"], [])
        self.assertIn("--fence <fence from claim>", out["next_commands"][1])

    def test_determinism_same_db_state_same_bytes(self):
        self._setup_claimed()
        first = self._packet("--json").stdout
        second = self._packet("--json").stdout
        self.assertEqual(first, second)
        self.assertEqual(self._packet().stdout, self._packet().stdout)

    def test_bounded_size_and_truncation_flag(self):
        # Long instructions + evidence: a small budget must cut, flag it,
        # and stay within the budget while keeping hashes exact.
        long_text = "L" * 5000
        run_cli("add-ticket", "--ticket", "T-PKT", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN",
                "--instructions", long_text, db=self.db)
        self._setup_claimed()
        res = self._packet("--json", "--max-chars", "1500")
        self.assertLessEqual(len(res.stdout), 1500)
        out = json.loads(res.stdout)
        self.assertTrue(out["truncated"])
        self.assertTrue(out["instructions"]["truncated"])
        self.assertEqual(out["instructions"]["sha256"],
                         hashlib.sha256(long_text.encode()).hexdigest())
        self.assertEqual(out["instructions"]["chars"], 5000)
        self.assertLess(len(out["instructions"]["excerpt"]), 5000)
        text = self._packet("--max-chars", "600").stdout
        self.assertLessEqual(len(text), 600)
        self.assertIn("truncated", text)

    def test_unknown_ticket_clean_error(self):
        res = run_cli("packet", "--ticket", "T-NOPE", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unknown ticket 'T-NOPE'", res.stderr)
        self.assertIn("add-ticket first", res.stderr)

    def test_max_chars_too_small_clean_error(self):
        res = run_cli("packet", "--ticket", "T-PKT", "--max-chars", "10",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--max-chars", res.stderr)

    def test_gate_and_named_gate(self):
        fence = self._setup_claimed()
        res = run_cli("gate", "--ticket", "T-PKT", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(self._packet("--json").stdout)
        self.assertEqual(len(out["gates"]), 1)
        self.assertEqual(out["gates"][0]["gate"], "REVIEWER")
        self.assertEqual(out["gates"][0]["outcome"], "APPROVED")
        self.assertEqual(out["named_gate"], "REVIEWER")

    def test_build_packet_unit_no_dump(self):
        self._setup_claimed()
        with k.db_conn(self.db) as conn:
            pkt = k.build_packet(conn, "T-PKT", max_chars=8000,
                                 db_path=self.db)
        # Latest checkpoint only; evidence refs only; no full history.
        self.assertEqual(pkt["latest_checkpoint"]["seq"], 1)
        self.assertNotIn("state_json", json.dumps(pkt))
        # Bounded state body is present (not truncated at this size).
        state = pkt["latest_checkpoint"]["state"]
        self.assertFalse(pkt["latest_checkpoint"]["state_truncated"])
        self.assertEqual(state["stage"], "next gated step")
        self.assertEqual(state["policy"], "batch")
        self.assertLessEqual(len(json.dumps(state)), 4000)

    def _claim(self):
        return claim_fence(run_cli(
            "claim", "--ticket", "T-PKT", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))

    def _checkpoint(self, fence, state):
        res = run_cli("checkpoint", "--ticket", "T-PKT", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def test_next_step_real_field_wins_over_stage(self):
        fence = self._claim()
        self._checkpoint(fence, {"stage": "legacy stage",
                                 "next_step": "real next step",
                                 "must_remain_unchanged": ["none"]})
        cp = json.loads(self._packet("--json").stdout)["latest_checkpoint"]
        self.assertEqual(cp["next_step"], "real next step")
        self.assertEqual(cp["state"]["next_step"], "real next step")

    def test_checkpoint_requires_next_step_or_stage(self):
        fence = self._claim()
        res = run_cli("checkpoint", "--ticket", "T-PKT", "--holder", "alice",
                      "--state-json", json.dumps({"must_remain_unchanged": ["none"]}),
                      "--require-lease", "--fence", str(fence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("next_step", res.stderr + res.stdout)
        out = json.loads(self._packet("--json").stdout)
        self.assertIsNone(out["latest_checkpoint"])

    def test_packet_compaction_resume_parent_from_packet_alone(self):
        fence = self._claim()
        self._checkpoint(fence, {
            "next_step": "dispatch child T-CHILD-1",
            "child_ticket_ids": ["T-CHILD-1", "T-CHILD-2"],
            "ticket_kind": "parent", "must_remain_unchanged": ["none"]})
        # Packet alone (no resume / ticket checkpoints call):
        cp = json.loads(self._packet("--json").stdout)["latest_checkpoint"]
        self.assertEqual(cp["next_step"], "dispatch child T-CHILD-1")
        self.assertEqual(cp["state"]["child_ticket_ids"],
                         ["T-CHILD-1", "T-CHILD-2"])

    def test_packet_oversized_state_bounded_and_truncated(self):
        fence = self._claim()
        self._checkpoint(fence, {"next_step": "next", "blob": "x" * 9000,
                                 "must_remain_unchanged": ["none"]})
        res = self._packet("--json", "--max-chars", "3000")
        self.assertLessEqual(len(res.stdout), 3000)
        cp = json.loads(res.stdout)["latest_checkpoint"]
        self.assertTrue(cp["state_truncated"])
        self.assertEqual(cp["next_step"], "next")
        self.assertLessEqual(len(json.dumps(cp["state"])), 4000)


if __name__ == "__main__":
    unittest.main()
