from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sf6_engine.combo_service import evaluate_combo_route  # noqa: E402
from sf6_engine.lethal_service import check_lethal  # noqa: E402
from sf6_engine.spacing_model import (  # noqa: E402
    SpacingModel,
    annotate_link_spacing,
    spacing_caution,
    spacing_hint,
)
from sf6_engine.store.memory_store import get_store  # noqa: E402

WHIFFS = (("5MK", "5MP"), ("5HK", "2LK"), ("5HK", "2LP"), ("5HP", "2LP"))


class SpacingModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()
        cls.master = cls.store.get_master("sagat")
        if not cls.master:
            raise unittest.SkipTest("sagat data is not in this mirror")
        cls.model = SpacingModel.from_master(cls.master)
        cls.links = cls.store.get_links_bundle("sagat")["links"]

    def caution(self, moves: list[str], kinds: list[str]) -> str | None:
        return (self.model.assess(moves, kinds) or {}).get("caution")

    def test_training_mode_results_win_over_the_estimate(self) -> None:
        for a, b in WHIFFS:
            with self.subTest(f"{a} > {b}"):
                self.assertIn("実機で空振り", self.caution([a, b], ["link"]))
        self.assertIsNone(self.caution(["5HK", "5LP"], ["link"]))
        self.assertIsNone(self.caution(["5MP", "5MP", "5LP"], ["link", "link"]))

    def test_estimate_only_cautions_say_so(self) -> None:
        text = self.caution(["5MP", "5MP", "5MP"], ["link", "link"])
        self.assertIn("実機未確認", text)

    def test_first_hit_distance(self) -> None:
        info = self.model.assess(["5MP", "2MP"], ["link"])
        self.assertAlmostEqual(info["first_hit_max_distance"], 1.08, delta=0.06)
        self.assertIn("1発目を間合い", spacing_hint({"spacing": self.model.assess(["5MK", "2MP"], ["link"])}))

    def test_rush_resets_distance_and_unknown_states_are_not_judged(self) -> None:
        self.assertIsNone(self.caution(["2MP", "5MP", "5MP"], ["drive_rush_cancel", "link"]))
        # 4HP のキャンセルは相手を浮かせる。地上の間合いでは判定しない
        self.assertIsNone(self.caution(["4HP", "5MP", "5MP", "5MP"], ["drive_rush_cancel", "link", "link"]))
        self.assertIsNone(self.model.assess(["5HP", "214HK"], ["cancel"]))

    def test_no_registered_combo_is_cautioned(self) -> None:
        for c in self.store.get_combos_bundle("sagat")["combos"]:
            kinds = [x.get("link_type", "link") for x in c["links"]]
            self.assertIsNone(self.caution(c["moves"], kinds), c["combo_id"])

    def test_links_carry_spacing_and_whiffs_are_air_only(self) -> None:
        found = [x for x in self.links if (x["from"], x["to"]) in WHIFFS and x["link_type"] == "link"]
        self.assertEqual({(x["from"], x["to"]) for x in found}, set(WHIFFS))
        self.assertTrue(all(x["air_only"] and x["spacing"]["tested"] == "whiff" for x in found))
        before = [dict(x) for x in self.links]
        annotate_link_spacing({"links": self.links}, self.master)
        self.assertEqual(before, self.links)

    def test_search_drops_whiffs_and_moves_cautions_back(self) -> None:
        for starter in ("5HP", "5MP"):
            r = check_lethal(
                "sagat", target_hp=1500, starter=starter, hit_state="punish_counter", drive_bars=3, super_bars=0,
                allow_burnout=False, include_candidates=True, top_k=50, store=self.store,
            )
            for key in ("tier2_recombined", "tier3_candidates"):
                flags = [bool(spacing_caution(x)) for x in r[key]]
                self.assertEqual(flags, sorted(flags))
                for x in r[key]:
                    self.assertFalse(set(WHIFFS) & {
                        (a, b) for a, b, k in zip(x["moves"], x["moves"][1:], x["link_types"]) if k == "link"
                    })

    def test_route_evaluation_shows_the_caution(self) -> None:
        r = evaluate_combo_route("sagat", ["5MK", "5MP"], hit_state="punish_counter", store=self.store)
        self.assertIn("距離注意", r["summary"])
        self.assertTrue(r["spacing"]["caution"])

    def test_characters_without_measurements_are_untouched(self) -> None:
        self.assertIsNone(SpacingModel.from_master(self.store.get_master("ryu")))
        self.assertFalse([x for x in self.store.get_links_bundle("ryu")["links"] if "spacing" in x])


if __name__ == "__main__":
    unittest.main()
