"""Step 3 OpenCode adapter proofs (Gatekeeper consult §4, test-first).

Run: python -m pytest tests/test_adapter.py -q

Scratch DBs only (tmp_path / TemporaryDirectory) — never the project or
legacy DB. Covers: unclaimed work blocked, stale heartbeat flagged,
checkpoint without evidence blocked/flagged, gate-stop blocks completion,
valid claim->checkpoint->evidence->gate->close->verify, adapter-layer
guard routing (checkpoint without --require-lease/--fence rejected before
the core runs, read-only pre-tool check passes with no lease).
"""
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial import adapter, poll as kp  # noqa: E402

NOW = datetime(2027, 1, 1, 1, 0, 0, tzinfo=timezone.utc)  # 09:00 SGT, not quiet


def run_cli(*argv, db, cwd=None):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=cwd or str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stdout + res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


def make_state(ticket, holder, fence, *, stage="next gated step",
               policy=None, policy_reason=None, extra=None):
    state = {
        "ticket": ticket, "attempt": "v1", "holder": holder,
        "next_step": stage, "stage": stage,
        "inputs": [], "outputs_so_far": [],
        "lease_expires_at": "2099-01-01T00:00:00+00:00", "fence": str(fence),
        "acceptance_check": "python -m pytest tests/test_adapter.py -q",
        "must_remain_unchanged": ["none"],
    }
    if policy:
        state["policy"] = policy
        state["policy_reason"] = policy_reason or "test adapter"
    if extra:
        state.update(extra)
    return state


