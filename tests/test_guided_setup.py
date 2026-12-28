#!/usr/bin/env python3
"""Tests for kranial/guided_setup.py (T-KRANIAL-GUIDED-PROMOTE).

Run: python -m pytest tests -q (from repo root)
Pure logic + scratch files only; no live DB, no live Souls touched.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kranial.guided_setup import (  # noqa: E402
    check_identity,
    classify_gaps,
    gated_install_plan,
    inject_soul_block,
    verify_snapshot,
    snapshot_hashes,
    _detect_fixture,
    _layer,
)


class GuidedSetupTests(unittest.TestCase):
    def test_engine_model_no_harness(self):
        gaps = classify_gaps(_detect_fixture(
            engine=_layer("basalt", "probed", 0.9),
            model=_layer("Qwen3-32B", "probed", 0.9)))
        codes = [g["code"] for g in gaps]
        self.assertIn("ENGINE_MODEL_NO_HARNESS", codes)
        self.assertNotIn("HARNESS_MISSING", codes)

    def test_harness_no_engine_cloud_api(self):
        gaps = classify_gaps(_detect_fixture(
            harness=_layer("kranial", "user-confirmed", 1.0),
            runtime=_layer("claude-code", "detected", 0.95),
            endpoint=_layer("https://api.example.test", "config", 0.5)))
        codes = [g["code"] for g in gaps]
        self.assertIn("HARNESS_NO_ENGINE_CLOUD_API", codes)
        self.assertNotIn("HARNESS_NO_ENGINE", codes)

    def test_runtime_only_never_infere_engine(self):
        gaps = classify_gaps(_detect_fixture(
            runtime=_layer("claude-code", "detected", 0.95)))
        self.assertIn("RUNTIME_ONLY", [g["code"] for g in gaps])

    def test_gated_plan_hash_checks(self):
        gated = gated_install_plan({"steps": [
            {"id": "download-basalt", "sha256": None,
             "pin": "hash-pinned: record sha256", "rollback": "delete extracted dir"},
            {"id": "docker-pull", "digest": "sha256:abc",
             "rollback": "docker rmi img"},
        ]})
        self.assertIn("pin pending", gated[0]["hash_check"])
        self.assertTrue(gated[0]["confirm_before_run"])
        self.assertEqual(gated[1]["hash_check"],
                         "digest must equal sha256:abc before first run")

    def test_snapshot_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "asset.bin"
            target.write_bytes(b"v1")
            snap = snapshot_hashes([target])
            target.write_bytes(b"v2-mutated")
            self.assertEqual(verify_snapshot(snap), [str(target)])
            target.write_bytes(b"v1")
            self.assertEqual(verify_snapshot(snap), [])

    def test_soul_injection_idempotent_scratch_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            soul = Path(tmp) / "SOUL.md"
            soul.write_text("# Test seat\n", encoding="utf-8")
            r1 = inject_soul_block(soul, backup_dir=Path(tmp))
            self.assertEqual(r1["status"], "injected")
            self.assertTrue(Path(r1["backup"]).is_file())
            r2 = inject_soul_block(soul, backup_dir=Path(tmp))
            self.assertEqual(r2["status"], "already injected")
            self.assertEqual(r1["post_sha256"], r2["pre_sha256"])


    def test_check_identity_accepts_any_configured_identity(self):
        # T-KRANIAL-IDENTITY-SWEEP: no pinned name/email — any configured
        # local git identity passes; unconfigured fails.
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            # Global config leaks into a fresh repo; clear locally first.
            subprocess.run(["git", "-C", tmp, "config", "user.name", ""], check=True)
            subprocess.run(["git", "-C", tmp, "config", "user.email", ""], check=True)
            ident = check_identity(tmp)
            self.assertFalse(ident["ok"])
            subprocess.run(["git", "-C", tmp, "config", "user.name", "Someone Else"],
                           check=True)
            subprocess.run(["git", "-C", tmp, "config", "user.email",
                            "someone@example.test"], check=True)
            ident = check_identity(tmp)
            self.assertTrue(ident["ok"])
            self.assertEqual(ident["user.name"], "Someone Else")


if __name__ == "__main__":
    unittest.main()
