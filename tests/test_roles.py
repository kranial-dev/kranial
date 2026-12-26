#!/usr/bin/env python3
"""Role contracts, novice/veteran topology, gated apply, ticket lint.

T-KRANIAL-ROLES-TOPOLOGY. Roles are contracts, not required seats; no
migration — roles live in the existing agent_profile.role column. No
live DB touched: every test runs on a temp scratch DB.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, str(ROOT / "kranial.py"),
                           "--db", str(db), *argv],
                          capture_output=True, text=True)


GOOD_TICKET = """\
[T-EXAMPLE-1] [Assignee: Sherry]
- Attempt: v1 initial
- Working folder: D:\\Agents\\Shared\\jobs\\2026-12-26\\T-EXAMPLE-1\\
- Inputs: src/example.py
- Deliverable: src/example.py (updated)
- Constraints: stdlib only, one deliverable
- Prior failures: none
- Must remain unchanged: none
- Acceptance Check: python -m unittest discover -s tests
- Gate: return to Mica inspection
"""


class RolesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _add_agent(self, seat_id, role="", model="m1"):
        res = run_cli("agent", "add", "--seat-id", seat_id,
                      "--role", role, "--model", model, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def _stored_role(self, seat_id):
        with k.db_conn(self.db) as conn:
            return conn.execute(
                "SELECT role FROM agent_profile WHERE seat_id = ?",
                (seat_id,)).fetchone()["role"]

    # -- contracts ------------------------------------------------------
    def test_five_role_contracts_router_only_optional(self):
        self.assertEqual(list(k.ROLE_CONTRACTS),
                         ["decomposer", "worker", "inspector",
                          "gatekeeper", "router"])
        for name, c in k.ROLE_CONTRACTS.items():
            self.assertTrue(c["does"] and c["does_not"] and c["soul_block"],
                            name)
            self.assertIn(name, (c["soul_block"] or "").lower(), name)
        self.assertTrue(k.ROLE_CONTRACTS["router"]["optional"])
        self.assertEqual([n for n, c in k.ROLE_CONTRACTS.items()
                          if not c["optional"]],
                         ["decomposer", "worker", "inspector", "gatekeeper"])

    def test_worker_never_records_own_gate_and_human_final_gate(self):
        worker = k.ROLE_CONTRACTS["worker"]
        self.assertTrue(any("Record its own acceptance gate" in d
                            for d in worker["does_not"]))
        gatekeeper = k.ROLE_CONTRACTS["gatekeeper"]
        self.assertIn("never self-recorded", gatekeeper["summary"])
        self.assertTrue(k.novice_topology()["human_final_gate"])

    def test_roles_list_and_show_cli(self):
        res = run_cli("roles", "list", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = json.loads(res.stdout)
        self.assertEqual([r["role"] for r in rows], list(k.ROLE_CONTRACTS))
        res = run_cli("roles", "show", "--role", "inspector", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Inspector:", res.stdout)
        self.assertIn("MICA", res.stdout)

    # -- novice ---------------------------------------------------------
    def test_novice_single_model_gate_separation(self):
        topo = k.novice_topology()
        self.assertEqual((topo["seats"], topo["models"]), (1, 1))
        self.assertTrue(topo["human_final_gate"])
        self.assertEqual(topo["optional_roles_omitted"], ["router"])
        self.assertEqual(len(topo["setup_steps"]), 7)
        self.assertTrue(any("ticket lint" in s for s in topo["setup_steps"]))
        self.assertTrue(any("Soul" in s for s in topo["setup_steps"]))
        res = run_cli("roles", "topology", "--mode", "novice", "--json",
                      db=self.db)
        self.assertEqual(json.loads(res.stdout)["mode"], "novice")

    # -- veteran --------------------------------------------------------
    def test_veteran_detect_proposes_and_reports_gaps(self):
        self._add_agent("Mica", role="QA gate", model="m2")
        self._add_agent("Sherry", role="", model="m1")
        self._add_agent("Carrie", role="decomposer", model="m3")
        prop = k.veteran_proposal([
            {"seat_id": "Mica", "display_name": "Mica", "role": "QA gate",
             "model": "m2"},
            {"seat_id": "Sherry", "display_name": "Sherry", "role": "",
             "model": "m1"},
            {"seat_id": "Carrie", "display_name": "Carrie",
             "role": "decomposer", "model": "m3"},
        ])
        by_seat = {p["seat_id"]: p["proposed_role"] for p in prop["proposal"]}
        self.assertEqual(by_seat, {"Mica": "inspector", "Sherry": "worker",
                                   "Carrie": "decomposer"})
        self.assertIn("gatekeeper", prop["gaps"])
        self.assertTrue(prop["multi_seat"] and prop["router_optional"])
        res = run_cli("roles", "topology", "--mode", "veteran", "--json",
                      db=self.db)
        data = json.loads(res.stdout)
        self.assertEqual(data["detected_seats"], 3)
        self.assertEqual({p["seat_id"]: p["proposed_role"]
                          for p in data["proposal"]}, by_seat)

    def test_apply_is_gated_dry_run_default_and_confirm_writes(self):
        self._add_agent("Sherry", role="worker")
        mapping = Path(self.tmp.name) / "mapping.json"
        mapping.write_text(json.dumps({"Sherry": "inspector"}),
                           encoding="utf-8")
        # Default and --dry-run write nothing.
        for extra in ([], ["--dry-run"]):
            res = run_cli("roles", "apply", "--mapping-json", str(mapping),
                          *extra, db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("worker -> inspector", res.stdout)
            self.assertEqual(self._stored_role("Sherry"), "worker")
        res = run_cli("roles", "apply", "--mapping-json", str(mapping),
                      "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._stored_role("Sherry"), "inspector")
        # Both flags together and unknown seats/roles are rejected.
        self.assertNotEqual(run_cli(
            "roles", "apply", "--mapping-json", str(mapping),
            "--dry-run", "--confirm", db=self.db).returncode, 0)
        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text(json.dumps({"Sherry": "wizard"}), encoding="utf-8")
        self.assertNotEqual(run_cli("roles", "apply", "--mapping-json",
                                    str(bad), "--confirm",
                                    db=self.db).returncode, 0)
        ghost = Path(self.tmp.name) / "ghost.json"
        ghost.write_text(json.dumps({"Ghost": "worker"}), encoding="utf-8")
        self.assertNotEqual(run_cli("roles", "apply", "--mapping-json",
                                    str(ghost), "--confirm",
                                    db=self.db).returncode, 0)

    # -- ticket lint / schema -------------------------------------------
    def test_ticket_lint_accepts_atomic_ticket(self):
        self.assertTrue(k.lint_ticket_text(GOOD_TICKET)["ok"])
        path = Path(self.tmp.name) / "ticket.txt"
        path.write_text(GOOD_TICKET, encoding="utf-8")
        res = run_cli("ticket", "lint", "--file", str(path), "--json",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(json.loads(res.stdout)["ok"])

    def test_ticket_lint_names_every_missing_field(self):
        result = k.lint_ticket_text("[T-X] vague request, no structure")
        self.assertFalse(result["ok"])
        self.assertTrue(any("Assignee" in e for e in result["errors"]))
        self.assertTrue(any("Acceptance Check" in e for e in result["errors"]))
        self.assertTrue(any("Gate" in e for e in result["errors"]))
        path = Path(self.tmp.name) / "thin.txt"
        path.write_text("[T-X] vague", encoding="utf-8")
        res = run_cli("ticket", "lint", "--file", str(path), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR", res.stdout)

    def test_roles_doc_covers_contracts_and_both_topologies(self):
        doc = (ROOT / "ROLES.md").read_text(encoding="utf-8")
        for role in k.ROLE_CONTRACTS:
            self.assertIn(role, doc, role)
        self.assertIn("Roles are contracts, not required seats", doc)
        self.assertIn("single-model", doc)
        self.assertIn("human final gate", doc.lower())
        self.assertIn("roles apply --mapping-json", doc)
        self.assertIn("Apache-2.0", doc)
        self.assertIn("ticket lint", doc)

    def test_ticket_schema_lists_all_fields(self):
        res = run_cli("ticket", "schema", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["fields"],
                         [label for label, _ in k.TICKET_FIELDS])
        self.assertIn("[T-XXX] [Assignee:", data["template"])


if __name__ == "__main__":
    unittest.main()
