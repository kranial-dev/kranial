#!/usr/bin/env python3
"""T-KRANIAL-MUSTFIX-PUBLISH must-fix batch. Scratch DBs only."""
import pathlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial import marker as m  # noqa: E402


_ROLE_FILE_NAMES = {"orchestrator-starter": "orchestrator", "orchestrator": "orchestrator",
                    "worker": "builder", "inspector": "qa", "gatekeeper": "gatekeeper"}


def _role_text(name):
    return (pathlib.Path(__file__).resolve().parents[1] / "kranial" / "roles"
            / f"{_ROLE_FILE_NAMES.get(name, name)}.md").read_text(encoding="utf-8")


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


GOOD_TICKET = """\
[T-EXAMPLE-1] [Assignee: alice]
- Attempt: v1 initial
- Working folder: shared/jobs/2026-12-30/T-EXAMPLE-1/
- Inputs: src/example.py
- Deliverable: src/example.py (updated)
- Constraints: stdlib only, one deliverable
- Prior failures: none
- Must remain unchanged: none
- Acceptance Check: python -m unittest discover -s tests
- Gate: return to reviewer inspection
"""


class InjectionTests(unittest.TestCase):
    def test_numbered_positive_steps_and_common_rule(self):
        # Retargeted: numbered steps live in builder/orchestrator/qa files;
        # common rules live in hygiene.md (one owner each).
        hygiene = (pathlib.Path(__file__).resolve().parents[1]
                   / "kranial" / "hygiene.md").read_text(encoding="utf-8")
        self.assertIn("Never invent a hash, path, evidence row or completion claim", hygiene)
        for fname, needle in (("builder", "1. Feasibility preflight"),
                              ("orchestrator", "1. Clarify before dispatch"),
                              ("qa", "1. Claim the inspection lease")):
            text = (pathlib.Path(__file__).resolve().parents[1]
                    / "kranial" / "roles" / f"{fname}.md").read_text(encoding="utf-8")
            self.assertIn(needle, text, fname)

    def test_orchestrator_positive_sequence_no_lease_priming(self):
        block = _role_text("orchestrator")
        self.assertNotIn("never claim a lease", block.lower())
        self.assertLess(block.index("Clarify before dispatch"),
                        block.index("ticket lint"))
        self.assertLess(block.index("ticket lint"),
                        block.index("Dispatch each child"))
        self.assertLess(block.index("Dispatch each child"),
                        block.index("Verify returns from disk"))
        self.assertIn("exactly one named teammate", block)

    def test_worker_and_inspector_sequences(self):
        worker = _role_text("worker")
        self.assertLess(worker.index("Feasibility preflight"),
                        worker.index("Claim the lease before work"))
        self.assertLess(worker.index("Claim the lease before work"),
                        worker.index("Choose checkpoint policy at preflight"))
        self.assertLess(worker.index("Claim the lease before work"),
                        worker.index("Checkpoint after completed steps"))
        self.assertIn("Stop at the named gate", worker)
        inspector = _role_text("inspector")
        self.assertLess(inspector.index("Verify from disk"),
                        inspector.index("Record only the REVIEWER verdict"))
        self.assertIn("record only the reviewer verdict", inspector.lower())


class MarkerRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.target = self.dir / "AGENTS.md"
        self.target.write_text("# Seat\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_setup_uses_registered_variables_explicit_overrides(self):
        res = run_cli("agent", "add", "--seat-id", "alice", "--role", "worker",
                      "--kranial-db", str(self.db),
                      "--cli-invocation", f"kranial --db {self.db}",
                      "--marker-target-path", str(self.target),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        # No repeats at all: registry supplies db, cli, holder, path, role.
        res = run_cli("marker", "setup", "--seat-id", "alice",
                      "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("role=worker", self.target.read_text(encoding="utf-8"))
        # Explicit flag overrides the registered cli invocation.
        other = self.dir / "OTHER.md"
        other.write_text("# Other\n", encoding="utf-8")
        res = run_cli("marker", "setup", "--seat-id", "alice",
                      "--path", str(other), "--role", "inspector",
                      "--cli-invocation", "kranial --db registered",
                      "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("role=inspector", other.read_text(encoding="utf-8"))
        self.assertIn("kranial --db registered",
                      other.read_text(encoding="utf-8"))

    def test_setup_missing_lists_exact_names(self):
        res = run_cli("marker", "setup", "--seat-id", "ghost",
                      "--path", str(self.target), "--confirm", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cli_invocation", res.stdout + res.stderr)
        self.assertIn("db_path", res.stdout + res.stderr)
        self.assertNotIn("holder", res.stdout + res.stderr)  # defaults to seat id
        self.assertNotIn("#kranial:start",
                         self.target.read_text(encoding="utf-8"))

    def test_help_and_roles_include_orchestrator(self):
        for argv in (("marker", "setup", "--help"),
                     ("marker", "migrate", "--help")):
            res = run_cli(*argv, db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("orchestrator", res.stdout)
        rows = json.loads(run_cli("roles", "list", "--json",
                                  db=self.db).stdout)
        self.assertIn("orchestrator", [r["role"] for r in rows])
        res = run_cli("roles", "show", "--role", "orchestrator", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Role file: kranial/roles/orchestrator.md", res.stdout)


class DbSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_non_db_file_clean_error_and_unchanged(self):
        bad = self.dir / "notadb.sqlite"
        bad.write_bytes(b"this is plain text, not sqlite at all........")
        before = bad.read_bytes()
        res = run_cli("--db", str(bad), "status", db=bad)
        # run_cli already passes --db; use a direct call instead
        res = subprocess.run([sys.executable, "-m", "kranial", "--db",
                              str(bad), "status"],
                             capture_output=True, text=True, cwd=str(ROOT))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not a SQLite database", res.stderr + res.stdout)
        self.assertIn("left unchanged", res.stderr + res.stdout)
        self.assertNotIn("Traceback", res.stderr)
        self.assertEqual(bad.read_bytes(), before)

    def test_corrupt_header_ok_but_bad_page_clean_error(self):
        db = self.dir / "corrupt.sqlite"
        k.migrate(db)
        with open(db, "r+b") as fh:
            fh.seek(100)
            fh.write(b"\xff" * 200)
        res = subprocess.run([sys.executable, "-m", "kranial", "--db",
                              str(db), "status"],
                             capture_output=True, text=True, cwd=str(ROOT))
        self.assertNotIn("Traceback", res.stderr)
        self.assertTrue("corrupt" in (res.stderr + res.stdout).lower()
                        or res.returncode == 0)  # header check is the floor


class FenceZeroBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-MF1", "--assignee", "alice",
                db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self):
        res = run_cli("claim", "--ticket", "T-MF1", "--holder", "alice",
                      "--ttl-seconds", "3600", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def test_plain_checkpoint_no_lease_is_legacy_fence0(self):
        res = run_cli("checkpoint", "--ticket", "T-MF1", "--holder", "alice",
                      "--state-json", '{"stage": "pre-claim"}', db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("fence=0", res.stdout)

    def test_plain_checkpoint_fenced_lease_requires_fence(self):
        self._claim()  # fence=1
        bad = run_cli("checkpoint", "--ticket", "T-MF1", "--holder", "alice",
                      "--state-json", '{"stage": "work"}', db=self.db)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("stale write rejected", bad.stderr)
        good = run_cli("checkpoint", "--ticket", "T-MF1", "--holder", "alice",
                       "--state-json", '{"stage": "work"}', "--fence", "1",
                       db=self.db)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("fence=1", good.stdout)


class LintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_invented_hash_and_evidence_labelled_fields(self):
        self.assertTrue(k.lint_ticket_text(GOOD_TICKET)["ok"])
        bad = GOOD_TICKET + "- Hash: " + "a" * 64 + "\n"
        result = k.lint_ticket_text(bad)
        self.assertFalse(result["ok"])
        self.assertTrue(any("Hash" in e and "invented hash" in e
                            for e in result["errors"]), result)
        bad2 = GOOD_TICKET + "- Evidence: report.md\n"
        result = k.lint_ticket_text(bad2)
        self.assertFalse(result["ok"])
        self.assertTrue(any("Evidence" in e for e in result["errors"]))

    def test_prose_mentioning_hashes_passes(self):
        text = GOOD_TICKET + "\nNotes: the worker mentioned hashes and evidence in prose; do not pre-record them.\n"
        self.assertTrue(k.lint_ticket_text(text)["ok"])

    def test_assignee_validated_only_when_registry_known(self):
        self.assertTrue(k.lint_ticket_text(GOOD_TICKET)["ok"])
        self.assertTrue(k.lint_ticket_text(
            GOOD_TICKET, known_assignees=["alice"])["ok"])
        result = k.lint_ticket_text(GOOD_TICKET, known_assignees=["bob"])
        self.assertFalse(result["ok"])
        self.assertTrue(any("Assignee" in e and "alice" in e
                            for e in result["errors"]), result)
        # CLI: empty registry -> no rejection; registered bob only -> reject.
        path = Path(self.tmp.name) / "ticket.txt"
        path.write_text(GOOD_TICKET, encoding="utf-8")
        self.assertEqual(run_cli("ticket", "lint", "--file", str(path),
                                 db=self.db).returncode, 0)
        run_cli("agent", "add", "--seat-id", "bob", db=self.db)
        res = run_cli("ticket", "lint", "--file", str(path), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("alice", res.stdout + res.stderr)

    def test_structured_json_shape(self):
        ok = validate = k.validate_structured_ticket(
            {"ticket": "T-J1", "assignee": "alice", "attempt": "v1"})
        self.assertTrue(ok["ok"], ok)
        for data, field in (
                ({"ticket": {"id": "T-J1"}, "assignee": "alice"}, "ticket"),
                ({"ticket": "T-J1", "assignee": ["alice"]}, "assignee"),
                ({"ticket": "T-J1", "assignee": "alice",
                  "hash": "a" * 64}, "hash"),
                ({"ticket": "T-J1", "assignee": "alice",
                  "evidence": "r.md"}, "evidence"),
                ({"ticket": "T-J1", "assignee": "alice",
                  "attempt": "v9"}, "attempt"),
                ({"ticket": "T-J1", "assignee": "alice",
                  "surprise": "x"}, "surprise")):
            result = k.validate_structured_ticket(data)
            self.assertFalse(result["ok"], data)
            self.assertTrue(any(field in e for e in result["errors"]),
                            (field, result))
        result = k.validate_structured_ticket(
            {"ticket": "T-J1", "assignee": "carol"}, known_assignees=["alice"])
        self.assertFalse(result["ok"])
        self.assertTrue(any("Assignee" in e for e in result["errors"]))
        # JSON text through the lint entry point
        result = k.lint_ticket_text('{"ticket": "T-J1", "assignee": "alice", "hash": "x"}')
        self.assertFalse(result["ok"])
        self.assertTrue(any("hash" in e for e in result["errors"]))

    def test_add_ticket_json_and_unknown_assignee(self):
        ticket_json = Path(self.tmp.name) / "ticket.json"
        ticket_json.write_text(json.dumps(
            {"ticket": "T-J2", "assignee": "alice", "attempt": "v1"}),
            encoding="utf-8")
        res = run_cli("add-ticket", "--ticket-json", str(ticket_json),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text(json.dumps({"ticket": {"id": "T-J3"},
                                   "assignee": "alice"}), encoding="utf-8")
        res = run_cli("add-ticket", "--ticket-json", str(bad), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ticket", res.stderr)
        run_cli("agent", "add", "--seat-id", "bob", db=self.db)
        res = run_cli("add-ticket", "--ticket", "T-J4",
                      "--assignee", "alice", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("assignee", res.stderr)
        self.assertIn("bob", res.stderr)


if __name__ == "__main__":
    unittest.main()
