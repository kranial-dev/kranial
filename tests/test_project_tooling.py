#!/usr/bin/env python3
"""`kranial project setup|run|env` — isolated project homes, scratch DB only.

Setup creates <home>/data/kranial.sqlite + workspace/, refuses existing
non-empty / already-a-home / default-home / inside-default-home / root
paths with no partial writes. Run injects KRANIAL_HOME/KRANIAL_DB into
the child env (no shell), passes stdout/stderr through, and preserves
the child exit code. Env prints shell-agnostic KEY=VALUE lines.
The live/default home is never written by these tests.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*argv, cwd=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run([sys.executable, "-m", "kranial", *argv],
                          capture_output=True, text=True,
                          cwd=cwd or str(ROOT), env=env)


class ProjectToolingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.home = self.dir / "project-home"

    def tearDown(self):
        self.tmp.cleanup()

    def _setup(self, home=None):
        res = run_cli("project", "setup", "--home", str(home or self.home))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return res

    def test_setup_creates_home_db_and_workspace(self):
        res = self._setup()
        self.assertIn(f"home={self.home.resolve()}", res.stdout)
        db = self.home.resolve() / "data" / "kranial.sqlite"
        self.assertIn(f"db={db}", res.stdout)
        self.assertTrue(db.is_file())
        self.assertTrue((self.home / "workspace").is_dir())
        self.assertIn("project run --home", res.stdout)
        self.assertIn("project env --home", res.stdout)

    def test_setup_uses_empty_existing_dir(self):
        self.home.mkdir()
        self._setup()
        self.assertTrue((self.home / "data" / "kranial.sqlite").is_file())

    def test_setup_refuses_existing_nonempty_no_partial_writes(self):
        self.home.mkdir()
        marker = self.home / "keep.txt"
        marker.write_text("keep", encoding="utf-8")
        res = run_cli("project", "setup", "--home", str(self.home))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not empty", res.stderr + res.stdout)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
        self.assertFalse((self.home / "data").exists())
        self.assertFalse((self.home / "workspace").exists())

    def test_setup_refuses_existing_file(self):
        self.home.write_text("not a dir", encoding="utf-8")
        res = run_cli("project", "setup", "--home", str(self.home))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not a directory", res.stderr + res.stdout)

    def test_setup_refuses_second_run_on_same_home(self):
        self._setup()
        res = run_cli("project", "setup", "--home", str(self.home))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("already a kranial home", res.stderr + res.stdout)

    def test_setup_refuses_default_home_and_inside_it(self):
        default = (Path.home() / ".kranial").resolve()
        for target in (default, default / "nested-test-home-xyz"):
            res = run_cli("project", "setup", "--home", str(target))
            self.assertNotEqual(res.returncode, 0, target)
            self.assertIn("default", res.stderr + res.stdout)
        self.assertFalse((default / "nested-test-home-xyz").exists())

    def test_setup_refuses_filesystem_root(self):
        res = run_cli("project", "setup", "--home", str(Path.home().anchor))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("filesystem root", res.stderr + res.stdout)

    def test_run_sets_env_preserves_exit_code_and_passthrough(self):
        self._setup()
        child = ("import os,sys; print('home='+os.environ['KRANIAL_HOME']); "
                 "print('db='+os.environ['KRANIAL_DB']); sys.exit(3)")
        res = run_cli("project", "run", "--home", str(self.home), "--",
                      sys.executable, "-c", child)
        self.assertEqual(res.returncode, 3)
        self.assertIn(f"home={self.home.resolve()}", res.stdout)
        self.assertIn(f"db={self.home.resolve() / 'data' / 'kranial.sqlite'}",
                      res.stdout)

    def test_run_no_shell_injection(self):
        self._setup()
        child = "import sys; print(repr(sys.argv[1:]))"
        res = run_cli("project", "run", "--home", str(self.home), "--",
                      sys.executable, "-c", child, "a;b", "$(touch pwned)",
                      "x|y", "`whoami`", cwd=str(self.dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("'a;b'", res.stdout)
        self.assertIn("'$(touch pwned)'", res.stdout)
        self.assertIn("'x|y'", res.stdout)
        self.assertFalse((self.dir / "pwned").exists())

    def test_run_bare_kranial_uses_scratch_db(self):
        self._setup()
        res = run_cli("project", "run", "--home", str(self.home), "--",
                      sys.executable, "-m", "kranial", "status")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(str(self.home.resolve() / "data" / "kranial.sqlite"),
                      res.stdout)
        self.assertIn("user_version: 13", res.stdout)
        self.assertIn("ticket: 0 rows", res.stdout)

    def test_run_write_lands_only_in_scratch(self):
        self._setup()
        res = run_cli("project", "run", "--home", str(self.home), "--",
                      sys.executable, "-m", "kranial", "add-ticket",
                      "--ticket", "T-TEST-TOOLING", "--assignee", "tester")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        res = run_cli("project", "run", "--home", str(self.home), "--",
                      sys.executable, "-m", "kranial", "status")
        self.assertIn("ticket: 1 rows", res.stdout)

    def test_run_refuses_missing_uninitialised_and_prod(self):
        for target in (self.dir / "missing", self.dir / "empty"):
            if target.name == "empty":
                target.mkdir()
            res = run_cli("project", "run", "--home", str(target), "--",
                          sys.executable, "-c", "pass")
            self.assertNotEqual(res.returncode, 0, target)
        res = run_cli("project", "run", "--home", str(Path.home() / ".kranial"),
                      "--", sys.executable, "-c", "pass")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("default", res.stderr + res.stdout)

    def test_run_requires_separator_and_command(self):
        self._setup()
        res = run_cli("project", "run", "--home", str(self.home),
                      sys.executable, "-c", "pass")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--", res.stderr + res.stdout)
        res = run_cli("project", "run", "--home", str(self.home), "--")
        self.assertNotEqual(res.returncode, 0)

    def test_env_output(self):
        self._setup()
        res = run_cli("project", "env", "--home", str(self.home))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), [
            f"KRANIAL_HOME={self.home.resolve()}",
            f"KRANIAL_DB={self.home.resolve() / 'data' / 'kranial.sqlite'}",
        ])

    def test_env_refuses_uninitialised_and_prod(self):
        res = run_cli("project", "env", "--home", str(self.home))
        self.assertNotEqual(res.returncode, 0)
        res = run_cli("project", "env", "--home", str(Path.home() / ".kranial"))
        self.assertNotEqual(res.returncode, 0)

    def test_setup_name_stored_in_config_json(self):
        res = run_cli("project", "setup", "--home", str(self.home),
                      "--name", "test-arm-b")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("name=test-arm-b", res.stdout)
        cfg = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["project_name"], "test-arm-b")
        # Item 6: project setup records the system-local default timezone.
        self.assertTrue(cfg.get("timezone"))

    def test_setup_without_name_writes_no_config(self):
        self._setup()
        self.assertFalse((self.home / "config.json").exists())

    def test_setup_blank_name_refused_no_writes(self):
        res = run_cli("project", "setup", "--home", str(self.home), "--name", "  ")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("--name", res.stderr + res.stdout)
        self.assertFalse(self.home.exists())

    def test_test_alias_removed(self):
        for argv in (("test", "--help"), ("test", "setup", "--help")):
            res = run_cli(*argv)
            self.assertNotEqual(res.returncode, 0, argv)

    def test_help(self):
        for argv in (("project", "--help"), ("project", "setup", "--help"),
                     ("project", "run", "--help"), ("project", "env", "--help")):
            res = run_cli(*argv)
            self.assertEqual(res.returncode, 0, argv)
        self.assertIn("setup", run_cli("project", "--help").stdout)
        self.assertIn("--home", run_cli("project", "run", "--help").stdout)


if __name__ == "__main__":
    unittest.main()
