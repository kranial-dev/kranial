#!/usr/bin/env python3
"""One-call checkpoint: --evidence-file + lease renewal + --json.
Scratch DBs only — never the live DB."""
import hashlib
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


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial",
                           "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


def claim_fence(res):
    assert res.returncode == 0, res.stderr
    return int(re.search(r"fence=(\d+)", res.stdout).group(1))


class OneCallCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-OC1", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self, holder="alice", ttl=3600):
        return run_cli("claim", "--ticket", "T-OC1", "--holder", holder,
                       "--ttl-seconds", str(ttl), db=self.db)

    def _rows(self, table):
        with k.db_conn(self.db) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {table} WHERE ticket_id = 'T-OC1'")]

    def _ev_file(self, name, content):
        p = Path(self.tmp.name) / name
        p.write_bytes(content)
        return p

    def test_one_call_happy_path_hash_and_renewal(self):
        claim = self._claim()
        self.assertEqual(claim_fence(claim), 1)
        claim_expiry = re.search(r"until (\S+)", claim.stdout).group(1)
        f1 = self._ev_file("ev1.txt", b"hello one-call")
        f2 = self._ev_file("ev2.txt", b"second file")
        res = run_cli("checkpoint", "--ticket", "T-OC1", "--holder", "alice",
                      "--state-json", json.dumps({"stage": "one-call"}),
                      "--require-lease", "--fence", "1",
                      "--evidence-file", str(f1), "--evidence-file", str(f2),
                      "--ttl-seconds", "7200", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)  # terse: single-line JSON
        self.assertEqual(len(res.stdout.strip().splitlines()), 1)
        self.assertEqual(out["seq"], 1)
        self.assertEqual(out["fence"], 1)
        self.assertEqual(len(out["evidence"]), 2)
        for entry, path in zip(out["evidence"], (f1, f2)):
            data = path.read_bytes()
            self.assertEqual(entry["path"], str(path))
            self.assertEqual(entry["bytes"], len(data))
            self.assertEqual(entry["sha256"],
                             hashlib.sha256(data).hexdigest())
            self.assertEqual(entry["kind"], "report")
        # Rows landed once each, with the computed hashes.
        self.assertEqual(len(self._rows("checkpoint")), 1)
        ev_rows = self._rows("evidence")
        self.assertEqual(len(ev_rows), 2)
        self.assertEqual({r["sha256"] for r in ev_rows},
                         {hashlib.sha256(f1.read_bytes()).hexdigest(),
                          hashlib.sha256(f2.read_bytes()).hexdigest()})
        self.assertTrue(all(r["fence"] == 1 for r in ev_rows))
        # Lease renewed (heartbeat expiry extended past the claim's).
        lease = self._rows("lease")[0]
        self.assertGreater(lease["expires_at"], claim_expiry)
        self.assertEqual(out["lease_expires_at"], lease["expires_at"])

    def test_stale_fence_rejected_no_partial_write(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        good = self._ev_file("good.txt", b"good")
        res = run_cli("checkpoint", "--ticket", "T-OC1", "--holder", "alice",
                      "--state-json", json.dumps({"stage": "good"}),
                      "--require-lease", "--fence", "1",
                      "--evidence-file", str(good), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        run_cli("release", "--ticket", "T-OC1", "--holder", "alice", db=self.db)
        bob = self._claim("bob")
        self.assertEqual(claim_fence(bob), 2)
        bob_expiry = re.search(r"until (\S+)", bob.stdout).group(1)
        late = self._ev_file("late.txt", b"late")
        res = run_cli("checkpoint", "--ticket", "T-OC1", "--holder", "bob",
                      "--state-json", json.dumps({"stage": "late"}),
                      "--require-lease", "--fence", "1",
                      "--evidence-file", str(late), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("stale write rejected", res.stderr)
        self.assertEqual(len(self._rows("checkpoint")), 1)
        self.assertEqual(len(self._rows("evidence")), 1)
        # No heartbeat renewal leaked from the rejected call.
        active = [r for r in self._rows("lease") if r["released_at"] is None]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["holder"], "bob")
        self.assertEqual(active[0]["expires_at"], bob_expiry)

    def test_missing_evidence_file_clean_error_no_partial(self):
        self.assertEqual(claim_fence(self._claim()), 1)
        res = run_cli("checkpoint", "--ticket", "T-OC1", "--holder", "alice",
                      "--state-json", json.dumps({"stage": "x"}),
                      "--require-lease", "--fence", "1",
                      "--evidence-file", str(Path(self.tmp.name) / "nope.txt"),
                      db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("is not a file", res.stderr)
        self.assertEqual(self._rows("checkpoint"), [])
        self.assertEqual(self._rows("evidence"), [])


if __name__ == "__main__":
    unittest.main()
