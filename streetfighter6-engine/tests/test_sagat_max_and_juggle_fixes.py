"""回帰テスト: 実行注記クリーニング・[0 PC] 地上膝崩れジャグル・OD D2補完・サガット6171最大合成。"""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path

os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_ANON_KEY"] = ""
os.environ["SUPABASE_SERVICE_KEY"] = ""
os.environ["SF6_MCP_LOCAL_ONLY"] = "1"
os.environ["SF6_KNOWLEDGE_STORE"] = "disabled"

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sf6_engine.combo_constraints import clean_execution_note  # noqa: E402
from sf6_engine.combo_service import search_combos  # noqa: E402
from sf6_engine.damage_engine import build_master_index, drive_cost_of  # noqa: E402
from sf6_engine.juggle_model import (  # noqa: E402
    MoveJuggleProfile,
    is_ground_launcher,
    step_juggle_state,
)
from sf6_engine.store import get_store  # noqa: E402


class _DummyProvider:
    model = "dummy-no-llm"

    async def generate_structured(self, *args, **kwargs):
        raise AssertionError("決定論パスが機能していれば LLM は呼ばれないはず")

    async def generate(self, *args, **kwargs):
        raise AssertionError("決定論サマリが機能していれば LLM は呼ばれないはず")


class TestSagatMaxAndJuggleFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()

    def test_clean_execution_note_strips_wiki_garbage_and_internal_tags(self) -> None:
        raw = "Must delay 2nd 4HP by 1-2 frames. * requires Sweet Spot connect.\n|}}\n}}\n</tabber>"
        cleaned = clean_execution_note(raw)
        self.assertEqual(cleaned, "Must delay 2nd 4HP by 1-2 frames. * requires Sweet Spot connect.")
        self.assertIsNone(clean_execution_note(["optional_variant", "clean_hit", "ground_hit"]))
        self.assertEqual(clean_execution_note(["delay", "skip:前ステ"]), "ディレイ(遅らせ)必要")

    def test_od_drive_cost_fallback_for_sagat_and_luke(self) -> None:
        _, sp = build_master_index(self.store.get_master("sagat"))
        _, lp = build_master_index(self.store.get_master("luke"))
        self.assertEqual(drive_cost_of(sp["236MPHP"]), 2.0)
        self.assertEqual(drive_cost_of(lp["214PP"]), 2.0)

    def test_sagat_6hk_pc_stagger_and_9move_juggle_trace(self) -> None:
        _, sp = build_master_index(self.store.get_master("sagat"))
        # 6HK has hit_adv=+7 and punish_adv=+21 Stagger -> NOT an airborne launcher!
        self.assertFalse(is_ground_launcher(sp["6HK"], hit_state="normal"))
        self.assertFalse(is_ground_launcher(sp["6HK"], hit_state="punish_counter"))
        # 4HP has hit_adv=KD +34 -> launcher unless canceled on hit 1
        self.assertTrue(is_ground_launcher(sp["4HP"], hit_state="normal"))

        route = ["6HK", "4HP", "236MP", "5HK", "5HK", "4HP", "236HK", "623MP", "236236K"]
        links = ["link", "cancel", "raw_drive_rush", "drive_rush_cancel", "drive_rush_cancel", "cancel", "link", "cancel"]
        air, jc = False, 0
        for i, mv in enumerate(route):
            row = sp[mv]
            hc = len(row.get("hit_values") or [1])
            nlt = links[i] if i < len(links) else None
            nxt = step_juggle_state(
                air,
                jc,
                MoveJuggleProfile.from_master_row(row),
                hc,
                row=row,
                hit_state="punish_counter" if i == 0 else "normal",
                next_link=nlt,
            )
            self.assertIsNotNone(nxt, f"Step {i} ({mv}) should succeed")
            air, jc = nxt
        self.assertTrue(air)

    def test_search_combos_surfaces_delay_notes_and_od_cost(self) -> None:
        res = search_combos("sagat", position="corner", drive_bars=6.0, super_bars=3, purpose="max_damage")
        self.assertTrue(res["found"])
        # Execution notes (delay / Sweet Spot) must be surfaced without Wiki garbage
        self.assertIn("実行注記:", res["summary"])
        self.assertIn("Sweet Spot", res["summary"])
        self.assertNotIn("|}}", res["summary"])
        # sagat-0069 (236MPHP OD Tiger Shot) must cost D2.0, not D0
        c69 = next((c for c in res["combos"] if c["combo_id"] == "sagat-0069"), None)
        if c69:
            self.assertEqual(c69["drive_cost"], 2.0)

    def test_sagat_6hk_pc_corner_max_synthesizes_6171_burnout_route_e2e(self) -> None:
        saved_secret = os.environ.get("SF6_KNOWLEDGE_SUBJECT_SECRET")
        try:
            import discord_bot.bot as bot_mod

            old_provider = bot_mod._provider
            bot_mod._provider = _DummyProvider()
            try:
                ans = asyncio.run(
                    bot_mod.handle_question(
                        "サガットの画面端 6HK始動 パニカン D6 SA3 最大コンボ"
                    )
                )
                # BO-allowed Tier 1 (sagat-0116, 6148) AND Tier 2 recombined (6208 & 6171) surfaced!
                self.assertIn("6148", ans)
                self.assertIn("6208", ans)
                self.assertIn("6171", ans)
                self.assertIn("要BO", ans)
                self.assertIn("実行注記:", ans)
                self.assertLessEqual(len(ans), 1950)
            finally:
                bot_mod._provider = old_provider
        finally:
            if saved_secret is None:
                os.environ.pop("SF6_KNOWLEDGE_SUBJECT_SECRET", None)
            else:
                os.environ["SF6_KNOWLEDGE_SUBJECT_SECRET"] = saved_secret


    def test_akuma_excludes_sirn_boss_moves_across_search_and_macros(self) -> None:
        from sf6_engine.macro_nodes import extract_macro_nodes

        res = search_combos("akuma", position="corner", drive_bars=6.0, super_bars=3, purpose="max_damage")
        self.assertTrue(res["found"])
        for c in res["combos"]:
            self.assertNotIn("22PPP", c["moves"])
            self.assertNotIn("214214K", c["moves"])
            self.assertNotIn("j.214PP", c["moves"])
        # Top playable normal-hit corner combo should now be Akuma-0142 (5915), not boss 22PPP (6100)
        self.assertEqual(res["combos"][0]["combo_id"], "Akuma-0142")
        self.assertEqual(res["combos"][0]["damage"], 5915)

        m = self.store.get_master("akuma")
        b = self.store.get_combos_bundle("akuma")
        macros = extract_macro_nodes("akuma", m, b, build_master_index(m))
        self.assertTrue(macros)
        for mac in macros:
            self.assertEqual(mac.super_move, "214214P")


if __name__ == "__main__":
    unittest.main()
