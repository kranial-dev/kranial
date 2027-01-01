import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kranial import render as R  # noqa: E402

CHECKS = ROOT / "kranial" / "checks.toml"


class TomlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_budget_mapping_every_role(self):
        budgets = R.load_budgets(CHECKS)
        for role in ("orchestrator-starter", "orchestrator", "worker",
                     "builder", "inspector", "qa", "gatekeeper", "custom"):
            self.assertIn(R.ROLE_BUDGET_KEYS[role], budgets)
        with self.assertRaises(R.RenderError):
            R.budget_for_role(budgets, "unknown-role")

    def test_packaged_defaults_generic(self):
        packaged = ROOT / "kranial" / "composition.toml"
        text = packaged.read_text(encoding="utf-8")
        for needle in ("Kranial Lead", "Transcendence", "Test Lead", "D:/Agents",
                       "D:/Transcendence", "Carrie"):
            self.assertNotIn(needle, text)

    def test_path_roots_refuse_escapes(self):
        d = pathlib.Path(self.tmp)
        (d / "ok.md").write_text("- hi\n", encoding="utf-8")
        self.assertEqual(R.resolve_entry("ok.md", d, d).name, "ok.md")
        for bad in ("../ok.md", "/etc/passwd"):
            with self.assertRaises(R.RenderError):
                R.resolve_entry(bad, d, d)
        # symlink escape
        link = d / "link.md"
        try:
            link.symlink_to(pathlib.Path(self.tmp).parent / "outside.md")
        except OSError:
            self.skipTest("no symlink support")
        with self.assertRaises(R.RenderError):
            R.resolve_entry("link.md", d, d)

    def test_header_rule_label_dropped_behaviour_kept(self):
        d = pathlib.Path(self.tmp)
        (d / "lab.md").write_text("# Project override: y\n\n- hi\n", encoding="utf-8")
        (d / "beh.md").write_text("# Builder — X\n\n- hi2\n", encoding="utf-8")
        c = {"seat": {"X": {"role": "worker", "project": "test",
                            "project_home": "H", "db_path": "D",
                            "files": ["lab.md", "beh.md"]}}}
        report = R.render_seat_report(c, "X", d, d)
        self.assertTrue(any("lab.md" in x for x in report["dropped_headers"]))
        self.assertIn("# Builder", report["render"])
        self.assertNotIn("# Project override", report["render"])

    def test_duplicate_within_single_file(self):
        d = pathlib.Path(self.tmp)
        (d / "dup.md").write_text("- Do the thing.\n- do  THE thing.\n", encoding="utf-8")
        c = {"seat": {"X": {"role": "worker", "project": "test",
                            "project_home": "H", "db_path": "D", "files": ["dup.md"]}}}
        with self.assertRaises(R.RenderError) as ctx:
            R.render_seat(c, "X", d, d)
        self.assertIn("within", str(ctx.exception))

    def test_backup_names_seat_unique(self):
        target = pathlib.Path(self.tmp) / "AGENTS.md"
        target.write_text("x\n", encoding="utf-8")
        bdir = pathlib.Path(self.tmp) / "b"
        a1 = R._backup(target, bdir, "Seat A")
        a2 = R._backup(target, bdir, "Seat A")
        b1 = R._backup(target, bdir, "Seat B")
        self.assertNotEqual(a1, a2)
        self.assertNotEqual(a1.name, b1.name)
        self.assertIn("Seat A", a1.name)
        self.assertIn("Seat B", b1.name)

    def test_toml_type_range_and_last_known_good(self):
        d = pathlib.Path(self.tmp)
        p = d / "policy.toml"
        p.write_text('[lease]\ndefault_ttl_seconds = 900\n', encoding="utf-8")
        cache = {}
        self.assertEqual(R.load_toml_lkg(p, cache)["lease"]["default_ttl_seconds"], 900)
        p.write_text('[lease]\ndefault_ttl_seconds = "nine"\n', encoding="utf-8")
        self.assertEqual(R.load_toml_lkg(p, cache)["lease"]["default_ttl_seconds"], 900)  # LKG
        p.write_text('[lease]\ndefault_ttl_seconds = 0\n', encoding="utf-8")
        self.assertEqual(R.load_toml_lkg(p, cache)["lease"]["default_ttl_seconds"], 900)  # range
        p.write_text('not [ toml\n', encoding="utf-8")
        self.assertEqual(R.load_toml_lkg(p, cache)["lease"]["default_ttl_seconds"], 900)  # parse

    def test_registry_update_only_on_apply(self):
        db = pathlib.Path(self.tmp) / "test.sqlite"
        comp = R.load_composition(ROOT / "projects" / "test" / "composition.toml")
        target = pathlib.Path(self.tmp) / "AGENTS.md"
        target.write_text("OLD\n", encoding="utf-8")
        # dry-run: no registry row
        R.apply_seat(comp, "Test QA", ROOT / "projects" / "test", target, CHECKS,
                     pathlib.Path(self.tmp) / "b", dry_run=True, packaged_dir=ROOT, db_path=db)
        self.assertFalse(db.exists())
        # apply: row updated, version retired to 0, hash = canonical bytes
        R.apply_seat(comp, "Test QA", ROOT / "projects" / "test", target, CHECKS,
                     pathlib.Path(self.tmp) / "b", packaged_dir=ROOT, db_path=db)
        conn = sqlite3.connect(str(db))
        row = conn.execute("SELECT marker_hash, marker_version, marker_updated_at "
                           "FROM agent_profile WHERE seat_id='Test QA'").fetchone()
        conn.close()
        self.assertEqual(row[0], R.sha256_hex(target.read_bytes()))
        self.assertEqual(row[1], 0)
        self.assertTrue(row[2])
        # no-op apply leaves row untouched
        before = pathlib.Path(db).read_bytes()
        R.apply_seat(comp, "Test QA", ROOT / "projects" / "test", target, CHECKS,
                     pathlib.Path(self.tmp) / "b", packaged_dir=ROOT, db_path=db)
        self.assertEqual(pathlib.Path(db).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
