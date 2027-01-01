#!/usr/bin/env python3
"""T-KRANIAL-A17 bug fixes: holder self-gate, verify pending, close
gate-outcome guard, close state carry-forward, canonical-UTC storage
with configured timezone, light-policy evidence exception. Scratch DBs."""
import json
import os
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


def run_cli(*argv, db, env=None):
    e = dict(os.environ)
    e.pop("KRANIAL_TIMEZONE", None)
    if env:
        e.update(env)
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT), env=e)


def claim_fence(res):
    assert res.returncode == 0, (res.stdout, res.stderr)
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


def rows(db, sql, params=()):
    conn = sqlite3.connect(str(db)); conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


class A17Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-A17", "--assignee", "alice", db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self, holder="alice", **kw):
        args = ["claim", "--ticket", "T-A17", "--holder", holder, "--ttl-seconds", "3600"]
        for key, val in kw.items():
            args += [f"--{key.replace('_', '-')}", str(val)]
        return claim_fence(run_cli(*args, db=self.db))

    def _checkpoint(self, fence, state, *extra):
        args = ["checkpoint", "--ticket", "T-A17", "--holder", "alice",
                "--state-json", json.dumps(state), "--require-lease",
                "--fence", str(fence), *extra]
        return run_cli(*args, db=self.db)

    # --- Item 1: holder self-gate -------------------------------------
    def test_item1_holder_human_approved_own_name_rejected(self):
        f = self._claim()
        res = run_cli("gate", "--ticket", "T-A17", "--gate", "HUMAN",
                      "--inspector", "alice", "--outcome", "APPROVED",
                      "--fence", str(f), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(rows(self.db, "SELECT * FROM ticket_gate"), [])

    def test_item1_holder_human_approved_default_inspector_rejected(self):
        f = self._claim()
        res = run_cli("gate", "--ticket", "T-A17", "--gate", "HUMAN",
                      "--outcome", "APPROVED", "--fence", str(f), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("explicit --inspector", res.stderr)
        self.assertEqual(rows(self.db, "SELECT * FROM ticket_gate"), [])

    def test_item1_holder_human_approved_other_explicit_passes(self):
        f = self._claim()
        run_cli("agent", "add", "--seat-id", "albert",
                "--display-name", "Albert", db=self.db)
        ev = self.dir / "albert-ev.txt"
        ev.write_text("evidence", encoding="utf-8")
        self.assertEqual(run_cli("evidence", "add", "--ticket", "T-A17",
                                 "--path", str(ev), "--kind", "report",
                                 "--fence", str(f), db=self.db).returncode, 0)
        res = run_cli("gate", "--ticket", "T-A17", "--gate", "HUMAN",
                      "--inspector", "Albert", "--outcome", "APPROVED",
                      "--fence", str(f), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_item1_lead_self_approved_rejected_and_rejected_outcome_ok(self):
        f = self._claim()
        self.assertNotEqual(run_cli(
            "gate", "--ticket", "T-A17", "--gate", "LEAD", "--inspector", "alice",
            "--outcome", "APPROVED", "--fence", str(f), db=self.db).returncode, 0)
        # APPROVED-only scope: self-REJECTED is harmless and passes.
        self.assertEqual(run_cli(
            "gate", "--ticket", "T-A17", "--gate", "HUMAN", "--inspector", "alice",
            "--outcome", "REJECTED", "--fence", str(f), db=self.db).returncode, 0)

    def test_item1_no_lease_human_approved_still_passes(self):
        res = run_cli("gate", "--ticket", "T-A17", "--gate", "HUMAN",
                      "--outcome", "APPROVED", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    # --- Items 3+4: close gate outcome + state carry-forward ----------
    def _gated(self, outcome):
        f = self._claim()
        state = {"stage": "done", "next_step": "done", "must_remain_unchanged": ["none"],
                 "acceptance_check": "echo ok", "policy": "standard",
                 "policy_reason": "precise", "inputs": ["in.txt"],
                 "outputs_so_far": [{"path": "out.txt", "status": "done"}],
                 "lease_expires_at": "2099-01-01T00:00:00+00:00", "fence": "1"}
        self.assertEqual(self._checkpoint(f, state).returncode, 0)
        self.assertEqual(run_cli(
            "gate", "--ticket", "T-A17", "--gate", "REVIEWER",
            "--inspector", "reviewer", "--outcome", outcome,
            "--fence", str(f), db=self.db).returncode, 0)
        return f

    def test_item3_rejected_close_pass_refused_no_write(self):
        f = self._gated("REJECTED")
        before = len(rows(self.db, "SELECT * FROM checkpoint"))
        res = run_cli("close", "--ticket", "T-A17", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(f), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(len(rows(self.db, "SELECT * FROM checkpoint")), before)
        self.assertEqual(rows(self.db, "SELECT status FROM ticket")[0]["status"], "OPEN")
        # FAIL after REJECTED passes.
        self.assertEqual(run_cli(
            "close", "--ticket", "T-A17", "--holder", "alice",
            "--outcome", "FAIL", "--fence", str(f), db=self.db).returncode, 0)

    def test_item3_blocked_close_pass_refused_and_override(self):
        f = self._gated("BLOCKED")
        self.assertNotEqual(run_cli(
            "close", "--ticket", "T-A17", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(f), db=self.db).returncode, 0)
        # Bare --override without verbatim refused.
        self.assertNotEqual(run_cli(
            "close", "--ticket", "T-A17", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(f), "--override",
            db=self.db).returncode, 0)
        res = run_cli("close", "--ticket", "T-A17", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(f), "--override",
                      "--override-verbatim", "accepted despite BLOCKED",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        state = json.loads(rows(self.db, "SELECT state_json FROM checkpoint "
                                         "ORDER BY seq DESC LIMIT 1")[0]["state_json"])
        self.assertEqual(state["override_verbatim"], "accepted despite BLOCKED")

    def test_item3_rejected_then_approved_close_pass(self):
        f = self._gated("REJECTED")
        self.assertEqual(run_cli(
            "gate", "--ticket", "T-A17", "--gate", "REVIEWER",
            "--inspector", "reviewer", "--outcome", "APPROVED",
            "--fence", str(f), db=self.db).returncode, 0)
        self.assertEqual(run_cli(
            "close", "--ticket", "T-A17", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(f), db=self.db).returncode, 0)

    def test_item4_close_carries_acceptance_and_strips_stale_lease(self):
        f = self._gated("APPROVED")
        self.assertEqual(run_cli(
            "close", "--ticket", "T-A17", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(f), db=self.db).returncode, 0)
        state = json.loads(rows(self.db, "SELECT state_json FROM checkpoint "
                                         "ORDER BY seq DESC LIMIT 1")[0]["state_json"])
        self.assertEqual(state["stage"], "done")
        self.assertEqual(state["acceptance_check"], "echo ok")
        self.assertEqual(state["policy"], "standard")
        self.assertEqual(state["inputs"], ["in.txt"])
        self.assertNotIn("lease_expires_at", state)
        self.assertNotIn("fence", state)
        out = json.loads(run_cli("verify", "--ticket", "T-A17", "--json",
                                 db=self.db).stdout)
        acc = [c for c in out["checks"] if c["name"] == "acceptance"][0]
        self.assertEqual(acc["status"], "pass")

    def test_item4_close_with_state_file_also_carries(self):
        f = self._gated("APPROVED")
        sf = self.dir / "close-state.json"
        sf.write_text(json.dumps({"stage": "work", "summary": "caller"}))
        res = run_cli("close", "--ticket", "T-A17", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(f),
                      "--state-file", str(sf), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        state = json.loads(rows(self.db, "SELECT state_json FROM checkpoint "
                                         "ORDER BY seq DESC LIMIT 1")[0]["state_json"])
        self.assertEqual(state["acceptance_check"], "echo ok")
        self.assertEqual(state["summary"], "caller")
        self.assertEqual(state["stage"], "done")

    def test_item4_close_after_corrupt_prior_state_succeeds(self):
        f = self._claim()
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO checkpoint (ticket_id, holder, seq, state_json,"
                     " state_sha256, created_at, fence) VALUES"
                     " ('T-A17', 'alice', 1, 'not json', '" + 'x' * 64 + "',"
                     " '2026-01-01T00:00:00+00:00', 1)")
        conn.execute("INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome, at)"
                     " VALUES ('T-A17', 'REVIEWER', 'reviewer', 'APPROVED',"
                     " '2026-01-01T00:00:00+00:00')")
        conn.execute("INSERT INTO checkpoint (ticket_id, holder, seq, state_json,"
                     " state_sha256, created_at, fence) VALUES"
                     " ('T-A17', 'alice', 2, '{\"stage\": \"done\"}', '" + 'x' * 64 + "',"
                     " '2026-01-01T00:00:00+00:00', 1)")
        conn.commit(); conn.close()
        res = run_cli("close", "--ticket", "T-A17", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(f), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    # --- Item 6: canonical UTC + configured timezone ------------------
    def test_item6_storage_is_utc_and_configured_offset_accepted(self):
        f = self._claim(at="2026-12-26T12:00:00+08:00")
        lease = rows(self.db, "SELECT * FROM lease")[0]
        self.assertEqual(lease["acquired_at"], "2026-12-26T04:00:00+00:00")
        self.assertEqual(lease["expires_at"], "2026-12-26T05:00:00+00:00")
        self.assertEqual(f, 1)

    def test_item6_disagreeing_offset_rejected_named_tz(self):
        res = run_cli("claim", "--ticket", "T-A17", "--holder", "alice",
                      "--ttl-seconds", "3600", "--at", "2026-12-26T12:00:00+00:00",
                      db=self.db, env={"KRANIAL_TIMEZONE": "+08:00"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("+08:00", res.stderr)
        self.assertEqual(rows(self.db, "SELECT * FROM lease"), [])
        # Configured-offset value accepted under the same config.
        res = run_cli("claim", "--ticket", "T-A17", "--holder", "alice",
                      "--ttl-seconds", "3600", "--at", "2026-12-26T12:00:00+08:00",
                      db=self.db, env={"KRANIAL_TIMEZONE": "+08:00"})
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_item6_utc_config_renders_differently_but_stores_utc(self):
        env = {"KRANIAL_TIMEZONE": "UTC"}
        f = claim_fence(run_cli("claim", "--ticket", "T-A17", "--holder", "alice",
                                "--ttl-seconds", "3600",
                                "--at", "2026-12-26T04:00:00+00:00",
                                db=self.db, env=env))
        self.assertEqual(rows(self.db, "SELECT * FROM lease")[0]["acquired_at"],
                         "2026-12-26T04:00:00+00:00")
        # sweep --now in UTC accepted; the lease expires after +1h.
        res = run_cli("sweep", "--json", "--release-expired",
                      "--now", "2026-12-26T06:00:00+00:00", db=self.db, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("T-A17", res.stdout)

    def test_item6_legacy_plus08_lease_expires_correctly(self):
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO lease (ticket_id, holder, acquired_at,"
                     " heartbeat_at, expires_at, fence) VALUES"
                     " ('T-A17', 'alice', '2026-12-26T00:00:00+08:00',"
                     " '2026-12-26T00:00:00+08:00', '2026-12-26T01:00:00+08:00', 1)")
        conn.execute("UPDATE ticket SET fence_high_water = 1 WHERE id = 'T-A17'")
        conn.commit(); conn.close()
        out = json.loads(run_cli("verify", "--ticket", "T-A17", "--json",
                                 db=self.db).stdout)
        lf = [c for c in out["checks"] if c["name"] == "lease_fence"][0]
        self.assertEqual(lf["status"], "fail")  # long expired, offset parsed
        self.assertIn("expired", lf["detail"])

    def test_item6_naive_at_assumed_configured_tz(self):
        res = run_cli("claim", "--ticket", "T-A17", "--holder", "alice",
                      "--ttl-seconds", "3600", "--at", "2026-12-26T12:00:00",
                      db=self.db, env={"KRANIAL_TIMEZONE": "+08:00"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(rows(self.db, "SELECT * FROM lease")[0]["acquired_at"],
                         "2026-12-26T04:00:00+00:00")

    def test_item6_default_config_records_timezone(self):
        cfg = k.default_config(self.dir / "home", self.db)
        self.assertTrue(cfg.get("timezone"))

    def test_item6_created_date_uses_configured_tz_not_utc_slice(self):
        # 2026-12-31T16:30Z is 2027-01-01 00:30 in +08:00.
        from datetime import datetime, timedelta, timezone
        from kranial.timeutil import fmt_in, tzinfo_for
        dt = datetime(2026, 12, 31, 16, 30, tzinfo=timezone.utc)
        self.assertEqual(fmt_in(dt, tzinfo_for("+08:00"))[:10], "2027-01-01")
        self.assertEqual(fmt_in(dt, tzinfo_for("UTC"))[:10], "2026-12-31")

    # --- Item 7: light-policy evidence exception ----------------------
    def _verify(self):
        return run_cli("verify", "--ticket", "T-A17", "--json", db=self.db)

    def test_item7_light_zero_evidence_passes_explicitly(self):
        f = self._claim()
        state = {"stage": "next gated step", "policy": "light",
                 "milestone": True, "policy_reason": "trivial",
                 "must_remain_unchanged": ["none"],
                 "acceptance_check": "echo ok"}
        self.assertEqual(self._checkpoint(f, state, "--policy", "light").returncode, 0)
        out = json.loads(self._verify().stdout)
        ev = [c for c in out["checks"] if c["name"] == "evidence"][0]
        self.assertEqual(ev["status"], "pass")
        self.assertIn("evidence optional under light policy", ev.get("detail", ""))

    def test_item7_standard_and_batch_zero_evidence_fail(self):
        for policy in ("standard", "batch"):
            db = self.dir / f"{policy}.sqlite"
            k.migrate(db)
            run_cli("add-ticket", "--ticket", "T-A17", "--assignee", "alice", db=db)
            f = claim_fence(run_cli("claim", "--ticket", "T-A17", "--holder", "alice",
                                    "--ttl-seconds", "3600", db=db))
            state = {"stage": "next gated step", "policy": policy,
                     "policy_reason": "test", "must_remain_unchanged": ["none"],
                     "acceptance_check": "echo ok"}
            if policy == "batch":
                state["steps"] = [{"id": "micro-1", "status": "done"}]
            self.assertEqual(run_cli(
                "checkpoint", "--ticket", "T-A17", "--holder", "alice",
                "--state-json", json.dumps(state), "--require-lease",
                "--fence", str(f), "--policy", policy, db=db).returncode, 0)
            out = json.loads(run_cli("verify", "--ticket", "T-A17", "--json",
                                     db=db).stdout)
            ev = [c for c in out["checks"] if c["name"] == "evidence"][0]
            self.assertEqual(ev["status"], "fail", policy)


if __name__ == "__main__":
    unittest.main()
