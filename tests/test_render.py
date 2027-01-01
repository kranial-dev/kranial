import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kranial import render as R  # noqa: E402

COMP = ROOT / "projects" / "kranial" / "composition.toml"
CHECKS = ROOT / "kranial" / "checks.toml"
HOME = ROOT / "projects" / "kranial"
TEST_HOME = ROOT / "projects" / "test"


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.comp = R.load_composition(COMP)
        self.comp_test = R.load_composition(ROOT / "projects" / "test" / "composition.toml")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _render(self, seat, **kw):
        return R.render_seat(self.comp, seat, HOME, ROOT, **kw)

    def _check(self, seat, **kw):
        return R.check_seat(self.comp, seat, HOME, CHECKS, ROOT, **kw)

    def test_composition_order_and_whole_file_only(self):
        out = self._render("Kranial Builder")
        self.assertLess(out.index("Never write to the legacy default DB"), out.index("Feasibility preflight"))
        self.assertLess(out.index("Feasibility preflight"), out.index("Framework production"))
        self.assertLess(out.index("Framework production"), out.index("Kranial code builder worker"))
        self.assertNotIn("{{", out)
        self.assertTrue(out.startswith("# Kranial Builder — worker"))

    def test_missing_and_duplicate_file(self):
        import copy
        c = copy.deepcopy(self.comp)
        c["seat"]["Kranial Builder"]["files"] = ["kranial/hygiene.md", "kranial/nope.md"]
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "Kranial Builder", HOME, ROOT)
        c = copy.deepcopy(self.comp)
        c["seat"]["Kranial Builder"]["files"].append("kranial/hygiene.md")
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "Kranial Builder", HOME, ROOT)

    def test_unknown_and_missing_placeholder(self):
        d = pathlib.Path(self.tmp)
        (d / "bad.md").write_text("- Use {{nosuchvar}}\n", encoding="utf-8")
        c = {"seat": {"X": {"role": "worker", "project": "test",
                            "project_home": "H", "db_path": "D", "files": ["bad.md"]}}}
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "X", d, d)
        c["seat"]["X"]["files"] = []
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "X", d, d)

    def test_duplicate_bullet_names_both_files(self):
        c = {"seat": {"X": {"role": "worker", "project": "test",
                            "project_home": "H", "db_path": "D",
                            "files": ["kranial/hygiene.md", "kranial/roles/builder.md",
                                      "kranial/hygiene.md"]}}}
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "X", HOME, ROOT)  # duplicate file caught first
        d = pathlib.Path(self.tmp)
        (d / "a.md").write_text("- Never invent a hash, path, evidence row or completion claim.\n", encoding="utf-8")
        (d / "b.md").write_text("-   never INVENT a hash, path,  evidence row or completion claim.\n", encoding="utf-8")
        c["seat"]["X"]["files"] = ["a.md", "b.md"]
        with self.assertRaises(R.RenderError) as ctx:
            R.render_seat(c, "X", d, d)
        self.assertIn("a.md", str(ctx.exception))
        self.assertIn("b.md", str(ctx.exception))

    def test_budget_and_header_meta_leakage(self):
        self.assertEqual(self._check("Kranial Builder"), 0)
        out = self._render("Kranial Builder")
        self.assertNotIn("<!--", out)
        self.assertNotIn("Seat deltas", out)
        self.assertNotIn("metadata:", out)
        d = pathlib.Path(self.tmp)
        (d / "h.md").write_text("<!-- metadata: x -->\n- hi\n", encoding="utf-8")
        c = {"seat": {"X": {"role": "worker", "project": "test",
                            "project_home": "H", "db_path": "D", "files": ["h.md"]}}}
        with self.assertRaises(R.RenderError):
            R.render_seat(c, "X", d, d)

    def test_dry_run_atomic_backup_prune_last_known_good(self):
        target = pathlib.Path(self.tmp) / "AGENTS.md"
        target.write_text("OLD\n", encoding="utf-8")
        self.assertEqual(R.apply_seat(self.comp_test, "Test Builder", TEST_HOME, target, CHECKS,
                                      pathlib.Path(self.tmp) / "backups", dry_run=True, packaged_dir=ROOT), 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "OLD\n")
        self.assertEqual(R.apply_seat(self.comp_test, "Test Builder", TEST_HOME, target, CHECKS,
                                      pathlib.Path(self.tmp) / "backups", packaged_dir=ROOT), 0)
        self.assertNotEqual(target.read_text(encoding="utf-8"), "OLD\n")
        # idempotent: second apply is a no-op, no new backup
        n = len(list((pathlib.Path(self.tmp) / "backups").glob("*")))
        self.assertEqual(R.apply_seat(self.comp_test, "Test Builder", TEST_HOME, target, CHECKS,
                                      pathlib.Path(self.tmp) / "backups", packaged_dir=ROOT), 0)
        self.assertEqual(len(list((pathlib.Path(self.tmp) / "backups").glob("*"))), n)
        # bad edit keeps last-known-good (unknown placeholder -> no write)
        good = target.read_bytes()
        import copy
        c = copy.deepcopy(self.comp_test)
        c["seat"]["Test Builder"]["files"] = ["kranial/hygiene.md", "kranial/roles/builder.md",
                                              "kranial/directions/test-proving-ground.md",
                                              "deltas/test-builder.md",
                                              "deltas/test-builder.md"]
        self.assertNotEqual(R.apply_seat(c, "Test Builder", TEST_HOME, target, CHECKS,
                                         pathlib.Path(self.tmp) / "backups", packaged_dir=ROOT), 0)
        self.assertEqual(target.read_bytes(), good)
        # prune: force 7 backups, cap is 5
        for i in range(7):
            R._backup(target, pathlib.Path(self.tmp) / "backups", "Test Builder")
        self.assertLessEqual(len(list((pathlib.Path(self.tmp) / "backups").glob("*"))), R.BACKUP_CAP)

    def test_registered_missing_vs_custom_warn(self):
        # Registered seat missing composition entry = ERROR (RenderError / check 1)
        with self.assertRaises(R.RenderError):
            self._render("No Such Seat")
        self.assertEqual(self._check("No Such Seat"), 1)
        # Unregistered/custom seat: check/diff do not touch any file (warn semantics, no write)
        target = pathlib.Path(self.tmp) / "custom.md"
        target.write_text("mine\n", encoding="utf-8")
        self.assertEqual(R.diff_seat(self.comp, "No Such Seat", HOME, target, ROOT), 2)
        self.assertEqual(target.read_text(encoding="utf-8"), "mine\n")

    def test_marker_hash_whole_file_canonical(self):
        rendered = R.render_seat(self.comp_test, "Test QA", TEST_HOME, ROOT)
        h = R.sha256_hex(R.canonical_bytes(rendered))
        self.assertEqual(h, R.sha256_hex(rendered.encode("utf-8")))
        self.assertEqual(R.canonical_bytes("a\r\nb\r\n"), b"a\nb\n")

    def test_diff_exit_codes(self):
        target = pathlib.Path(self.tmp) / "AGENTS.md"
        self.assertEqual(R.diff_seat(self.comp_test, "Test QA", TEST_HOME, target, ROOT), 1)  # missing
        R.apply_seat(self.comp_test, "Test QA", TEST_HOME, target, CHECKS, pathlib.Path(self.tmp) / "b", packaged_dir=ROOT)
        self.assertEqual(R.diff_seat(self.comp_test, "Test QA", TEST_HOME, target, ROOT), 0)
        target.write_text("changed\n", encoding="utf-8")
        self.assertEqual(R.diff_seat(self.comp_test, "Test QA", TEST_HOME, target, ROOT), 1)


if __name__ == "__main__":
    unittest.main()
