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


if __name__ == "__main__":
    unittest.main()
