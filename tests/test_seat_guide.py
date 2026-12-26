"""Docs-only tests for KRANIAL_SEAT_GUIDE.md (T-KRANIAL-SOUL-SETUP).

Verifies the guide pins the Phase 0 lifecycle and that its Soul pointer
matches the verbatim one-liner pinned by T-KRANIAL-DOGFOOD-DESIGN §1.
No DB, no live state touched.
"""

import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "kranial" / "KRANIAL_SEAT_GUIDE.md").read_text(encoding="utf-8")

ONE_LINER = (
    "Kranial: on every ticket, claim your lease first, checkpoint state "
    "before any long step or context compaction, record evidence with hash, "
    "and stop at the named gate \u2014 a claim or checkpoint without its "
    "hash is not done."
)


class SeatGuideTests(unittest.TestCase):
    def test_guide_exists_and_is_substantive(self):
        self.assertGreater(len(GUIDE), 3000)

    def test_soul_pointer_verbatim(self):
        self.assertIn(ONE_LINER, GUIDE)
        self.assertIn("KRANIAL_SEAT_GUIDE.md", GUIDE)

    def test_pinned_commands_present(self):
        for cmd in (
            "add-ticket", "claim", "heartbeat", "checkpoint --require-lease",
            "evidence add", "gate", "release", "--outcome PASS|FAIL|BLOCKED",
            "resume --ticket",
        ):
            self.assertIn(cmd, GUIDE, cmd)
        self.assertIn("--db D:\\Kranial\\data\\transcendence.sqlite", GUIDE)
        self.assertIn("900", GUIDE)

    def test_checkpoint_minimum_fields(self):
        for field in (
            '"ticket"', '"attempt"', '"holder"', '"stage"', '"inputs"',
            '"outputs_so_far"', '"lease_expires_at"', '"acceptance_check"',
            '"must_remain_unchanged"',
        ):
            self.assertIn(field, GUIDE, field)
        self.assertIn("Never pass `--seq`", GUIDE)

    def test_required_sections(self):
        for heading in (
            "## 2. Lifecycle",
            "## 4. Contention",
            "## 5. Resume drill",
        ):
            self.assertIn(heading, GUIDE, heading)

    def test_phase0_semantics(self):
        # Self-hashing evidence, single-row add-ticket, close guards.
        self.assertIn("computes `bytes`/`sha256`", GUIDE)
        self.assertIn("One row per id", GUIDE)
        self.assertIn("stage:\"done\"", GUIDE)


if __name__ == "__main__":
    unittest.main()
