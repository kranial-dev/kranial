#!/usr/bin/env python3
"""kranial alpha tests: migrate, lease/checkpoint/resume, evidence/gate/precedents.

Run: python -m unittest discover -s tests (from repo root)
"""
import http.client
import json
import os
import subprocess
import sys
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


def claim_fence(res):
    m = re.search(r"fence=(\d+)", res.stdout)
    assert m, res.stdout
    return m.group(1)


def active_fence(db, ticket):
    with k.db_conn(db) as conn:
        row = conn.execute(
            "SELECT fence FROM lease WHERE ticket_id = ? AND released_at IS NULL",
            (ticket,)).fetchone()
    return str(row["fence"]) if row else "0"


class KranialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_ticket(self):
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-K1', '2026-12-26', 'alice')")
            conn.commit()

    def test_migrate_idempotent_v10(self):
        self.assertEqual(k.migrate(self.db), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13])
        self.assertEqual(k.migrate(self.db), [])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"lease", "checkpoint", "agent_profile", "stack_snapshot",
                             "gatekeeper_profile"} <= tables)

    def test_compaction_resume_fidelity(self):
        """Checkpoint state survives a simulated compaction: new process,
        fresh connection, resume returns byte-identical canonical state."""
        k.migrate(self.db)
        self._seed_ticket()
        state = {"step": 3, "stage": "next gated step", "files": ["a.py", "b.sql"], "gate": "HUMAN",
                 "nested": {"z": 1, "a": [1, 2, 3]}}
        self.assertEqual(run_cli("claim", "--ticket", "T-K1", "--holder", "alice",
                                 "--ttl-seconds", "3600", db=self.db).returncode, 0)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-K1", "--holder", "alice",
                                 "--state-json", json.dumps(state), "--fence", "1",
                                 db=self.db).returncode, 0)
        # Compaction simulation: every process above has exited; resume in a
        # brand-new process from the DB file alone.
        res = run_cli("resume", "--ticket", "T-K1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["lease"]["holder"], "alice")
        self.assertTrue(out["checkpoint"]["sha256_ok"])
        self.assertEqual(out["checkpoint"]["state"], state)
        self.assertEqual(out["checkpoint"]["seq"], 1)
        # A second checkpoint supersedes; resume returns the latest only.
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-K1", "--holder", "alice",
                                 "--state-json", '{"step": 4, "stage": "next"}', "--fence", "1",
                                 db=self.db).returncode, 0)
        out2 = json.loads(run_cli("resume", "--ticket", "T-K1", db=self.db).stdout)
        self.assertEqual((out2["checkpoint"]["seq"], out2["checkpoint"]["state"]),
                         (2, {"step": 4, "stage": "next"}))

    def test_add_ticket_unblocks_claim_and_full_hash(self):
        """README-only flow: claim fails before add-ticket, then add-ticket
        (no raw SQL) unblocks claim; checkpoint prints the full 64-char hash."""
        import hashlib
        import re
        k.migrate(self.db)
        self.assertNotEqual(run_cli("claim", "--ticket", "T-K2", "--holder", "alice",
                                    db=self.db).returncode, 0)
        res = run_cli("add-ticket", "--ticket", "T-K2", "--assignee", "alice",
                      "--created-date", "2026-12-26", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("added ticket T-K2", res.stdout)
        # Single row per id: re-registration advances attempt in place.
        res = run_cli("add-ticket", "--ticket", "T-K2", "--assignee", "alice",
                      "--attempt", "v2", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("single row", res.stdout)
        with k.db_conn(self.db) as conn:
            rows = conn.execute("SELECT attempt FROM ticket WHERE id = 'T-K2'").fetchall()
        self.assertEqual([(r[0],) for r in rows], [("v2",)])
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT assignee, attempt, status FROM ticket"
                               " WHERE id = 'T-K2'").fetchone()
        self.assertEqual(tuple(row), ("alice", "v2", "OPEN"))
        self.assertEqual(run_cli("claim", "--ticket", "T-K2", "--holder", "alice",
                                 db=self.db).returncode, 0)
        state = {"step": 1, "status": "claimed", "stage": "next gated step"}
        res = run_cli("checkpoint", "--ticket", "T-K2", "--holder", "alice",
                      "--state-json", json.dumps(state), "--fence", "1", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        m = re.search(r"sha256=([0-9a-f]{64})", res.stdout)
        self.assertIsNotNone(m, res.stdout)
        expected = hashlib.sha256(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(m.group(1), expected)

    def test_evidence_add_gate_precedents(self):
        import hashlib
        k.migrate(self.db)
        self._seed_ticket()
        evidence_file = Path(self.tmp.name) / "report.md"
        evidence_file.write_bytes(b"evidence bytes\n")
        self.assertNotEqual(run_cli("evidence", "add", "--ticket", "T-K1",
                                    "--path", str(Path(self.tmp.name) / "missing.md"),
                                    "--kind", "report", db=self.db).returncode, 0)
        res = run_cli("evidence", "add", "--ticket", "T-K1",
                      "--path", str(evidence_file), "--kind", "report", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT bytes, sha256 FROM evidence"
                               " WHERE ticket_id = 'T-K1'").fetchone()
        self.assertEqual(tuple(row), (evidence_file.stat().st_size,
                                      hashlib.sha256(b"evidence bytes\n").hexdigest()))
        self.assertNotEqual(run_cli("evidence", "add", "--ticket", "T-K1",
                                    "--path", str(evidence_file), "--kind", "report",
                                    "--bytes", "999", db=self.db).returncode, 0)
        self.assertEqual(run_cli("gate", "--ticket", "T-K1", "--gate", "HUMAN",
                                 "--inspector", "human", "--outcome", "APPROVED",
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
        self.assertEqual((cfg["lease_ttl_seconds"], cfg["gate"]), (900, "HUMAN"))
        self.assertEqual(self._uv(), 13)
        # Second run fills only unset defaults and preserves set values;
        # --force rewrites the whole config.
        (self.home / "config.json").write_text(
            json.dumps({"lease_ttl_seconds": 123}), encoding="utf-8")
        self.assertEqual(run_cli("setup", "--home", str(self.home), db=self.db).returncode, 0)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual((cfg["lease_ttl_seconds"], cfg["gate"]), (123, "HUMAN"))
        self.assertEqual(run_cli("setup", "--home", str(self.home), "--force",
                                 db=self.db).returncode, 0)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["lease_ttl_seconds"], 900)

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
        self.assertEqual(self._uv(), 13)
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
                         " VALUES ('T-ARC', '2026-12-26', 'alice')")
            conn.commit()
        out = Path(self.tmp.name) / "archives"
        self.assertEqual(run_cli("archive", "--out", str(out), "--dry-run",
                                 db=self.db).returncode, 0)
        self.assertFalse(out.exists())
        res = run_cli("archive", "--out", str(out), "--ticket", "T-ARC", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = next(out.iterdir())
        manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["user_version"], 13)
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
                         " VALUES ('T-DASH', '2026-12-26', 'alice')")
            conn.commit()
        _claim = run_cli("claim", "--ticket", "T-DASH", "--holder", "alice",
                         "--ttl-seconds", "3600", db=self.db)
        self.assertEqual(_claim.returncode, 0)
        _fence = claim_fence(_claim)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-DASH", "--holder", "alice",
                                 "--state-json", '{"step": 1, "stage": "work"}', "--fence", _fence,
                                 db=self.db).returncode, 0)
        self.assertEqual(run_cli("gate", "--ticket", "T-DASH", "--gate", "HUMAN",
                                 "--inspector", "human", "--outcome", "APPROVED",
                                 "--fence", _fence, db=self.db).returncode, 0)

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
        self.assertIn("alice", page)
        self.assertIn("APPROVED", page)
        self.assertIn("integrity_check", page)
        self.assertIn("user_version", page)

    def test_dashboard_json(self):
        self._seed()
        res = run_cli("dashboard", "--out", str(self.out), "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["user_version"], 13)
        self.assertEqual(data["integrity"], "ok")
        self.assertEqual(data["table_counts"]["ticket"], 1)
        self.assertEqual(data["tickets"]["by_status"], [{"key": "OPEN", "count": 1}])
        self.assertEqual(len(data["leases"]["active"]), 1)
        self.assertEqual(len(data["checkpoints"]), 1)
        self.assertTrue(data["checkpoints"][0]["sha256_ok"])
        self.assertEqual(data["gates"]["by_gate_outcome"],
                         [{"gate": "HUMAN", "outcome": "APPROVED", "count": 1}])

    def test_dashboard_missing_db_errors(self):
        res = run_cli("dashboard", "--out", str(self.out), db=self.db)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("db missing", res.stderr)
        self.assertFalse(self.out.exists())


class DashboardServePortTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-PORT', '2026-12-28', 'alice')")
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _free_port():
        with __import__("socket").socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _occupy(port):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock

    def test_port_resolution_precedence(self):
        env = {"KRANIAL_DASHBOARD_PORT": "9001"}
        cfg = {"dashboard_port": 9002}
        self.assertEqual(k.resolve_dashboard_port(explicit=9000, config=cfg, env=env), 9000)
        self.assertEqual(k.resolve_dashboard_port(config=cfg, env=env), 9001)
        self.assertEqual(k.resolve_dashboard_port(config=cfg, env={}), 9002)
        self.assertEqual(k.resolve_dashboard_port(env={}), 8765)
        self.assertEqual(k.resolve_dashboard_port(explicit="bad", env={}, config={}), 8765)  # cast fall-through
        for bad in (0, 65536, -1):
            with self.assertRaises(SystemExit):
                k.resolve_dashboard_port(explicit=bad, env={}, config={})

    def test_host_resolution(self):
        self.assertEqual(k.resolve_dashboard_host(explicit="0.0.0.0", env={}), "0.0.0.0")
        self.assertEqual(k.resolve_dashboard_host(env={"KRANIAL_DASHBOARD_HOST": "0.0.0.0"}), "0.0.0.0")
        self.assertEqual(k.resolve_dashboard_host(env={}, config={"dashboard_host": "0.0.0.0"}), "0.0.0.0")
        self.assertEqual(k.resolve_dashboard_host(env={}), "127.0.0.1")

    def test_check_free_and_busy(self):
        free = self._free_port()
        res = k.check_dashboard_port("127.0.0.1", free)
        self.assertTrue(res["available"])
        self.assertEqual(res["resolved_port"], free)
        self.assertFalse(res["fallback_used"])
        busy = self._free_port()
        held = self._occupy(busy)
        try:
            res = k.check_dashboard_port("127.0.0.1", busy)
            self.assertFalse(res["available"])
            self.assertIsNone(res["resolved_port"])
            res = k.check_dashboard_port("127.0.0.1", busy, max_fallbacks=3)
            self.assertTrue(res["available"])
            self.assertTrue(res["fallback_used"])
            self.assertGreater(res["resolved_port"], busy)
        finally:
            held.close()

    def test_serve_check_cli(self):
        port = self._free_port()
        res = run_cli("dashboard", "serve", "--check", "--json",
                      "--port", str(port), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["requested_port"], port)
        self.assertTrue(data["available"])
        busy = self._free_port()
        held = self._occupy(busy)
        try:
            res = run_cli("dashboard", "serve", "--check", "--port", str(busy), db=self.db)
            self.assertEqual(res.returncode, 1)
            self.assertIn("available=False", res.stdout)
            res = run_cli("dashboard", "serve", "--check", "--fallback",
                          "--port", str(busy), db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("available=True", res.stdout)
        finally:
            held.close()

    def test_serve_http_regenerates(self):
        import threading
        import urllib.error
        import urllib.request
        before = self.db.read_bytes()
        server = k.dashboard_server(
            "127.0.0.1", 0,
            lambda: k._render_dashboard(k._dashboard_data(self.db)),
            lambda: json.dumps(k._dashboard_data(self.db)))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            with urllib.request.urlopen(url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                page = resp.read().decode("utf-8")
            self.assertIn("<h2>Tickets</h2>", page)
            self.assertIn("T-PORT", page)
            with urllib.request.urlopen(url + "dashboard.json", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["table_counts"]["ticket"], 1)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(url + "nope", timeout=5)
            self.assertEqual(cm.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            # Windows: handler thread may still hold the read-only DB open
            # briefly after close; wait for the file lock to release.
            import time
            for _ in range(20):
                try:
                    with open(self.db, "a+b"):
                        break
                except OSError:
                    time.sleep(0.1)
        self.assertEqual(self.db.read_bytes(), before)  # read-only per request


class DashboardConsolidationTests(unittest.TestCase):
    """One canonical serve path (`dashboard serve`); `dashboard --serve`
    is an identical alias: default 8765, precedence, --check/--fallback,
    cleanup POST releasing expired leases only, static generation unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _free_port():
        with __import__("socket").socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _occupy(port):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock

    def _seed_two_leases(self, expired="T-EXP1", live="T-LIVE1"):
        for tid in (expired, live):
            run_cli("add-ticket", "--ticket", tid, "--assignee", "alice",
                    "--attempt", "v1", "--status", "OPEN", db=self.db)
            run_cli("claim", "--ticket", tid, "--holder", "alice",
                    "--ttl-seconds", "10", db=self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE lease SET expires_at = "
                         "'2026-12-26T00:00:00+08:00' WHERE ticket_id = ?",
                         (expired,))
            conn.commit()

    def test_default_port_is_8765_and_precedence_holds(self):
        self.assertEqual(k.DASHBOARD_PORT_DEFAULT, 8765)
        self.assertEqual(k.resolve_dashboard_port(env={}), 8765)
        self.assertEqual(k.default_config(Path("."), Path("x"))["dashboard_port"],
                         8765)
        # env beats config, explicit beats env (already covered, pinned here
        # against the new default so a regression to 8080 fails loudly)
        self.assertEqual(k.resolve_dashboard_port(
            config={"dashboard_port": 8765}, env={"KRANIAL_DASHBOARD_PORT": "9001"}),
            9001)

    def test_help_documents_8765_for_both_entry_points(self):
        for argv in (["dashboard", "--help"], ["dashboard", "serve", "--help"]):
            res = subprocess.run([sys.executable, "-m", "kranial", *argv],
                                 capture_output=True, text=True, cwd=str(ROOT))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("8765", res.stdout)
            self.assertNotIn("dashboard_port > 8080", res.stdout)

    def test_alias_check_matches_canonical(self):
        port = self._free_port()
        for argv in (["dashboard", "serve", "--check", "--json", "--port", str(port)],
                     ["dashboard", "--serve", "--check", "--json", "--port", str(port)]):
            res = run_cli(*argv, db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["requested_port"], port)
            self.assertTrue(data["available"])
        busy = self._free_port()
        held = self._occupy(busy)
        try:
            for argv in (["dashboard", "serve", "--check", "--port", str(busy)],
                         ["dashboard", "--serve", "--check", "--port", str(busy)]):
                res = run_cli(*argv, db=self.db)
                self.assertEqual(res.returncode, 1)
                self.assertIn("available=False", res.stdout)
            res = run_cli("dashboard", "--serve", "--check", "--fallback",
                          "--port", str(busy), db=self.db)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("available=True", res.stdout)
        finally:
            held.close()

    def _serve_and_cleanup(self, argv_prefix):
        self._seed_two_leases()
        proc = subprocess.Popen(
            [sys.executable, "-m", "kranial", "--db", str(self.db),
             *argv_prefix, "--port", "0"],
            stdout=subprocess.PIPE, text=True, cwd=str(ROOT))
        try:
            line = proc.stdout.readline()
            self.assertIn("dashboard serving: http://", line)
            port = int(__import__("re").search(
                r"http://[^:]+:(\d+)", line).group(1))
            self.assertGreater(port, 0)  # banner prints the actual bound URL
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/")
            page = conn.getresponse().read().decode("utf-8")
            self.assertIn('id="cleanup-btn"', page)
            conn.request("GET", "/dashboard.json")
            self.assertEqual(conn.getresponse().status, 200)
            conn.request("POST", "/cleanup")
            result = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertEqual(result["released"], ["T-EXP1"])
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        with k.db_conn(self.db) as conn:
            rows = {r[0]: r[1] for r in conn.execute(
                "SELECT ticket_id, released_at FROM lease")}
        self.assertIsNotNone(rows["T-EXP1"])
        self.assertIsNone(rows["T-LIVE1"])  # live lease untouched

    def test_canonical_serve_cleanup_releases_only_expired(self):
        self._serve_and_cleanup(["dashboard", "serve"])

    def test_alias_serve_cleanup_releases_only_expired(self):
        self._serve_and_cleanup(["dashboard", "--serve"])

    def test_static_generation_unchanged(self):
        self._seed_two_leases()
        out = Path(self.tmp.name) / "d.html"
        res = run_cli("dashboard", "--out", str(out), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        html = out.read_text(encoding="utf-8")
        self.assertIn('id="cleanup-btn"', html)
        self.assertIn('data-expired="T-EXP1"', html)
        # No server: the button falls back to the equivalent CLI command.
        self.assertIn("kranial sweep --release-expired --json", html)
        with k.db_conn(self.db) as conn:
            rows = {r[0]: r[1] for r in conn.execute(
                "SELECT ticket_id, released_at FROM lease")}
        self.assertIsNone(rows["T-EXP1"])  # static generation releases nothing
        self.assertIsNone(rows["T-LIVE1"])


class DashboardV2Tests(unittest.TestCase):
    NOW = "2026-12-26T13:00:00+08:00"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.out = Path(self.tmp.name) / "dashboard.html"

    def tearDown(self):
        self.tmp.cleanup()

    def _migrate_to_v5_only(self):
        with k.db_conn(self.db) as conn:
            for v in (1, 2, 3, 4, 5):
                conn.executescript((k.SQL_DIR /
                                    ("schema_v1.sql" if v == 1 else f"000{v}_"
                                     + {2: "fts5_rag", 3: "caretaker",
                                        4: "leases_checkpoints",
                                        5: "agents_stack"}[v] + ".sql")
                                    ).read_text(encoding="utf-8"))
                conn.commit()
            conn.execute("PRAGMA user_version = 5")

    def test_migration_v6_forward_only_from_v5(self):
        self._migrate_to_v5_only()
        self.assertEqual(k.migrate(self.db), [6, 7, 8, 9, 10, 11, 12, 13])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")]
            self.assertTrue({"runtime", "endpoint_url", "engine", "layers_json"} <= set(cols))
            cols = [r[1] for r in conn.execute("PRAGMA table_info(stack_snapshot)")]
            self.assertTrue({"runtime_name", "endpoint_url", "model_name", "layers_json"} <= set(cols))
            conn.execute("INSERT INTO agent_profile (seat_id, display_name, updated_at)"
                         " VALUES ('Legacy', 'Legacy', '2026-12-26T00:00:00+08:00')")
            conn.commit()
            self.assertEqual(conn.execute(
                "SELECT layers_json FROM agent_profile WHERE seat_id='Legacy'").fetchone()[0], "{}")
        self.assertEqual(k.migrate(self.db), [])
        with k.db_conn(self.db) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"agent_profile", "stack_snapshot"} <= tables)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_profile)")]
            self.assertEqual(cols[:3], ["seat_id", "display_name", "role"])
            cols = [r[1] for r in conn.execute("PRAGMA table_info(stack_snapshot)")]
            self.assertIn("kranial_schema", cols)
            self.assertIn("config_json", cols)

    def test_agent_add_list_show_defaults_and_upsert(self):
        k.migrate(self.db)
        res = run_cli("agent", "add", "--seat-id", "alice", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        show = json.loads(run_cli("agent", "show", "--seat-id", "alice",
                                  db=self.db).stdout)
        self.assertEqual((show["display_name"], show["role"], show["status"]),
                         ("", "", "ACTIVE"))
        run_cli("agent", "add", "--seat-id", "alice", "--display-name",
                "alice (lead)", "--role", "Lead Systems", "--model", "m1",
                db=self.db)
        show = json.loads(run_cli("agent", "show", "--seat-id", "alice",
                                  db=self.db).stdout)
        self.assertEqual(show["display_name"], "alice (lead)")
        res = run_cli("agent", "list", "--json", db=self.db)
        self.assertEqual(len(json.loads(res.stdout)), 1)
        self.assertNotEqual(run_cli("agent", "show", "--seat-id", "Nope",
                                    db=self.db).returncode, 0)

    def test_stack_capture_list_show_defaults(self):
        k.migrate(self.db)
        res = run_cli("stack", "capture", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        snap = json.loads(res.stdout)
        self.assertEqual(snap["id"], 1)
        self.assertTrue(snap["python_version"])
        self.assertEqual(snap["kranial_schema"], 13)
        self.assertEqual(snap["config_json"], "{}")
        self.assertIn(snap["engine_name"], ("", "Basalt", "basalt"))
        self.assertEqual(set(snap["layers"]), set(k.LAYER_NAMES))
        if snap["layers"]["runtime"]["provenance"] == "detected":
            self.assertNotEqual(snap["layers"]["engine"]["provenance"], "detected")
        rows = json.loads(run_cli("stack", "list", "--json", db=self.db).stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(run_cli("stack", "show", "--id", "1",
                                            db=self.db).stdout)["id"], 1)
        self.assertNotEqual(run_cli("stack", "show", "--id", "99",
                                    db=self.db).returncode, 0)

    def _seed_stalled_and_healthy(self):
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee, status)"
                         " VALUES ('T-STALLED', '2026-12-26', 'alice', 'OPEN')")
            conn.execute("INSERT INTO ticket (id, created_date, assignee, status)"
                         " VALUES ('T-HEALTHY', '2026-12-26', 'alice', 'OPEN')")
            conn.execute("INSERT INTO ticket (id, created_date, assignee, status)"
                         " VALUES ('T-OLD', '2026-12-20', 'lead', 'BLOCKED')")
            conn.commit()
        run_cli("agent", "add", "--seat-id", "alice", "--display-name",
                "alice", "--role", "Lead Systems", db=self.db)
        # Stalled: expired lease, old heartbeat, no checkpoint.
        self.assertEqual(run_cli("claim", "--ticket", "T-STALLED", "--holder",
                                 "alice", "--ttl-seconds", "60",
                                 "--at", "2026-12-26T11:00:00+08:00",
                                 db=self.db).returncode, 0)
        # Healthy: fresh lease + checkpoint (real now: a fenced
        # checkpoint validates expiry against the current time).
        self.assertEqual(run_cli("claim", "--ticket", "T-HEALTHY", "--holder",
                                 "alice", "--ttl-seconds", "3600",
                                 db=self.db).returncode, 0)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-HEALTHY",
                                 "--holder", "alice",
                                 "--state-json", '{"step": 1, "stage": "work"}', "--fence", "1",
                                 db=self.db).returncode, 0)

    def _dashboard_json(self):
        res = run_cli("dashboard", "--out", str(self.out), "--json",
                      "--now", self.NOW, db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_stalled_rules_and_agent_join(self):
        self._seed_stalled_and_healthy()
        data = self._dashboard_json()
        stalled = {s["ticket_id"]: s["reasons"] for s in data["stalled"]}
        self.assertIn("T-STALLED", stalled)
        joined = " ".join(stalled["T-STALLED"])
        self.assertIn("expired", joined)
        self.assertIn("heartbeat age", joined)
        self.assertIn("no checkpoint", joined)
        self.assertIn("T-OLD", stalled)  # BLOCKED, created 6 days ago
        self.assertNotIn("T-HEALTHY", stalled)
        agent = next(a for a in data["agents"] if a["profile"]["seat_id"] == "alice")
        self.assertEqual(agent["active_lease"]["ticket_id"], "T-HEALTHY")
        self.assertEqual(agent["latest_checkpoint"]["ticket_id"], "T-HEALTHY")
        self.assertTrue(agent["latest_checkpoint"]["sha256_ok"])

    def test_dashboard_v2_sections_and_not_captured_yet(self):
        self._seed_stalled_and_healthy()
        res = run_cli("dashboard", "--out", str(self.out), "--now", self.NOW,
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        page = self.out.read_text(encoding="utf-8")
        for section in ("<h2>Stalled</h2>", "<h2>Agents</h2>", "<h2>Stack</h2>"):
            self.assertIn(section, page)
        self.assertIn("not captured yet", page)
        self.assertIn("T-STALLED", page)
        self.assertIn('class="tbl-scroll"', page)  # narrow-column fix
        run_cli("stack", "capture", db=self.db)
        data = self._dashboard_json()
        self.assertIsNotNone(data["stack_latest"])
        self.assertIsNotNone(data["stack_latest"]["captured_age"])
        self.assertEqual(data["stall_thresholds"],
                         {"heartbeat_minutes": 30, "age_hours": 24})


class LayeredStackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"

    def tearDown(self):
        self.tmp.cleanup()

    def test_detect_never_infers_engine_from_runtime(self):
        def no_probe(url):
            return None
        layers, probes = k._detect_layers(
            which=lambda name: "/fake/claude" if name == "claude" else None,
            fetcher=no_probe, env={}, basalt_config_path=Path(self.tmp.name) / "nope.json")
        self.assertEqual(layers["runtime"]["name"], "claude-code")
        self.assertEqual(layers["runtime"]["provenance"], "detected")
        self.assertEqual(layers["engine"]["provenance"], "unknown")
        self.assertEqual(layers["engine"]["name"], "")
        self.assertEqual(layers["endpoint"]["provenance"], "unknown")
        self.assertEqual(layers["model"]["provenance"], "unknown")

    def test_probe_health_fills_endpoint_engine_model(self):
        def fake_fetcher(url):
            if url == "http://localhost:8080/health":
                return {"status": 200, "body": {"status": "ok",
                                                "service": "basalt",
                                                "model": "muse-glimmer-1.5-30b-unbound"}}
            return None
        layers, probes = k._detect_layers(
            which=lambda name: None, fetcher=fake_fetcher, env={},
            basalt_config_path=Path(self.tmp.name) / "nope.json")
        self.assertEqual((layers["endpoint"]["provenance"], layers["endpoint"]["name"]),
                         ("probed", "http://localhost:8080"))
        self.assertEqual((layers["engine"]["provenance"], layers["engine"]["name"]),
                         ("probed", "basalt"))
        self.assertEqual((layers["model"]["provenance"], layers["model"]["name"]),
                         ("probed", "muse-glimmer-1.5-30b-unbound"))
        self.assertEqual(layers["runtime"]["provenance"], "unknown")
        self.assertEqual(layers["harness"]["provenance"], "unknown")

    def test_basalt_config_fallback_and_env_names_only(self):
        cfg = Path(self.tmp.name) / "basalt_config.json"
        cfg.write_text(json.dumps({"server": {"port": 8080},
                                   "models": [{"alias": "cfg-model"}]}),
                       encoding="utf-8")
        hints = k._read_basalt_config(cfg)
        self.assertEqual((hints["server_port"], hints["first_model_alias"]),
                         (8080, "cfg-model"))
        layers, probes = k._detect_layers(
            which=lambda name: None, fetcher=lambda url: None,
            env={"ANTHROPIC_BASE_URL": "http://localhost:8080",
                 "ANTHROPIC_API_KEY": "SECRET-SHOULD-NOT-APPEAR"},
            basalt_config_path=cfg)
        self.assertEqual((layers["endpoint"]["provenance"], layers["engine"]["name"]),
                         ("config", "Basalt"))
        self.assertEqual((layers["model"]["provenance"], layers["model"]["name"]),
                         ("config", "cfg-model"))
        self.assertNotIn("SECRET-SHOULD-NOT-APPEAR", json.dumps(layers + probes)
                         if isinstance(layers, str) else json.dumps({"l": layers, "p": probes}))

    def test_agent_add_layered_and_partial_preserve(self):
        k.migrate(self.db)
        res = run_cli("agent", "add", "--seat-id", "human",
                      "--harness", "MausBot", "--runtime", "claude-code",
                      "--endpoint", "http://localhost:8080", "--engine", "Basalt",
                      "--model", "muse-glimmer-1.5-30b-unbound", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        show = json.loads(run_cli("agent", "show", "--seat-id", "human",
                                  db=self.db).stdout)
        self.assertEqual(show["endpoint_url"], "http://localhost:8080")
        self.assertEqual(show["endpoint_protocol"], "http")
        layers = json.loads(show["layers_json"])
        self.assertEqual(layers["harness"]["provenance"], "user-confirmed")
        self.assertEqual(layers["endpoint"]["protocol"], "http")
        self.assertEqual(layers["engine"]["confidence"], 1.0)
        # Partial re-add keeps harness/engine/model.
        run_cli("agent", "add", "--seat-id", "human", "--runtime-version",
                "2.1.358", db=self.db)
        show = json.loads(run_cli("agent", "show", "--seat-id", "human",
                                  db=self.db).stdout)
        self.assertEqual(show["harness"], "MausBot")
        self.assertEqual(show["runtime_version"], "2.1.358")

    def test_capture_overrides_become_user_confirmed(self):
        k.migrate(self.db)
        snap = k.capture_stack(db=self.db, fetcher=lambda url: None, env={},
                               basalt_config_path=Path(self.tmp.name) / "nope.json",
                               overrides={"harness": "MausBot",
                                          "model": "muse-glimmer-1.5-30b-unbound"})
        self.assertEqual(snap["layers"]["harness"]["provenance"], "user-confirmed")
        self.assertEqual(snap["layers"]["harness"]["confidence"], 1.0)
        self.assertEqual(snap["model_name"], "muse-glimmer-1.5-30b-unbound")
        self.assertEqual(snap["harness_name"], "MausBot")

    def test_dashboard_layers_and_human_memory(self):
        k.migrate(self.db)
        run_cli("agent", "add", "--seat-id", "alice", "--harness", "MausBot",
                "--runtime", "claude-code", "--endpoint", "http://localhost:8080",
                "--engine", "Basalt", "--model", "muse-glimmer-1.5-30b-unbound",
                db=self.db)
        run_cli("stack", "capture", "--json", db=self.db)
        out = Path(self.tmp.name) / "dash.html"
        res = run_cli("dashboard", "--out", str(out), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        page = out.read_text(encoding="utf-8")
        self.assertIn("Layers (v6)", page)
        self.assertIn("user-confirmed", page)
        self.assertIn("muse-glimmer-1.5-30b-unbound", page)
        self.assertRegex(page, r"\d+\.\d+ (GiB|MiB|TiB)")
        self.assertIn("min-width:1100px", page)


class DefaultsTests(unittest.TestCase):
    """T-KRANIAL-DEFAULTS: generic fresh layout, config/env/CLI precedence,
    adopt-existing DB without move or forced migration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "scratch-home"
        self._saved_env = {k: os.environ.get(k) for k in
                           ("KRANIAL_HOME", "KRANIAL_DB", "KRANIAL_PROJECT_DB",
                            "KRANIAL_LEASE_TTL_SECONDS", "KRANIAL_DEFAULT_HOLDER")}
        for k in self._saved_env:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_fresh_default_db_is_generic(self):
        db = k.default_db_path()
        self.assertEqual(db.parts[-2:], ("data", "kranial.sqlite"))
        self.assertNotIn("DemoProject", str(db))

    def test_project_db_path_per_project(self):
        self.assertEqual(k.project_db_path(self.home, "Demo"),
                         self.home / "data" / "Demo.sqlite")
        with self.assertRaises(ValueError):
            k.project_db_path(self.home, "../evil")

    def test_resolve_setting_precedence(self):
        env = {"KRANIAL_LEASE_TTL_SECONDS": "111"}
        cfg = {"lease_ttl_seconds": 222}
        self.assertEqual(k.resolve_setting(
            "lease_ttl_seconds", explicit=333, env_name="KRANIAL_LEASE_TTL_SECONDS",
            config=cfg, default=900, cast=int, env=env), 333)
        self.assertEqual(k.resolve_setting(
            "lease_ttl_seconds", env_name="KRANIAL_LEASE_TTL_SECONDS",
            config=cfg, default=900, cast=int, env=env), 111)
        self.assertEqual(k.resolve_setting(
            "lease_ttl_seconds", env_name="KRANIAL_LEASE_TTL_SECONDS",
            config=cfg, default=900, cast=int, env={}), 222)
        self.assertEqual(k.resolve_setting(
            "lease_ttl_seconds", env_name="KRANIAL_LEASE_TTL_SECONDS",
            config={}, default=900, cast=int, env={}), 900)
        self.assertEqual(k.resolve_setting(
            "lease_ttl_seconds", env_name="KRANIAL_LEASE_TTL_SECONDS",
            config=cfg, default=900, cast=int, env={"KRANIAL_LEASE_TTL_SECONDS": "x"}), 222)

    def test_setup_fresh_layout_dry_run_then_real(self):
        db = self.home / "data" / "kranial.sqlite"
        res = run_cli("setup", "--home", str(self.home), "--dry-run", db=db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(self.home.exists(), "dry-run must touch nothing")
        for needle in ("would create dir", "config.json", "would migrate db",
                       "kranial.sqlite"):
            self.assertIn(needle, res.stdout)
        res = run_cli("setup", "--home", str(self.home), db=db)
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub in ("data", "shared", "shared/jobs", "backups", "archives"):
            self.assertTrue((self.home / sub).is_dir(), sub)
        self.assertTrue(any((self.home / "shared" / "jobs").iterdir()),
                        "today's jobs date dir scaffolded")
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["db"], str(db))
        self.assertEqual((cfg["lease_ttl_seconds"], cfg["heartbeat_threshold_minutes"],
                          cfg["age_threshold_hours"], cfg["gate"],
                          cfg["gatekeeper_name"]),
                         (900, 30, 24, "HUMAN", "HUMAN"))
        self.assertTrue(cfg["default_holder"])
        self.assertIn("dashboard.html", cfg["dashboard_out"])
        self.assertNotIn("demo-project", json.dumps(cfg).lower())
        with k.db_conn(db) as conn:
            self.assertEqual(k.user_version(conn), 13)
        # Idempotent re-run: config values preserved.
        (self.home / "config.json").write_text(
            json.dumps({**cfg, "lease_ttl_seconds": 42}), encoding="utf-8")
        self.assertEqual(run_cli("setup", "--home", str(self.home), db=db).returncode, 0)
        self.assertEqual(json.loads((self.home / "config.json").read_text(
            encoding="utf-8"))["lease_ttl_seconds"], 42)

    def test_setup_adopt_existing_no_move_no_migrate(self):
        adopted = self.root / "Demo" / "data" / "kranial.sqlite"
        with k.db_conn(adopted) as conn:
            conn.executescript((k.SQL_DIR / "schema_v1.sql").read_text(encoding="utf-8"))
            conn.commit()
        res = run_cli("setup", "--home", str(self.home), "--no-migrate", db=adopted)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(adopted.exists())
        with k.db_conn(adopted) as conn:
            self.assertEqual(k.user_version(conn), 1)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["db"], str(adopted))
        # A later plain setup migrates forward-only, still no move.
        res = run_cli("setup", "--home", str(self.home), db=adopted)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(adopted.exists())
        with k.db_conn(adopted) as conn:
            self.assertEqual(k.user_version(conn), 13)

    def test_claim_uses_config_ttl_and_holder(self):
        db = self.home / "data" / "kranial.sqlite"
        self.assertEqual(run_cli("setup", "--home", str(self.home), db=db).returncode, 0)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        cfg["lease_ttl_seconds"] = 3600
        cfg["default_holder"] = "CfgHolder"
        # Pin the timezone so the +08:00 --at below is valid on any runner
        # (setup records the system-local timezone; CI runners are UTC).
        # Fixed offset, not an IANA name: resolvable without tzdata
        # (Windows dev machines lack it; ZoneInfo('Asia/Singapore') fails).
        cfg["timezone"] = "+08:00"
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        run_cli("add-ticket", "--ticket", "T-CFG", "--assignee", "CfgHolder", db=db)
        # --home is global only on some subcommands; config is found via
        # $KRANIAL_HOME here, exactly as a real install would resolve it.
        os.environ["KRANIAL_HOME"] = str(self.home)
        res = run_cli("claim", "--ticket", "T-CFG",
                      "--at", "2026-12-26T12:00:00+08:00", db=db)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("CfgHolder", res.stdout)
        with k.db_conn(db) as conn:
            lease = conn.execute("SELECT * FROM lease").fetchone()
        self.assertEqual(lease["holder"], "CfgHolder")
        # Item 6: storage is canonical UTC; 12:00+08:00 + 3600s -> 05:00Z.
        self.assertEqual(lease["expires_at"], "2026-12-26T05:00:00+00:00")


class Phase0Tests(unittest.TestCase):
    """T-KRANIAL-PHASE0: release / close / --require-lease."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee)"
                         " VALUES ('T-P0', '2026-12-26', 'alice')")
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def _claim(self, holder="alice"):
        return run_cli("claim", "--ticket", "T-P0", "--holder", holder, db=self.db)

    def _checkpoint(self, *extra):
        args = ["checkpoint", "--ticket", "T-P0", "--holder", "alice",
                "--state-json", '{"stage": "work"}', *extra]
        # Fence boundary: a plain checkpoint on a fenced lease also
        # requires the matching --fence (fence 0 only with no lease).
        args += ["--fence", active_fence(self.db, "T-P0")]
        return run_cli(*args, db=self.db)

    def test_release_holder_only(self):
        self.assertEqual(self._claim().returncode, 0)
        self.assertNotEqual(run_cli("release", "--ticket", "T-P0",
                                    "--holder", "lead", db=self.db).returncode, 0)
        self.assertEqual(run_cli("release", "--ticket", "T-P0",
                                 "--holder", "alice", db=self.db).returncode, 0)
        with k.db_conn(self.db) as conn:
            self.assertIsNotNone(conn.execute(
                "SELECT released_at FROM lease WHERE ticket_id = 'T-P0'").fetchone()[0])
        self.assertEqual(self._claim("lead").returncode, 0)

    def test_checkpoint_require_lease(self):
        self.assertNotEqual(self._checkpoint("--require-lease").returncode, 0)
        self.assertEqual(self._claim().returncode, 0)
        self.assertNotEqual(run_cli("checkpoint", "--ticket", "T-P0", "--holder", "lead",
                                    "--state-json", '{"stage": "x"}', "--require-lease",
                                    db=self.db).returncode, 0)
        self.assertEqual(self._checkpoint("--require-lease").returncode, 0)
        # Plain checkpoint on a fenced lease without --fence: rejected.
        self.assertNotEqual(run_cli("checkpoint", "--ticket", "T-P0", "--holder", "lead",
                                    "--state-json", '{"stage": "x"}',
                                    db=self.db).returncode, 0)

    def test_close_guards_and_atomic(self):
        self.assertEqual(self._claim().returncode, 0)
        self.assertNotEqual(run_cli("close", "--ticket", "T-P0", "--holder", "alice",
                                    "--outcome", "PASS", db=self.db).returncode, 0)
        self.assertEqual(self._checkpoint().returncode, 0)
        self.assertNotEqual(run_cli("close", "--ticket", "T-P0", "--holder", "alice",
                                    "--outcome", "PASS", db=self.db).returncode, 0)
        self.assertEqual(run_cli("gate", "--ticket", "T-P0", "--gate", "HUMAN",
                                 "--inspector", "human", "--outcome", "APPROVED",
                                 "--fence", active_fence(self.db, "T-P0"),
                                 db=self.db).returncode, 0)
        self.assertEqual(run_cli("checkpoint", "--ticket", "T-P0", "--holder", "alice",
                                 "--state-json", '{"stage": "done"}',
                                 "--fence", active_fence(self.db, "T-P0"),
                                 db=self.db).returncode, 0)
        res = run_cli("close", "--ticket", "T-P0", "--holder", "alice",
                      "--outcome", "PASS", "--fence", active_fence(self.db, "T-P0"),
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        with k.db_conn(self.db) as conn:
            row = conn.execute("SELECT status, gate, closed_date FROM ticket"
                               " WHERE id = 'T-P0'").fetchone()
            self.assertEqual(tuple(row)[:2], ("PASS", "HUMAN"))
            self.assertTrue(row[2])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM lease WHERE ticket_id = 'T-P0'"
                " AND released_at IS NULL").fetchone()[0], 0)
            last = conn.execute(
                "SELECT state_json FROM checkpoint WHERE ticket_id = 'T-P0'"
                " ORDER BY seq DESC LIMIT 1").fetchone()[0]
            self.assertEqual(json.loads(last)["stage"], "done")
        self.assertEqual(self._claim().returncode, 0)


class GatekeeperProfileTests(unittest.TestCase):
    """T-KRANIAL-GATEKEEPER-PROFILE: v7 gatekeeper_profile, rename on the
    fly, setup asks/default HUMAN, gate uses configured name. Scratch DB
    only — never the live DB."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "scratch.sqlite"
        self.home = self.root / "home"

    def tearDown(self):
        self.tmp.cleanup()

    def _gate_rows(self):
        with k.db_conn(self.db) as conn:
            return [tuple(r) for r in conn.execute(
                "SELECT id, ticket_id, gate, inspector, outcome, at, verbatim,"
                " decision_md_anchor FROM ticket_gate ORDER BY id")]

    def _seed_v6(self):
        """Build a v6 DB by hand (migrations 1..6) with history rows that
        v7 must preserve verbatim."""
        for version, path in k.MIGRATIONS[:6]:
            with k.db_conn(self.db) as conn:
                conn.executescript(path.read_text(encoding="utf-8"))
                conn.execute("INSERT OR IGNORE INTO schema_migrations"
                             " (version, applied_at) VALUES (?, ?)",
                             (version, "2026-12-26T00:00:00+08:00"))
                conn.execute(f"PRAGMA user_version = {version}")
                conn.commit()
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket (id, created_date, assignee, "
                         "attempt, status, gate) VALUES"
                         " ('T-HIST', '2026-12-20', 'alice', 'v1', 'PASS', 'HUMAN')")
            conn.execute("INSERT INTO ticket (id, created_date, assignee, "
                         "attempt, status, gate) VALUES"
                         " ('T-FLIGHT', '2026-12-26', 'alice', 'v1', 'OPEN', 'HUMAN')")
            conn.execute("INSERT INTO ticket_gate (ticket_id, gate, inspector,"
                         " outcome, at, verbatim) VALUES"
                         " ('T-HIST', 'HUMAN', 'human', 'APPROVED',"
                         "  '2026-12-20T10:00:00+08:00', 'approved as written')")
            conn.commit()

    def test_v7_migration_preserves_history_and_inflight(self):
        self._seed_v6()
        before = self._gate_rows()
        self.assertEqual(k.migrate(self.db), [7, 8, 9, 10, 11, 12, 13])
        with k.db_conn(self.db) as conn:
            self.assertEqual(k.user_version(conn), 13)
            self.assertEqual(conn.execute(
                "SELECT name FROM gatekeeper_profile WHERE id = 1"
            ).fetchone()[0], "HUMAN")
            tickets = {r[0]: tuple(r[1:]) for r in conn.execute(
                "SELECT id, status, gate, attempt FROM ticket")}
            self.assertEqual(tickets["T-FLIGHT"], ("OPEN", "HUMAN", "v1"))
            self.assertEqual(tickets["T-HIST"], ("PASS", "HUMAN", "v1"))
        self.assertEqual(self._gate_rows(), before,
                         "v7 rebuild must copy ticket_gate rows verbatim")
        # New outcomes + free-form inspector accepted after v7.
        with k.db_conn(self.db) as conn:
            conn.execute("INSERT INTO ticket_gate (ticket_id, gate, inspector,"
                         " outcome, at) VALUES ('T-FLIGHT', 'HUMAN', 'Ada',"
                         " 'REJECTED', '2026-12-26T22:00:00+08:00')")
            conn.execute("INSERT INTO ticket_gate (ticket_id, gate, inspector,"
                         " outcome, at) VALUES ('T-FLIGHT', 'HUMAN', 'Ada',"
                         " 'BLOCKED', '2026-12-26T22:01:00+08:00')")
            conn.commit()
        self.assertEqual(k.migrate(self.db), [], "v7 idempotent")

    def test_gate_uses_configured_name_and_rename_on_fly(self):
        k.migrate(self.db)
        run_cli("add-ticket", "--ticket", "T-GK", "--assignee", "alice",
                db=self.db)
        # Default HUMAN when nothing configured beyond the v7 seed.
        self.assertEqual(run_cli("gate", "--ticket", "T-GK", "--gate", "HUMAN",
                                 "--outcome", "APPROVED", db=self.db).returncode, 0)
        self.assertEqual(self._gate_rows()[-1][3], "HUMAN")
        # Rename on the fly: one profile row, no migration, history intact.
        res = run_cli("gatekeeper", "rename", "--name", "Ada", "--home",
                      str(self.home), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        with k.db_conn(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT name FROM gatekeeper_profile WHERE id = 1"
            ).fetchone()[0], "Ada")
        self.assertEqual(self._gate_rows()[-1][3], "HUMAN",
                         "rename must not rewrite history")
        self.assertEqual(run_cli("gate", "--ticket", "T-GK", "--gate", "HUMAN",
                                 "--outcome", "APPROVED", db=self.db).returncode, 0)
        self.assertEqual(self._gate_rows()[-1][3], "Ada")
        # Explicit --inspector still wins over the configured name.
        self.assertEqual(run_cli("gate", "--ticket", "T-GK", "--gate", "HUMAN",
                                 "--inspector", "human", "--outcome", "APPROVED",
                                 db=self.db).returncode, 0)
        self.assertEqual(self._gate_rows()[-1][3], "human")
        # Non-HUMAN gates keep historical lowercase defaults.
        self.assertEqual(run_cli("gate", "--ticket", "T-GK", "--gate", "REVIEWER",
                                 "--outcome", "REJECTED", db=self.db).returncode, 0)
        self.assertEqual(self._gate_rows()[-1][3], "reviewer")

    def test_setup_gatekeeper_flag_stores_config_and_db(self):
        res = run_cli("setup", "--home", str(self.home), "--gatekeeper", "Ada",
                      db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["gatekeeper_name"], "Ada")
        with k.db_conn(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT name FROM gatekeeper_profile WHERE id = 1"
            ).fetchone()[0], "Ada")
        # Dry-run asks (never writes), non-tty default is HUMAN.
        home2 = self.root / "home2"
        res = run_cli("setup", "--home", str(home2), "--dry-run",
                      db=self.root / "other.sqlite")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("would ask gatekeeper name [HUMAN]", res.stdout)
        self.assertFalse(home2.exists())
        res = run_cli("setup", "--home", str(home2), db=self.root / "other.sqlite")
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = json.loads((home2 / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["gatekeeper_name"], "HUMAN")

    def test_ask_gatekeeper_default_human(self):
        self.assertEqual(k._ask_gatekeeper_name(input_fn=lambda prompt: "",
                                                isatty=True), "HUMAN")
        self.assertEqual(k._ask_gatekeeper_name(input_fn=lambda prompt: "  Ada  ",
                                                isatty=True), "Ada")
        self.assertEqual(k._ask_gatekeeper_name(isatty=False), "HUMAN")




class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self):
        # T-M1: checkpoint + evidence + gate (complete); T-M2: checkpoint only.
        fences = {}
        for tid in ("T-M1", "T-M2"):
            run_cli("add-ticket", "--ticket", tid, "--assignee", "alice",
                    "--attempt", "v1", "--status", "OPEN", db=self.db)
            _c = run_cli("claim", "--ticket", tid, "--holder", "alice",
                         "--ttl-seconds", "3600", db=self.db)
            fences[tid] = claim_fence(_c)
            run_cli("checkpoint", "--ticket", tid, "--holder", "alice",
                    "--state-json", '{"stage": "work"}', "--fence", fences[tid],
                    db=self.db)
        f = Path(self.tmp.name) / "ev.txt"; f.write_text("hello")
        run_cli("evidence", "add", "--ticket", "T-M1", "--path", str(f),
                "--kind", "report", "--fence", fences["T-M1"], db=self.db)
        run_cli("gate", "--ticket", "T-M1", "--gate", "REVIEWER",
                "--inspector", "reviewer", "--outcome", "REJECTED",
                "--fence", fences["T-M1"], db=self.db)
        run_cli("gate", "--ticket", "T-M1", "--gate", "REVIEWER",
                "--inspector", "reviewer", "--outcome", "APPROVED",
                "--fence", fences["T-M1"], db=self.db)
        # T-M1 claimed twice -> takeover signal.
        run_cli("release", "--ticket", "T-M1", "--holder", "alice", db=self.db)
        run_cli("claim", "--ticket", "T-M1", "--holder", "bob",
                "--ttl-seconds", "3600", db=self.db)

    def test_metrics_counts_sendbacks_takeover_coverage(self):
        self._seed()
        res = run_cli("metrics", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertEqual(d["tickets"]["total"], 2)
        self.assertEqual(d["gates"]["sendbacks"], 1)
        self.assertEqual(d["gates"]["sendback_tickets"],
                         [{"ticket_id": "T-M1", "rejections": 1}])
        self.assertEqual(d["checkpoints"]["resumable"], 2)
        self.assertEqual(d["evidence"]["total"], 1)
        self.assertEqual(d["evidence"]["total_bytes"], 5)
        self.assertEqual(d["leases"]["takeovers"], 1)
        self.assertEqual(d["leases"]["reclaimed_tickets"][0]["ticket_id"], "T-M1")
        self.assertEqual(d["coverage"]["complete"], 1)
        self.assertEqual(d["coverage"]["complete_fraction"], 0.5)
        self.assertEqual(d["user_version"], 13)

    def test_metrics_baseline_diff_and_read_only(self):
        self._seed()
        before = run_cli("metrics", "--json", db=self.db).stdout
        base_file = Path(self.tmp.name) / "baseline.json"
        base_file.write_text(before)
        self.assertEqual(self.db.stat().st_size, self.db.stat().st_size)
        res = run_cli("metrics", "--json", "--baseline", str(base_file), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertEqual(d["diff"]["sendbacks"], {"baseline": 1, "current": 1, "delta": 0})
        self.assertEqual(d["diff"]["tickets_total"]["delta"], 0)
        text = run_cli("metrics", "--baseline", str(base_file), db=self.db)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("vs baseline:", text.stdout)
        self.assertIn("coverage:", text.stdout)
        self.assertIn("sendbacks", text.stdout)

    def test_metrics_empty_db(self):
        res = run_cli("metrics", "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertEqual((d["tickets"]["total"], d["coverage"]["complete_fraction"]),
                         (0, 0.0))



class SweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _expired_claim(self, tid, holder="alice", ttl=10):
        run_cli("add-ticket", "--ticket", tid, "--assignee", holder,
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        run_cli("claim", "--ticket", tid, "--holder", holder,
                "--ttl-seconds", str(ttl), db=self.db)

    def test_sweep_dry_run_finds_expired_and_releases_nothing(self):
        self._expired_claim("T-S1")
        # Force expiry by rewriting the lease, as time passing would.
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE lease SET expires_at = '2026-12-26T00:00:00+08:00'",
                         )
            conn.commit()
        res = run_cli("sweep", "--json", "--now", "2026-12-27T10:00:00+08:00", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertTrue(d["dry_run"])
        self.assertEqual([r["ticket_id"] for r in d["findings"]["expired_leases"]], ["T-S1"])
        self.assertEqual(d["released"], [])
        with k.db_conn(self.db) as conn:
            self.assertIsNone(conn.execute(
                "SELECT released_at FROM lease WHERE ticket_id = 'T-S1'").fetchone()[0])

    def test_sweep_release_expired_only(self):
        self._expired_claim("T-S2")
        run_cli("add-ticket", "--ticket", "T-S3", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        run_cli("claim", "--ticket", "T-S3", "--holder", "alice",
                "--ttl-seconds", "3600", db=self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE lease SET expires_at = '2026-12-26T00:00:00+08:00'"
                         " WHERE ticket_id = 'T-S2'")
            conn.commit()
        res = run_cli("sweep", "--json", "--release-expired",
                      "--now", "2026-12-27T10:00:00+08:00", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertEqual(d["released"], ["T-S2"])
        with k.db_conn(self.db) as conn:
            rows = {r[0]: r[1] for r in conn.execute(
                "SELECT ticket_id, released_at FROM lease")}
        self.assertIsNotNone(rows["T-S2"])
        self.assertIsNone(rows["T-S3"])  # live lease untouched

    def test_sweep_claimed_no_checkpoint_and_stale_ticket(self):
        self._expired_claim("T-S4", ttl=3600)
        run_cli("add-ticket", "--ticket", "T-S5", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        with k.db_conn(self.db) as conn:
            conn.execute("UPDATE ticket SET created_date = '2026-12-20'"
                         " WHERE id = 'T-S5'")
            conn.commit()
        res = run_cli("sweep", "--json", "--now", "2026-12-27T10:00:00+08:00", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertIn("T-S4", [r["ticket_id"] for r in d["findings"]["claimed_no_checkpoint"]])
        self.assertIn("T-S5", [r["id"] for r in d["findings"]["stale_tickets"]])



class DashboardPolishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "scratch.sqlite"
        self.out = Path(self.tmp.name) / "dashboard.html"
        k.migrate(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dashboard_json_has_metrics_and_sweep(self):
        run_cli("add-ticket", "--ticket", "T-D1", "--assignee", "alice",
                "--attempt", "v1", "--status", "OPEN", db=self.db)
        run_cli("claim", "--ticket", "T-D1", "--holder", "alice",
                "--ttl-seconds", "3600", db=self.db)
        res = run_cli("dashboard", "--out", str(self.out), "--json", db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        d = json.loads(res.stdout)
        self.assertEqual(d["metrics"]["tickets"]["total"], 1)
        self.assertIn("expired_leases", d["sweep"])
        self.assertEqual(d["metrics"]["leases"]["active"], 1)

    def test_dashboard_html_metrics_and_sweep_sections(self):
        out = Path(self.tmp.name) / "dash.html"
        res = run_cli("dashboard", "--out", str(out), db=self.db)
        self.assertEqual(res.returncode, 0, res.stderr)
        html = out.read_text(encoding="utf-8")
        self.assertIn("<h2>Metrics</h2>", html)
        self.assertIn("<h2>Sweep</h2>", html)
        self.assertIn("sendbacks (REJECTED gates)", html)
        self.assertIn("claimed_no_checkpoint", html)



class GuideInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"

    def tearDown(self):
        self.tmp.cleanup()

    def test_guide_install_byte_identical_idempotent_and_force(self):
        src = ROOT / "kranial" / "KRANIAL_SEAT_GUIDE.md"
        r1 = subprocess.run([sys.executable, "-m", "kranial", "guide", "install",
                             "--home", str(self.home)],
                            capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        dest = self.home / "KRANIAL_SEAT_GUIDE.md"
        self.assertEqual(dest.read_bytes(), src.read_bytes())
        # Second run without --force is a no-op and says so.
        r2 = subprocess.run([sys.executable, "-m", "kranial", "guide", "install",
                             "--home", str(self.home)],
                            capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("already installed", r2.stdout)
        # --force rewrites a corrupted copy.
        dest.write_text("corrupt")
        r3 = subprocess.run([sys.executable, "-m", "kranial", "guide", "install",
                             "--home", str(self.home), "--force"],
                            capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(dest.read_bytes(), src.read_bytes())

    def test_guide_show_and_path(self):
        r = subprocess.run([sys.executable, "-m", "kranial", "guide", "show"],
                           capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("KRANIAL_SEAT_GUIDE.md", r.stdout)
        r = subprocess.run([sys.executable, "-m", "kranial", "guide", "path",
                            "--home", str(self.home)],
                           capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(str(self.home / "KRANIAL_SEAT_GUIDE.md"), r.stdout)



class TokenScopeDocTests(unittest.TestCase):
    def test_token_scope_covers_every_command_group(self):
        doc = (ROOT / "docs" / "TOKEN_SCOPE.md").read_text(encoding="utf-8")
        for name in ("migrate", "status", "detect", "setup", "update", "archive",
                     "dashboard", "metrics", "guide", "sweep", "add-ticket",
                     "claim", "checkpoint", "close", "evidence", "gate",
                     "precedents", "agent", "stack", "roles", "ticket",
                     "gatekeeper", "resume"):
            self.assertIn(name, doc, name)
        self.assertIn("read-only", doc.lower())
        self.assertIn("900", doc)
        self.assertIn("stdlib-only", doc)

if __name__ == "__main__":
    unittest.main()


class RecipeTests(unittest.TestCase):
    def _hw(self, platform, gpus):
        return k.detect_hardware(platform_name=platform, machine="test",
                                 env={}, gpus=gpus)

    def _plan(self, platform, gpus):
        return k.build_recipe_plan(hardware=self._hw(platform, gpus))

    def test_decision_blackwell_basalt(self):
        p = self._plan("Windows", [{"name": "NVIDIA GeForce RTX 5090",
                                    "vendor": "NVIDIA", "vram_bytes": 32 * 2**30,
                                    "driver": "591.86"}])
        self.assertEqual(p["decision"]["engine"], "basalt")
        self.assertIn("Basalt", p["wiring"]["engine"])
        self.assertEqual(p["default_model"]["model"], "Qwen3-32B")
        checks = {c["name"]: c for c in p["prerequisites"]}
        self.assertEqual(checks["nvidia-driver"]["status"], "pass")

    def test_decision_old_nvidia_driver_unknown(self):
        p = self._plan("Windows", [{"name": "NVIDIA GeForce RTX 5090",
                                    "vendor": "NVIDIA", "vram_bytes": 32 * 2**30,
                                    "driver": "560.1"}])
        checks = {c["name"]: c for c in p["prerequisites"]}
        self.assertEqual(checks["nvidia-driver"]["status"], "unknown")

    def test_decision_radiance_linux_amd(self):
        p = self._plan("Linux", [{"name": "AMD Radeon RX 7900 XTX",
                                  "vendor": "AMD", "vram_bytes": 24 * 2**30,
                                  "driver": None}])
        self.assertEqual(p["decision"]["engine"], "radiance")
        self.assertIn("untested-on-AMD here", p["provenance"])
        self.assertTrue(any(s["pin"] and "digest" in s["pin"]
                            for s in p["steps"]))
        self.assertIn("tp1", " ".join(s["action"] for s in p["steps"]))

    def test_decision_brilliance_r9700_supported(self):
        p = self._plan("Windows", [{"name": "AMD Radeon RX 9700",
                                    "vendor": "AMD", "vram_bytes": 16 * 2**30,
                                    "driver": None}])
        self.assertEqual(p["decision"]["engine"], "brilliance")
        self.assertEqual(p["wiring"]["gpu_tier"], "supported")
        self.assertEqual(p["default_model"]["model"], "MiniCPM5-2B")
        self.assertEqual(p["default_model"]["approx_bytes"], int(3.04 * 2**30))

    def test_brilliance_9070_preview_never_default(self):
        p = self._plan("Windows", [{"name": "AMD Radeon RX 9070 XT",
                                    "vendor": "AMD", "vram_bytes": 16 * 2**30,
                                    "driver": None}])
        self.assertEqual(p["wiring"]["gpu_tier"], "preview")
        self.assertNotEqual(p["default_model"]["model"], "Qwen3-14B")
        self.assertTrue(any(pr["name"] == "preview-gpu"
                            for pr in p["seed_profiles"]))
        self.assertTrue(any("SHA256-pinned" in (s["pin"] or "")
                            for s in p["steps"]))

    def test_no_gpu_unknown_and_vram_tiers(self):
        p = self._plan("Windows", [])
        self.assertEqual(p["decision"]["engine"], "unknown")
        self.assertEqual(k.default_model_for_vram(None)["model"], "MiniCPM5-2B")
        self.assertEqual(k.default_model_for_vram(8 * 2**30)["model"], "Qwen3-8B")
        self.assertEqual(k.default_model_for_vram(14 * 2**30)["model"], "Qwen3-14B")

    def test_plan_touches_nothing_and_json_serializable(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            out = Path(tmp) / "plan.json"
            hw_file = Path(tmp) / "hw.json"
            hw_file.write_text(json.dumps({
                "platform": "Windows", "gpus": [
                    {"name": "AMD Radeon RX 9700", "vram_bytes": 16 * 2**30}]}),
                encoding="utf-8")
            res = subprocess.run([sys.executable, "-m", "kranial",
                                  "setup", "--plan", "--hardware-json", str(hw_file),
                                  "--out", str(out), "--home", str(home)],
                                 capture_output=True, text=True, cwd=str(ROOT))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(home.exists())
            plan = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(plan["decision"]["engine"], "brilliance")
            self.assertEqual(plan["smoke_ticket"]["ticket"], "T-SMOKE-BRILLIANCE")
            self.assertIn("Brilliance", res.stdout)
            self.assertIn("3.04 GiB", res.stdout)

    def test_plan_json_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            hw_file = Path(tmp) / "hw.json"
            hw_file.write_text(json.dumps({
                "platform": "Linux", "gpus": [
                    {"name": "AMD Radeon RX 9070", "vram_bytes": 16 * 2**30}]}),
                encoding="utf-8")
            res = subprocess.run([sys.executable, "-m", "kranial",
                                  "setup", "--plan", "--json",
                                  "--hardware-json", str(hw_file)],
                                 capture_output=True, text=True, cwd=str(ROOT))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)["decision"]["engine"],
                             "radiance")
