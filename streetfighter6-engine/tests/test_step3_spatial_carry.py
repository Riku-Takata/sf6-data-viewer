"""Step 3 テスト: Layer D 空間・運び距離モデルとコンボ検索・確反計画・Discord Bot E2E。"""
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

from sf6_engine.combo_intent import deterministic_combo_search_intent  # noqa: E402
from sf6_engine.combo_service import search_combos  # noqa: E402
from sf6_engine.damage_engine import build_master_index  # noqa: E402
from sf6_engine.punish_planner import plan_punish_setup  # noqa: E402
from sf6_engine.spatial_carry import estimate_combo_carry, project_end_position  # noqa: E402
from sf6_engine.store import get_store  # noqa: E402


class _DummyProvider:
    model = "dummy-no-llm"

    async def generate_structured(self, *args, **kwargs):
        raise AssertionError("決定論パスが機能していれば LLM は呼ばれないはず")

    async def generate(self, *args, **kwargs):
        raise AssertionError("決定論サマリが機能していれば LLM は呼ばれないはず")


class TestSpatialCarryModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()

    def test_project_end_position_transitions(self) -> None:
        self.assertEqual(project_end_position("midscreen", 7.0, False), "corner")
        self.assertEqual(project_end_position("midscreen", 4.5, False), "near_corner")
        self.assertEqual(project_end_position("midscreen", 1.5, False), "midscreen")
        # Side switch from back_to_corner escapes directly into opponent corner/near_corner
        self.assertIn(project_end_position("back_to_corner", 2.0, True), ("corner", "near_corner"))
        self.assertEqual(project_end_position("corner", 1.0, True), "back_to_corner")

    def test_structured_db_fields_take_priority_over_heuristics(self) -> None:
        master = self.store.get_master("ed")
        idx = build_master_index(master)
        fake_combo = {
            "combo_id": "ed-future-001",
            "moves": ["5HP", "214HP"],
            "carry_units": 8.2,
            "carry_rating": "high",
            "post_combo_position": "corner",
            "side_switch": False,
        }
        res = estimate_combo_carry(
            ["5HP", "214HP"],
            ["cancel"],
            master_json=master,
            master_index=idx,
            combo_record=fake_combo,
            start_position="midscreen",
        )
        self.assertEqual(res.source, "structured_db")
        self.assertEqual(res.estimated_carry_units, 8.2)
        self.assertTrue(res.reaches_corner)
        self.assertEqual(res.projected_end_position, "corner")

    def test_negative_no_wall_carry_note_caps_estimate(self) -> None:
        master = self.store.get_master("ed")
        bundle = self.store.get_combos_bundle("ed")
        idx = build_master_index(master)
        ed_0026 = next(c for c in bundle["combos"] if c["combo_id"] == "ed-0026")
        ed_0028 = next(c for c in bundle["combos"] if c["combo_id"] == "ed-0028")

        c26 = estimate_combo_carry(
            ed_0026["moves"],
            [l.get("link_type", "link") for l in (ed_0026.get("links") or [])],
            master_json=master,
            master_index=idx,
            combo_record=ed_0026,
            start_position="midscreen",
        )
        c28 = estimate_combo_carry(
            ed_0028["moves"],
            [l.get("link_type", "link") for l in (ed_0028.get("links") or [])],
            master_json=master,
            master_index=idx,
            combo_record=ed_0028,
            start_position="midscreen",
        )
        # ed-0026 notes explicitly say "no wall carry" -> capped low (<=2.0)
        self.assertEqual(c26.source, "notes_and_model")
        self.assertLessEqual(c26.estimated_carry_units, 2.0)
        self.assertEqual(c26.carry_tier, "low")
        # ed-0028 notes say "Decent wall carry" -> higher than ed-0026
        self.assertGreater(c28.estimated_carry_units, c26.estimated_carry_units)

    def test_search_combos_carry_and_side_switch_purposes(self) -> None:
        res_carry = search_combos("ryu", position="midscreen", purpose="carry", top_k=3)
        self.assertTrue(res_carry["found"])
        self.assertTrue(all("carry" in c for c in res_carry["combos"]))
        self.assertIn("運び", res_carry["summary"])
        self.assertIn("推定", res_carry["summary"])
        # Top carry combo should have high carry
        self.assertGreaterEqual(res_carry["combos"][0]["carry"]["estimated_carry_units"], 5.5)

        res_ss = search_combos("ken", position="back_to_corner", purpose="side_switch", top_k=3)
        self.assertTrue(res_ss["found"])
        self.assertTrue(any(c["side_switch"] for c in res_ss["combos"]))

    def test_punish_planner_attaches_carry_metadata(self) -> None:
        res = plan_punish_setup("ryu", punish_window_f=36, current_position="midscreen", drive_bars=6.0, super_bars=2)
        imm = next(p for p in res["plans"] if p["action_id"] == "immediate")
        self.assertIn("carry", imm["best_route"])
        self.assertIn("estimated_carry_units", imm["best_route"]["carry"])
        self.assertIn("運び", res["summary"])

    def test_intent_and_bot_e2e_carry_query_zero_llm(self) -> None:
        it_carry = deterministic_combo_search_intent("リュウの中央運びコンボを教えて D6 SA3")
        self.assertIsNotNone(it_carry)
        self.assertEqual(it_carry["purpose"], "carry")

        it_ss = deterministic_combo_search_intent("ケンの端背負い位置入れ替えコンボは？")
        self.assertIsNotNone(it_ss)
        self.assertEqual(it_ss["purpose"], "side_switch")

        saved_secret = os.environ.get("SF6_KNOWLEDGE_SUBJECT_SECRET")
        try:
            import discord_bot.bot as bot_mod

            old_provider = bot_mod._provider
            bot_mod._provider = _DummyProvider()
            try:
                ans = asyncio.run(bot_mod.handle_question("リュウの中央運びコンボを教えて D6 SA3"))
                self.assertIn("コンボ検索", ans)
                self.assertIn("運び推定", ans)
            finally:
                bot_mod._provider = old_provider
        finally:
            if saved_secret is None:
                os.environ.pop("SF6_KNOWLEDGE_SUBJECT_SECRET", None)
            else:
                os.environ["SF6_KNOWLEDGE_SUBJECT_SECRET"] = saved_secret


if __name__ == "__main__":
    unittest.main()
