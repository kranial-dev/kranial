#!/usr/bin/env python3
"""Lease renewal by checkpoint + kranial_heartbeat semantics.

Plain checkpoints renew the lease (proof of life); evidence-attached
checkpoints renew exactly once; handover releases without renewing;
stale claim tokens still reject with no row written. Scratch DBs only.
"""
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402

SGT = timezone(timedelta(hours=8))


def _iso(moment):
    return moment.astimezone(SGT).isoformat()


def _now_sgt(offset_seconds=0):
    return datetime.now(SGT) + timedelta(seconds=offset_seconds)


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


class HeartbeatRenewalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-HB', '2026-12-26', 'alice')")
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self, holder="alice", ttl=900, at=None):
        args = ["claim", "--ticket", "T-HB", "--holder", holder,
                "--ttl-seconds", str(ttl)]
        if at:
            args += ["--at", _iso(at)]
        res = run_cli(*args, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def _lease(self):
        with k.db_conn(self.db) as conn:
            return conn.execute(
                "SELECT * FROM lease WHERE ticket_id = 'T-HB' "
                "ORDER BY id DESC LIMIT 1").fetchone()

    def _checkpoint(self, holder="alice", fence=None, require_lease=False,
                    state='{"stage": "work", "next_step": "next"}',
                    **extra):
        args = ["checkpoint", "--ticket", "T-HB", "--holder", holder,
                "--state-json", state]
        if fence is not None:
            args += ["--fence", str(fence)]
        if require_lease:
            args += ["--require-lease"]
        for key, value in extra.items():
            args += [key, value]
        return run_cli(*args, db=self.db)

    def _set_expires(self, expires):
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE lease SET expires_at = ? "
                         "WHERE ticket_id = 'T-HB'", (expires,))
            conn.commit()

    def test_plain_checkpoint_near_expiry_renews_then_write_accepted(self):
        # Claim 10 s ago with a 30 s TTL: ~20 s left. A plain checkpoint
        # must renew (default 900 s), and a later write under the same
        # fence must be accepted.
        self._claim(ttl=30, at=_now_sgt(-10))
        before = self._lease()
        self.assertLess(datetime.fromisoformat(before["expires_at"]),
                        _now_sgt(120))
        fence = str(before["fence"])
        res = self._checkpoint(fence=fence, require_lease=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("heartbeat T-HB", res.stdout)
        after = self._lease()
        self.assertEqual(after["fence"], before["fence"])  # preserved
        self.assertGreater(datetime.fromisoformat(after["expires_at"]),
                           datetime.fromisoformat(before["expires_at"]))
        self.assertIsNotNone(after["heartbeat_at"])
        # Later write under the same fence accepted (renewed lease lives).
        res = self._checkpoint(fence=fence, require_lease=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_stale_fence_rejection_unchanged_and_lease_not_extended(self):
        self._claim(ttl=30, at=_now_sgt(-10))
        old_fence = str(self._lease()["fence"])
        self._set_expires(_iso(_now_sgt(-1)))  # expire alice's lease
        self._claim(holder="lead", ttl=3600, at=_now_sgt(0))
        new_lease = self._lease()
        res = self._checkpoint(fence=old_fence)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        with k.db_conn(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM checkpoint WHERE ticket_id = 'T-HB'"
            ).fetchone()[0], 0)  # no row written
        self.assertEqual(self._lease()["expires_at"], new_lease["expires_at"])

    def test_expired_lease_plain_checkpoint_fails_no_resurrection(self):
        self._claim(ttl=3600, at=_now_sgt(-10))
        fence = str(self._lease()["fence"])
        past = _iso(_now_sgt(-60))
        self._set_expires(past)
        res = self._checkpoint(fence=fence, require_lease=True)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertEqual(self._lease()["expires_at"], past)  # not resurrected

    def test_evidence_attached_checkpoint_renews_exactly_once(self):
        self._claim(ttl=3600, at=_now_sgt(-10))
        fence = str(self._lease()["fence"])
        ev = Path(self.tmp.name) / "ev.txt"
        ev.write_text("evidence\n")
        res = self._checkpoint(fence=fence, **{"--evidence-file": str(ev)})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.count("heartbeat T-HB"), 1)
        lease = self._lease()
        # Renewed once from now (+900 s), not twice (+1800 s).
        self.assertLess(datetime.fromisoformat(lease["expires_at"]),
                        _now_sgt(1000))
        self.assertGreater(datetime.fromisoformat(lease["expires_at"]),
                           _now_sgt(800))

    def test_handover_checkpoint_releases_without_renewal(self):
        self._claim(ttl=3600, at=_now_sgt(-10))
        fence = str(self._lease()["fence"])
        before = self._lease()
        res = self._checkpoint(
            fence=fence,
            state='{"stage": "done", "next_step": "inspect", '
                  '"handover": true}')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("heartbeat T-HB", res.stdout)
        self.assertIsNotNone(self._lease()["released_at"])
        self.assertEqual(self._lease()["expires_at"], before["expires_at"])

    def test_heartbeat_holder_only_expired_fence_and_extension(self):
        self._claim(ttl=30, at=_now_sgt(-10))
        fence = str(self._lease()["fence"])
        # Non-holder fails.
        res = run_cli("heartbeat", "--ticket", "T-HB", "--holder", "lead",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        # Fence mismatch fails.
        res = run_cli("heartbeat", "--ticket", "T-HB", "--holder", "alice",
                      "--fence", str(int(fence) + 9), db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        # Live lease renews, fence preserved, no checkpoint row.
        res = run_cli("heartbeat", "--ticket", "T-HB", "--holder", "alice",
                      "--fence", fence, "--ttl-seconds", "120", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        lease = self._lease()
        self.assertEqual(lease["fence"], int(fence))
        self.assertLess(datetime.fromisoformat(lease["expires_at"]),
                        _now_sgt(150))
        self.assertGreater(datetime.fromisoformat(lease["expires_at"]),
                           _now_sgt(100))
        with k.db_conn(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM checkpoint WHERE ticket_id = 'T-HB'"
            ).fetchone()[0], 0)
        # Expired lease fails (takeover signal).
        self._set_expires(_iso(_now_sgt(-60)))
        res = run_cli("heartbeat", "--ticket", "T-HB", "--holder", "alice",
                      db=self.db)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("expired", res.stderr + res.stdout)


if __name__ == "__main__":
    unittest.main()
