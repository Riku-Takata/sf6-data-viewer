from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sf6_engine.combo_recheck import recheck_damage_flags  # noqa: E402

MASTER = {
    "moves": [
        {"notation": n, "damage": "1000", "hit_values": [1000], "category": "ground_normal", "scaling": {}}
        for n in ("A", "B")
    ]
}


def combo(reported, warnings, **extra):
    return {
        "moves": ["A", "B"], "links": [{"link_type": "link"}], "starter_condition": "normal",
        "damage_calc": 1500, "damage_reported": reported, "validation_status": "needs_review",
        "validation_warnings": warnings, "preconditions": [], **extra,
    }


class DamageFlagRecheckTest(unittest.TestCase):
    def check(self, c):
        restored = recheck_damage_flags([c], MASTER, {})
        return restored, c["validation_status"], c["validation_warnings"]

    def test_matching_damage_clears_the_only_flag(self) -> None:
        c = combo(2001, ["damage_mismatch:calc1500_reported2001"])
        self.assertEqual(self.check(c), (1, "verified", []))

    def test_punish_bonus_is_included(self) -> None:
        c = combo(2200, ["damage_mismatch:calc1500_reported2200"], starter_condition="punish_counter")
        self.assertEqual(self.check(c), (1, "verified", []))

    def test_real_mismatch_keeps_the_flag(self) -> None:
        w = ["damage_mismatch:calc1500_reported2100"]
        self.assertEqual(self.check(combo(2100, w)), (0, "needs_review", w))

    def test_other_warnings_keep_the_row_under_review(self) -> None:
        c = combo(2000, ["frame_gap_suspect:A->B", "damage_mismatch:calc1500_reported2000"])
        self.assertEqual(self.check(c), (0, "needs_review", ["frame_gap_suspect:A->B"]))

    def test_rows_without_a_damage_flag_or_reported_value_are_untouched(self) -> None:
        self.assertEqual(self.check(combo(2000, [])), (0, "needs_review", []))
        w = ["damage_mismatch:unknown"]
        self.assertEqual(self.check(combo(None, w)), (0, "needs_review", w))


if __name__ == "__main__":
    unittest.main()
