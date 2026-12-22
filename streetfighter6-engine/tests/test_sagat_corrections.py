from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sf6_engine.combo_aftermath import combo_aftermath, format_aftermath  # noqa: E402
from sf6_engine.combo_service import evaluate_combo_route  # noqa: E402
from sf6_engine.damage_engine import build_master_index, calculate_combo_damage  # noqa: E402
from sf6_engine.store.memory_store import get_store  # noqa: E402


class SagatCorrectionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()
        cls.master = cls.store.get_master("sagat")
        bundle = cls.store.get_combos_bundle("sagat")
        if not cls.master or not bundle:
            raise unittest.SkipTest("sagat data is not in this mirror")
        cls.index = build_master_index(cls.master)
        cls.combos = {c["combo_id"]: c for c in bundle["combos"]}

    def after(self, moves, links=None, hit_state="normal"):
        links = links or ["link"] * (len(moves) - 1)
        return combo_aftermath(moves, links, self.master, self.index, hit_state=hit_state)

    def test_hit_context_applies_to_typed_routes(self) -> None:
        for moves, state, total in (
            (["4HP", "236HK", "623LP"], "normal", 2850),
            (["5MP", "5HK", "214HK", "214K~6HK", "4HP", "623[HP]"], "punish_counter", 3700),
            (["2HP", "214HK", "214K~6HK", "4HP", "623[HP]"], "punish_counter", 3860),
        ):
            with self.subTest(moves):
                self.assertAlmostEqual(evaluate_combo_route("サガット", moves, hit_state=state)["damage"], total, delta=1)

    def test_hit_context_needs_the_neighbouring_move_and_yields_to_overrides(self) -> None:
        def hits(moves, pos, links=None, **kw):
            res = calculate_combo_damage(moves, self.master, {}, links, master_index=self.index, **kw)
            return res["per_move"][pos]["hits"]

        self.assertEqual(hits(["2MP", "236HK"], 1), [500, 900])
        self.assertEqual(hits(["5HK", "623HP"], 0), [600, 300])
        self.assertEqual(hits(["214HK", "214K~6HK", "4HP"], 2, ["follow_up", "raw_drive_rush"]), [200, 600])
        self.assertEqual(hits(["4HP", "236HK"], 1, move_overrides={"1": {"hit_values": [900]}}), [900])

    def test_reported_values_are_explained(self) -> None:
        for cid, word in (("sagat-0015", "SA"), ("sagat-0020", "調整前"), ("sagat-0075", "調整前"), ("sagat-0003", "締め")):
            with self.subTest(cid):
                self.assertEqual(self.combos[cid]["validation_status"], "verified")
                self.assertIn(word, self.combos[cid]["damage_note"])
        self.assertEqual(self.combos["sagat-0033"]["validation_status"], "rejected")
        # 説明できない行と、ほかの警告がある行は要確認のまま
        for cid in ("sagat-0090", "sagat-0098", "sagat-0131"):
            self.assertEqual(self.combos[cid]["validation_status"], "needs_review")

    def test_grounded_finishers_are_exact(self) -> None:
        a = self.after(["2MP", "623PP"])
        self.assertEqual((a["kd_adv"], a["after_fwd_dash_adv"], a["exact"]), (25, 2, True))
        a = self.after(["5LP", "2MP", "236HK"])
        self.assertEqual((a["kd_adv"], a["kd_adv_max"], a["after_fwd_dash_adv"]), (40, 41, 17))
        self.assertIn("前ステ後 +17〜+18F", format_aftermath(a))

    def test_standing_finisher_is_not_a_knockdown(self) -> None:
        a = self.after(["5LP", "5LP", "214LK", "214K~6LK"])
        self.assertEqual((a["state"], a["hit_adv"], a["kd_adv"]), ("standing", 3, None))
        self.assertEqual(self.after(["5LP", "5MP"], ["drive_rush_cancel"])["hit_adv"], 10)
        self.assertEqual(self.after(["2MP"], hit_state="punish_counter")["hit_adv"], 8)

    def test_juggled_finishers_are_approximate_unless_measured(self) -> None:
        a = self.after(["4HP", "236HK", "623LP"])
        self.assertEqual((a["kd_adv"], a["exact"]), (32, False))
        self.assertIn("目安", format_aftermath(a))
        a = self.after(["2HP", "214HK", "214K~6HK", "5HK", "623HP"])
        self.assertEqual((a["kd_adv"], a["after_fwd_dash_adv"], a["exact"]), (30, 7, True))
        a = self.after(["4HP", "236HK", "623LP", "236236K"])
        self.assertEqual((a["state"], a["kd_adv"], a["exact"]), ("hard_knockdown", 15, True))
        # 立ちヒットの値しか無い技で浮いた相手を締めたときは、値を出さない
        self.assertIsNone(self.after(["214HK", "214K~6HK", "6HK"]))


if __name__ == "__main__":
    unittest.main()
