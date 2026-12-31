#!/usr/bin/env python3
"""Worker-chosen checkpoint policy (light/batch/standard) + batch steps.

No schema change: policy lives in checkpoint state / --policy, batch
steps merge into the hashed state under `steps`. Scratch DBs only."""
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


class PolicyUnitTests(unittest.TestCase):
    def test_policy_levels_and_invalid(self):
        for level in ("light", "batch", "standard"):
            self.assertEqual(k.validate_policy(level), level)
        self.assertEqual(k.normalize_policy(" BATCH "), "batch")  # stripped
        self.assertEqual(k.normalize_policy("light "), "light")  # stripped
        for bad in ("turbo", "strict", "", None, 1):
            with self.assertRaises(ValueError):
                k.validate_policy(bad)

    def test_batch_steps_validation(self):
        ok = k.validate_batch_steps([
            {"id": "s1", "status": "done"},
            {"id": "s2", "status": "done", "detail": "x"}])
        self.assertEqual([s["id"] for s in ok], ["s1", "s2"])
        for bad in ([], [{"id": "s1", "status": "in-progress"}],
                    [{"id": "s1", "status": "done"},
                     {"id": "s1", "status": "done"}],
                    [{"status": "done"}], ["s1"], "nope"):
            with self.assertRaises(ValueError):
                k.validate_batch_steps(bad)


class PolicyBatchCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-PB1", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        claim_fence(run_cli("claim", "--ticket", "T-PB1", "--holder", "alice",
                            "--ttl-seconds", "3600", db=self.db))

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self, table):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE ticket_id = 'T-PB1'")]

    def _checkpoint(self, state, *extra):
        return run_cli("checkpoint", "--ticket", "T-PB1", "--holder", "alice",
                       "--state-json", json.dumps(state),
                       "--require-lease", "--fence", "1", *extra, db=self.db)

    def test_invalid_policy_clean_error_no_row(self):
        res = self._checkpoint({"stage": "next", "policy": "turbo"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("invalid policy 'turbo'", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])

    def test_standard_default_unchanged(self):
        res = self._checkpoint({"stage": "next"}, "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["policy"], "standard")
        self.assertEqual(out["batch_steps"], 0)

    def test_batch_atomic_one_checkpoint_and_resume_next_step(self):
        ev = Path(self.tmp.name) / "ev.txt"
        ev.write_bytes(b"batch proof")
        res = self._checkpoint(
            {"stage": "verify batch", "policy": "standard"},
            "--batch-steps-json",
            json.dumps([{"id": "s1", "status": "done"},
                        {"id": "s2", "status": "done"}]),
            "--evidence-file", str(ev), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["batch_steps"], 2)
        rows = self._rows("checkpoint")
        self.assertEqual(len(rows), 1)  # one atomic checkpoint, not two
        state = json.loads(rows[0]["state_json"])
        self.assertEqual([s["id"] for s in state["steps"]], ["s1", "s2"])
        self.assertEqual(len(self._rows("evidence")), 1)
        resume = run_cli("resume", "--ticket", "T-PB1", db=self.db)
        self.assertEqual(json.loads(resume.stdout)["preamble"]["next_step"],
                         "verify batch")

    def test_batch_mid_step_rejected_no_partial_write(self):
        res = self._checkpoint(
            {"stage": "next"},
            "--batch-steps-json",
            json.dumps([{"id": "s1", "status": "in-progress"}]))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("never mid-step", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])

    def test_batch_requires_steps_no_forced_evidence(self):
        res = self._checkpoint({"stage": "next", "policy": "batch"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("policy 'batch' requires completed steps", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])
        # Batch with completed steps and no evidence file: accepted.
        res = self._checkpoint(
            {"stage": "next", "policy": "batch",
             "policy_reason": "many non-critical micro-steps"},
            "--batch-steps-json",
            json.dumps([{"id": "s1", "status": "done"}]), "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["policy"], "batch")
        self.assertEqual(out["policy_reason"],
                         "many non-critical micro-steps")
        self.assertEqual(out["batch_steps"], 1)
        rows = self._rows("checkpoint")
        self.assertEqual(len(rows), 1)
        state = json.loads(rows[0]["state_json"])
        self.assertEqual(state["policy"], "batch")
        self.assertEqual(state["policy_reason"],
                         "many non-critical micro-steps")
        self.assertEqual([s["id"] for s in state["steps"]], ["s1"])
        self.assertEqual(self._rows("evidence"), [])

    def test_strict_rejected_state_and_cli_no_row(self):
        res = self._checkpoint({"stage": "next", "policy": "strict"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("invalid policy 'strict'", res.stderr)
        self.assertIn("light, batch, standard", res.stderr)
        res = self._checkpoint({"stage": "next"}, "--policy", "strict")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("invalid choice: 'strict'", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])

    def test_standard_no_evidence_forced_reason_recorded(self):
        # Standard: each completed step, but --evidence-file only when a
        # step produced an artifact worth proving (none here).
        res = self._checkpoint(
            {"stage": "next", "policy": "standard",
             "policy_reason": "risky, handoff-likely"}, "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["policy"], "standard")
        self.assertEqual(out["policy_reason"], "risky, handoff-likely")
        self.assertEqual(self._rows("evidence"), [])
        self.assertEqual(
            json.loads(self._rows("checkpoint")[0]["state_json"])
            ["policy_reason"], "risky, handoff-likely")

    def test_blank_policy_reason_rejected_no_row(self):
        res = self._checkpoint(
            {"stage": "next", "policy": "standard", "policy_reason": "  "})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("policy_reason", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])

    def test_light_requires_milestone_or_done(self):
        res = self._checkpoint({"stage": "next", "policy": "light"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("end/milestones", res.stderr)
        res = self._checkpoint(
            {"stage": "next", "policy": "light", "milestone": True,
             "policy_reason": "trivial, short"}, "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["policy"], "light")
        self.assertEqual(out["policy_reason"], "trivial, short")
        self.assertEqual(len(self._rows("checkpoint")), 1)



class PolicyFormMatrixTests(unittest.TestCase):
    """T-KRANIAL-BATCH-FIX Option A: every policy value via param, state
    and state-file is recorded as chosen (output + stored state); light
    without a milestone is rejected in every form with no row."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-PB2", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        claim_fence(run_cli("claim", "--ticket", "T-PB2", "--holder", "alice",
                            "--ttl-seconds", "3600", db=self.db))

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM checkpoint WHERE ticket_id = 'T-PB2'")]

    def _base(self, **kw):
        state = {"stage": "next gated step"}
        state.update(kw)
        return state

    def _by_state_json(self, state, *extra):
        return run_cli("checkpoint", "--ticket", "T-PB2", "--holder", "alice",
                       "--state-json", json.dumps(state), "--require-lease",
                       "--fence", "1", *extra, db=self.db)

    def _by_param(self, policy, state, *extra):
        return run_cli("checkpoint", "--ticket", "T-PB2", "--holder", "alice",
                       "--state-json", json.dumps(state), "--require-lease",
                       "--fence", "1", "--policy", policy, *extra, db=self.db)

    def _by_state_file(self, state, *extra):
        f = Path(self.tmp.name) / "state.json"
        f.write_text(json.dumps(state))
        return run_cli("checkpoint", "--ticket", "T-PB2", "--holder", "alice",
                       "--state-file", str(f), "--require-lease",
                       "--fence", "1", *extra, db=self.db)

    def _assert_recorded(self, res, policy, before=0):
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["policy"], policy)
        rows = self._rows()
        self.assertEqual(len(rows), before + 1)
        self.assertEqual(json.loads(rows[-1]["state_json"])["policy"], policy)

    def test_light_all_forms_recorded_with_milestone(self):
        self._assert_recorded(
            self._by_param("light", self._base(milestone=True), "--json"), "light")
        # state form needs its own ticket state; use a second claim cycle
        # via fresh DB is overkill: second checkpoint is a new row, so
        # verify state form on a fresh setUp-like row count below.
        rows = self._rows()
        self.assertEqual(json.loads(rows[0]["state_json"])["policy"], "light")

    def test_light_state_and_state_file_recorded(self):
        self._assert_recorded(
            self._by_state_json(self._base(policy="light", milestone=True), "--json"),
            "light")
        self._assert_recorded(
            self._by_state_file(self._base(policy="light", milestone=True), "--json"),
            "light", before=1)

    def test_light_without_milestone_rejected_all_forms_no_row(self):
        for res in (self._by_param("light", self._base()),
                    self._by_state_json(self._base(policy="light")),
                    self._by_state_file(self._base(policy="light"))):
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('"milestone": true', res.stderr)
            self.assertIn('"next_step": "done"', res.stderr)
            self.assertIn("never drop --policy", res.stderr)
        self.assertEqual(self._rows(), [])

    def test_batch_all_forms_recorded(self):
        steps = [{"id": "s1", "status": "done"}]
        self._assert_recorded(
            self._by_param("batch", self._base(), "--batch-steps-json",
                           json.dumps(steps), "--json"), "batch")
        self._assert_recorded(
            self._by_state_json(self._base(policy="batch", steps=steps), "--json"),
            "batch", before=1)
        self._assert_recorded(
            self._by_state_file(self._base(policy="batch", steps=steps), "--json"),
            "batch", before=2)

    def test_standard_all_forms_recorded(self):
        self._assert_recorded(
            self._by_param("standard", self._base(), "--json"), "standard")
        self._assert_recorded(
            self._by_state_json(self._base(policy="standard"), "--json"), "standard", before=1)
        self._assert_recorded(
            self._by_state_file(self._base(policy="standard"), "--json"), "standard", before=2)

    def test_param_state_disagreement_errors_no_row(self):
        res = self._by_param("light", self._base(policy="standard", milestone=True))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("disagree", res.stderr)
        res = self._by_param("standard", self._base(policy="batch",
                                                    steps=[{"id": "s1", "status": "done"}]))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("disagree", res.stderr)
        self.assertEqual(self._rows(), [])

    def test_case_insensitive_state_policy_normalized(self):
        self._assert_recorded(
            self._by_state_json(self._base(policy="LIGHT", milestone=True), "--json"),
            "light")
        self._assert_recorded(
            self._by_state_json(self._base(policy=" Batch ",
                                           steps=[{"id": "s1", "status": "done"}]), "--json"),
            "batch", before=1)


if __name__ == "__main__":
    unittest.main()
