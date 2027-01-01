#!/usr/bin/env python3
"""Step 4 orchestrator-starter parent-ticket intake (Gatekeeper design
sections 1-8). Temp DBs only. Tests 1-12 map to design section 8."""
import hashlib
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
from kranial import marker as m  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


ORDER = ("Build the release in three steps: draft the notes, bake the "
         "package, then publish it. Publish only after human approval.")


class ParentIntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        for seat, role in (("orch-1", "orchestrator-starter"),
                           ("worker-1", "worker"),
                           ("insp-1", "inspector"),
                           ("HUMAN", "gatekeeper")):
            res = run_cli("agent", "add", "--seat-id", seat, "--role", role,
                          db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
        self.order_file = self.dir / "order.txt"
        self.order_file.write_text(ORDER, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _add_parent(self, ticket="T-P-ALPHA", order_file=None):
        res = run_cli("add-ticket", "--ticket", ticket, "--assignee", "orch-1",
                      "--status", "OPEN",
                      "--instructions-file", str(order_file or self.order_file),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def _claim(self, ticket, holder="orch-1"):
        return claim_fence(run_cli("claim", "--ticket", ticket,
                                   "--holder", holder, "--ttl-seconds", "3600",
                                   db=self.db))

    def _state(self, ticket, stage, **extra):
        state = {"ticket": ticket, "attempt": "v1", "holder": "orch-1",
                 "stage": stage, "ticket_kind": "parent",
                 "parent_ticket_id": ticket,
                 "order_sha256": hashlib.sha256(
                     ORDER.encode("utf-8")).hexdigest(),
                 "interpretation": "Three dependent steps; publish last.",
                 "assumptions": [{"assumption": "Draft format follows the "
                                   "last release notes.",
                                   "scope_or_cost_or_irreversible": False}],
                 "decisions": [], "children": [],
                 "gate_state": "none", "gate_verbatim": None,
                 "inputs": [str(self.order_file)],
                 "outputs_so_far": [], "lease_expires_at": "later",
                 "fence": "1", "acceptance_check": "pytest -q",
                 "must_remain_unchanged": ["none"],
                 "policy": "standard",
                 "policy_reason": "parent coordination state"}
        state.update(extra)
        return state

    def _checkpoint(self, ticket, fence, state, expect_ok=True):
        res = run_cli("checkpoint", "--ticket", ticket, "--holder", "orch-1",
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), "--policy", "standard",
                      db=self.db)
        if expect_ok:
            self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def _first_parent_checkpoint(self, ticket, fence):
        return self._checkpoint(ticket, fence, self._state(
            ticket, "decompose the order into atomic child tickets"))

    def _ticket_row(self, ticket):
        conn = sqlite3.connect(self.db); conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM ticket WHERE id=?",
                                (ticket,)).fetchone()
        finally:
            conn.close()

    def _count(self, table, where="", params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table} {where}",
                                params).fetchone()[0]
        finally:
            conn.close()

    def _list_json(self, *extra):
        res = run_cli("ticket", "list", "--json", *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)["tickets"]

    def _latest_checkpoint(self, ticket):
        res = run_cli("ticket", "checkpoints", "--ticket", ticket,
                      "--limit", "1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        cps = json.loads(res.stdout)["checkpoints"]
        return cps[0]["state"] if cps else None

    # -- 1. verbatim + hash ----------------------------------------------
    def test_parent_order_verbatim_and_hash(self):
        self._add_parent()
        row = self._ticket_row("T-P-ALPHA")
        self.assertEqual(row["original_instructions"], ORDER)
        self.assertEqual(row["original_instructions_sha256"],
                         hashlib.sha256(ORDER.encode("utf-8")).hexdigest())
        fence = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence)
        # Interpretation lives only in checkpoint state; stored field intact.
        self.assertEqual(self._ticket_row("T-P-ALPHA")["original_instructions"],
                         ORDER)

    # -- 2. duplicate open parent resumed, not duplicated -----------------
    def test_duplicate_open_parent_resumed(self):
        self._add_parent()
        fence = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence)
        # Intake again: same seat + same order hash, parent OPEN -> resume.
        listed = self._list_json("--assignee", "orch-1", "--status", "OPEN")
        self.assertEqual([t["id"] for t in listed], ["T-P-ALPHA"])
        self.assertEqual(listed[0]["original_instructions_sha256"],
                         hashlib.sha256(ORDER.encode("utf-8")).hexdigest())
        self.assertEqual(listed[0]["latest_checkpoint_ticket_kind"], "parent")
        self.assertEqual(self._count("ticket"), 1)

    # -- 3. repeated order after closure -> fresh parent ------------------
    def test_repeated_order_after_closure_fresh_parent(self):
        self._add_parent()
        fence = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence)
        _ev = self.dir / "parent-ev.txt"
        _ev.write_text("evidence", encoding="utf-8")
        self.assertEqual(run_cli("evidence", "add", "--ticket", "T-P-ALPHA",
                                 "--path", str(_ev), "--kind", "report",
                                 "--fence", str(fence), db=self.db).returncode, 0)
        res = run_cli("gate", "--ticket", "T-P-ALPHA", "--gate", "HUMAN",
                      "--inspector", "HUMAN", "--outcome", "APPROVED",
                      "--verbatim", "2026-12-31: release approved.",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._checkpoint("T-P-ALPHA", fence, self._state("T-P-ALPHA", "done"))
        res = run_cli("close", "--ticket", "T-P-ALPHA", "--holder", "orch-1",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._ticket_row("T-P-ALPHA")["status"], "PASS")
        # Closed parent is no longer a resume/duplicate candidate.
        self.assertEqual(self._list_json("--assignee", "orch-1",
                                         "--status", "OPEN"), [])
        self._add_parent("T-P-ALPHA-2")
        self.assertEqual(self._count("ticket"), 2)
        self.assertEqual(self._ticket_row("T-P-ALPHA")["status"], "PASS")
        self.assertEqual(self._ticket_row("T-P-ALPHA-2")["status"], "OPEN")

    # -- 4. child carries parent ID ---------------------------------------
    def test_child_carries_parent_id(self):
        self._add_parent()
        child_file = self.dir / "child.txt"
        child_file.write_text("[T-CHILD-1] [Assignee: worker-1]\n"
                              "- Attempt: v1 initial\n"
                              "- Parent ticket: T-P-ALPHA\n"
                              "- Deliverable: notes draft\n", encoding="utf-8")
        res = run_cli("add-ticket", "--ticket", "T-CHILD-1",
                      "--assignee", "worker-1", "--status", "OPEN",
                      "--instructions",
                      "Parent ticket: T-P-ALPHA\nDraft the release notes.",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self._ticket_row("T-CHILD-1")["original_instructions"]
                        .startswith("Parent ticket: T-P-ALPHA\n"))
        # No parent field in the structured schema.
        tj = self.dir / "child.json"
        tj.write_text(json.dumps({"ticket": "T-CHILD-2", "assignee": "worker-1",
                                  "parent": "T-P-ALPHA"}), encoding="utf-8")
        res = run_cli("add-ticket", "--ticket-json", str(tj), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        # First child checkpoint carries parent_ticket_id.
        fence = self._claim("T-CHILD-1", holder="worker-1")
        state = {"ticket": "T-CHILD-1", "attempt": "v1", "holder": "worker-1",
                 "stage": "draft the notes", "parent_ticket_id": "T-P-ALPHA",
                 "inputs": [], "outputs_so_far": [],
                 "lease_expires_at": "later", "fence": str(fence),
                 "acceptance_check": "notes file exists",
                 "must_remain_unchanged": ["none"], "policy": "standard",
                 "policy_reason": "child execution"}
        res = run_cli("checkpoint", "--ticket", "T-CHILD-1",
                      "--holder", "worker-1", "--state-json", json.dumps(state),
                      "--require-lease", "--fence", str(fence),
                      "--policy", "standard", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._latest_checkpoint("T-CHILD-1")
                         ["parent_ticket_id"], "T-P-ALPHA")

    # -- 5. checkpoint sequence survives compaction -----------------------
    def test_compaction_resume_from_parent_packet_only(self):
        self._add_parent()
        fence = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence)
        self._checkpoint("T-P-ALPHA", fence, self._state(
            "T-P-ALPHA", "dispatch T-CHILD-1 to worker-1",
            decisions=[{"decision": "three child tickets, publish last"}],
            children=[{"id": "T-CHILD-1", "assignee": "worker-1",
                       "status": "dispatched", "next_step": "draft notes"}]))
        self._checkpoint("T-P-ALPHA", fence, self._state(
            "T-P-ALPHA", "verify T-CHILD-1 return from disk",
            children=[{"id": "T-CHILD-1", "assignee": "worker-1",
                       "status": "verified", "next_step": "gate reached"}]))
        self._checkpoint("T-P-ALPHA", fence, self._state(
            "T-P-ALPHA", "await relayed REVIEWER verdict for T-CHILD-1",
            gate_state="reached",
            children=[{"id": "T-CHILD-1", "assignee": "worker-1",
                       "status": "gate reached", "next_step": "verdict"}]))
        self._checkpoint("T-P-ALPHA", fence, self._state(
            "T-P-ALPHA", "dispatch T-CHILD-2 after verdict",
            gate_state="verdict_received",
            gate_verbatim="2026-12-31: notes APPROVED.",
            children=[{"id": "T-CHILD-1", "assignee": "worker-1",
                       "status": "approved", "next_step": "done"},
                      {"id": "T-CHILD-2", "assignee": "worker-1",
                       "status": "planned", "next_step": "bake package"}]))
        # Fresh thread: packet only, no chat memory.
        res = run_cli("packet", "--ticket", "T-P-ALPHA", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        packet = json.loads(res.stdout)
        self.assertEqual(packet["latest_checkpoint"]["next_step"],
                         "dispatch T-CHILD-2 after verdict")
        latest = self._latest_checkpoint("T-P-ALPHA")
        self.assertEqual([c["id"] for c in latest["children"]],
                         ["T-CHILD-1", "T-CHILD-2"])
        self.assertIn("publish it", packet["instructions"]["excerpt"])
        resume = run_cli("resume", "--ticket", "T-P-ALPHA",
                         "--reason", "compaction", db=self.db)
        self.assertEqual(resume.returncode, 0, resume.stderr)
        self.assertIn("dispatch T-CHILD-2 after verdict", resume.stdout)

    # -- 6. vague order logs assumptions ----------------------------------
    def test_vague_order_logs_assumptions(self):
        vague = self.dir / "vague.txt"
        vague.write_text("Make the thing better, somehow.", encoding="utf-8")
        self._add_parent("T-P-VAGUE", order_file=vague)
        fence = self._claim("T-P-VAGUE")
        state = self._state("T-P-VAGUE", "clarify scope before dispatch")
        state["assumptions"] = [
            {"assumption": "Scope: the current release only.",
             "scope_or_cost_or_irreversible": False},
            {"assumption": "Mode: draft only, no publish.",
             "scope_or_cost_or_irreversible": False}]
        self._checkpoint("T-P-VAGUE", fence, state)
        latest = self._latest_checkpoint("T-P-VAGUE")
        self.assertEqual(len(latest["assumptions"]), 2)
        self.assertEqual(self._count("ticket", "WHERE id LIKE 'T-CHILD%'"), 0)

    # -- 7. material ambiguity stops before dispatch ----------------------
    def test_material_ambiguity_stops_before_dispatch(self):
        self._add_parent()
        fence = self._claim("T-P-ALPHA")
        state = self._state("T-P-ALPHA", "ask: publish or draft only?")
        state["assumptions"] = [{"assumption": "Publish may be irreversible",
                                 "scope_or_cost_or_irreversible": True}]
        self._checkpoint("T-P-ALPHA", fence, state)
        latest = self._latest_checkpoint("T-P-ALPHA")
        self.assertTrue(latest["assumptions"][0]
                        ["scope_or_cost_or_irreversible"])
        self.assertEqual(self._count("ticket", "WHERE id LIKE 'T-CHILD%'"), 0)
        # Reversible assumption: dispatch proceeds, assumption stays logged.
        state2 = self._state("T-P-ALPHA", "dispatch T-CHILD-1 to worker-1",
                             assumptions=[{"assumption": "Draft format "
                                           "follows last release.",
                                           "scope_or_cost_or_irreversible":
                                           False}],
                             children=[{"id": "T-CHILD-1",
                                        "assignee": "worker-1",
                                        "status": "dispatched",
                                        "next_step": "draft notes"}])
        self._checkpoint("T-P-ALPHA", fence, state2)
        self.assertEqual(self._latest_checkpoint("T-P-ALPHA")["children"][0]
                         ["status"], "dispatched")

    # -- 8. multiple open parents list-and-ask ----------------------------
    def test_multiple_open_parents_list_and_ask(self):
        other = self.dir / "other.txt"
        other.write_text("A different order: fix the docs page.", encoding="utf-8")
        self._add_parent("T-P-ALPHA")
        self._add_parent("T-P-BETA", order_file=other)
        listed = self._list_json("--assignee", "orch-1", "--status", "OPEN")
        self.assertEqual([t["id"] for t in listed],
                         ["T-P-ALPHA", "T-P-BETA"])
        # Intake enumerates only: nothing created, nothing picked.
        self.assertEqual(self._count("ticket"), 2)

    # -- 9. stale fence on parent checkpoint refused ----------------------
    def test_parent_checkpoint_stale_fence_refused(self):
        self._add_parent()
        fence1 = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence1)
        fence2 = self._claim("T-P-ALPHA")  # reclaim bumps the fence
        self.assertGreater(fence2, fence1)
        res = self._checkpoint("T-P-ALPHA", fence1, self._state(
            "T-P-ALPHA", "stale write"), expect_ok=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._count("checkpoint",
                                     "WHERE ticket_id=?", ("T-P-ALPHA",)), 1)
        resume = run_cli("resume", "--ticket", "T-P-ALPHA",
                         "--reason", "explicit", db=self.db)
        self.assertEqual(resume.returncode, 0, resume.stderr)
        self.assertIn('"fence_status": "stale"', resume.stdout)

    # -- 10. template-text lease wording ----------------------------------
    def test_starter_lease_wording_template_text(self):
        text = m.STANDARD_ROLE_TEMPLATES["orchestrator-starter"]
        sentence = ("Claim the coordination lease on your parent ticket only. "
                    "Child tickets belong to workers; never claim them, "
                    "never execute their work.")
        self.assertIn(sentence, text)
        self.assertLess(text.index(sentence), text.index("4. Decompose"))
        self.assertNotIn("claim first", text)
        self.assertNotIn("never claim a lease", text)
        self.assertNotIn("claim a child", text)
        self.assertNotIn("execute their work. Child", text)
        self.assertIn("one active thread per seat", text)
        # Hygiene tails present in all three changed templates.
        for role in ("worker", "inspector", "orchestrator-starter"):
            t = m.STANDARD_ROLE_TEMPLATES[role]
            self.assertIn("forward-slash absolute paths", t, role)
            self.assertIn("never print environment variables or secrets", t, role)
        self.assertEqual(text, k.ROLE_CONTRACTS["orchestrator-starter"]
                         ["soul_block"])
        self.assertEqual(m.TEMPLATE_VERSION, 2)
        self.assertEqual(m.role_template_hash("orchestrator-starter"),
                         hashlib.sha256(
                             f"role=orchestrator-starter\n"
                             f"template={m.TEMPLATE_VERSION}\n{text}"
                             .encode()).hexdigest())

    # -- 11. ticket-control-only byte-identical ---------------------------
    def test_orchestrator_ticket_control_only_byte_identical(self):
        pinned = ("Orchestrator: 1. Check the atomic packet first (fields per "
                  "`kranial ticket schema`). 2. Run `kranial ticket lint "
                  "--file <ticket>` and a feasibility check against context "
                  "and tools; stop before dispatch if the ticket cannot fit "
                  "or tools are missing. 3. Create or confirm the ticket "
                  "with `kranial add-ticket --ticket <id> --assignee <named "
                  "seat> [--instructions \"<verbatim>\"]`, then dispatch to "
                  "exactly one named worker or decomposer. When a ticket states its own TTL "
                  "(known generation/sleep work), the worker passes `ttl_seconds` / "
                  "`--ttl-seconds` on claim and on every heartbeat and checkpoint renewal; "
                  "state the TTL in the ticket and verify the claim used it — never rely "
                  "on the 900 s default or `KRANIAL_LEASE_TTL_SECONDS` for a single ticket. "
                  "4. Verify the "
                  "return from disk: `kranial packet --ticket <id> --json`, "
                  "bounded `kranial ticket checkpoints --ticket <id> "
                  "--limit N`, evidence, hashes, diffs, and tests against "
                  "the acceptance check - separate claim from independent "
                  "verification. 5. Retry at most the ticketed surgical "
                  "retries (default 3 after the initial attempt, each "
                  "naming the failed check and what must stay unchanged), "
                  "then escalate a repeated defect, canon, method, "
                  "spending, batch, promotion, merge, visual approval, "
                  "ambiguity, conflict, or secret upward. "
                  "6. Heartbeat-reading: before escalating or reclaiming a silent ticket,"
                  " read `kranial packet --ticket <id> --json` and compare the lease"
                  " `heartbeat_at`/`expires_at` against the latest checkpoint `created_at`;"
                  " a fresh heartbeat — `heartbeat_at` within the ticket's TTL and the lease"
                  " unexpired — with no new checkpoint means a long silent step, so leave"
                  " the ticket alone; only a heartbeat/checkpoint stale beyond the ticket's"
                  " TTL (lease expired) is stalled, so escalate with the packet and"
                  " checkpoint history — never reclaim or escalate on silence alone."
                  " Stop at the "
                  "named gate: inspector records REVIEWER first and the "
                  "human records the final gate; the orchestrator records "
                  "no gate, dispatch and return-check are not a gate, and "
                  "no production work is executed here. Invent nothing: "
                  "omit or use null for unknown hash, path, or evidence "
                  "values; hashes come only from tools that compute them "
                  "from file bytes; acceptance is a check or criterion "
                  "unless a source hash is pinned from evidence; escalate "
                  "when a required tool is missing. Single marker block, "
                  "role=orchestrator: router is an optional layer only "
                  "for complex multi-channel/department setups, not a "
                  "forced sub-pass; a router records the routing flow in "
                  "the DB, and the harness transports the ticket.")
        self.assertEqual(m.STANDARD_ROLE_TEMPLATES["orchestrator"], pinned)
        self.assertEqual(k.ROLE_CONTRACTS["orchestrator"]["soul_block"], pinned)
        # Version word only: hash recomputes at v2 over the same text.
        self.assertEqual(m.role_template_hash("orchestrator"),
                         hashlib.sha256(
                             f"role=orchestrator\ntemplate=2\n{pinned}"
                             .encode()).hexdigest())

    # -- 12. ticket list ---------------------------------------------------
    def test_ticket_list_open_parents(self):
        self._add_parent()
        fence = self._claim("T-P-ALPHA")
        self._first_parent_checkpoint("T-P-ALPHA", fence)
        listed = self._list_json("--assignee", "orch-1", "--status", "OPEN")
        self.assertEqual(len(listed), 1)
        t = listed[0]
        self.assertEqual(t["id"], "T-P-ALPHA")
        self.assertEqual(t["status"], "OPEN")
        self.assertEqual(t["original_instructions_sha256"],
                         hashlib.sha256(ORDER.encode("utf-8")).hexdigest())
        self.assertIsNone(t["closed_date"])
        self.assertEqual(t["latest_checkpoint_ticket_kind"], "parent")
        self.assertEqual(self._list_json("--assignee", "worker-1",
                                         "--status", "OPEN"), [])
        res = run_cli("ticket", "list", "--assignee", "orch-1",
                      "--status", "OPEN", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("T-P-ALPHA", res.stdout)


if __name__ == "__main__":
    unittest.main()
