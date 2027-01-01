#!/usr/bin/env python3
"""Structure step 2A: `profile show` and `ticket new` reference
implementations + EXECUTOR_CONTRACT.md. Scratch DBs only.

profile show is read-only and aggregates config, agent_profile,
gatekeeper_profile and version, with hygiene / signing / no-secret
references and the three separate status dimensions (stored status,
derived CLAIMED/REVIEW, named gate + latest gate outcome).
ticket new emits a reference-only skeleton of at most 800 chars.
No lifecycle code change in 2A.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db, home=None):
    env = dict(os.environ)
    env.pop("KRANIAL_GATEKEEPER", None)
    env.pop("KRANIAL_DB", None)
    env.pop("KRANIAL_PROJECT_DB", None)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "kranial", "--db", str(db), *argv]
    if home is not None:
        cmd += ["--home", str(home)]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT),
                          env=env)


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


class StructureStep2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _add(self, ticket, *extra):
        res = run_cli("add-ticket", "--ticket", ticket, "--assignee",
                      "alice", *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return res

    def _profile(self, *extra, home=None):
        return run_cli("profile", "show", *extra, db=self.db,
                       home=self.home if home is None else home)

    # -- profile show -------------------------------------------------------

    def test_profile_show_json_aggregates_and_is_read_only(self):
        self._add("T-1")
        res = run_cli("agent", "add", "--seat-id", "alice",
                      "--display-name", "Alice", "--role", "worker",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._add("T-2")
        before = self.db.read_bytes()
        out = json.loads(self._profile("--json").stdout)
        # Read-only: DB bytes unchanged by the call.
        self.assertEqual(self.db.read_bytes(), before)
        self.assertTrue(out["version"])
        self.assertEqual(out["schema_version"], 13)
        self.assertEqual(out["db"], str(self.db))
        self.assertEqual([a["seat_id"] for a in out["agents"]], ["alice"])
        self.assertEqual(out["agent_count"], 1)
        self.assertEqual(out["gatekeeper"]["db_name"], "HUMAN")
        self.assertEqual(out["gatekeeper"]["name"], "HUMAN")
        self.assertEqual(out["hygiene"]["read_only"], True)
        self.assertEqual(out["hygiene"]["writes_nothing"], True)
        self.assertEqual(out["hygiene"]["no_secret_values"], True)
        self.assertEqual(out["signing"]["mode"], "reference-only")
        self.assertEqual(out["signing"]["evidence_hash"], "sha256")
        self.assertIsNone(out["signing"]["key"])
        self.assertIn("no secret", out["no_secret"]["reference"].lower())
        self.assertIn("CLAIMED", out["status_definition"])
        self.assertIn("REVIEW", out["status_definition"])
        # No --ticket: dimensions for every ticket, three dimensions each.
        by_id = {d["ticket"]: d for d in
                 out["status_dimensions_by_ticket"]}
        self.assertEqual(set(by_id), {"T-1", "T-2"})
        self.assertEqual(by_id["T-1"]["stored_status"], "OPEN")
        self.assertEqual(by_id["T-1"]["derived_status"], "OPEN")
        self.assertEqual(by_id["T-1"]["named_gate"], "NONE")
        self.assertIsNone(by_id["T-1"]["latest_gate_outcome"])

    def test_profile_show_hygiene_rules(self):
        out = json.loads(self._profile("--json").stdout)
        rules = out["hygiene"]["rules"]
        self.assertEqual(len(rules), 7)  # hygiene.md bullets (Step 2-C file authority)
        joined = "\n".join(rules)
        self.assertNotIn("{{", joined)  # no raw placeholders in profile show
        self.assertIn("your pinned CLI/project wrapper", joined)
        self.assertIn("your project DB", joined)
        for phrase in ("Run Kranial only through your pinned CLI/project wrapper",
                       "Never write to the legacy default DB",
                       "Never print environment variables or secret values",
                       "Never invent a hash",
                       "forward-slash absolute paths",
                       "Heartbeat before lease expiry"):
            self.assertIn(phrase, joined)
        text = self._profile().stdout
        self.assertIn("hygiene rules (authoritative", text)

    def test_profile_show_config_gatekeeper_and_secret_redaction(self):
        config = {"project_name": "kranial", "gatekeeper_name": "Albert",
                  "lease_ttl_seconds": 900, "timezone": "Asia/Singapore",
                  "api_token": "should-not-appear", "db_password": "nope"}
        (self.home / "config.json").write_text(
            json.dumps(config), encoding="utf-8")
        res = run_cli("gatekeeper", "rename", "--name", "Gate Person",
                      db=self.db, home=self.home)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(self._profile("--json").stdout)
        self.assertEqual(out["config"]["project_name"], "kranial")
        self.assertEqual(out["config"]["gatekeeper_name"], "Gate Person")
        # Secret values never surface; only key names are reported.
        self.assertNotIn("api_token", out["config"])
        self.assertNotIn("should-not-appear", json.dumps(out))
        self.assertNotIn("nope", json.dumps(out))
        self.assertEqual(sorted(out["secret_keys_present"]),
                         ["api_token", "db_password"])
        # DB gatekeeper_profile beats config mirror.
        self.assertEqual(out["gatekeeper"]["db_name"], "Gate Person")
        self.assertEqual(out["gatekeeper"]["name"], "Gate Person")

    def test_profile_show_missing_db_clean_error(self):
        missing = Path(self.tmp.name) / "nope.sqlite"
        res = run_cli("profile", "show", "--json", db=missing,
                      home=self.home)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("run migrate", res.stderr)

    def test_profile_show_text_states_three_dimensions_separately(self):
        self._add("T-DIM")
        text = self._profile("--ticket", "T-DIM").stdout
        self.assertIn("stored_status: OPEN", text)
        self.assertIn("derived_status: OPEN", text)
        self.assertIn("named_gate: NONE", text)
        self.assertIn("latest_gate_outcome: none", text)
        self.assertIn("hygiene:", text)
        self.assertIn("signing: reference-only", text)
        self.assertIn("no-secret:", text)

    def test_profile_show_unknown_ticket_clean_error(self):
        res = self._profile("--ticket", "T-NOPE", "--json")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unknown ticket 'T-NOPE'", res.stderr)

    # -- derived status (pinned definition) ---------------------------------

    def _checkpoint(self, ticket, holder, fence, state):
        res = run_cli("checkpoint", "--ticket", ticket, "--holder", holder,
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_derived_status_claimed_regardless_of_stage(self):
        self._add("T-C")
        fence = claim_fence(run_cli(
            "claim", "--ticket", "T-C", "--holder", "alice",
            "--ttl-seconds", "3600", db=self.db))
        self._checkpoint("T-C", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.derived_status(conn, "T-C"), "CLAIMED")
        dims = json.loads(self._profile("--ticket", "T-C", "--json").stdout)
        self.assertEqual(dims["status_dimensions"]["derived_status"],
                         "CLAIMED")
        packet = json.loads(run_cli("packet", "--ticket", "T-C", "--json",
                                    db=self.db).stdout)
        self.assertEqual(packet["derived_status"], "CLAIMED")

    def test_derived_status_review_on_done_or_handover_without_approved(self):
        run_cli("agent", "add", "--seat-id", "alice",
                "--display-name", "Alice", db=self.db)
        run_cli("agent", "add", "--seat-id", "reviewer",
                "--display-name", "Reviewer", db=self.db)
        for ticket, state in (
                ("T-DONE", {"stage": "done", "next_step": "done"}),
                ("T-HAND", {"stage": "work", "next_step": "handover",
                            "handover": True})):
            self._add(ticket)
            fence = claim_fence(run_cli(
                "claim", "--ticket", ticket, "--holder", "alice",
                "--ttl-seconds", "3600", db=self.db))
            self._checkpoint(ticket, "alice", fence, state)
            run_cli("release", "--ticket", ticket, "--holder", "alice",
                    db=self.db)
            with k.db_conn(self.db) as conn:
                self.assertEqual(k.derived_status(conn, ticket), "REVIEW",
                                 ticket)
            # An APPROVED gate moves REVIEW back to OPEN (stored status
            # is untouched by the derivation).
            fence = claim_fence(run_cli(
                "claim", "--ticket", ticket, "--holder", "alice",
                "--ttl-seconds", "3600", db=self.db))
            ev = Path(self.tmp.name) / f"{ticket}-ev.txt"
            ev.write_text("evidence", encoding="utf-8")
            res = run_cli("evidence", "add", "--ticket", ticket,
                          "--path", str(ev), "--kind", "report",
                          "--fence", str(fence), db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            res = run_cli("gate", "--ticket", ticket, "--gate", "REVIEWER",
                          "--inspector", "reviewer", "--outcome", "APPROVED",
                          "--fence", str(fence), db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            run_cli("release", "--ticket", ticket, "--holder", "alice",
                    db=self.db)
            with k.db_conn(self.db) as conn:
                self.assertEqual(k.derived_status(conn, ticket), "OPEN",
                                 ticket)
            dims = json.loads(
                self._profile("--ticket", ticket, "--json").stdout)
            self.assertEqual(
                dims["status_dimensions"]["latest_gate_outcome"],
                "APPROVED")

    def test_derived_status_expired_lease_is_not_claimed(self):
        self._add("T-EXP")
        run_cli("claim", "--ticket", "T-EXP", "--holder", "alice",
                "--ttl-seconds", "3600", db=self.db)
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.derived_status(conn, "T-EXP"), "CLAIMED")
            # Far-future `now`: lease no longer unexpired.
            from datetime import datetime, timedelta, timezone
            future = datetime.now(timezone.utc) + timedelta(hours=2)
            self.assertEqual(
                k.derived_status(conn, "T-EXP", now=future), "OPEN")

    # -- ticket new ---------------------------------------------------------

    def test_ticket_new_skeleton_fields_and_length(self):
        res = run_cli("ticket", "new", "--ticket", "T-NEW-1",
                      "--parent-id", "T-PARENT", "--kind", "qa",
                      "--deliverable", "tests/test_new.py",
                      "--acceptance",
                      "python -m pytest tests/test_new.py -q",
                      "--assignee", "alice", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertLessEqual(len(res.stdout), 800)
        self.assertIn("T-NEW-1", res.stdout)
        self.assertIn("T-PARENT", res.stdout)
        self.assertIn("qa", res.stdout)
        self.assertIn("tests/test_new.py", res.stdout)
        self.assertIn("python -m pytest tests/test_new.py -q", res.stdout)
        self.assertIn("reference only", res.stdout.lower())
        # Emit-only: no ticket row was created.
        with k.db_conn(self.db) as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM ticket WHERE id = 'T-NEW-1'").fetchone())

    def test_ticket_new_no_instructions_flag_and_length_guard(self):
        res = run_cli("ticket", "new", "--ticket", "T-NEW-2",
                      "--parent-id", "T-P", "--kind", "task",
                      "--deliverable", "out.md", "--acceptance", "true",
                      "--instructions", "re-quote me", db=self.db)
        self.assertNotEqual(res.returncode, 0)  # no instructions to re-quote
        res = run_cli("ticket", "new", "--ticket", "T-NEW-3",
                      "--parent-id", "T-P", "--kind", "task",
                      "--deliverable", "out.md",
                      "--acceptance", "x" * 900, db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("800", res.stderr + res.stdout)
        res = run_cli("ticket", "new", "--ticket", "T-NEW-4",
                      "--parent-id", "T-P", "--kind", "bogus",
                      "--deliverable", "out.md", "--acceptance", "true",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0)

    # -- contract doc -------------------------------------------------------

    def test_executor_contract_covers_required_topics(self):
        doc = (ROOT / "kranial" / "EXECUTOR_CONTRACT.md").read_text(
            encoding="utf-8")
        for phrase in ("claim", "fence", "checkpoint policy", "evidence",
                       "append-only", "latest-per-path", "gate honesty",
                       "inspector_id", "dependency", "cycle", "auto_close",
                       "verify", "rehash", "atomic", "packet", "profile show",
                       "ticket new", "CLAIMED", "REVIEW"):
            self.assertIn(phrase.lower(), doc.lower(), phrase)
        self.assertIn("no lifecycle code change in 2a",
                      doc.lower().replace("`", "").replace("*", ""))


# ------------------------------------------------------------------ 2B
class StructureStep2BTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        k.migrate(self.db)
        run_cli("agent", "add", "--seat-id", "alice",
                "--display-name", "Alice", db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _add(self, ticket, *extra):
        res = run_cli("add-ticket", "--ticket", ticket, "--assignee",
                      "alice", *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return res

    def _agent(self, seat_id, display_name):
        res = run_cli("agent", "add", "--seat-id", seat_id,
                      "--display-name", display_name, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def _claim(self, ticket, holder="alice"):
        return claim_fence(run_cli(
            "claim", "--ticket", ticket, "--holder", holder,
            "--ttl-seconds", "3600", db=self.db))

    def _checkpoint(self, ticket, holder, fence, state, *extra):
        res = run_cli("checkpoint", "--ticket", ticket, "--holder", holder,
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return res

    def _evidence(self, ticket, fence, name="ev.txt"):
        path = Path(self.tmp.name) / name
        path.write_text("evidence for " + ticket, encoding="utf-8")
        res = run_cli("evidence", "add", "--ticket", ticket,
                      "--path", str(path), "--kind", "report",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return path

    def _deps(self, ticket):
        with k.db_conn(self.db) as conn:
            return [r[0] for r in conn.execute(
                "SELECT depends_on FROM ticket_dependency "
                "WHERE ticket_id = ? ORDER BY depends_on", (ticket,))]

    def _json_deps(self, ticket):
        with k.db_conn(self.db) as conn:
            return conn.execute(
                "SELECT depends_on FROM ticket WHERE id = ?",
                (ticket,)).fetchone()[0]

    def _migrate_to(self, db, upto):
        from kranial.db import MIGRATIONS, user_version
        with k.db_conn(db) as conn:
            for version, path in MIGRATIONS:
                if version > upto or user_version(conn) >= version:
                    continue
                conn.executescript(path.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, "2026-01-01T00:00:00+08:00"))
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()

    def test_migration_0013_tolerant_backfill_and_gate_rebuild(self):
        db = Path(self.tmp.name) / "v12.sqlite"
        self._migrate_to(db, 12)
        with k.db_conn(db) as conn:
            for tid, deps in (("T-A", "[]"), ("T-OK", '["T-A"]'),
                              ("T-BAD", "not json"), ("T-UNK", '["T-GONE"]'),
                              ("T-MIX", '["T-A", "T-GONE"]')):
                conn.execute(
                    "INSERT INTO ticket (id, created_date, assignee, depends_on)"
                    " VALUES (?, '2026-01-01', 'alice', ?)", (tid, deps))
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome,"
                " at, inspector_id, fence) VALUES"
                " ('T-A', 'REVIEWER', 'reviewer', 'APPROVED',"
                "  '2026-01-01T00:00:00+00:00', '', 7)")
            conn.execute(
                "INSERT INTO ticket_gate (ticket_id, gate, inspector, outcome,"
                " at, inspector_id, fence) VALUES"
                " ('T-A', 'LEAD', 'lead', 'REJECTED',"
                "  '2026-01-01T01:00:00+00:00', 'seat-9', 8)")
            conn.commit()
        self.assertEqual(k.migrate(db), [13])
        with k.db_conn(db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            cols = {r[1]: r for r in conn.execute(
                "PRAGMA table_info(ticket_gate)")}
            self.assertEqual(cols["inspector_id"][3], 0)  # nullable
            self.assertIsNone(cols["inspector_id"][4])    # no default
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM ticket_gate ORDER BY id")]
            self.assertEqual([r["id"] for r in rows], [1, 2])
            self.assertIsNone(rows[0]["inspector_id"])
            self.assertEqual(rows[0]["fence"], 7)
            self.assertEqual(rows[1]["inspector_id"], "seat-9")
            self.assertEqual(rows[1]["fence"], 8)
            self.assertEqual(
                [tuple(r) for r in conn.execute(
                    "SELECT ticket_id, depends_on FROM ticket_dependency"
                    " ORDER BY ticket_id")],
                [("T-OK", "T-A")])
            self.assertEqual(
                conn.execute("SELECT depends_on FROM ticket WHERE id = 'T-BAD'").fetchone()[0],
                "not json")
            self.assertTrue(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index'"
                " AND name LIKE '%depends_on%'").fetchone())
            # Idempotent: second migrate is a no-op.
            self.assertEqual(k.migrate(db), [])

    def test_add_and_reregister_sync_unknown_and_cycle(self):
        self._add("T-A")
        self._add("T-B")
        self._add("T-C", "--depends-on", '["T-B"]')
        self.assertEqual(self._deps("T-C"), ["T-B"])
        self.assertEqual(json.loads(self._json_deps("T-C")), ["T-B"])
        self._add("T-C", "--depends-on", '["T-A"]')  # re-register
        self.assertEqual(self._deps("T-C"), ["T-A"])
        self.assertEqual(json.loads(self._json_deps("T-C")), ["T-A"])
        res = run_cli("add-ticket", "--ticket", "T-D", "--assignee", "alice",
                      "--depends-on", '["T-GONE"]', db=self.db)
        self.assertNotEqual(res.returncode, 0)
        with k.db_conn(self.db) as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM ticket WHERE id = 'T-D'").fetchone())
        res = run_cli("add-ticket", "--ticket", "T-E", "--assignee", "alice",
                      "--depends-on", '["T-E"]', db=self.db)
        self.assertNotEqual(res.returncode, 0)
        # Cycle on re-register: P -> Q, then P depends on Q.
        self._add("T-P")
        self._add("T-Q", "--depends-on", '["T-P"]')
        res = run_cli("add-ticket", "--ticket", "T-P", "--assignee", "alice",
                      "--depends-on", '["T-Q"]', db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._deps("T-P"), [])
        self.assertEqual(json.loads(self._json_deps("T-P")), [])
        # Claim cycle via table (bypassing add validation).
        self._add("T-C1")
        self._add("T-C2")
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket_dependency VALUES ('T-C1', 'T-C2')")
            conn.execute("INSERT INTO ticket_dependency VALUES ('T-C2', 'T-C1')")
            conn.commit()
        res = run_cli("claim", "--ticket", "T-C1", "--holder", "alice",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cycle", (res.stderr + res.stdout).lower())

    def test_claim_table_truth_and_pass_is_stored_status_only(self):
        self._agent("reviewer", "Reviewer")
        self._add("T-DEP")
        self._add("T-CHILD", "--depends-on", '["T-DEP"]')
        fence = self._claim("T-DEP")
        self._checkpoint("T-DEP", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self._evidence("T-DEP", fence, "dep-ev.txt")
        res = run_cli("gate", "--ticket", "T-DEP", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        # APPROVED gate alone: stored status still OPEN, claim blocked.
        self.assertNotEqual(run_cli(
            "claim", "--ticket", "T-CHILD", "--holder", "alice",
            db=self.db).returncode, 0)
        res = run_cli("close", "--ticket", "T-DEP", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(self._claim("T-CHILD"), 1)
        # Divergence: JSON says dep, table does not -> table wins.
        self._add("T-DIV")
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE ticket SET depends_on = '[\"T-CHILD\"]' "
                         "WHERE id = 'T-DIV'")
            conn.commit()
        self.assertEqual(self._claim("T-DIV"), 1)
        # Divergence other way: table says dep, JSON does not -> table wins.
        self._add("T-DIV2")
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket_dependency VALUES ('T-DIV2', 'T-CHILD')")
            conn.commit()
        self.assertNotEqual(run_cli(
            "claim", "--ticket", "T-DIV2", "--holder", "alice",
            db=self.db).returncode, 0)

    def test_gate_inspector_id_mapped_unmapped_distinct_light(self):
        self._agent("alice", "Alice")
        self._agent("reviewer", "Reviewer Person")
        self._add("T-G")
        fence = self._claim("T-G")
        self._checkpoint("T-G", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self._evidence("T-G", fence, "g-ev.txt")
        res = run_cli("gate", "--ticket", "T-G", "--gate", "REVIEWER",
                      "--inspector", "Reviewer Person", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT inspector, inspector_id FROM ticket_gate"
                               " ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(row["inspector"], "Reviewer Person")
            self.assertEqual(row["inspector_id"], "reviewer")
        # Unmapped stores NULL, not an error (non-APPROVED).
        res = run_cli("gate", "--ticket", "T-G", "--gate", "REVIEWER",
                      "--inspector", "ghost", "--outcome", "REJECTED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT inspector_id FROM ticket_gate"
                               " ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNone(row["inspector_id"])
        # APPROVED unmapped fails; display-name alias of holder fails distinct.
        self.assertNotEqual(run_cli(
            "gate", "--ticket", "T-G", "--gate", "REVIEWER",
            "--inspector", "ghost", "--outcome", "APPROVED",
            "--fence", str(fence), db=self.db).returncode, 0)
        self.assertNotEqual(run_cli(
            "gate", "--ticket", "T-G", "--gate", "REVIEWER",
            "--inspector", "Alice", "--outcome", "APPROVED",
            "--fence", str(fence), db=self.db).returncode, 0)
        # Light-policy latest checkpoint: APPROVED without evidence passes.
        self._add("T-LIGHT")
        fence = self._claim("T-LIGHT")
        self._checkpoint("T-LIGHT", "alice", fence,
                         {"stage": "done", "next_step": "done",
                          "policy": "light",
                          "policy_reason": "trivial"})
        res = run_cli("gate", "--ticket", "T-LIGHT", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_gate_approved_requires_evidence_non_light(self):
        self._agent("reviewer", "Reviewer")
        self._add("T-NOEV")
        fence = self._claim("T-NOEV")
        self._checkpoint("T-NOEV", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self.assertNotEqual(run_cli(
            "gate", "--ticket", "T-NOEV", "--gate", "REVIEWER",
            "--inspector", "reviewer", "--outcome", "APPROVED",
            "--fence", str(fence), db=self.db).returncode, 0)
        self._evidence("T-NOEV", fence, "noev.txt")
        self.assertEqual(run_cli(
            "gate", "--ticket", "T-NOEV", "--gate", "REVIEWER",
            "--inspector", "reviewer", "--outcome", "APPROVED",
            "--fence", str(fence), db=self.db).returncode, 0)

    def test_instance_lead_self_gate_only_with_flag(self):
        self._agent("alice", "Alice")
        self._add("T-INST", "--kind", "instance")
        fence = self._claim("T-INST")
        self._checkpoint("T-INST", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self._evidence("T-INST", fence, "inst-ev.txt")
        self.assertNotEqual(run_cli(
            "gate", "--ticket", "T-INST", "--gate", "LEAD",
            "--inspector", "alice", "--outcome", "APPROVED",
            "--fence", str(fence), db=self.db).returncode, 0)
        res = run_cli("gate", "--ticket", "T-INST", "--gate", "LEAD",
                      "--inspector", "alice", "--outcome", "APPROVED",
                      "--self-gate", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_lint_kind_exemptions_validity_parent_dep_secret(self):
        base = ("[T-X] [Assignee: alice]\n- Attempt: v1\n"
                "- Working folder: w/\n- Inputs: in\n"
                "- Constraints: c\n- Prior failures: none\n"
                "- Must remain unchanged: none\n- Gate: reviewer\n")
        parent = base + "- Kind: parent\n"
        self.assertTrue(k.lint_ticket_text(parent)["ok"])
        standing = base + "- Kind: standing\n"
        self.assertTrue(k.lint_ticket_text(standing)["ok"])
        task = base + "- Kind: task\n"
        self.assertFalse(k.lint_ticket_text(task)["ok"])
        bad_kind = base + "- Kind: bogus\n- Deliverable: d\n- Acceptance Check: true\n"
        self.assertFalse(k.lint_ticket_text(bad_kind)["ok"])
        full = (base + "- Kind: task\n- Deliverable: d\n"
                "- Acceptance Check: true\n- Parent: T-P\n"
                "- Depends-on: [\"T-D\"]\n")
        self.assertTrue(k.lint_ticket_text(
            full, known_ticket_ids={"T-P", "T-D"})["ok"])
        self.assertFalse(k.lint_ticket_text(
            full, known_ticket_ids={"T-P"})["ok"])
        secret = (base + "- Kind: task\n- Deliverable: d\n"
                  "- Acceptance Check: true\n"
                  "- Constraints: api_key=supersecretvalue123\n")
        res = k.lint_ticket_text(secret)
        self.assertFalse(res["ok"])
        self.assertNotIn("supersecretvalue123", json.dumps(res))

    def test_close_requires_approved_and_stage_done_override_never_stage(self):
        self._agent("reviewer", "Reviewer")
        self._add("T-CLOSE")
        fence = self._claim("T-CLOSE")
        self._checkpoint("T-CLOSE", "alice", fence,
                         {"stage": "work", "next_step": "work"})
        self._evidence("T-CLOSE", fence, "close-ev.txt")
        res = run_cli("gate", "--ticket", "T-CLOSE", "--gate", "REVIEWER",
                      "--inspector", "reviewer", "--outcome", "APPROVED",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotEqual(run_cli(
            "close", "--ticket", "T-CLOSE", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(fence),
            db=self.db).returncode, 0)
        self._checkpoint("T-CLOSE", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self.assertEqual(run_cli(
            "close", "--ticket", "T-CLOSE", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(fence),
            db=self.db).returncode, 0)
        # Override bypasses BLOCKED but never stage-not-done.
        self._add("T-OVR")
        fence = self._claim("T-OVR")
        self._checkpoint("T-OVR", "alice", fence,
                         {"stage": "work", "next_step": "work"})
        self._evidence("T-OVR", fence, "ovr-ev.txt")
        self.assertEqual(run_cli(
            "gate", "--ticket", "T-OVR", "--gate", "REVIEWER",
            "--inspector", "reviewer", "--outcome", "BLOCKED",
            "--fence", str(fence), db=self.db).returncode, 0)
        self.assertNotEqual(run_cli(
            "close", "--ticket", "T-OVR", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(fence), "--override",
            "--override-verbatim", "accepted", db=self.db).returncode, 0)
        self._checkpoint("T-OVR", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        self.assertEqual(run_cli(
            "close", "--ticket", "T-OVR", "--holder", "alice",
            "--outcome", "PASS", "--fence", str(fence), "--override",
            "--override-verbatim", "accepted", db=self.db).returncode, 0)

    def test_packet_dimensions_are_distinct_fields(self):
        self._add("T-PKT2")
        fence = self._claim("T-PKT2")
        self._checkpoint("T-PKT2", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        out = json.loads(run_cli("packet", "--ticket", "T-PKT2", "--json",
                                 db=self.db).stdout)
        self.assertEqual(out["stored_status"], "OPEN")
        self.assertEqual(out["derived_status"], "CLAIMED")
        self.assertIn("named_gate", out)
        self.assertIsNone(out["latest_gate_outcome"])
        self.assertEqual(out["status_dimensions"]["stored_status"], "OPEN")
        self.assertEqual(out["status_dimensions"]["derived_status"],
                         "CLAIMED")
        run_cli("release", "--ticket", "T-PKT2", "--holder", "alice",
                db=self.db)
        out = json.loads(run_cli("packet", "--ticket", "T-PKT2", "--json",
                                 db=self.db).stdout)
        self.assertEqual(out["derived_status"], "REVIEW")
        self.assertEqual(out["status_dimensions"]["derived_status"],
                         "REVIEW")
        self.assertEqual(out["stored_status"], "OPEN")


# ------------------------------------------------------------------ 2C
class StructureStep2CTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        k.migrate(self.db)
        for seat in ("alice", "reviewer"):
            run_cli("agent", "add", "--seat-id", seat,
                    "--display-name", seat.capitalize(), db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _add(self, ticket, *extra):
        res = run_cli("add-ticket", "--ticket", ticket, "--assignee",
                      "alice", *extra, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return res

    def _claim(self, ticket, holder="alice"):
        return claim_fence(run_cli(
            "claim", "--ticket", ticket, "--holder", holder,
            "--ttl-seconds", "3600", db=self.db))

    def _checkpoint(self, ticket, holder, fence, state):
        res = run_cli("checkpoint", "--ticket", ticket, "--holder", holder,
                      "--state-json", json.dumps(state), "--require-lease",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def _record(self, ticket, fence, path, content):
        path.write_text(content, encoding="utf-8")
        res = run_cli("evidence", "add", "--ticket", ticket,
                      "--path", str(path), "--kind", "report",
                      "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def _gate(self, ticket, fence, outcome="APPROVED", gate="REVIEWER"):
        return run_cli("gate", "--ticket", ticket, "--gate", gate,
                       "--inspector", "reviewer", "--outcome", outcome,
                       "--fence", str(fence), db=self.db)

    def _verify(self, ticket):
        res = run_cli("verify", "--ticket", ticket, "--json", db=self.db)
        return res, json.loads(res.stdout) if res.stdout.strip() else {}

    def _rows(self, sql, params=()):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(sql, params)]

    def _status(self, ticket):
        return self._rows(
            "SELECT status, gate, closed_date FROM ticket WHERE id = ?",
            (ticket,))[0]

    def _lease_released(self, ticket):
        rows = self._rows(
            "SELECT released_at FROM lease WHERE ticket_id = ? "
            "ORDER BY id DESC LIMIT 1", (ticket,))
        return bool(rows and rows[0]["released_at"])

    def _gate_rows(self, ticket):
        return self._rows(
            "SELECT * FROM ticket_gate WHERE ticket_id = ? ORDER BY id",
            (ticket,))

    # -- verify: latest-per-path -------------------------------------------

    def test_verify_superseded_passes_latest_only(self):
        self._add("T-V1")
        fence = self._claim("T-V1")
        self._checkpoint("T-V1", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "v1.txt"
        self._record("T-V1", fence, path, "first")
        self._record("T-V1", fence, path, "second")
        _, out = self._verify("T-V1")
        by_name = {c["name"]: c for c in out["checks"]}
        ev = [c for c in out["checks"] if c["name"].startswith("evidence:")]
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[0]["status"], "pass")
        self.assertIn("superseded", ev[0].get("detail", ""))
        self.assertIn("evidence:2", ev[0]["detail"])
        self.assertEqual(ev[1]["status"], "pass")
        self.assertNotIn("evidence", by_name)

    def test_verify_latest_mismatch_fails_no_fallback_to_superseded(self):
        self._add("T-V2")
        fence = self._claim("T-V2")
        self._checkpoint("T-V2", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "v2.txt"
        self._record("T-V2", fence, path, "first")
        self._record("T-V2", fence, path, "second")
        # Restore first-row content: latest (second) now mismatches, but a
        # fallback to the superseded row would wrongly pass.
        path.write_text("first", encoding="utf-8")
        _, out = self._verify("T-V2")
        ev = [c for c in out["checks"] if c["name"].startswith("evidence:")]
        self.assertEqual(ev[0]["status"], "pass")
        self.assertIn("superseded", ev[0].get("detail", ""))
        self.assertEqual(ev[1]["status"], "fail")
        self.assertIn("mismatch", ev[1].get("detail", ""))
        self.assertFalse(out["ok"])

    def test_verify_latest_missing_and_sha_none_fail_no_fallback(self):
        self._add("T-V3")
        fence = self._claim("T-V3")
        self._checkpoint("T-V3", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "v3.txt"
        self._record("T-V3", fence, path, "first")
        self._record("T-V3", fence, path, "second")
        path.unlink()
        _, out = self._verify("T-V3")
        ev = [c for c in out["checks"] if c["name"].startswith("evidence:")]
        self.assertEqual(ev[0]["status"], "pass")
        self.assertIn("superseded", ev[0].get("detail", ""))
        self.assertEqual(ev[1]["status"], "fail")
        self.assertIn("missing", ev[1].get("detail", ""))
        # sha256 None on the latest row only.
        self._record("T-V3", fence, path, "third")
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE evidence SET sha256 = NULL WHERE id = "
                         "(SELECT MAX(id) FROM evidence WHERE ticket_id = ?)",
                         ("T-V3",))
            conn.commit()
        _, out = self._verify("T-V3")
        ev = [c for c in out["checks"] if c["name"].startswith("evidence:")]
        self.assertEqual(len(ev), 3)
        self.assertEqual(ev[0]["status"], "pass")
        self.assertEqual(ev[1]["status"], "pass")
        self.assertIn("superseded", ev[1].get("detail", ""))
        self.assertEqual(ev[2]["status"], "fail")
        self.assertIn("no recorded sha256", ev[2].get("detail", ""))

    # -- auto_close gate ----------------------------------------------------

    def test_gate_auto_close_rehash_failure_writes_no_gate_row(self):
        self._add("T-A1", "--auto-close", "1")
        fence = self._claim("T-A1")
        self._checkpoint("T-A1", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "a1.txt"
        self._record("T-A1", fence, path, "good")
        path.write_text("corrupt", encoding="utf-8")
        res = self._gate("T-A1", fence)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._gate_rows("T-A1"), [])
        self.assertEqual(self._status("T-A1")["status"], "OPEN")
        self.assertFalse(self._lease_released("T-A1"))

    def test_gate_auto_close_stage_not_done_records_gate_stays_open(self):
        self._add("T-A2", "--auto-close", "1")
        fence = self._claim("T-A2")
        self._checkpoint("T-A2", "alice", fence,
                         {"stage": "work", "next_step": "work"})
        path = Path(self.tmp.name) / "a2.txt"
        self._record("T-A2", fence, path, "good")
        res = self._gate("T-A2", fence)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(len(self._gate_rows("T-A2")), 1)
        self.assertEqual(self._status("T-A2")["status"], "OPEN")
        self.assertIsNone(self._status("T-A2")["closed_date"])
        self.assertFalse(self._lease_released("T-A2"))

    def test_gate_auto_close_stage_done_closes_atomically_latest_only(self):
        self._add("T-A3", "--auto-close", "1")
        fence = self._claim("T-A3")
        self._checkpoint("T-A3", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "a3.txt"
        # Superseded row must not block: only the latest rehash counts.
        self._record("T-A3", fence, path, "first")
        self._record("T-A3", fence, path, "latest")
        res = self._gate("T-A3", fence)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(len(self._gate_rows("T-A3")), 1)
        row = self._status("T-A3")
        self.assertEqual(row["status"], "PASS")
        self.assertEqual(row["gate"], "REVIEWER")
        self.assertTrue(row["closed_date"])
        self.assertTrue(self._lease_released("T-A3"))

    def test_gate_auto_close_rehash_uses_latest_not_superseded(self):
        self._add("T-A4", "--auto-close", "1")
        fence = self._claim("T-A4")
        self._checkpoint("T-A4", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "a4.txt"
        self._record("T-A4", fence, path, "first")
        self._record("T-A4", fence, path, "latest")
        # File now matches the superseded row, not the latest.
        path.write_text("first", encoding="utf-8")
        res = self._gate("T-A4", fence)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._gate_rows("T-A4"), [])
        self.assertEqual(self._status("T-A4")["status"], "OPEN")

    def test_gate_auto_close_zero_unchanged(self):
        self._add("T-A0")
        fence = self._claim("T-A0")
        self._checkpoint("T-A0", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "a0.txt"
        self._record("T-A0", fence, path, "good")
        path.write_text("corrupt", encoding="utf-8")
        res = self._gate("T-A0", fence)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(len(self._gate_rows("T-A0")), 1)
        self.assertEqual(self._status("T-A0")["status"], "OPEN")
        self.assertFalse(self._lease_released("T-A0"))

    # -- close on auto_close -------------------------------------------------

    def test_close_auto_close_rehash_guard_atomic_then_passes(self):
        self._add("T-C1", "--auto-close", "1")
        fence = self._claim("T-C1")
        self._checkpoint("T-C1", "alice", fence,
                         {"stage": "work", "next_step": "work"})
        path = Path(self.tmp.name) / "c1.txt"
        self._record("T-C1", fence, path, "good")
        # Gate while not done: records, stays open, lease stays active.
        self.assertEqual(self._gate("T-C1", fence).returncode, 0)
        self._checkpoint("T-C1", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        seqs_before = self._rows(
            "SELECT COUNT(*) AS n FROM checkpoint WHERE ticket_id = 'T-C1'")[0]["n"]
        path.write_text("corrupt", encoding="utf-8")
        res = run_cli("close", "--ticket", "T-C1", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._rows(
            "SELECT COUNT(*) AS n FROM checkpoint WHERE ticket_id = 'T-C1'")[0]["n"],
            seqs_before)
        self.assertEqual(self._status("T-C1")["status"], "OPEN")
        self.assertFalse(self._lease_released("T-C1"))
        # Restore the file: close now passes atomically.
        path.write_text("good", encoding="utf-8")
        res = run_cli("close", "--ticket", "T-C1", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(self._status("T-C1")["status"], "PASS")
        self.assertTrue(self._lease_released("T-C1"))

    def test_close_auto_close_zero_ignores_rehash(self):
        self._add("T-C0")
        fence = self._claim("T-C0")
        self._checkpoint("T-C0", "alice", fence,
                         {"stage": "done", "next_step": "done"})
        path = Path(self.tmp.name) / "c0.txt"
        self._record("T-C0", fence, path, "good")
        self.assertEqual(self._gate("T-C0", fence).returncode, 0)
        path.write_text("corrupt", encoding="utf-8")
        res = run_cli("close", "--ticket", "T-C0", "--holder", "alice",
                      "--outcome", "PASS", "--fence", str(fence), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(self._status("T-C0")["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
