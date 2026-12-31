#!/usr/bin/env python3
"""Role contracts, novice/veteran topology, gated apply, ticket lint.

T-KRANIAL-ROLES-TOPOLOGY. Roles are contracts, not required seats; no
migration — roles live in the existing agent_profile.role column. No
live DB touched: every test runs on a temp scratch DB.
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial import marker as _marker  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


GOOD_TICKET = """\
[T-EXAMPLE-1] [Assignee: alice]
- Attempt: v1 initial
- Working folder: shared\\jobs\\2026-12-26\\T-EXAMPLE-1\\
- Inputs: src/example.py
- Deliverable: src/example.py (updated)
- Constraints: stdlib only, one deliverable
- Prior failures: none
- Must remain unchanged: none
- Acceptance Check: python -m unittest discover -s tests
- Gate: return to reviewer inspection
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
    def test_seven_role_contracts_router_and_orchestrator_optional(self):
        self.assertEqual(list(k.ROLE_CONTRACTS),
                         ["decomposer", "worker", "inspector",
                          "gatekeeper", "router", "orchestrator",
                          "orchestrator-starter"])
        for name, c in k.ROLE_CONTRACTS.items():
            self.assertTrue(c["does"] and c["does_not"] and c["soul_block"],
                            name)
            self.assertIn(name, (c["soul_block"] or "").lower(), name)
        self.assertTrue(k.ROLE_CONTRACTS["router"]["optional"])
        self.assertTrue(k.ROLE_CONTRACTS["orchestrator"]["optional"])
        self.assertIn("ticket-control-only advanced",
                      k.ROLE_CONTRACTS["orchestrator"]["summary"].lower())
        self.assertTrue(k.ROLE_CONTRACTS["orchestrator-starter"]["optional"])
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
        self.assertIn("REVIEWER", res.stdout)

    def test_orchestrator_starter_contract_and_proposal(self):
        starter = k.ROLE_CONTRACTS["orchestrator-starter"]
        self.assertTrue(starter["optional"])
        self.assertTrue(starter["soul_block"].startswith(
            "Orchestrator-starter: 1. "))
        for phrase in ("project run --home", "project_name", "project_home",
                       "never use a bare or legacy DB", "one-deliverable",
                       "ticket lint", "exactly one named worker",
                       "dependencies are verified", "parallel only when",
                       "bounded", "verify", "byte-exact", "byte count",
                       "sha256", "light", "batch", "standard",
                       "first checkpoint", "policy_reason", "surgical",
                       "Heartbeat-reading", "heartbeat_at", "expires_at"):
            self.assertIn(phrase, starter["soul_block"], phrase)
        self.assertEqual(starter["soul_block"],
                         _marker.STANDARD_ROLE_TEMPLATES["orchestrator-starter"])
        self.assertEqual(
            _marker.role_template_hash("orchestrator-starter"),
            hashlib.sha256(
                ("role=orchestrator-starter\ntemplate=" + str(_marker.TEMPLATE_VERSION) + "\n"
                 + starter["soul_block"]).encode("utf-8")).hexdigest())
        self.assertEqual(
            k._propose_role({"role": "starter lead",
                             "display_name": "Starter"}),
            "orchestrator-starter")
        self.assertEqual(
            k._propose_role({"role": "", "display_name": "orchestrator"}),
            "orchestrator")

    def test_orchestrator_starter_roles_show_cli(self):
        res = run_cli("roles", "show", "--role", "orchestrator-starter",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Orchestrator-starter: 1. ", res.stdout)
        self.assertIn("project run --home", res.stdout)
        res = run_cli("marker", "setup", "--help", db=self.db)
        self.assertIn("orchestrator-starter", res.stdout)
        res = run_cli("marker", "migrate", "--help", db=self.db)
        self.assertIn("orchestrator-starter", res.stdout)

    # -- novice ---------------------------------------------------------
    def test_novice_single_model_gate_separation(self):
        topo = k.novice_topology()
        self.assertEqual((topo["seats"], topo["models"]), (1, 1))
        self.assertTrue(topo["human_final_gate"])
        self.assertEqual(topo["optional_roles_omitted"],
                         ["router", "orchestrator", "orchestrator-starter"])
        self.assertEqual(len(topo["setup_steps"]), 7)
        self.assertTrue(any("ticket lint" in s for s in topo["setup_steps"]))
        self.assertTrue(any("Soul" in s for s in topo["setup_steps"]))
        res = run_cli("roles", "topology", "--mode", "novice", "--json",
                      db=self.db)
        self.assertEqual(json.loads(res.stdout)["mode"], "novice")

    # -- veteran --------------------------------------------------------
    def test_veteran_detect_proposes_and_reports_gaps(self):
        self._add_agent("reviewer", role="QA gate", model="m2")
        self._add_agent("alice", role="", model="m1")
        self._add_agent("lead", role="decomposer", model="m3")
        prop = k.veteran_proposal([
            {"seat_id": "reviewer", "display_name": "reviewer", "role": "QA gate",
             "model": "m2"},
            {"seat_id": "alice", "display_name": "alice", "role": "",
             "model": "m1"},
            {"seat_id": "lead", "display_name": "lead",
             "role": "decomposer", "model": "m3"},
        ])
        by_seat = {p["seat_id"]: p["proposed_role"] for p in prop["proposal"]}
        self.assertEqual(by_seat, {"reviewer": "inspector", "alice": "worker",
                                   "lead": "decomposer"})
        self.assertIn("gatekeeper", prop["gaps"])
        self.assertNotIn("orchestrator-starter", prop["gaps"])
        self.assertTrue(prop["multi_seat"] and prop["router_optional"])
        res = run_cli("roles", "topology", "--mode", "veteran", "--json",
                      db=self.db)
        data = json.loads(res.stdout)
        self.assertEqual(data["detected_seats"], 3)
        self.assertEqual({p["seat_id"]: p["proposed_role"]
                          for p in data["proposal"]}, by_seat)

    def test_apply_is_gated_dry_run_default_and_confirm_writes(self):
        self._add_agent("alice", role="worker")
        mapping = Path(self.tmp.name) / "mapping.json"
        mapping.write_text(json.dumps({"alice": "inspector"}),
                           encoding="utf-8")
        # Default and --dry-run write nothing.
        for extra in ([], ["--dry-run"]):
            res = run_cli("roles", "apply", "--mapping-json", str(mapping),
                          *extra, db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("worker -> inspector", res.stdout)
            self.assertEqual(self._stored_role("alice"), "worker")
        res = run_cli("roles", "apply", "--mapping-json", str(mapping),
                      "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._stored_role("alice"), "inspector")
        # Both flags together and unknown seats/roles are rejected.
        self.assertNotEqual(run_cli(
            "roles", "apply", "--mapping-json", str(mapping),
            "--dry-run", "--confirm", db=self.db).returncode, 0)
        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text(json.dumps({"alice": "wizard"}), encoding="utf-8")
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
        doc = (ROOT / "kranial" / "ROLES.md").read_text(encoding="utf-8")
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


class PresetsTests(RolesTests):
    """Guided setup presets (amendment): solo / small / large / custom.
    Every preset must carry seats/roles, Soul blocks, gate policy,
    hardware/model guidance, and a no-data-loss upgrade path."""

    def _preset(self, name):
        data = k.preset_topology(name)
        self.assertEqual(data["mode"], name)
        self.assertTrue(data["human_final_gate"], name)
        self.assertTrue(data["seats_roles"], name)
        self.assertTrue(data["soul_blocks"], name)
        self.assertTrue(data["gate_policy"], name)
        self.assertTrue(data["hardware_model"]["guidance"], name)
        self.assertTrue(data["hardware_model"]["model"], name)
        self.assertTrue(data["hardware_model"]["concurrency"], name)
        self.assertTrue(data["setup_steps"], name)
        self.assertIn("No data loss", data["upgrade"]["how"], name)
        self.assertIn("agent_profile.role", data["upgrade"]["how"], name)
        for entry in data["seats_roles"]:
            self.assertIn(entry["role"], list(k.ROLE_CONTRACTS) +
                          ["(proposed by heuristic, then confirmed)",
                           "gatekeeper (human only — paste into the human's "
                           "instructions, not the seat's)"], entry)
        for block in data["soul_blocks"]:
            role = block.split(" ")[0]
            self.assertIn(role, k.ROLE_CONTRACTS, (name, block))
            self.assertTrue(k.ROLE_CONTRACTS[role]["soul_block"], role)
        return data

    def test_three_presets_plus_custom(self):
        self.assertEqual(k.PRESET_ORDER, ["solo", "small", "large",
                                          "custom"])
        for name in k.PRESET_ORDER:
            self._preset(name)
        with self.assertRaises(ValueError):
            k.preset_topology("mega")

    def test_solo_one_seat_one_model_worker_router_omitted(self):
        data = self._preset("solo")
        self.assertEqual((data["seats"], data["models"]), (1, 1))
        seat_roles = {s["role"] for s in data["seats_roles"]}
        self.assertEqual(seat_roles, {"worker", "gatekeeper"})
        self.assertNotIn("router", [s["role"] for s in
                                    data["seats_roles"]])
        self.assertTrue(any("never records a gate" in g or
                            "never records" in g
                            for g in data["gate_policy"]))
        self.assertIn("MiniCPM5-2B", data["hardware_model"]["model"])
        self.assertEqual(data["upgrade"]["to"], "small")

    def test_small_three_distinct_seats_plus_human(self):
        data = self._preset("small")
        self.assertEqual(data["seats"], 3)
        seat_roles = [s["role"] for s in data["seats_roles"]]
        self.assertEqual(seat_roles[:3], ["decomposer", "worker",
                                          "inspector"])
        self.assertEqual(seat_roles[3], "gatekeeper")
        self.assertTrue(any("REVIEWER first" in g for g in
                            data["gate_policy"]))
        self.assertIn("Qwen3-14B", data["hardware_model"]["model"])
        self.assertEqual(data["upgrade"]["to"], "large")

    def test_large_parallel_pool_never_self_inspected(self):
        data = self._preset("large")
        self.assertGreaterEqual(data["min_seats"], 6)
        roles = [s["role"] for s in data["seats_roles"]]
        self.assertGreaterEqual(roles.count("worker"), 1)
        self.assertGreaterEqual(roles.count("inspector"), 2)
        self.assertIn("router", roles)
        self.assertIn("decomposer", roles)
        self.assertTrue(any("never checks a lane it worked" in g or
                            "never the producer" in g
                            for g in data["gate_policy"]))
        self.assertTrue(any("serialise" in g or "serial" in g
                            for g in data["gate_policy"]))
        self.assertEqual(data["upgrade"]["to"], "custom")

    def test_upgrade_chain_solo_small_large_custom(self):
        self.assertEqual(self._preset("solo")["upgrade"]["to"], "small")
        self.assertEqual(self._preset("small")["upgrade"]["to"], "large")
        self.assertEqual(self._preset("large")["upgrade"]["to"], "custom")
        self.assertEqual(self._preset("custom")["upgrade"]["to"], "custom")

    def test_preset_cli_modes_and_json(self):
        for mode in ("solo", "small", "large"):
            res = run_cli("roles", "topology", "--mode", mode, "--json",
                          db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["mode"], mode)
            self.assertIn("seats_roles", data)
        res = run_cli("roles", "topology", "--mode", "small", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Small orchestrated team", res.stdout)
        self.assertIn("Seats / roles", res.stdout)
        self.assertIn("Upgrade -> large", res.stdout)
        # custom reads the DB like veteran, plus the preset block
        self._add_agent("alice", role="worker", model="m1")
        res = run_cli("roles", "topology", "--mode", "custom", "--json",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["mode"], "custom")
        self.assertEqual(data["detected_seats"], 1)
        self.assertEqual(data["preset"]["label"], "Custom / veteran mapping")

    def test_preset_doc_covers_all_presets(self):
        doc = (ROOT / "kranial" / "ROLES.md").read_text(encoding="utf-8")
        for name in ("solo model worker", "small orchestrated team",
                     "large parallel team", "custom / veteran mapping"):
            self.assertIn(name, doc.lower(), name)
        self.assertIn("never loses data", doc)
        self.assertIn("VRAM_TIERS", doc)
        for heading in ("Seats/roles", "Soul blocks", "Gate policy",
                        "Hardware/model", "Upgrade"):
            self.assertIn(heading, doc)


class LeanTemplateSyncTests(unittest.TestCase):
    """T-KRANIAL-OVERHEAD-4: every standard template is byte-identical
    in ROLE_CONTRACTS and STANDARD_ROLE_TEMPLATES, hash-pinned, and
    keeps its role-exclusive positive numbered steps."""

    def test_all_templates_synced_and_hash_pinned(self):
        self.assertEqual(list(_marker.STANDARD_ROLE_TEMPLATES),
                         list(k.ROLE_CONTRACTS))
        for name, template in _marker.STANDARD_ROLE_TEMPLATES.items():
            self.assertEqual(template, k.ROLE_CONTRACTS[name]["soul_block"], name)
            self.assertEqual(_marker.role_template_hash(name),
                             hashlib.sha256(
                                 f"role={name}\ntemplate={_marker.TEMPLATE_VERSION}\n{template}"
                                 .encode()).hexdigest(), name)
            self.assertTrue(template.startswith(name.capitalize()), name)
            self.assertIn("1. ", template, name)
            self.assertNotIn("before any long", template, name)
            self.assertNotIn("before every long", template, name)

    def test_heartbeat_reading_lines_verbatim_and_synced(self):
        orch = k.ROLE_CONTRACTS["orchestrator"]["soul_block"]
        starter = k.ROLE_CONTRACTS["orchestrator-starter"]["soul_block"]
        self.assertIn(
            "6. Heartbeat-reading: before escalating or reclaiming a "
            "silent ticket, read `kranial packet --ticket <id> --json` and "
            "compare the lease `heartbeat_at`/`expires_at` against the "
            "latest checkpoint `created_at`", orch)
        self.assertIn("never reclaim or escalate on silence alone", orch)
        self.assertIn(
            "8a. Heartbeat-reading: before escalating or reclaiming a "
            "silent child ticket, read `kranial packet --ticket <id> --json` "
            "and compare the child's lease `heartbeat_at`/`expires_at` "
            "against its latest checkpoint `created_at`", starter)
        self.assertIn("warn before reclaiming", starter)
        self.assertEqual(orch, _marker.STANDARD_ROLE_TEMPLATES["orchestrator"])
        self.assertEqual(starter,
                         _marker.STANDARD_ROLE_TEMPLATES["orchestrator-starter"])

    def test_role_exclusive_forms_survive(self):
        worker = k.ROLE_CONTRACTS["worker"]["soul_block"]
        self.assertIn("Checkpoint per the chosen policy, never "
                      "mid-step and never before compaction", worker)
        self.assertIn("--evidence-file", worker)
        self.assertIn("--policy light|batch|standard", worker)
        self.assertNotIn("strict", worker)
        self.assertIn("Choose the checkpoint policy at preflight", worker)
        self.assertIn("policy_reason", worker)
        self.assertIn("Uncertain: default `standard`", worker)
        self.assertIn("kranial packet --ticket", worker)
        self.assertNotIn("never claim a lease",
                         k.ROLE_CONTRACTS["orchestrator"]["soul_block"].lower())
        self.assertIn("Consult mode (read-only)",
                      k.ROLE_CONTRACTS["gatekeeper"]["soul_block"])


if __name__ == "__main__":
    unittest.main()
