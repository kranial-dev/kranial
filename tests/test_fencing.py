#!/usr/bin/env python3
"""Fencing (schema v10), inspector gate, auto-release on close, and
orchestrator marker tests. Scratch DBs only — never the live DB."""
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
from kranial import marker as m  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


class FencingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-F1", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self, holder="alice", ttl=3600, **kw):
        return run_cli("claim", "--ticket", "T-F1", "--holder", holder,
                       "--ttl-seconds", str(ttl), db=self.db, **kw)

    def _rows(self, table, ticket="T-F1"):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE ticket_id = ?", (ticket,))]

    def test_migrate_v10_columns_and_backcompat_defaults(self):
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            self.assertIn("fence_high_water",
                          [r[1] for r in conn.execute("PRAGMA table_info(ticket)")])
            for table in ("lease", "checkpoint", "evidence", "ticket_gate"):
                self.assertIn("fence", [r[1] for r in
                                        conn.execute(f"PRAGMA table_info({table})")], table)
            # Pre-v10 style inserts keep fence 0 / high-water 0.
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-LEG', '2026-12-30', 'alice')")
            conn.commit()
            row = conn.execute(
                "SELECT fence_high_water FROM ticket WHERE id = 'T-LEG'").fetchone()
            self.assertEqual(row[0], 0)

    def test_claim_issues_monotonic_fence_and_heartbeat_preserves(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        self.assertEqual(run_cli("heartbeat", "--ticket", "T-F1",
                                 "--holder", "alice", "--fence", "1",
                                 db=self.db).returncode, 0)
        self.assertNotEqual(run_cli("heartbeat", "--ticket", "T-F1",
                                    "--holder", "alice", "--fence", "2",
                                    db=self.db).returncode, 0)
        self.assertEqual(self._rows("lease")[0]["fence"], 1)
        run_cli("release", "--ticket", "T-F1", "--holder", "alice", db=self.db)
        self.assertEqual(claim_fence(self._claim("bob")), 2)

    def test_checkpoint_stale_and_missing_fence_rejected_no_row(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        state = {"stage": "work", "fence": "1"}
        ok = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                     "--state-json", json.dumps(state), "--require-lease",
                     "--fence", "1", db=self.db)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("fence=1", ok.stdout)
        # Missing fence on a fenced lease: rejected, seq unconsumed.
        bad = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      db=self.db)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("stale write rejected", bad.stderr)
        # Wrong (older) fence after handover: rejected, no row written.
        run_cli("release", "--ticket", "T-F1", "--holder", "alice", db=self.db)
        self.assertEqual(claim_fence(self._claim("bob")), 2)
        stale = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "bob",
                        "--state-json", json.dumps(state), "--require-lease",
                        "--fence", "1", db=self.db)
        self.assertNotEqual(stale.returncode, 0)
        self.assertEqual(len(self._rows("checkpoint")), 1)
        self.assertEqual(self._rows("checkpoint")[0]["fence"], 1)

    def test_evidence_and_gate_fence_validation_inspector_not_holder(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        f = Path(self.tmp.name) / "ev.txt"; f.write_text("x")
        self.assertNotEqual(run_cli("evidence", "add", "--ticket", "T-F1",
                                    "--path", str(f), "--kind", "report",
                                    db=self.db).returncode, 0)
        res = run_cli("evidence", "add", "--ticket", "T-F1", "--path", str(f),
                      "--kind", "report", "--fence", "1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._rows("evidence")[0]["fence"], 1)
        # Inspector seat (not the claim holder) gates with the active fence.
        res = run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", "1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("fence=1", res.stdout)
        self.assertEqual(self._rows("ticket_gate")[0]["fence"], 1)
        self.assertNotEqual(run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                                    "--inspector", "reviewer", "--outcome", "APPROVED",
                                    "--fence", "9", db=self.db).returncode, 0)
        self.assertEqual(len(self._rows("ticket_gate")), 1)

    def test_close_auto_releases_lease_in_same_transaction(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                "--state-json", '{"stage": "done"}', "--require-lease",
                "--fence", "1", db=self.db)
        _ev = Path(self.tmp.name) / "close-ev.txt"; _ev.write_text("x")
        run_cli("evidence", "add", "--ticket", "T-F1", "--path", str(_ev),
                "--kind", "report", "--fence", "1", db=self.db)
        run_cli("gate", "--ticket", "T-F1", "--gate", "HUMAN",
                "--inspector", "human", "--outcome", "APPROVED",
                "--fence", "1", db=self.db)
        # Stale close rejected atomically: lease still held, status open.
        self.assertNotEqual(run_cli("close", "--ticket", "T-F1", "--holder", "alice",
                                    "--outcome", "PASS", "--fence", "7",
                                    db=self.db).returncode, 0)
        self.assertEqual(len([r for r in self._rows("lease")
                              if r["released_at"] is None]), 1)
        res = run_cli("close", "--ticket", "T-F1", "--holder", "alice",
                      "--outcome", "PASS", "--fence", "1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("lease released", res.stdout)
        self.assertEqual(len([r for r in self._rows("lease")
                              if r["released_at"] is None]), 0)
        with k.db_conn(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT status FROM ticket WHERE id = 'T-F1'").fetchone()[0], "PASS")
            final = conn.execute(
                "SELECT fence FROM checkpoint WHERE ticket_id = 'T-F1'"
                " ORDER BY seq DESC LIMIT 1").fetchone()
            self.assertEqual(final[0], 1)
            # Next claim after close increments the high-water, never resets.
            self.assertEqual(conn.execute(
                "SELECT fence_high_water FROM ticket WHERE id = 'T-F1'").fetchone()[0], 1)
        self.assertEqual(claim_fence(self._claim("alice")), 2)

    def test_resume_fence_status_current_stale_none(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                "--state-json", '{"stage": "work"}', "--require-lease",
                "--fence", "1", db=self.db)
        out = json.loads(run_cli("resume", "--ticket", "T-F1", db=self.db).stdout)
        self.assertEqual(out["preamble"]["fence"], 1)
        self.assertEqual(out["preamble"]["fence_status"], "current")
        self.assertEqual(out["preamble"]["latest_checkpoint_fence"], 1)
        self.assertEqual(out["lease"]["fence"], 1)
        run_cli("release", "--ticket", "T-F1", "--holder", "alice", db=self.db)
        self.assertEqual(claim_fence(self._claim("bob")), 2)
        out = json.loads(run_cli("resume", "--ticket", "T-F1", db=self.db).stdout)
        self.assertEqual(out["preamble"]["fence_status"], "stale")
        run_cli("release", "--ticket", "T-F1", "--holder", "bob", db=self.db)
        out = json.loads(run_cli("resume", "--ticket", "T-F1", db=self.db).stdout)
        self.assertIsNone(out["preamble"]["fence"])
        self.assertEqual(out["preamble"]["fence_status"], "none")

    def test_sweep_releases_expired_and_next_claim_increments(self):
        run_cli("claim", "--ticket", "T-F1", "--holder", "alice",
                "--ttl-seconds", "10", "--at", "2026-12-30T00:00:00+08:00",
                db=self.db)
        res = run_cli("sweep", "--release-expired",
                      "--now", "2026-12-30T01:00:00+08:00", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("T-F1", res.stdout)
        self.assertEqual(claim_fence(self._claim("alice")), 2)

    def test_expiry_reclaim_by_other_holder_increments(self):
        run_cli("claim", "--ticket", "T-F1", "--holder", "alice",
                "--ttl-seconds", "10", "--at", "2026-12-30T00:00:00+08:00",
                db=self.db)
        res = run_cli("claim", "--ticket", "T-F1", "--holder", "bob",
                      "--ttl-seconds", "3600", "--at", "2026-12-30T01:00:00+08:00",
                      db=self.db)
        self.assertEqual(claim_fence(res), 2)


    def test_handover_final_checkpoint_releases_lease_immediately(self):
        wfence = claim_fence(self._claim("alice"))
        # Non-final checkpoint does NOT release.
        res = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                      "--state-json", json.dumps({"stage": "working"}),
                      "--require-lease", "--fence", str(wfence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotEqual(self._claim("inspector").returncode, 0)
        # Final handover checkpoint releases in the same transaction.
        res = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                      "--state-json", json.dumps(
                          {"stage": "done", "handover": True}),
                      "--require-lease", "--fence", str(wfence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("handover", res.stdout)
        self.assertEqual(self._rows("lease")[0]["released_at"] is not None, True)
        # Inspector claims at once, with a higher fence.
        infence = claim_fence(self._claim("inspector-seat"))
        self.assertGreater(infence, wfence)
        res = run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(infence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        # Worker writes with the old fence are stale — no row written.
        before_cp, before_ev, before_gate = (len(self._rows("checkpoint")),
            len(self._rows("evidence")), len(self._rows("ticket_gate")))
        res = run_cli("checkpoint", "--ticket", "T-F1", "--holder", "alice",
                      "--state-json", json.dumps({"stage": "late"}),
                      "--require-lease", "--fence", str(wfence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        f = Path(self.tmp.name) / "late.txt"; f.write_text("x")
        self.assertNotEqual(run_cli("evidence", "add", "--ticket", "T-F1",
                                    "--path", str(f), "--kind", "report",
                                    "--fence", str(wfence), db=self.db).returncode, 0)
        self.assertNotEqual(run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                                    "--inspector", "reviewer", "--outcome", "APPROVED",
                                    "--fence", str(wfence), db=self.db).returncode, 0)
        self.assertEqual((len(self._rows("checkpoint")), len(self._rows("evidence")),
                          len(self._rows("ticket_gate"))),
                         (before_cp, before_ev, before_gate))

    def test_reviewer_inspector_must_differ_from_holder(self):
        fence = claim_fence(self._claim("alice"))
        res = run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                      "--inspector", "alice", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._rows("ticket_gate"), [])
        res = run_cli("gate", "--ticket", "T-F1", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
class OrchestratorMarkerTests(unittest.TestCase):
    def test_orchestrator_contract_distinct_from_router(self):
        orch, rout = k.ROLE_CONTRACTS["orchestrator"], k.ROLE_CONTRACTS["router"]
        self.assertTrue(orch["optional"] and rout["optional"])
        self.assertNotEqual(orch["soul_block"], rout["soul_block"])
        self.assertIn("Orchestrator:", orch["soul_block"])
        self.assertIn("router is an optional layer only", orch["soul_block"])
        self.assertIn("not a forced sub-pass", orch["soul_block"])
        self.assertIn("records the routing flow in the DB", orch["soul_block"])
        self.assertIn("harness transports", orch["soul_block"])
        self.assertIn("single marker block", orch["soul_block"].lower())
        self.assertTrue(any("Never record an acceptance gate" in d or
                            "Record an acceptance gate" in d
                            for d in orch["does_not"]))
        self.assertEqual(orch["soul_block"], m.STANDARD_ROLE_TEMPLATES["orchestrator"])

    def test_orchestrator_marker_patch_injects_and_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "AGENTS.md"
            target.write_text("# Seat\n", encoding="utf-8")
            variables = {"db_path": "data/kranial.sqlite",
                         "cli_invocation": "kranial --db data/kranial.sqlite",
                         "holder": "orchestrator-seat", "seat_id": "seat-1",
                         "target_path": str(target), "role": "orchestrator"}
            result = m.patch_file(target, variables)
            self.assertEqual(result["status"], "injected")
            text = target.read_text(encoding="utf-8")
            self.assertIn(f"role=orchestrator template={m.TEMPLATE_VERSION}", text)
            self.assertIn("Orchestrator:", text)
            self.assertEqual(m.patch_file(target, variables)["status"], "no-op")

    def test_worker_and_inspector_templates_carry_fence_rules(self):
        self.assertIn("Use the fence returned by claim", m.STANDARD_ROLE_TEMPLATES["worker"])
        self.assertIn("validates the fence and an unexpired lease, not the claim holder",
                      m.STANDARD_ROLE_TEMPLATES["inspector"])
