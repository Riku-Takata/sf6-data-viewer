from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sf6_engine.lethal_service import check_lethal  # noqa: E402
from sf6_engine.link_corrections import add_confirmed_links  # noqa: E402
from sf6_engine.store.memory_store import get_store  # noqa: E402


class LinkCorrectionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()
        bundle = cls.store.get_links_bundle("sagat")
        if not bundle:
            raise unittest.SkipTest("sagat data is not in this mirror")
        cls.links = bundle["links"]

    def verified(self, a: str, b: str, kind: str) -> dict:
        found = [
            x for x in self.links
            if (x["from"], x["to"], x["link_type"], x["confidence"]) == (a, b, kind, "verified")
        ]
        self.assertEqual(len(found), 1, f"{a} > {b} ({kind})")
        return found[0]

    def test_links_from_combos_and_footage_are_added_with_conditions(self) -> None:
        for a, b, kind, counter, air in (
            ("2LP", "2MP", "link", "counter_hit", False),
            ("6MP", "2MP", "link", "punish_counter", False),
            ("214MK", "214K~6MK", "follow_up", "normal", False),
            ("6HK", "623MP", "link", "normal", True),
            ("214K~6HK", "236HK", "link", "normal", True),
            ("2HP", "4HP", "drive_rush_cancel", "normal", False),
            ("5HP", "5HP~HK", "chain", "normal", False),
        ):
            with self.subTest(f"{a} > {b}"):
                link = self.verified(a, b, kind)
                self.assertEqual(link["conditions"]["hit_type"], counter)
                self.assertEqual(bool(link.get("air_only")), air)
                self.assertTrue(link["source"])

    def test_unconfirmed_footage_links_stay_out(self) -> None:
        for a, b in (("2MP", "2HP"), ("214K~6HK", "2HP"), ("j.HK", "5MP")):
            self.assertFalse([x for x in self.links if (x["from"], x["to"], x["confidence"]) == (a, b, "verified")])

    def test_adding_twice_changes_nothing(self) -> None:
        before = len(self.links)
        added = add_confirmed_links(
            self.store.get_links_bundle("sagat"),
            self.store.get_combos_bundle("sagat"),
            self.store.get_master("sagat"),
        )
        self.assertEqual((added, len(self.links)), (0, before))

    def test_characters_without_facts_are_untouched(self) -> None:
        bundle = {"links": []}
        self.assertEqual(add_confirmed_links(bundle, {"combos": [{"moves": ["A", "B"]}]}, {"moves": []}), 0)
        self.assertEqual(bundle["links"], [])

    def test_search_does_not_link_moves_that_miss_airborne_opponents(self) -> None:
        for state in ("normal", "counter_hit"):
            res = check_lethal(
                "サガット", target_hp=9000, hit_state=state, position="corner", drive_bars=6, super_bars=0
            )
            best = res["max_recombined"]
            self.assertIsNotNone(best)
            moves = best["moves"]
            self.assertNotIn("~", moves[0])
            if "4HP" in moves:
                self.assertNotIn("5MP", moves[moves.index("4HP") + 1:])


if __name__ == "__main__":
    unittest.main()