def rows(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    out = conn.execute(sql, params).fetchall()
    conn.close()
    return out


def _poll_db(path, *, hb_age, ckpt_age, expired, status_hint=None):
    """Minimal poll-schema DB (mirrors tests/test_poll_option_a.py)."""
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE ticket (id TEXT PRIMARY KEY, assignee TEXT, status TEXT,
            created_date TEXT, original_instructions TEXT);
        CREATE TABLE lease (id INTEGER PRIMARY KEY, ticket_id TEXT, holder TEXT,
            heartbeat_at TEXT, expires_at TEXT, released_at TEXT, fence INTEGER);
        CREATE TABLE checkpoint (id INTEGER PRIMARY KEY, ticket_id TEXT, seq INTEGER,
            state_json TEXT, created_at TEXT, fence INTEGER, state_sha256 TEXT);
        CREATE TABLE ticket_gate (id INTEGER PRIMARY KEY, ticket_id TEXT, gate TEXT,
            outcome TEXT, at TEXT, fence INTEGER);
    """)
    conn.execute("INSERT INTO ticket VALUES (?,?,?,?,?)",
                 ("T-1", "agent-1", "OPEN", "2026-12-31", ""))
    exp = (NOW - timedelta(seconds=60)).isoformat() if expired \
        else (NOW + timedelta(seconds=900)).isoformat()
    conn.execute("INSERT INTO lease VALUES (?,?,?,?,?,NULL,1)",
                 (1, "T-1", "Seat 1",
                  (NOW - timedelta(seconds=hb_age)).isoformat(), exp))
    conn.execute("INSERT INTO checkpoint VALUES (?,?,?,?,?,0,?)",
                 (1, "T-1", 1, json.dumps({"stage": "work", "ttl_seconds": 900}),
                  (NOW - timedelta(seconds=ckpt_age)).isoformat(), "0" * 64))
    conn.commit(); conn.close()
    return path


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.ev = self.dir / "ev.txt"
        self.ev.write_bytes(b"adapter evidence one")
        res = run_cli("add-ticket", "--ticket", "T-ADP", "--assignee",
                      "agent-1", "--attempt", "v1", "--status", "OPEN",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    # -- 1. Unclaimed work blocked -------------------------------------
    def test_unclaimed_checkpoint_blocked_no_row(self):
        state = make_state("T-ADP", "alice", 1)
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", "1", db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(rows(self.db, "SELECT COUNT(*) FROM checkpoint"), [(0,)])

    def test_pre_tool_check_blocks_unclaimed_mutation_passes_read(self):
        packet = {"ticket": "T-ADP", "lease": None, "latest_checkpoint": None,
                  "evidence": [], "gates": []}
        mut = adapter.check_packet(packet, "alice", fence=1, kind="checkpoint")
        self.assertFalse(mut["allowed"])
        self.assertTrue(mut["fail_closed"])
        self.assertIn("unclaimed", mut["reason"])
        rd = adapter.check_packet(packet, "alice", kind="read")
        self.assertTrue(rd["allowed"])
        self.assertFalse(rd["fail_closed"])

    def test_adapter_check_cli_blocks_unclaimed(self):
        res = run_cli("adapter", "check", "--ticket", "T-ADP", "--holder",
                      "alice", "--fence", "1", "--kind", "checkpoint",
                      "--json", db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(json.loads(res.stdout)["allowed"])

    # -- 2. Stale heartbeat flagged ------------------------------------
    def test_poll_stale_heartbeat_stalled_working(self):
        db = _poll_db(self.dir / "poll-stale.sqlite", hb_age=1800,
                      ckpt_age=1800, expired=True)
        actions, _ = kp.run_poll_once(
            str(db), [kp.AgentSnapshot(agent_id="agent-1", status="working")],
            NOW, {}, dry_run=True, history_path=str(self.dir / "h.json"))
        self.assertTrue(any(a.kind == "stalled" and a.action == "reclaim_resume"
                            for a in actions), actions)

    def test_poll_fresh_heartbeat_leave_alone(self):
        db = _poll_db(self.dir / "poll-fresh.sqlite", hb_age=60,
                      ckpt_age=1800, expired=False)
        actions, _ = kp.run_poll_once(
            str(db), [kp.AgentSnapshot(agent_id="agent-1", status="working")],
            NOW, {}, dry_run=True, history_path=str(self.dir / "h2.json"))
        self.assertTrue(any(a.kind == "fresh-heartbeat"
                            and a.action == "leave_alone" for a in actions),
                        actions)

    def test_poll_ready_parked_idle(self):
        db = _poll_db(self.dir / "poll-parked.sqlite", hb_age=1800,
                      ckpt_age=1800, expired=True)
        actions, _ = kp.run_poll_once(
            str(db), [kp.AgentSnapshot(agent_id="agent-1", status="ready")],
            NOW, {}, dry_run=True, history_path=str(self.dir / "h3.json"))
        self.assertTrue(any(a.kind == "parked-idle"
                            and a.action == "resume_nudge" for a in actions),
                        actions)

    # -- 3. Checkpoint without evidence --------------------------------
    def test_standard_checkpoint_zero_evidence_fails_verify(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence, policy="standard")
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--policy", "standard",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ver = run_cli("verify", "--ticket", "T-ADP", "--json", db=self.db)
        data = json.loads(ver.stdout)
        ev = [c for c in data["checks"] if c["name"] == "evidence"][0]
        self.assertEqual(ev["status"], "fail", data)

    def test_light_milestone_zero_evidence_passes_evidence_check(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence, policy="light",
                           extra={"milestone": True})
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--policy", "light", db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ver = run_cli("verify", "--ticket", "T-ADP", "--json", db=self.db)
        data = json.loads(ver.stdout)
        ev = [c for c in data["checks"] if c["name"] == "evidence"][0]
        self.assertEqual(ev["status"], "pass", data)
        self.assertIn("evidence optional under light policy", ev.get("detail", "") or "")

    def test_evidence_caller_sha_mismatch_fails(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        res = run_cli("evidence", "add", "--ticket", "T-ADP", "--path",
                      str(self.ev), "--kind", "report", "--fence",
                      str(fence), "--sha256", "0" * 64, db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(rows(self.db, "SELECT COUNT(*) FROM evidence"), [(0,)])

    # -- 4. Gate-stop blocks completion --------------------------------
    def test_gate_stop_done_without_approved_gate_fails_verify(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence, stage="done",
                           extra={"milestone": True})
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--policy", "light",
                      "--evidence-file", str(self.ev), db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ver = run_cli("verify", "--ticket", "T-ADP", "--json", db=self.db)
        self.assertNotEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        gate = [c for c in json.loads(ver.stdout)["checks"]
                if c["name"] == "gate"][0]
        self.assertEqual(gate["status"], "fail", gate)
        # Adapter check must also block close before any gate row.
        decision = adapter.check_packet(
            _packet_via_cli(self.db), "alice", fence=fence, kind="close")
        self.assertFalse(decision["allowed"])
        self.assertIn("gate", decision["reason"])

    def test_pending_gate_not_ok(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence, policy="light",
                           extra={"milestone": True})
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--policy", "light",
                      "--evidence-file", str(self.ev), db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ver = run_cli("verify", "--ticket", "T-ADP", "--json", db=self.db)
        self.assertNotEqual(ver.returncode, 0)
        self.assertFalse(json.loads(ver.stdout)["ok"])

    def test_close_before_any_gate_rejected(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence)
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--evidence-file", str(self.ev),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        res = run_cli("close", "--ticket", "T-ADP", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)

    # -- 5. Valid path + stale fence -----------------------------------
    def test_valid_claim_checkpoint_evidence_gate_close_verify(self):
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        state = make_state("T-ADP", "alice", fence, stage="done")
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--evidence-file", str(self.ev),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        # Evidence hash is computed by the core, not supplied.
        ev = rows(self.db, "SELECT bytes, sha256 FROM evidence")[0]
        self.assertEqual(ev[0], len(b"adapter evidence one"))
        self.assertEqual(ev[1], hashlib.sha256(b"adapter evidence one").hexdigest())
        res = run_cli("gate", "--ticket", "T-ADP", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        res = run_cli("close", "--ticket", "T-ADP", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ver = run_cli("verify", "--ticket", "T-ADP", "--json", db=self.db)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertTrue(json.loads(ver.stdout)["ok"])

    def test_stale_fence_rejected_no_row(self):
        fence1 = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        res = run_cli("release", "--ticket", "T-ADP", "--holder", "alice",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        fence2 = claim_fence(run_cli(
            "claim", "--ticket", "T-ADP", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        self.assertGreater(fence2, fence1)
        state = make_state("T-ADP", "alice", fence1)
        res = run_cli("checkpoint", "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence1), db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(rows(self.db, "SELECT COUNT(*) FROM checkpoint"), [(0,)])
        # Adapter layer: stale fence blocks before the core runs.
        decision = adapter.check_packet(
            _packet_via_cli(self.db), "alice", fence=fence1, kind="checkpoint")
        self.assertFalse(decision["allowed"])
        self.assertIn("stale", decision["reason"])

    # -- 6. Adapter-layer guards ---------------------------------------
    def test_guard_rejects_checkpoint_without_require_lease_or_fence(self):
        errors = adapter.validate_guarded_args(
            ["checkpoint", "--ticket", "T-ADP", "--holder", "alice",
             "--state-json", "{}"])
        self.assertTrue(any("--require-lease" in e for e in errors), errors)
        self.assertTrue(any("--fence" in e for e in errors), errors)
        errors = adapter.validate_guarded_args(
            ["checkpoint", "--ticket", "T-ADP", "--holder", "alice",
             "--state-json", "{}", "--require-lease", "--fence", "1"])
        self.assertEqual(errors, [])
        self.assertTrue(adapter.validate_guarded_args(
            ["gate", "--ticket", "T-ADP", "--gate", "REVIEWER",
             "--outcome", "APPROVED"]))
        self.assertTrue(adapter.validate_guarded_args(
            ["close", "--ticket", "T-ADP", "--outcome", "PASS"]))
        self.assertEqual(adapter.validate_guarded_args(
            ["packet", "--ticket", "T-ADP", "--json"]), [])
        self.assertEqual(adapter.validate_guarded_args(
            ["claim", "--ticket", "T-ADP", "--holder", "alice"]), [])

    def test_wrap_rejects_guarded_before_core_no_row(self):
        res = run_cli("adapter", "wrap", "--ticket", "T-ADP", "--holder",
                      "alice", "--fence", "1", "--", "checkpoint",
                      "--ticket", "T-ADP", "--holder", "alice",
                      "--state-json", "{}", db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(rows(self.db, "SELECT COUNT(*) FROM checkpoint"), [(0,)])

    def test_route_uses_project_run_prefix(self):
        routed = adapter.route(["checkpoint", "--ticket", "T-ADP"],
                               home="D:/Agents/Shared/kranial-projects/kranial")
        self.assertEqual(routed[:3], ["kranial", "project", "run"])
        self.assertIn("--home", routed)
        self.assertIn("D:/Agents/Shared/kranial-projects/kranial", routed)
        self.assertEqual(routed[routed.index("--") + 1], "kranial")

    def test_mcp_seven_tools_unchanged(self):
        from kranial.mcp_server import TOOL_DEFINITIONS
        names = [t["name"] for t in TOOL_DEFINITIONS]
        self.assertEqual(names, ["kranial_claim", "kranial_heartbeat",
                                 "kranial_checkpoint", "kranial_evidence",
                                 "kranial_gate", "kranial_verify",
                                 "kranial_packet"])

    def test_docs_opencode_covers_native_mcp_hooks_openbot_only(self):
        doc = (ROOT / "docs" / "OPENCODE.md").read_text(encoding="utf-8")
        for needle in ["opencode mcp add", "mcp", "2024-11-05", "plugin",
                       "OpenBot-only", "opencode.json", "2.7.0",
                       "No Claude Code"]:
            self.assertIn(needle, doc, needle)


def _packet_via_cli(db):
    res = run_cli("packet", "--ticket", "T-ADP", "--json", db=db)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


if __name__ == "__main__":
    unittest.main()
