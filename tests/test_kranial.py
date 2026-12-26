#!/usr/bin/env python3
"""kranial alpha tests: migrate, lease/checkpoint/resume, evidence/gate/precedents.

Run: python -m unittest discover -s tests (from repo root)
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
    return subprocess.run([sys.executable, str(ROOT / "kranial.py"), "--db", str(db), *argv],
                          capture_output=True, text=True)


class KranialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_ticket(self):
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-K1', '2026-12-26', 'Sherry')")
            conn.commit()

    def test_migrate_idempotent_v4(self):
        self.assertEqual(k.migrate(self.db), [1, 2, 3, 4])
        self.assertEqual(k.migrate(self.db), [])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 4)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"lease", "checkpoint"} <= tables)

    def test_compaction_resume_fidelity(self):
        """Checkpoint state survives a simulated compaction: new process,
        fresh connection, resume returns byte-identical canonical state."""
        k.migrate(self.db)
        self._seed_ticket()
        state = {"step": 3, "files": ["a.py", "b.sql"], "gate": "ALBERT",
                 "nested": {"z": 1, "a": [1, 2, 3]}}
        self.assertEqual(run_cli("claim", "--ticket", "T-K1", "--holder", "Sherry",
                                 "--ttl-seconds", "3600", db=self.db).returncode, 0)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-K1", "--holder", "Sherry",
                                 "--state-json", json.dumps(state),
                                 db=self.db).returncode, 0)
        # Compaction simulation: every process above has exited; resume in a
        # brand-new process from the DB file alone.
        res = run_cli("resume", "--ticket", "T-K1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["lease"]["holder"], "Sherry")
        self.assertTrue(out["checkpoint"]["sha256_ok"])
        self.assertEqual(out["checkpoint"]["state"], state)
        self.assertEqual(out["checkpoint"]["seq"], 1)
        # A second checkpoint supersedes; resume returns the latest only.
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-K1", "--holder", "Sherry",
                                 "--state-json", '{"step": 4}', db=self.db).returncode, 0)
        out2 = json.loads(run_cli("resume", "--ticket", "T-K1", db=self.db).stdout)
        self.assertEqual((out2["checkpoint"]["seq"], out2["checkpoint"]["state"]),
                         (2, {"step": 4}))

    def test_add_ticket_unblocks_claim_and_full_hash(self):
        """README-only flow: claim fails before add-ticket, then add-ticket
        (no raw SQL) unblocks claim; checkpoint prints the full 64-char hash."""
        import hashlib
        import re
        k.migrate(self.db)
        self.assertNotEqual(run_cli("claim", "--ticket", "T-K2", "--holder", "Sherry",
                                    db=self.db).returncode, 0)
        res = run_cli("add-ticket", "--ticket", "T-K2", "--assignee", "Sherry",
                      "--created-date", "2026-12-26", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("added ticket T-K2", res.stdout)
        self.assertNotEqual(run_cli("add-ticket", "--ticket", "T-K2",
                                    "--assignee", "Sherry", db=self.db).returncode, 0)
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT assignee, attempt, status FROM ticket"
                               " WHERE id = 'T-K2'").fetchone()
        self.assertEqual(tuple(row), ("Sherry", "v1", "OPEN"))
        self.assertEqual(run_cli("claim", "--ticket", "T-K2", "--holder", "Sherry",
                                 db=self.db).returncode, 0)
        state = {"step": 1, "status": "claimed"}
        res = run_cli("checkpoint", "--ticket", "T-K2", "--holder", "Sherry",
                      "--state-json", json.dumps(state), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        m = re.search(r"sha256=([0-9a-f]{64})", res.stdout)
        self.assertIsNotNone(m, res.stdout)
        expected = hashlib.sha256(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(m.group(1), expected)

    def test_evidence_add_gate_precedents(self):
        k.migrate(self.db)
        self._seed_ticket()
        self.assertEqual(run_cli("evidence", "add", "--ticket", "T-K1",
                                 "--path", "report.md", "--kind", "report",
                                 db=self.db).returncode, 0)
        self.assertEqual(run_cli("gate", "--ticket", "T-K1", "--gate", "ALBERT",
                                 "--inspector", "Albert", "--outcome", "APPROVED",
                                 db=self.db).returncode, 0)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO episode (id, title, body) VALUES"
                         " ('EP-1', 'lease design', 'leases expire on heartbeat')")
            conn.commit()
        res = run_cli("precedents", "lease", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("EP-1", res.stdout)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.home = Path(self.tmp.name) / "home"

    def tearDown(self):
        self.tmp.cleanup()

    def _uv(self):
        with k.db_conn(self.db) as conn:
            return k.user_version(conn)

    def _migrate_v1_only(self):
        with k.db_conn(self.db) as conn:
            conn.executescript((k.SQL_DIR / "schema_v1.sql").read_text(encoding="utf-8"))
            conn.commit()
        self.assertEqual(self._uv(), 1)

    def test_detect_json_and_human(self):
        info = k.detect_stack(db=self.db, home=self.home)
        self.assertTrue(info["ok"])
        self.assertIn("3.", info["python"])
        self.assertTrue(info["sqlite_version"])
        self.assertFalse(info["db_exists"])
        res = run_cli("detect", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["db_path"], str(self.db))
        self.assertEqual(run_cli("detect", db=self.db).returncode, 0)

    def test_setup_defaults_idempotent_and_dry_run(self):
        res = run_cli("setup", "--home", str(self.home), "--dry-run", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(self.home.exists())
        res = run_cli("setup", "--home", str(self.home), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual((cfg["lease_ttl_seconds"], cfg["gate"]), (900, "ALBERT"))
        self.assertEqual(self._uv(), 4)
        # Second run keeps config, no error; --force rewrites it.
        (self.home / "config.json").write_text("{}", encoding="utf-8")
        self.assertEqual(run_cli("setup", "--home", str(self.home), db=self.db).returncode, 0)
        self.assertEqual((self.home / "config.json").read_text(encoding="utf-8"), "{}")
        self.assertEqual(run_cli("setup", "--home", str(self.home), "--force",
                                 db=self.db).returncode, 0)
        self.assertNotEqual((self.home / "config.json").read_text(encoding="utf-8"), "{}")

    def test_update_gated_backup_rollback(self):
        self._migrate_v1_only()
        self.assertEqual(run_cli("update", "--dry-run", db=self.db).returncode, 0)
        self.assertEqual(self._uv(), 1)
        gated = run_cli("update", db=self.db)
        self.assertEqual(gated.returncode, 2)
        self.assertEqual(self._uv(), 1)
        self.assertFalse((self.db.parent / "backup").exists())
        res = run_cli("update", "--confirm", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._uv(), 4)
        backups = list((self.db.parent / "backup").iterdir())
        self.assertEqual(len(backups), 1)
        manifest = json.loads((backups[0] / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["user_version_before"], 1)
        self.assertEqual(run_cli("update", "--confirm", db=self.db).returncode, 0)  # no-op
        self.assertEqual(run_cli("update", "--rollback", db=self.db).returncode, 0)
        self.assertEqual(self._uv(), 1)

    def test_archive_export_verified(self):
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-ARC', '2026-12-26', 'Sherry')")
            conn.commit()
        out = Path(self.tmp.name) / "archives"
        self.assertEqual(run_cli("archive", "--out", str(out), "--dry-run",
                                 db=self.db).returncode, 0)
        self.assertFalse(out.exists())
        res = run_cli("archive", "--out", str(out), "--ticket", "T-ARC", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = next(out.iterdir())
        manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["user_version"], 4)
        self.assertEqual(manifest["tables"]["ticket"], 1)
        import hashlib
        self.assertEqual(manifest["sha256"], hashlib.sha256(
            (dest / self.db.name).read_bytes()).hexdigest())
        self.assertIn("CREATE TABLE", (dest / "schema.sql").read_text(encoding="utf-8"))
        rows = json.loads((dest / "ticket.json").read_text(encoding="utf-8"))["rows"]
        self.assertEqual(rows["ticket"][0]["id"], "T-ARC")
        self.assertNotEqual(run_cli("archive", "--out", str(out), "--ticket", "T-NOPE",
                                    db=self.db).returncode, 0)


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.out = Path(self.tmp.name) / "nested" / "dashboard.html"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self):
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-DASH', '2026-12-26', 'Sherry')")
            conn.commit()
        self.assertEqual(run_cli("claim", "--ticket", "T-DASH", "--holder", "Sherry",
                                 "--ttl-seconds", "3600", db=self.db).returncode, 0)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-DASH", "--holder", "Sherry",
                                 "--state-json", '{"step": 1}', db=self.db).returncode, 0)
        self.assertEqual(run_cli("gate", "--ticket", "T-DASH", "--gate", "ALBERT",
                                 "--inspector", "Albert", "--outcome", "APPROVED",
                                 db=self.db).returncode, 0)

    def test_dashboard_html_sections_and_read_only(self):
        self._seed()
        before = self.db.read_bytes()
        res = run_cli("dashboard", "--out", str(self.out), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("dashboard written:", res.stdout)
        self.assertEqual(self.db.read_bytes(), before)  # read-only: DB untouched
        page = self.out.read_text(encoding="utf-8")
        for section in ("<h2>Health</h2>", "<h2>Tickets</h2>",
                        "<h2>Leases</h2>", "<h2>Gates</h2>"):
            self.assertIn(section, page)
        self.assertIn("T-DASH", page)
        self.assertIn("Sherry", page)
        self.assertIn("APPROVED", page)
        self.assertIn("integrity_check", page)
        self.assertIn("user_version", page)

    def test_dashboard_json(self):
        self._seed()
        res = run_cli("dashboard", "--out", str(self.out), "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["user_version"], 4)
        self.assertEqual(data["integrity"], "ok")
        self.assertEqual(data["table_counts"]["ticket"], 1)
        self.assertEqual(data["tickets"]["by_status"], [{"key": "OPEN", "count": 1}])
        self.assertEqual(len(data["leases"]["active"]), 1)
        self.assertEqual(len(data["checkpoints"]), 1)
        self.assertTrue(data["checkpoints"][0]["sha256_ok"])
        self.assertEqual(data["gates"]["by_gate_outcome"],
                         [{"gate": "ALBERT", "outcome": "APPROVED", "count": 1}])

    def test_dashboard_missing_db_errors(self):
        res = run_cli("dashboard", "--out", str(self.out), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("db missing", res.stderr)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
