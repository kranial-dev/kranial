#!/usr/bin/env python3
"""Ticket structure (schema v12, T-KRANIAL-STRUCTURE-1A). Scratch DBs only.

Covers: MIGRATIONS registration + user_version=12, exact 8 column specs
and defaults, idx_ticket_parent / parent FK RESTRICT, true v11 fixture
migrated twice (idempotence, existing-row defaults, single version-12
schema_migrations row), add-ticket CLI flags, depends_on validation,
explicit-only re-register, --ticket-json flat-string-only, and
_has_column guards on a pre-v12 DB.
"""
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


def run_cli(*argv, db):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT), env=env)


def _cols(conn, table):
    # name -> (type, notnull, dflt_value)
    return {r[1]: (r[2], r[3], r[4]) for r in conn.execute(f"PRAGMA table_info({table})")}


class StructureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_v11(self):
        """True v11 DB by hand (migrations 1..11), with a ticket and a
        ticket_gate row that predate v12."""
        for version, path in k.MIGRATIONS[:11]:
            with k.db_conn(self.db) as conn:
                conn.executescript(path.read_text(encoding="utf-8"))
                conn.execute("INSERT OR IGNORE INTO schema_migrations"
                             " (version, applied_at) VALUES (?, ?)",
                             (version, "2026-12-26T00:00:00+08:00"))
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee, "
                         "attempt, status) VALUES ('T-V11', '2026-12-30', "
                         "'alice', 'v1', 'OPEN')")
            conn.execute("INSERT INTO ticket_gate (ticket_id, gate, inspector,"
                         " outcome, at) VALUES ('T-V11', 'REVIEWER', 'reviewer',"
                         " 'APPROVED', '2026-12-30T10:00:00+08:00')")
            conn.commit()
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 11)
            self.assertNotIn("kind", _cols(conn, "ticket"))
            self.assertNotIn("inspector_id", _cols(conn, "ticket_gate"))

    def _row(self, ticket_id):
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT * FROM ticket WHERE id = ?",
                               (ticket_id,)).fetchone()
            return dict(row) if row else None

    # -- migration ----------------------------------------------------------

    def test_migration_registered_and_user_version_13(self):
        self.assertIn((12, k.SQL_DIR / "0012_structure.sql"), k.MIGRATIONS)
        self.assertEqual(k.migrate(self.db)[-1], 13)
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM schema_migrations "
                             "WHERE version = 12").fetchone()[0], 1)
            self.assertEqual(k.migrate(self.db), [])

    def test_column_specs_exact(self):
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            ticket = _cols(conn, "ticket")
            self.assertEqual(ticket["parent_id"], ("TEXT", 0, None))
            self.assertEqual(ticket["kind"], ("TEXT", 1, "'task'"))
            self.assertEqual(ticket["depends_on"], ("TEXT", 1, "'[]'"))
            self.assertEqual(ticket["deliverable"], ("TEXT", 1, "''"))
            self.assertEqual(ticket["auto_close"], ("INTEGER", 1, "0"))
            self.assertEqual(ticket["supersedes"], ("TEXT", 1, "''"))
            self.assertEqual(ticket["schedule_routine_id"], ("TEXT", 1, "''"))
            self.assertEqual(_cols(conn, "ticket_gate")["inspector_id"],
                             ("TEXT", 0, None))
            indexes = {r[1]: r[2] for r in conn.execute("PRAGMA index_list(ticket)")}
            self.assertIn("idx_ticket_parent", indexes)
            self.assertEqual(
                [r[2] for r in conn.execute("PRAGMA index_info(idx_ticket_parent)")],
                ["parent_id"])
            fk = [tuple(r) for r in conn.execute("PRAGMA foreign_key_list(ticket)")
                  if r[3] == "parent_id"]
            self.assertEqual(len(fk), 1)
            self.assertEqual((fk[0][2], fk[0][4], fk[0][6]), ("ticket", "id", "RESTRICT"))
            # CHECKs enforced by the schema itself.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO ticket (id, created_date, assignee, kind)"
                             " VALUES ('T-KBAD', '2027-01-01', 'alice', 'bogus')")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO ticket (id, created_date, assignee, auto_close)"
                             " VALUES ('T-ABAD', '2027-01-01', 'alice', 2)")

    def test_v11_to_v12_idempotent_existing_row_defaults(self):
        self._seed_v11()
        self.assertEqual(k.migrate(self.db), [12, 13])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            row = dict(conn.execute(
                "SELECT parent_id, kind, depends_on, deliverable, auto_close,"
                " supersedes, schedule_routine_id FROM ticket WHERE id = 'T-V11'").fetchone())
            self.assertEqual(row, {"parent_id": None, "kind": "task",
                                   "depends_on": "[]", "deliverable": "",
                                   "auto_close": 0, "supersedes": "",
                                   "schedule_routine_id": ""})
            self.assertEqual(
                conn.execute("SELECT inspector_id FROM ticket_gate "
                             "WHERE ticket_id = 'T-V11'").fetchone()[0], None)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM schema_migrations "
                             "WHERE version = 12").fetchone()[0], 1)
        # Second migrate() is a no-op via the user_version guard.
        self.assertEqual(k.migrate(self.db), [])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM schema_migrations "
                             "WHERE version = 12").fetchone()[0], 1)
        # New ticket on the migrated DB also gets the defaults.
        self.assertEqual(run_cli("add-ticket", "--ticket", "T-NEW",
                                 "--assignee", "alice", db=self.db).returncode, 0)
        row = self._row("T-NEW")
        self.assertEqual((row["kind"], row["depends_on"], row["auto_close"],
                          row["parent_id"]), ("task", "[]", 0, None))

    # -- add-ticket flags ----------------------------------------------------

    def test_add_ticket_structure_flags(self):
        k.migrate(self.db)
        self.assertEqual(run_cli("add-ticket", "--ticket", "T-PARENT",
                                 "--assignee", "alice", "--kind", "parent",
                                 db=self.db).returncode, 0)
        res = run_cli("add-ticket", "--ticket", "T-CHILD", "--assignee", "alice",
                      "--parent-id", "T-PARENT", "--kind", "qa",
                      "--depends-on", '["T-PARENT"]', "--deliverable", "out.md",
                      "--auto-close", "1", "--supersedes", "T-OLD",
                      "--schedule-routine-id", "routine-1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        row = self._row("T-CHILD")
        self.assertEqual((row["parent_id"], row["kind"], row["deliverable"],
                          row["auto_close"], row["supersedes"],
                          row["schedule_routine_id"]),
                         ("T-PARENT", "qa", "out.md", 1, "T-OLD", "routine-1"))
        self.assertEqual(json.loads(row["depends_on"]), ["T-PARENT"])
        self.assertEqual(self._row("T-PARENT")["kind"], "parent")

    def test_add_ticket_defaults(self):
        k.migrate(self.db)
        self.assertEqual(run_cli("add-ticket", "--ticket", "T-PLAIN",
                                 "--assignee", "alice", db=self.db).returncode, 0)
        row = self._row("T-PLAIN")
        self.assertEqual((row["parent_id"], row["kind"], row["depends_on"],
                          row["deliverable"], row["auto_close"],
                          row["supersedes"], row["schedule_routine_id"]),
                         (None, "task", "[]", "", 0, "", ""))

    def test_add_ticket_invalid_depends_on_and_kind(self):
        k.migrate(self.db)
        for value in ("not-json", '{"T-A": 1}', '["T-A", 1]', '[""]',
                      '["T-A", "T-A"]', '"T-A"'):
            res = run_cli("add-ticket", "--ticket", "T-BAD", "--assignee", "alice",
                          "--depends-on", value, db=self.db)
            self.assertNotEqual(res.returncode, 0, value)
            self.assertIsNone(self._row("T-BAD"), value)
        for argv in (("--kind", "bogus"), ("--auto-close", "2")):
            res = run_cli("add-ticket", "--ticket", "T-BAD", "--assignee",
                          "alice", *argv, db=self.db)
            self.assertNotEqual(res.returncode, 0, argv)
        # Empty array is valid.
        self.assertEqual(run_cli("add-ticket", "--ticket", "T-EMPTY",
                                 "--assignee", "alice", "--depends-on", "[]",
                                 db=self.db).returncode, 0)
        self.assertEqual(self._row("T-EMPTY")["depends_on"], "[]")

    def test_reregister_updates_explicit_only(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-A").returncode, 0)
        self.assertEqual(run_cli("add-ticket", "--ticket", "T-R", "--assignee",
                                 "alice", "--kind", "qa",
                                 "--depends-on", '["T-A"]', "--deliverable",
                                 "first.md", "--auto-close", "1",
                                 db=self.db).returncode, 0)
        res = run_cli("add-ticket", "--ticket", "T-R", "--assignee", "alice",
                      "--deliverable", "second.md", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        row = self._row("T-R")
        self.assertEqual((row["kind"], row["deliverable"], row["auto_close"]),
                         ("qa", "second.md", 1))
        self.assertEqual(json.loads(row["depends_on"]), ["T-A"])
        # No structure flags at all: unchanged.
        res = run_cli("add-ticket", "--ticket", "T-R", "--assignee", "alice",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(self._row("T-R")["deliverable"], "second.md")

    def test_ticket_json_stays_flat_string_only(self):
        k.migrate(self.db)
        base = {"ticket": "T-JSON", "assignee": "alice"}
        for extra in ({"kind": "task"}, {"depends_on": ["T-A"]},
                      {"auto_close": 1}, {"parent_id": "T-A"}):
            path = Path(self.tmp.name) / "ticket.json"
            path.write_text(json.dumps({**base, **extra}), encoding="utf-8")
            res = run_cli("add-ticket", "--ticket-json", str(path), db=self.db)
            self.assertNotEqual(res.returncode, 0, extra)
            self.assertIsNone(self._row("T-JSON"), extra)
        path = Path(self.tmp.name) / "ticket.json"
        path.write_text(json.dumps(base), encoding="utf-8")
        self.assertEqual(run_cli("add-ticket", "--ticket-json", str(path),
                                 db=self.db).returncode, 0)

    def test_pre_v12_add_ticket_has_column_guards(self):
        self._seed_v11()
        res = run_cli("add-ticket", "--ticket", "T-PRE", "--assignee", "alice",
                      "--parent-id", "T-V11", "--kind", "qa",
                      "--depends-on", '["T-V11"]', "--deliverable", "x.md",
                      "--auto-close", "1", "--supersedes", "T-0",
                      "--schedule-routine-id", "r0", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 11)
            self.assertNotIn("kind", _cols(conn, "ticket"))
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM ticket WHERE id = 'T-PRE'").fetchone())
        # Re-register on pre-v12 also writes no new columns and errors on none.
        res = run_cli("add-ticket", "--ticket", "T-PRE", "--assignee", "alice",
                      "--kind", "parent", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    # -- 1B: claim / close / children / rollup / retry / cancel --------------

    def _add(self, ticket, *extra):
        return run_cli("add-ticket", "--ticket", ticket, "--assignee",
                       "alice", *extra, db=self.db)

    def _claim_fence(self, ticket, holder="alice"):
        res = run_cli("claim", "--ticket", ticket, "--holder", holder,
                      "--ttl-seconds", "3600", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return int(re.search(r"fence=(\d+)", res.stdout).group(1))

    def _checkpoint(self, ticket, holder, fence, stage="work"):
        return run_cli("checkpoint", "--ticket", ticket, "--holder", holder,
                       "--state-json", json.dumps({"stage": stage}),
                       "--require-lease", "--fence", str(fence), db=self.db)

    def _gate(self, ticket, fence, outcome="APPROVED", gate="REVIEWER"):
        return run_cli("gate", "--ticket", ticket, "--gate", gate,
                       "--inspector", "reviewer", "--outcome", outcome,
                       "--fence", str(fence), db=self.db)

    def _rows(self, table, ticket):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE ticket_id = ?", (ticket,))]

    def _close_ticket(self, ticket, outcome="PASS", gate="REVIEWER"):
        fence = self._claim_fence(ticket)
        self.assertEqual(self._checkpoint(ticket, "alice", fence, stage="done").returncode, 0)
        self.assertEqual(self._gate(ticket, fence, gate=gate).returncode, 0)
        res = run_cli("close", "--ticket", ticket, "--holder", "alice",
                      "--outcome", outcome, "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return fence

    def _gated_parent(self, parent, gate="HUMAN"):
        fence = self._claim_fence(parent)
        self.assertEqual(self._checkpoint(parent, "alice", fence, stage="done").returncode, 0)
        res = self._gate(parent, fence, gate=gate)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return fence

    def test_claim_blocked_until_dependency_pass(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-DEP").returncode, 0)
        self.assertEqual(self._add("T-CHILD", "--depends-on",
                                   '["T-DEP"]').returncode, 0)
        res = run_cli("claim", "--ticket", "T-CHILD", "--holder", "alice",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("T-DEP", res.stderr + res.stdout)
        self.assertEqual(self._rows("lease", "T-CHILD"), [])
        # Unknown dependency is rejected at add-ticket.
        self.assertNotEqual(self._add("T-ORPHAN-DEP", "--depends-on",
                                   '["T-MISSING"]').returncode, 0)
        # Once the dependency is PASS, claim succeeds.
        self._close_ticket("T-DEP")
        self.assertEqual(self._claim_fence("T-CHILD"), 1)

    def test_parent_close_blocked_by_open_and_derived_child(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-PARENT", "--kind", "parent").returncode, 0)
        self.assertEqual(self._add("T-KID", "--parent-id", "T-PARENT").returncode, 0)
        fence = self._gated_parent("T-PARENT")
        res = run_cli("close", "--ticket", "T-PARENT", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("T-KID", res.stderr + res.stdout)
        self.assertEqual(self._row("T-PARENT")["status"], "OPEN")
        # Closing the child unblocks the parent.
        self._close_ticket("T-KID")
        res = run_cli("close", "--ticket", "T-PARENT", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        # Derived-not-done: status PASS but latest checkpoint stage != done.
        self.assertEqual(self._add("T-P2", "--kind", "parent").returncode, 0)
        self.assertEqual(self._add("T-K2", "--parent-id", "T-P2",
                                   "--status", "PASS").returncode, 0)
        cfence = self._claim_fence("T-K2")
        self.assertEqual(self._checkpoint("T-K2", "alice", cfence,
                                          stage="work").returncode, 0)
        run_cli("release", "--ticket", "T-K2", "--holder", "alice", db=self.db)
        pfence = self._gated_parent("T-P2")
        res = run_cli("close", "--ticket", "T-P2", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(pfence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("derived", (res.stderr + res.stdout).lower())
        # A done-stage checkpoint unblocks it.
        cfence = self._claim_fence("T-K2")
        self.assertEqual(self._checkpoint("T-K2", "alice", cfence,
                                          stage="done").returncode, 0)
        res = run_cli("close", "--ticket", "T-P2", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(pfence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_parent_close_force_orphan_requires_verbatim(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-PARENT", "--kind", "parent").returncode, 0)
        self.assertEqual(self._add("T-KID", "--parent-id", "T-PARENT").returncode, 0)
        fence = self._gated_parent("T-PARENT")
        base = ["close", "--ticket", "T-PARENT", "--holder", "alice",
                "--outcome", "PASS", "--fence", str(fence)]
        self.assertNotEqual(run_cli(*base, "--force-orphan", db=self.db).returncode, 0)
        self.assertNotEqual(run_cli(*base, "--force-orphan-verbatim",
                                    "orphaning T-KID", db=self.db).returncode, 0)
        self.assertEqual(self._row("T-PARENT")["status"], "OPEN")
        res = run_cli(*base, "--force-orphan", "--force-orphan-verbatim",
                      "orphaning T-KID: child superseded by lead decision",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(self._row("T-KID")["status"], "OPEN")
        final = self._rows("checkpoint", "T-PARENT")[-1]
        state = json.loads(final["state_json"])
        self.assertIs(state.get("force_orphan"), True)
        self.assertEqual(state.get("force_orphan_verbatim"),
                         "orphaning T-KID: child superseded by lead decision")
        self.assertIn("T-KID", state.get("force_orphan_children", []))

    def test_supersedes_retry_links_prior_failure(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-PRIOR").returncode, 0)
        fence = self._claim_fence("T-PRIOR")
        self.assertEqual(self._checkpoint("T-PRIOR", "alice", fence, stage="done").returncode, 0)
        self.assertEqual(self._gate("T-PRIOR", fence, outcome="REJECTED").returncode, 0)
        res = run_cli("close", "--ticket", "T-PRIOR", "--holder", "alice",
                      "--outcome", "FAIL", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res = run_cli("ticket", "retry", "--ticket", "T-RETRY",
                      "--assignee", "alice", "--supersedes", "T-PRIOR",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        row = self._row("T-RETRY")
        self.assertEqual((row["supersedes"], row["attempt"]), ("T-PRIOR", "v2"))
        self.assertEqual(self._row("T-PRIOR")["status"], "FAIL")
        # Unknown / non-failed predecessors are rejected, writing nothing.
        self.assertNotEqual(run_cli("ticket", "retry", "--ticket", "T-R2",
                                    "--assignee", "alice", "--supersedes",
                                    "T-MISSING", db=self.db).returncode, 0)
        self.assertIsNone(self._row("T-R2"))
        self.assertEqual(self._add("T-OK", "--status", "PASS").returncode, 0)
        self.assertNotEqual(run_cli("ticket", "retry", "--ticket", "T-R3",
                                    "--assignee", "alice", "--supersedes",
                                    "T-OK", db=self.db).returncode, 0)
        self.assertIsNone(self._row("T-R3"))
        # Plain add-ticket keeps the 1A free-form supersedes surface
        # (no existence/failure check); retry is the validating path.
        self.assertEqual(self._add("T-NEW", "--supersedes", "T-PRIOR").returncode, 0)
        self.assertEqual(self._row("T-NEW")["supersedes"], "T-PRIOR")

    def test_standing_parent_cancel_closes_instances_then_gates(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-STAND", "--kind", "standing").returncode, 0)
        self.assertEqual(self._add("T-INST-1", "--parent-id", "T-STAND",
                                   "--kind", "instance").returncode, 0)
        self.assertEqual(self._add("T-INST-2", "--parent-id", "T-STAND",
                                   "--kind", "instance").returncode, 0)
        self.assertEqual(self._add("T-INST-DONE", "--parent-id", "T-STAND",
                                   "--kind", "instance", "--status",
                                   "PASS").returncode, 0)
        self._claim_fence("T-INST-1", holder="bob")
        self._claim_fence("T-STAND", holder="alice")
        res = run_cli("ticket", "cancel", "--ticket", "T-STAND",
                      "--holder", "alice", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        for tid in ("T-INST-1", "T-INST-2"):
            row = self._row(tid)
            self.assertEqual(row["status"], "BLOCKED")
            self.assertTrue(row["closed_date"])
            self.assertEqual([r for r in self._rows("lease", tid)
                              if r["released_at"] is None], [])
        self.assertEqual(self._row("T-INST-DONE")["status"], "PASS")
        gates = self._rows("ticket_gate", "T-STAND")
        self.assertEqual(len(gates), 1)
        self.assertEqual((gates[0]["gate"], gates[0]["outcome"]), ("LEAD", "BLOCKED"))
        # Parent itself stays OPEN with its lease held; gate follows children.
        self.assertEqual(self._row("T-STAND")["status"], "OPEN")
        self.assertEqual(len([r for r in self._rows("lease", "T-STAND")
                              if r["released_at"] is None]), 1)
        # Non-standing and unknown parents are rejected.
        self.assertEqual(self._add("T-PLAIN").returncode, 0)
        self._claim_fence("T-PLAIN", holder="alice")
        self.assertNotEqual(run_cli("ticket", "cancel", "--ticket", "T-PLAIN",
                                    "--holder", "alice", db=self.db).returncode, 0)
        self.assertNotEqual(run_cli("ticket", "cancel", "--ticket", "T-NOPE",
                                    "--holder", "alice", db=self.db).returncode, 0)

    def test_ticket_children_and_parent_rollup(self):
        k.migrate(self.db)
        self.assertEqual(self._add("T-PARENT", "--kind", "parent").returncode, 0)
        self.assertEqual(self._add("T-K-OPEN", "--parent-id", "T-PARENT").returncode, 0)
        self.assertEqual(self._add("T-K-PASS", "--parent-id", "T-PARENT",
                                   "--status", "PASS").returncode, 0)
        self.assertEqual(self._add("T-K-FAIL", "--parent-id", "T-PARENT",
                                   "--status", "FAIL").returncode, 0)
        self.assertEqual(self._add("T-STRAY").returncode, 0)
        res = run_cli("ticket", "children", "--ticket", "T-PARENT",
                      "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        out = json.loads(res.stdout)
        self.assertEqual([c["id"] for c in out["children"]],
                         ["T-K-FAIL", "T-K-OPEN", "T-K-PASS"])
        self.assertEqual(out["children"][1]["status"], "OPEN")
        plain = run_cli("ticket", "children", "--ticket", "T-PARENT", db=self.db)
        self.assertIn("T-K-OPEN", plain.stdout)
        self.assertNotIn("T-STRAY", plain.stdout)
        for argv in (("ticket", "children", "--ticket", "T-NOPE"),
                     ("parent", "rollup", "--ticket", "T-NOPE"),
                     ("ticket", "rollup", "--ticket", "T-NOPE")):
            self.assertNotEqual(run_cli(*argv, "--json", db=self.db).returncode, 0)
        for argv in (("parent", "rollup", "--ticket", "T-PARENT"),
                     ("ticket", "rollup", "--ticket", "T-PARENT")):
            out = json.loads(run_cli(*argv, "--json", db=self.db).stdout)
            self.assertEqual((out["total"], out["open"], out["done"]), (3, 1, 2))
            self.assertEqual(out["derived_status"], "not-done")
            self.assertIs(out["can_close"], False)
            self.assertIn("T-K-OPEN", [b["id"] for b in out["blockers"]])
        self.assertEqual(self._add("T-P2", "--kind", "parent").returncode, 0)
        self.assertEqual(self._add("T-K2", "--parent-id", "T-P2",
                                   "--status", "PASS").returncode, 0)
        out = json.loads(run_cli("parent", "rollup", "--ticket", "T-P2",
                                 "--json", db=self.db).stdout)
        self.assertEqual((out["total"], out["done"], out["derived_status"],
                          out["can_close"]), (1, 1, "done", True))

    def test_claim_pre_v12_ignores_structure(self):
        self._seed_v11()
        self.assertEqual(run_cli("claim", "--ticket", "T-V11",
                                 "--holder", "alice", db=self.db).returncode, 0)

    def test_parent_fk_restrict_and_unknown_parent(self):
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-P", "--assignee", "alice", db=self.db)
        run_cli("add-ticket", "--ticket", "T-C", "--assignee", "alice",
                "--parent-id", "T-P", db=self.db)
        with k.db_conn(self.db) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM ticket WHERE id = 'T-P'")
        res = run_cli("add-ticket", "--ticket", "T-ORPHAN", "--assignee",
                      "alice", "--parent-id", "T-MISSING", db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIsNone(self._row("T-ORPHAN"))


if __name__ == "__main__":
    unittest.main()
