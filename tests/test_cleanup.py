#!/usr/bin/env python3
"""`kranial cleanup preview|execute` — temp directories only, never a real project.

Covers: keep-override wins, stale manifest hash refused, outside-root
refused, symlink escape refused, active-lease block, archive + manifest
round-trip, Archive/Delete execute only from an approved preview, Delete
bytes actually freed, active-use injection flagged / delete-selection
blocked on first preview / second confirmation, partial failures.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kranial.cleanup import _canonical, _inventory_hash, _sha256_text  # noqa: E402


def run_cli(*argv, cwd=None, env_extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run([sys.executable, "-m", "kranial", *argv],
                          capture_output=True, text=True, cwd=cwd or str(ROOT), env=env)


def _query(db, sql, params=()):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _recompute(manifest):
    manifest["inventory_sha256"] = _inventory_hash(manifest)
    manifest["manifest_sha256"] = _sha256_text(
        _canonical({k: v for k, v in manifest.items() if k != "manifest_sha256"}))
    return manifest


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "project-home"
        res = run_cli("project", "setup", "--home", str(self.home))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.db = self.home / "data" / "kranial.sqlite"
        self.ws = self.home / "workspace"
        self.out = self.dir / "preview.json"

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ------------------------------------------------------------
    def _write(self, rel, data=b"x"):
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def _preview(self, *extra):
        return run_cli("cleanup", "preview", "--home", str(self.home),
                       "--out", str(self.out), *extra)

    def _load(self):
        return json.loads(self.out.read_text(encoding="utf-8"))

    def _save(self, manifest):
        self.out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    def _make_second_root(self):
        (self.home / "evidence").mkdir(exist_ok=True)

    def _execute(self, *extra):
        return run_cli("cleanup", "execute", "--home", str(self.home),
                       "--manifest", str(self.out), *extra)

    # -- required behaviours ------------------------------------------------
    def test_keep_override_wins_over_delete_glob(self):
        self._make_second_root()
        self._write("important.txt", b"keep-me")
        self._write("junk.txt", b"junkjunk")
        res = self._preview("--delete", "*.txt", "--keep", "important.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        by_rel = {e["rel_path"]: e for e in self._load()["entries"]}
        self.assertEqual(by_rel["important.txt"]["selection"], "keep")
        self.assertEqual(by_rel["important.txt"]["user_override"], "keep")
        self.assertEqual(by_rel["junk.txt"]["selection"], "delete")

    def test_stale_manifest_hash_refused_when_file_changes(self):
        self._make_second_root()
        path = self._write("stale.txt", b"v1")
        res = self._preview("--delete", "stale.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        path.write_bytes(b"v2-changed-content")
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        self.assertIn("stale", (res.stderr + res.stdout).lower())
        self.assertTrue(path.exists())

    def test_stale_manifest_hash_refused_when_manifest_tampered(self):
        self._make_second_root()
        self._write("tamper.txt", b"data")
        self.assertEqual(self._preview("--delete", "tamper.txt", "--mode", "delete").returncode, 0)
        manifest = self._load()
        entry = next(e for e in manifest["entries"] if e["rel_path"] == "tamper.txt")
        entry["selection"] = "keep"  # hand edit, hashes not recomputed
        self._save(manifest)
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)

    def test_outside_root_refused(self):
        # A root that is an ancestor of the home (or the filesystem root) is refused.
        res = self._preview("--root", str(self.dir))
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        self.assertFalse(self.out.exists())

    def test_symlink_escape_refused_and_not_followed(self):
        outside_dir = self.dir / "outside"
        outside_dir.mkdir(exist_ok=True)
        (outside_dir / "outside.txt").write_bytes(b"outside")
        link = self.ws / "escape-link"
        made = False
        if os.name == "nt":
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"New-Item -ItemType Junction -Path '{link}' -Target '{outside_dir}' | Out-Null"],
                capture_output=True, text=True)
            made = res.returncode == 0 and link.exists()
        if not made:
            try:
                os.symlink(outside_dir, link, target_is_directory=True)
                made = True
            except (OSError, NotImplementedError):
                pass
        if not made:
            self.skipTest("symlinks/junctions unavailable on this host")
        outside = outside_dir / "outside.txt"
        res = self._preview("--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        entries = [e for e in self._load()["entries"] if e["kind"] in ("symlink", "junction")]
        self.assertTrue(entries, self._load()["entries"])
        entry = entries[0]
        self.assertEqual(entry["category"], "unknown")
        self.assertEqual(entry["selection"], "unselected")
        self.assertIn("escapes", entry["reason"])
        self.assertTrue(outside.exists())

    def test_active_lease_blocks_execute(self):
        self._make_second_root()
        self._write("leased.txt", b"data")
        self.assertEqual(run_cli("--db", str(self.db), "add-ticket", "--ticket", "T-LEASE",
                                 "--assignee", "tester").returncode, 0)
        self.assertEqual(run_cli("--db", str(self.db), "claim", "--ticket", "T-LEASE",
                                 "--holder", "tester").returncode, 0)
        res = self._preview("--delete", "leased.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)  # preview lists blocker
        manifest = self._load()
        self.assertTrue(manifest["blockers"]["active_leases"])
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        self.assertIn("lease", (res.stderr + res.stdout).lower())
        self.assertTrue((self.ws / "leased.txt").exists())

    def test_shm_wal_sidecars_never_delete_eligible(self):
        self._make_second_root()
        self._write("data.sqlite", b"db")
        self._write("data.sqlite-wal", b"wal")
        self._write("data.sqlite-shm", b"shm")
        self._write("junk.txt", b"junk")
        res = self._preview("--delete", "*", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        by_rel = {e["rel_path"]: e for e in self._load()["entries"]}
        for rel in ("data.sqlite-wal", "data.sqlite-shm"):
            self.assertEqual(by_rel[rel]["category"], "active-use", rel)
            self.assertNotEqual(by_rel[rel]["category"], "delete-eligible", rel)
            self.assertNotEqual(by_rel[rel]["selection"], "delete", rel)
        self.assertEqual(by_rel["junk.txt"]["selection"], "delete")

    def test_execute_own_lease_does_not_block_other_leases_do(self):
        self._make_second_root()
        path = self._write("own.txt", b"data")
        for tid in ("T-OWN", "T-OTHER"):
            self.assertEqual(run_cli("--db", str(self.db), "add-ticket",
                                     "--ticket", tid, "--assignee", "tester").returncode, 0)
        self.assertEqual(run_cli("--db", str(self.db), "claim", "--ticket", "T-OWN",
                                 "--holder", "tester").returncode, 0)
        res = self._preview("--delete", "own.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        # Own lease alone: --ticket T-OWN lets execute through.
        res = self._execute("--mode", "delete", "--confirm", "--ticket", "T-OWN")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertFalse(path.exists())
        # A second lease on another ticket still blocks, even for T-OWN.
        self._write("other.txt", b"data")
        self.assertEqual(run_cli("--db", str(self.db), "claim", "--ticket", "T-OTHER",
                                 "--holder", "tester").returncode, 0)
        res = self._preview("--delete", "other.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res = self._execute("--mode", "delete", "--confirm", "--ticket", "T-OWN")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("T-OTHER", res.stderr + res.stdout)
        self.assertTrue((self.ws / "other.txt").exists())

    def test_archive_round_trip_with_manifest(self):
        self._make_second_root()
        path = self._write("old/report.txt", b"archived-content")
        res = self._preview("--delete", "old/report.txt", "--mode", "archive")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res = self._execute("--mode", "archive", "--confirm")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertFalse(path.exists())
        dests = list((self.home / "archives").glob("cleanup-*/old/report.txt"))
        self.assertEqual(len(dests), 1)
        self.assertEqual(dests[0].read_bytes(), b"archived-content")
        self.assertTrue((dests[0].parent.parent / "manifest.json").is_file())
        self.assertEqual(_query(self.db, "SELECT status, mode FROM cleanup_run"), [("ok", "archive")])
        entries = _query(self.db, "SELECT action, archive_path FROM cleanup_entry ORDER BY path")
        self.assertIn("archive", [r[0] for r in entries])
        self.assertTrue(any(r[1] for r in entries))

    def test_execute_only_from_approved_preview(self):
        self._make_second_root()
        path = self._write("gated.txt", b"data")
        # No manifest at all.
        res = run_cli("cleanup", "execute", "--home", str(self.home),
                      "--manifest", str(self.dir / "nope.json"),
                      "--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2)
        # Preview without a mode: execute refuses until a mode is recorded.
        self.assertEqual(self._preview("--delete", "gated.txt").returncode, 0)
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        # Missing --confirm and mismatched --mode both refuse.
        self.assertEqual(self._preview("--delete", "gated.txt", "--mode", "delete").returncode, 0)
        self.assertEqual(self._execute("--mode", "delete").returncode, 2)
        res = self._execute("--mode", "archive", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        self.assertTrue(path.exists())

    def test_delete_reports_bytes_actually_freed(self):
        self._make_second_root()
        path = self._write("fat.bin", b"Z" * 1234)
        self.assertEqual(self._preview("--delete", "fat.bin", "--mode", "delete").returncode, 0)
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("bytes_freed: 1234", res.stdout)
        self.assertFalse(path.exists())
        bytes_json = json.loads(_query(self.db, "SELECT bytes_json FROM cleanup_run")[0][0])
        self.assertEqual(bytes_json["bytes_freed"], 1234)

    def test_active_use_injection_flagged_blocked_then_second_confirmation(self):
        self._make_second_root()
        target = self._write("AGENTS.md", b"# seat file")
        res = run_cli("--db", str(self.db), "agent", "add", "--seat-id", "seat-1",
                      "--marker-target-path", str(target))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res = self._preview("--delete", "AGENTS.md", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        manifest = self._load()
        entry = next(e for e in manifest["entries"] if e["rel_path"] == "AGENTS.md")
        self.assertEqual(entry["category"], "active-use")
        self.assertIsNotNone(entry["active_use"])
        self.assertTrue(entry["active_use"]["first_flagged"])
        self.assertEqual(entry["selection"], "keep")
        self.assertIn("blocked", entry["reason"])
        # Edit selection (hashes recomputed) — execute still needs per-path confirmation.
        entry["selection"] = "delete"
        _recompute(manifest)
        self._save(manifest)
        res = self._execute("--mode", "delete", "--confirm")
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        res = self._execute("--mode", "delete", "--confirm",
                            "--confirm-active-use", str(target))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertFalse(target.exists())

    def test_partial_failure_records_exactly_failed_files(self):
        self._make_second_root()
        self._write("good.txt", b"good")
        self._write("clash.txt", b"clash")
        res = self._preview("--delete", "good.txt", "--delete", "clash.txt", "--mode", "archive")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        manifest = self._load()
        # Pre-create the destination for clash.txt so only it fails.
        dest = self.home / "archives" / f"cleanup-{manifest['generated_at'][:10]}-" \
            f"{manifest['manifest_sha256'][:12]}" / "clash.txt"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"pre-existing")
        res = self._execute("--mode", "archive", "--confirm")
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        self.assertFalse((self.ws / "good.txt").exists())
        self.assertTrue((self.ws / "clash.txt").exists())
        self.assertEqual(dest.read_bytes(), b"pre-existing")
        self.assertEqual(_query(self.db, "SELECT status FROM cleanup_run")[0][0], "partial")
        rows = dict(_query(self.db, "SELECT rel_path, action FROM cleanup_entry"))
        self.assertEqual(rows["good.txt"], "archive")
        self.assertEqual(rows["clash.txt"], "failed")

    def test_migration_0011_user_version_11(self):
        self.assertEqual(_query(self.db, "PRAGMA user_version")[0][0], 11)
        tables = {r[0] for r in _query(self.db, "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("cleanup_run", tables)
        self.assertIn("cleanup_entry", tables)

    def test_preview_is_dry_run_and_excludes_outside_selection(self):
        self._make_second_root()
        path = self._write("stays.txt", b"stay")
        res = self._preview("--exclude", "stays.txt", "--mode", "delete")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertTrue(path.exists())
        self.assertNotIn("stays.txt", [e["rel_path"] for e in self._load()["entries"]])


if __name__ == "__main__":
    unittest.main()
