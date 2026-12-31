#!/usr/bin/env python3
"""Legacy a10 boilerplate migration + template-flag tests.

Run: python -m unittest discover -s tests (from repo root)
"""
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import kranial as k  # noqa: E402
from kranial import marker as m  # noqa: E402
from kranial.guided_setup import SOUL_BLOCK, MARKER_START, MARKER_END  # noqa: E402


def run_cli(*argv, db):
    return subprocess.run([sys.executable, "-m", "kranial", "--db", str(db), *argv],
                          capture_output=True, text=True, cwd=str(ROOT))


class LegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "scratch.sqlite"
        k.migrate(self.db)
        self.target = self.dir / "Souls.md"
        self.target.write_bytes(b"# Seat\n\nUser content stays.\n")
        self.vars = {"db_path": str(self.db),
                     "cli_invocation": f"kranial --db {self.db}",
                     "holder": "alice", "seat_id": "alice",
                     "target_path": str(self.target), "role": "worker"}

    def tearDown(self):
        self.tmp.cleanup()

    def _marked(self, body):
        return f"{MARKER_START}\n{body}\n{MARKER_END}\n"

    def _write(self, text):
        self.target.write_bytes(text.encode("utf-8"))

    def test_template_flags_and_consult_standard(self):
        worker = m.STANDARD_ROLE_TEMPLATES["worker"]
        self.assertIn("Checkpoint per the chosen policy, never "
                      "mid-step and never before compaction", worker)
        self.assertNotIn("before any long", worker)
        self.assertNotIn("before compaction", worker.split("never ")[0])
        gate = m.STANDARD_ROLE_TEMPLATES["gatekeeper"]
        self.assertIn("Consult mode (read-only)", gate)
        self.assertIn("never claim a lease or commit unless ticketed", gate)
        self.assertIn("stop at the named gate", gate)
        for role, template in m.STANDARD_ROLE_TEMPLATES.items():
            self.assertEqual(template, k.ROLE_CONTRACTS[role]["soul_block"], role)
            self.assertEqual(m.role_template_hash(role), hashlib.sha256(
                f"role={role}\ntemplate={m.TEMPLATE_VERSION}\n{template}".encode()).hexdigest(), role)
        # No standard template uses the old before-long-step wording.
        for template in m.STANDARD_ROLE_TEMPLATES.values():
            self.assertNotIn("before any long step", template)
            self.assertNotIn("before every long step", template)
        self.assertEqual(m.LEGACY_BODY_RELEASE_PREP, SOUL_BLOCK)

    def test_exact_a10_marked_migrates_outside_preserved(self):
        self._write(
            "# Seat\n\nBefore.\n" + self._marked(m.LEGACY_BODY_A10) + "After.\n")
        before = self.target.read_bytes()
        result = m.migrate_legacy_file(self.target, self.vars)
        self.assertEqual(result["status"], "migrated")
        self.assertEqual(result["legacy_variant"], "a10-marked")
        after = self.target.read_bytes()
        self.assertTrue(after.startswith(b"# Seat\n\nBefore.\n"))
        self.assertTrue(after.endswith(b"After.\n"))
        self.assertEqual(after.count(b"#kranial:start"), 1)
        self.assertNotIn(MARKER_START.encode(), after)
        parsed = m.parse_block(after)
        self.assertEqual(parsed["role"], "worker")
        self.assertEqual(parsed["hash"], result["hash"])
        self.assertTrue(list(self.dir.glob("Souls.md.kranial-backup.*")))
        # Backup holds the original bytes.
        backup = list(self.dir.glob("Souls.md.kranial-backup.*"))[0]
        self.assertEqual(backup.read_bytes(), before)

    def test_exact_a10_plain_and_release_prep_migrate(self):
        for variant_id, content in [
            ("a10-plain", "# Seat\n\n" + m.LEGACY_BODY_A10 + "\n\nTail.\n"),
            ("release-prep-marked", "# Seat\n\n" + self._marked(m.LEGACY_BODY_RELEASE_PREP) + "Tail.\n"),
        ]:
            self._write(content)
            result = m.migrate_legacy_file(self.target, self.vars)
            self.assertEqual(result["status"], "migrated", variant_id)
            self.assertEqual(result["legacy_variant"], variant_id)
            self.assertIn("Tail.", self.target.read_text(encoding="utf-8"))
            self.assertEqual(m.parse_block(self.target.read_bytes())["role"], "worker")

    def test_modified_skip_diff_no_write(self):
        modified = m.LEGACY_BODY_A10.replace("checkpoint state before",
                                             "checkpoint before")
        self._write("# Seat\n\n" + self._marked(modified) + "Tail.\n")
        before = self.target.read_bytes()
        result = m.migrate_legacy_file(self.target, self.vars)
        self.assertEqual(result["status"], "skipped-modified")
        self.assertIn("diff", result)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(list(self.dir.glob("*.kranial-backup.*")), [])

    def test_absent_skip_diff_no_write(self):
        self._write("# Seat\n\nNo boilerplate here.\n")
        before = self.target.read_bytes()
        result = m.migrate_legacy_file(self.target, self.vars)
        self.assertEqual(result["status"], "skipped-no-boilerplate")
        self.assertIn("diff", result)
        self.assertEqual(self.target.read_bytes(), before)

    def test_custom_and_undefined_skip_no_write(self):
        self._write("# Seat\n\n" + self._marked(m.LEGACY_BODY_A10))
        before = self.target.read_bytes()
        self.assertEqual(m.migrate_legacy_file(
            self.target, dict(self.vars, role="art-lead"))["status"], "skipped-custom")
        no_role = {kk: vv for kk, vv in self.vars.items() if kk != "role"}
        self.assertEqual(m.migrate_legacy_file(self.target, no_role)["status"],
                         "skipped-undefined")
        self.assertEqual(self.target.read_bytes(), before)

    def test_dry_run_and_missing_variables(self):
        self._write("# Seat\n\n" + self._marked(m.LEGACY_BODY_A10))
        before = self.target.read_bytes()
        result = m.migrate_legacy_file(self.target, self.vars, dry_run=True)
        self.assertEqual(result["status"], "dry-run")
        self.assertIn("diff", result)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(list(self.dir.glob("*.kranial-backup.*")), [])
        with self.assertRaises(m.MarkerVariablesMissing):
            m.migrate_legacy_file(self.target, dict(self.vars, db_path=" "))

    def test_crlf_migrate_preserves_outside(self):
        content = ("# Seat\r\n\r\nBefore.\r\n" + self._marked(m.LEGACY_BODY_A10)
                   .replace("\n", "\r\n") + "After.\r\n").encode("utf-8")
        self.target.write_bytes(content)
        result = m.migrate_legacy_file(self.target, self.vars)
        self.assertEqual(result["status"], "migrated")
        after = self.target.read_bytes()
        self.assertTrue(after.startswith(b"# Seat\r\n\r\nBefore.\r\n"))
        self.assertTrue(after.endswith(b"After.\r\n"))
        self.assertEqual(m.parse_block(after)["role"], "worker")

    def test_marker_noop_and_patch_migrates_legacy(self):
        m.patch_file(self.target, self.vars)
        result = m.migrate_legacy_file(self.target, self.vars)
        self.assertEqual(result["status"], "marker-no-op")
        other = self.dir / "Other.md"
        other.write_text("# Other\n" + self._marked(m.LEGACY_BODY_A10), encoding="utf-8")
        res = m.patch_file(other, dict(self.vars, target_path=str(other)))
        self.assertEqual(res["status"], "migrated")
        self.assertEqual(other.read_text(encoding="utf-8").count("#kranial:start"), 1)

    def test_cli_migrate(self):
        self._write("# Seat\n\n" + self._marked(m.LEGACY_BODY_A10))
        base = ["marker", "migrate", "--seat-id", "alice", "--path", str(self.target),
                "--kranial-db", str(self.db), "--cli-invocation",
                f"kranial --db {self.db}", "--role", "worker"]
        gated = run_cli(*base, db=self.db)
        self.assertEqual(gated.returncode, 2)
        dry = run_cli(*base, "--dry-run", db=self.db)
        self.assertEqual(dry.returncode, 0)
        self.assertIn("dry-run", dry.stdout)
        self.assertNotIn("#kranial:start", self.target.read_text(encoding="utf-8"))
        done = run_cli(*base, "--confirm", db=self.db)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("migrated", done.stdout)
        self.assertIn("legacy_variant: a10-marked", done.stdout)
        again = run_cli(*base, "--confirm", db=self.db)
        self.assertIn("marker-no-op", again.stdout)
        missing = run_cli("marker", "migrate", "--seat-id", "bob",
                          "--path", str(self.target), "--role", "worker",
                          "--confirm", db=self.db)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("missing-variables", missing.stdout)


if __name__ == "__main__":
    unittest.main()
