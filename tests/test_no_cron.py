#!/usr/bin/env python3
"""T-KRANIAL-NO-CRON: cron is gone; dashboard cleanup button does a lazy
sweep; uninstall removes Soul block + config only.

Run: python -m unittest tests.test_no_cron (from repo root)
"""
import http.client
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial.guided_setup import (  # noqa: E402
    MARKER_START, SOUL_BLOCK, inject_soul_block, remove_soul_block)


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


class NoCronTests(unittest.TestCase):
    def test_no_caretaker_module_or_subcommand(self):
        self.assertIsNone(importlib.util.find_spec("kranial.caretaker"))
        self.assertFalse((ROOT / "kranial" / "caretaker.py").exists())
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "k.sqlite"
            res = run_cli("caretaker", "status", db=db)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("invalid choice", res.stderr)

    def test_dashboard_static_has_cleanup_button_no_caretaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, out = Path(tmp) / "k.sqlite", Path(tmp) / "d.html"
            k.migrate(db)
            run_cli("add-ticket", "--ticket", "T-NC1", "--assignee", "alice",
                    "--attempt", "v1", "--status", "OPEN", db=db)
            run_cli("claim", "--ticket", "T-NC1", "--holder", "alice",
                    "--ttl-seconds", "10", db=db)
            with k.db_conn(db) as conn:
                conn.execute("UPDATE lease SET expires_at = "
                             "'2026-12-26T00:00:00+08:00'")
                conn.commit()
            res = run_cli("dashboard", "--out", str(out), "--json", db=db)
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertNotIn("caretaker", data)
            html = out.read_text(encoding="utf-8")
            self.assertNotIn("<h2>Caretaker</h2>", html)
            self.assertNotIn("schtasks", html)
            self.assertNotIn("crontab", html)
            # Lazy: button only; sweep is applied on click, not at generation.
            self.assertIn('id="cleanup-btn"', html)
            self.assertIn('data-expired="T-NC1"', html)
            self.assertIn('fetch("/cleanup", {method: "POST"})', html)
            with k.db_conn(db) as conn:
                self.assertIsNone(conn.execute(
                    "SELECT released_at FROM lease WHERE ticket_id = 'T-NC1'"
                ).fetchone()[0])  # generation released nothing


class UninstallTests(unittest.TestCase):
    def _scratch(self, tmp):
        home = Path(tmp) / "home"
        home.mkdir()
        (home / "config.json").write_text('{"version": 1}\n', encoding="utf-8")
        db = home / "data" / "k.sqlite"
        db.parent.mkdir()
        db.write_bytes(b"fake-db")
        soul = Path(tmp) / "SOUL.md"
        soul.write_text("# Seat\nstateless\n", encoding="utf-8")
        inject_soul_block(soul)
        return home, db, soul

    def test_uninstall_removes_soul_config_keeps_db_no_cron(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, db, soul = self._scratch(tmp)
            report = k._uninstall(home, db, soul_paths=[soul])
            self.assertNotIn("cron", report)
            self.assertEqual(report["souls"][0]["status"], "removed")
            self.assertIn("removed", report["config"])
            self.assertTrue(db.is_file())
            self.assertFalse(report["db_removed"])
            self.assertNotIn(MARKER_START, soul.read_text(encoding="utf-8"))

    def test_uninstall_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, db, soul = self._scratch(tmp)
            report = k._uninstall(home, db, soul_paths=[soul], dry_run=True)
            self.assertTrue((home / "config.json").is_file())
            self.assertIn(MARKER_START, soul.read_text(encoding="utf-8"))
            self.assertIn("would remove", report["config"])

    def test_uninstall_purge_db_and_known_soul_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, db, soul = self._scratch(tmp)
            report = k._uninstall(home, db, soul_paths=[soul], purge_db=True)
            self.assertTrue(report["db_removed"])
            self.assertFalse(db.is_file())
            self.assertEqual(k._known_soul_paths(db, explicit=[soul, soul]),
                             [str(soul)])


class ServeCleanupTests(unittest.TestCase):
    def test_serve_cleanup_releases_only_expired_on_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "k.sqlite"
            k.migrate(db)
            for tid in ("T-SRV1", "T-SRV2"):
                run_cli("add-ticket", "--ticket", tid, "--assignee", "alice",
                        "--attempt", "v1", "--status", "OPEN", db=db)
                run_cli("claim", "--ticket", tid, "--holder", "alice",
                        "--ttl-seconds", "10", db=db)
            with k.db_conn(db) as conn:
                conn.execute("UPDATE lease SET expires_at = "
                             "'2026-12-26T00:00:00+08:00' WHERE ticket_id = 'T-SRV1'")
                conn.commit()
            proc = subprocess.Popen(
                [sys.executable, "-m", "kranial", "--db", str(db),
                 "dashboard", "--serve", "--port", "0"],
                stdout=subprocess.PIPE, text=True, cwd=str(ROOT))
            try:
                line = proc.stdout.readline()
                import re as _re
                port = int(_re.search(r"http://[^:]+:(\d+)", line).group(1))
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", "/")
                page = conn.getresponse().read().decode("utf-8")
                self.assertIn('id="cleanup-btn"', page)
                conn.request("POST", "/cleanup")
                result = json.loads(conn.getresponse().read().decode("utf-8"))
                self.assertEqual(result["released"], ["T-SRV1"])
            finally:
                proc.terminate()
                proc.wait(timeout=10)
            with k.db_conn(db) as conn:
                rows = {r[0]: r[1] for r in conn.execute(
                    "SELECT ticket_id, released_at FROM lease")}
            self.assertIsNotNone(rows["T-SRV1"])
            self.assertIsNone(rows["T-SRV2"])  # live lease untouched


if __name__ == "__main__":
    unittest.main()
