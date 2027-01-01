import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kranial import render as R  # noqa: E402

CHECKS = ROOT / "kranial" / "checks.toml"


class CTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_custom_role_with_and_without_budget(self):
        budgets = R.load_budgets(CHECKS)
        self.assertEqual(R.budget_for_role(budgets, "decomposer", budget_key="worker"), 2900)
        self.assertEqual(R.budget_for_role(budgets, "decomposer", budget=1234), 1234)
        with self.assertRaises(R.RenderError):
            R.budget_for_role(budgets, "decomposer")

    def test_nonstandard_role_header_kept_label_dropped(self):
        d = pathlib.Path(self.tmp)
        (d / "dec.md").write_text("# Decomposer — Zed\n\n- split tickets\n", encoding="utf-8")
        (d / "lab.md").write_text("# Project override: y\n\n- hi\n", encoding="utf-8")
        c = {"seat": {"Zed": {"role": "decomposer", "project": "test",
                              "project_home": "H", "db_path": "D",
                              "budget_key": "worker", "files": ["dec.md", "lab.md"]}}}
        report = R.render_seat_report(c, "Zed", d, d)
        self.assertIn("# Decomposer", report["render"])
        self.assertNotIn("# Project override", report["render"])
        self.assertTrue(report["dropped_headers"])

    def test_lkg_on_disk_across_restart(self):
        p = pathlib.Path(self.tmp) / "policy.toml"
        p.write_text('[lease]\ndefault_ttl_seconds = 900\n', encoding="utf-8")
        R.load_toml_lkg(p, {})  # writes snapshot, fresh cache next call
        p.write_text('garbage [\n', encoding="utf-8")
        # new process semantics: empty cache, snapshot on disk must win
        self.assertEqual(R.load_toml_lkg(p, {})["lease"]["default_ttl_seconds"], 900)
        snaps = list(pathlib.Path(self.tmp).glob("policy.toml.lkg.*"))
        self.assertTrue(snaps)
        self.assertLessEqual(len(snaps), R.LKG_CAP)

    def test_write_registry_recoverable_both_orders(self):
        comp = R.load_composition(ROOT / "projects" / "test" / "composition.toml")
        home = ROOT / "projects" / "test"
        target = pathlib.Path(self.tmp) / "AGENTS.md"
        db = pathlib.Path(self.tmp) / "ok.sqlite"
        self.assertEqual(R.apply_seat(comp, "Test QA", home, target, CHECKS,
                                      pathlib.Path(self.tmp) / "b", packaged_dir=ROOT, db_path=db), 0)
        # registry failure (db path is a directory): file wins, retry, exit 4
        bad_db = pathlib.Path(self.tmp) / "adir"
        bad_db.mkdir()
        target.write_text("STALE\n", encoding="utf-8")
        code = R.apply_seat(comp, "Test QA", home, target, CHECKS,
                            pathlib.Path(self.tmp) / "b", packaged_dir=ROOT, db_path=bad_db)
        self.assertEqual(code, 4)
        self.assertNotEqual(target.read_text(encoding="utf-8"), "STALE\n")
        self.assertIn("desired", R.LAST_MISMATCH["Test QA"])

    def test_packaged_examples_generic_all_roles(self):
        comp = R.load_composition(ROOT / "kranial" / "composition.toml")
        roles = {v["role"] for v in comp["seat"].values()}
        self.assertTrue({"orchestrator-starter", "worker", "inspector", "gatekeeper"} <= roles)
        text = (ROOT / "kranial" / "composition.toml").read_text(encoding="utf-8")
        for needle in ("Kranial", "Transcendence", "Test Lead", "D:/Agents", "D:/Transcendence"):
            self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
