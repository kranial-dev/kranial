#!/usr/bin/env python3
"""Deterministic verify: `kranial verify --ticket T-X [--json]
[--run-checks]`. Read-only, terse pass/fail, exit 0/nonzero. Scratch DBs only."""
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db, cwd=None):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=cwd or str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.ev = self.dir / "ev.txt"
        self.ev.write_bytes(b"verify evidence one")
        res = run_cli("add-ticket", "--ticket", "T-VRF", "--assignee", "alice",
                      "--attempt", "v1", "--status", "OPEN", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def _setup(self, acceptance_check="echo ok"):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-VRF", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = {"stage": "next gated step",
                 "must_remain_unchanged": ["none"],
                 "acceptance_check": acceptance_check}
        res = run_cli("checkpoint", "--ticket", "T-VRF", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence),
                      "--evidence-file", str(self.ev), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = run_cli("gate", "--ticket", "T-VRF", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return fence

    def _verify(self, *extra):
        return run_cli("verify", "--ticket", "T-VRF", *extra, db=self.db)

    def _write_script(self, name, body):
        script = self.dir / name
        script.write_text(body, encoding="utf-8")
        return f'"{sys.executable}" "{script}"'

    def _rows(self, sql, params=()):
        conn = sqlite3.connect(str(self.db))
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return rows

    def test_pass_terse_text_and_json_no_mutation(self):
        self._setup()
        before = self._rows("SELECT COUNT(*) FROM checkpoint")
        res = self._verify()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS evidence:1", res.stdout)
        self.assertIn("PASS checkpoint_chain", res.stdout)
        self.assertIn("verify T-VRF: PASS", res.stdout)
        self.assertNotIn("FAIL", res.stdout)
        self.assertEqual(before, self._rows("SELECT COUNT(*) FROM checkpoint"))
        out = json.loads(self._verify("--json").stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["ticket"], "T-VRF")
        for check in out["checks"]:
            self.assertEqual(check["status"], "pass")
            self.assertNotIn("detail", check)

    def test_unknown_ticket_fails(self):
        res = run_cli("verify", "--ticket", "T-NOPE", "--json", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        out = json.loads(res.stdout)
        self.assertFalse(out["ok"])
        self.assertEqual(out["checks"][0]["name"], "ticket")

    def test_hash_mismatch_and_missing_file(self):
        self._setup()
        self.ev.write_bytes(b"tampered contents")
        res = self._verify("--json")
        self.assertNotEqual(res.returncode, 0)
        out = json.loads(res.stdout)
        bad = [c for c in out["checks"] if c["name"] == "evidence:1"][0]
        self.assertEqual(bad["status"], "fail")
        self.assertIn("sha256 mismatch", bad["detail"])
        self.ev.unlink()
        bad = [c for c in json.loads(self._verify("--json").stdout)["checks"]
               if c["name"] == "evidence:1"][0]
        self.assertIn("missing file", bad["detail"])

    def test_no_evidence_and_no_gate_fail(self):
        res = self._verify("--json")
        self.assertNotEqual(res.returncode, 0)
        by_name = {c["name"]: c for c in json.loads(res.stdout)["checks"]}
        self.assertEqual(by_name["evidence"]["status"], "fail")
        # No checkpoint at all: gate is pending (not failed) — overall
        # still fails on evidence/checkpoint_chain.
        self.assertEqual(by_name["gate"]["status"], "pending")
        self.assertEqual(by_name["gate"]["gate_state"], "pending")
        self.assertEqual(by_name["checkpoint_chain"]["status"], "fail")

    def _pre_gate(self, stage="next gated step"):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-VRF", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = {"stage": stage, "must_remain_unchanged": ["none"],
                 "acceptance_check": "echo ok"}
        res = run_cli("checkpoint", "--ticket", "T-VRF", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence),
                      "--evidence-file", str(self.ev), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return fence

    def test_pre_gate_pending_not_ok_exit_1(self):
        # Item 2: no gate row -> gate check pending, but pending does not
        # count toward ok: exit 1, final line PENDING (not PASS).
        self._pre_gate()
        res = self._verify()
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PENDING gate", res.stdout)
        self.assertIn("verify T-VRF: PENDING", res.stdout)
        self.assertNotIn("verify T-VRF: PASS", res.stdout)
        out = json.loads(self._verify("--json").stdout)
        self.assertFalse(out["ok"])
        self.assertEqual(out["gate_state"], "pending")
        gate = [c for c in out["checks"] if c["name"] == "gate"][0]
        self.assertEqual(gate["status"], "pending")
        self.assertEqual(gate["gate_state"], "pending")

    def test_gated_pass_and_fail(self):
        fence = self._pre_gate()
        res = run_cli("gate", "--ticket", "T-VRF", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(self._verify("--json").stdout)
        self.assertTrue(out["ok"])
        gate = [c for c in out["checks"] if c["name"] == "gate"][0]
        self.assertEqual((gate["status"], gate["gate_state"], gate["outcome"]),
                         ("pass", "passed", "APPROVED"))
        # Latest row wins: a later REJECTED flips it to failed.
        res = run_cli("gate", "--ticket", "T-VRF", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "REJECTED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self._verify("--json")
        self.assertNotEqual(res.returncode, 0)
        out = json.loads(res.stdout)
        self.assertFalse(out["ok"])
        gate = [c for c in out["checks"] if c["name"] == "gate"][0]
        self.assertEqual((gate["status"], gate["gate_state"]), ("fail", "failed"))

    def test_blocked_gate_state(self):
        fence = self._pre_gate()
        res = run_cli("gate", "--ticket", "T-VRF", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "BLOCKED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(self._verify("--json").stdout)
        self.assertFalse(out["ok"])
        gate = [c for c in out["checks"] if c["name"] == "gate"][0]
        self.assertEqual((gate["status"], gate["gate_state"]), ("fail", "blocked"))

    def test_done_stage_no_approved_gate_is_failed(self):
        self._pre_gate(stage="done")
        out = json.loads(self._verify("--json").stdout)
        gate = [c for c in out["checks"] if c["name"] == "gate"][0]
        self.assertEqual((gate["status"], gate["gate_state"]), ("fail", "failed"))
        self.assertFalse(out["ok"])

    def test_checkpoint_chain_hash_tamper(self):
        self._setup()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE checkpoint SET state_json = ? WHERE ticket_id = ?",
                     ('{"stage": "forged"}', "T-VRF"))
        conn.commit(); conn.close()
        bad = [c for c in json.loads(self._verify("--json").stdout)["checks"]
               if c["name"] == "checkpoint_chain"][0]
        self.assertEqual(bad["status"], "fail")
        self.assertIn("state_sha256 mismatch", bad["detail"])

    def test_checkpoint_chain_seq_gap(self):
        fence = self._setup()
        state = {"stage": "second step", "must_remain_unchanged": ["none"]}
        res = run_cli("checkpoint", "--ticket", "T-VRF", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        conn = sqlite3.connect(str(self.db))
        conn.execute("DELETE FROM checkpoint WHERE ticket_id = ? AND seq = 1",
                     ("T-VRF",))
        conn.commit(); conn.close()
        bad = [c for c in json.loads(self._verify("--json").stdout)["checks"]
               if c["name"] == "checkpoint_chain"][0]
        self.assertIn("seq gap", bad["detail"])

    def test_lease_expired_and_fence_stale(self):
        self._setup()
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE lease SET expires_at = '2020-01-01T00:00:00+08:00' "
                     "WHERE ticket_id = ?", ("T-VRF",))
        conn.commit(); conn.close()
        bad = [c for c in json.loads(self._verify("--json").stdout)["checks"]
               if c["name"] == "lease_fence"][0]
        self.assertIn("expired", bad["detail"])

        # Restore expiry and stale the checkpoint fence instead.
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE lease SET expires_at = '2999-01-01T00:00:00+08:00' "
                     "WHERE ticket_id = ?", ("T-VRF",))
        conn.execute("UPDATE checkpoint SET fence = 0 WHERE ticket_id = ?",
                     ("T-VRF",))
        conn.commit(); conn.close()
        bad = [c for c in json.loads(self._verify("--json").stdout)["checks"]
               if c["name"] == "lease_fence"][0]
        self.assertIn("!= active fence", bad["detail"])

    def test_acceptance_not_run_by_default(self):
        self._setup(self._write_script("fail.py", "raise SystemExit(3)\n"))
        res = self._verify()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS acceptance", res.stdout)

    def test_acceptance_pass_and_fail_with_run_checks(self):
        self._setup(self._write_script("ok.py", "print('ok')\n"))
        res = self._verify("--run-checks", "--json")
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertEqual([c for c in json.loads(res.stdout)["checks"]
                          if c["name"] == "acceptance"][0]["status"], "pass")

        # Re-record a failing acceptance check as a second checkpoint.
        fence = self._rows("SELECT fence FROM lease WHERE ticket_id = 'T-VRF'")[0][0]
        state = {"stage": "recheck",
                 "acceptance_check": self._write_script(
                     "bad.py", "print('nope')\nraise SystemExit(3)\n"),
                 "must_remain_unchanged": ["none"]}
        res = run_cli("checkpoint", "--ticket", "T-VRF", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self._verify("--run-checks", "--json")
        self.assertNotEqual(res.returncode, 0)
        bad = [c for c in json.loads(res.stdout)["checks"]
               if c["name"] == "acceptance"][0]
        self.assertEqual(bad["status"], "fail")
        self.assertIn("exit=3", bad["detail"])
        self.assertIn("nope", bad["detail"])

    def test_acceptance_timeout(self):
        self._setup(self._write_script(
            "slow.py", "import time; time.sleep(10)\n"))
        res = self._verify("--run-checks", "--timeout", "1", "--json")
        self.assertNotEqual(res.returncode, 0)
        bad = [c for c in json.loads(res.stdout)["checks"]
               if c["name"] == "acceptance"][0]
        self.assertIn("timeout after 1s", bad["detail"])

    def test_acceptance_only_recorded_fields_run(self):
        # A hostile-looking string in a non-acceptance field must not run.
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-VRF", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        marker = self.dir / "pwned.txt"
        state = {"stage": "next gated step",
                 "summary": f'touch "{marker}"',
                 "must_remain_unchanged": ["none"]}
        res = run_cli("checkpoint", "--ticket", "T-VRF", "--holder", "alice",
                      "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence),
                      "--evidence-file", str(self.ev), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = run_cli("gate", "--ticket", "T-VRF", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self._verify("--run-checks", "--json")
        self.assertNotEqual(res.returncode, 0)  # no acceptance recorded
        self.assertFalse(marker.exists())
        self.assertIn("no acceptance check recorded",
                      [c.get("detail", "") for c in json.loads(res.stdout)["checks"]])


if __name__ == "__main__":
    unittest.main()
