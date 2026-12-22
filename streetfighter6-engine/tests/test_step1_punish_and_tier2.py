"""Step 1 テスト: Layer C (多段ジャグル・SA終了・位置別リンク・CH/PC制限) + Layer A (確定反撃セットアップ計画)。"""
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

from sf6_engine.combo_intent import deterministic_punish_plan_intent  # noqa: E402
from sf6_engine.damage_engine import build_master_index, parse_hit_list  # noqa: E402
from sf6_engine.juggle_model import (  # noqa: E402
    MoveJuggleProfile,
    build_link_position_map,
    is_projectile_or_install_super,
    is_super_terminating,
    link_allowed_for_position,
    parse_juggle_field,
    step_juggle_state,
)
from sf6_engine.lethal_service import _tier2_search  # noqa: E402
from sf6_engine.punish_planner import (  # noqa: E402
    MovementProfile,
    parse_jump_speed,
    plan_punish_setup,
)
from sf6_engine.store import get_store  # noqa: E402


class _DummyProvider:
    model = "dummy-no-llm"

    async def generate_structured(self, *args, **kwargs):
        raise AssertionError("決定論パスが機能していれば LLM は呼ばれないはず")

    async def generate(self, *args, **kwargs):
        raise AssertionError("決定論サマリが機能していれば LLM は呼ばれないはず")


class TestLayerCJuggleAndTier2(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()

    def test_parse_juggle_field_real_formats(self) -> None:
        self.assertEqual(parse_juggle_field("0x6,1"), ([0, 0, 0, 0, 0, 0, 1], [0, 0, 0, 0, 0, 0, 1]))
        self.assertEqual(parse_juggle_field("1 ground / 1x9 air"), ([1], [1] * 9))
        self.assertEqual(parse_juggle_field("12x9"), ([12] * 9, [12] * 9))
        self.assertEqual(parse_juggle_field("-1 ground / 1 air"), ([-1], [1]))
        self.assertEqual(parse_juggle_field("0 (1 air)"), ([0], [1]))
        self.assertEqual(parse_juggle_field(None), ([0], [0]))
        self.assertEqual(parse_juggle_field("-"), ([0], [0]))

    def test_ed_dream_combo_juggle_trace_and_limit_rejection(self) -> None:
        master = self.store.get_master("ed")
        _, primary = build_master_index(master)
        dream = ["5HP", "214PP", "214214P", "214HP", "623HP", "623HP", "623HP"]
        air, jc = False, 0
        for mv in dream:
            row = primary[mv]
            hv = row.get("hit_values")
            hits = (
                hv
                if (hv is not None and row.get("hit_values_for_damage") == row.get("damage"))
                else parse_hit_list(row.get("damage"))
            )
            hc = max(1, len(hits)) if hits else 1
            nxt = step_juggle_state(air, jc, MoveJuggleProfile.from_master_row(row), hc)
            self.assertIsNotNone(nxt, f"Dream combo step {mv} should be valid")
            air, jc = nxt
        self.assertTrue(air)
        self.assertEqual(jc, 15)

        # Juggle count 16 exceeds 623HP limit=15 -> rejected
        row_dp = primary["623HP"]
        self.assertIsNone(step_juggle_state(True, 16, MoveJuggleProfile.from_master_row(row_dp), 1))

    def test_super_termination_and_continuable_guards(self) -> None:
        _, ryu_p = build_master_index(self.store.get_master("ryu"))
        _, ed_p = build_master_index(self.store.get_master("ed"))
        _, jamie_p = build_master_index(self.store.get_master("jamie"))
        _, gief_p = build_master_index(self.store.get_master("zangief"))

        self.assertTrue(is_super_terminating("ryu", "236236K", ryu_p["236236K"]))
        self.assertTrue(is_super_terminating("zangief", "720+P", gief_p["720+P"]))
        self.assertFalse(is_super_terminating("ed", "214214P", ed_p["214214P"]))
        self.assertTrue(is_projectile_or_install_super("ed", "214214P", ed_p["214214P"]))
        self.assertFalse(is_super_terminating("jamie", "236236P", jamie_p["236236P"]))
        ca_row = dict(jamie_p["236236P"], variant_label="critical_art")
        self.assertTrue(is_super_terminating("jamie", "236236P", ca_row))

    def test_tier2_ryu_blocks_sa3_followup_and_filters_corner_links(self) -> None:
        master = self.store.get_master("ryu")
        links = self.store.get_links_bundle("ryu")
        combos = self.store.get_combos_bundle("ryu")
        scaling = self.store.get_scaling_system()
        idx = build_master_index(master)

        lpm = build_link_position_map(combos)
        corner_edge = {"from": "236HK", "to": "623HP", "link_type": "link", "confidence": "verified"}
        if ("236HK", "623HP", "link") in lpm:
            self.assertFalse(link_allowed_for_position(corner_edge, "midscreen", lpm))
            self.assertTrue(link_allowed_for_position(corner_edge, "corner", lpm))

        best_mid, cands_mid, _ = _tier2_search(
            links, combos, master, scaling, idx, {},
            miner_slug="ryu", target_hp=3500, starter="2MK", hit_state="normal",
            drive_bars=6.0, super_bars=3, position="midscreen", prefer_ca=False,
            allow_burnout=True, after_perfect_parry=False, include_candidates=False,
            max_depth=8, time_budget_ms=500,
        )
        self.assertGreater(best_mid["damage"], 0)
        for c in cands_mid:
            moves = c["moves"]
            if "236236K" in moves:
                self.assertEqual(moves[-1], "236236K", f"No move may follow SA3: {moves}")

    def test_tier2_blocks_mid_combo_punish_counter_only_links(self) -> None:
        master = self.store.get_master("ryu")
        links = self.store.get_links_bundle("ryu")
        combos = self.store.get_combos_bundle("ryu")
        scaling = self.store.get_scaling_system()
        idx = build_master_index(master)

        best, _, _ = _tier2_search(
            links, combos, master, scaling, idx, {},
            miner_slug="ryu", target_hp=4500, starter="2LP", hit_state="punish_counter",
            drive_bars=0.0, super_bars=3, position="midscreen", prefer_ca=False,
            allow_burnout=False, after_perfect_parry=False, include_candidates=False,
            max_depth=7, time_budget_ms=300,
        )
        moves = best.get("moves") or []
        # 5MP -> 5HP is punish_counter-only, so with D0 it must NOT appear mid-combo after 2LP > 5MP
        for i in range(1, len(moves) - 1):
            self.assertFalse(
                moves[i] == "5MP" and moves[i + 1] == "5HP",
                f"PC-only link 5MP->5HP must not appear mid-combo without DR: {moves}",
            )


    def test_tier2_checks_ground_link_against_current_hit_advantage(self) -> None:
        master = self.store.get_master("sagat")
        index = build_master_index(master)
        links = {"links": [
            {"from": source, "to": target, "link_type": "link", "confidence": "verified"}
            for source, target in [("6HK", "5MP"), ("5MP", "5MP"), ("5MP", "4HP"), ("5MP", "5HK")]
        ]}

        def search(starter: str):
            return _tier2_search(
                links, None, master, self.store.get_scaling_system(), index, {},
                miner_slug="sagat", target_hp=1, starter=starter,
                hit_state="punish_counter", drive_bars=0, super_bars=0,
                position="corner", prefer_ca=False, allow_burnout=False,
                after_perfect_parry=False, include_candidates=False, max_depth=4,
                time_budget_ms=300,
            )

        best, candidates, _ = search("6HK")
        self.assertEqual(best["moves"], ["6HK", "5MP", "5MP"])
        self.assertFalse(any("4HP" in candidate["moves"] for candidate in candidates))
        self.assertFalse(any("5HK" in candidate["moves"] for candidate in candidates))
        _, candidates, _ = search("5MP")
        self.assertIn(["5MP", "4HP"], [candidate["moves"] for candidate in candidates])


    def test_tier2_uses_recorded_stage_startup_and_does_not_borrow_other_prefixes(self) -> None:
        master = self.store.get_master("sagat")
        index = build_master_index(master)
        links = {"links": [
            {"from": starter, "to": "5HK", "link_type": "link", "confidence": "verified"}
            for starter in ("5MP", "6HK")
        ]}

        def search(starter: str, recorded_starter: str, stage: int):
            record = {
                "combo_id": "stage-fixture", "validation_status": "verified",
                "starter_condition": "punish_counter", "moves": [recorded_starter, "5HK"],
                "links": [{"link_type": "link"}],
                "move_overrides": {"1": {"hits_connected": [stage]}},
            }
            best, _, _ = _tier2_search(
                links, {"combos": [record]}, master, self.store.get_scaling_system(), index, {},
                miner_slug="sagat", target_hp=1, starter=starter, hit_state="punish_counter",
                drive_bars=0, super_bars=0, position="corner", prefer_ca=False,
                allow_burnout=False, after_perfect_parry=False, include_candidates=False,
                max_depth=2, time_budget_ms=300, require_hit_evidence=True,
            )
            return best

        first = search("5MP", "5MP", 1)
        self.assertEqual(first["hit_evidence"][0]["hits_connected"], [1])
        self.assertIsNone(search("5MP", "5MP", 2)["moves"])  # +10F does not reach stage 2 at 12F.
        self.assertIsNone(search("5MP", "6HK", 1)["moves"])
        second = search("6HK", "6HK", 2)
        self.assertEqual(second["hit_evidence"][0]["hits_connected"], [2])


class TestLayerAPunishPlanner(unittest.TestCase):
    def test_parse_jump_speed_variants(self) -> None:
        self.assertEqual(parse_jump_speed("4+38+3"), (4, 38, 3))
        self.assertEqual(parse_jump_speed("4+38+3(6+40+3)"), (4, 38, 3))
        self.assertEqual(parse_jump_speed("4+68+3"), (4, 68, 3))
        self.assertEqual(parse_jump_speed("5+38+3"), (5, 38, 3))

    def test_ed_36f_window_universal_vs_big_body_and_jump_infeasible(self) -> None:
        res_gen = plan_punish_setup(
            "ed",
            punish_window_f=36,
            current_position="midscreen",
            drive_bars=6.0,
            super_bars=2,
        )
        self.assertTrue(res_gen["found"])
        self.assertTrue(res_gen["frame_punishable"])
        self.assertEqual(res_gen["punish_window_f"], 36)
        rec_gen = res_gen["recommended_plan"]["best_route"]
        # Generic opponent prefers universal dream combo (ed-0029, 5230) over big-body-only (ed-0031, 5260)
        self.assertEqual(rec_gen["combo_id"], "ed-0029")
        self.assertEqual(rec_gen["damage"], 5230)

        # Jump-in (~38F) must be infeasible on +36F
        inf_ids = {x["action_id"] for x in res_gen["infeasible_setups"]}
        self.assertIn("jump_in", inf_ids)

        # With Zangief (big_body), ed-0031 (5260) is unlocked cleanly
        res_gief = plan_punish_setup(
            "ed",
            punish_window_f=36,
            current_position="midscreen",
            drive_bars=6.0,
            super_bars=2,
            opponent_character="zangief",
        )
        rec_gief = res_gief["recommended_plan"]["best_route"]
        self.assertEqual(rec_gief["combo_id"], "ed-0031")
        self.assertEqual(rec_gief["damage"], 5260)

    def test_ed_42f_window_unlocks_jump_in_and_dhalsim_does_not(self) -> None:
        res_ed = plan_punish_setup(
            "ed",
            punish_window_f=42,
            current_position="back_to_corner",
            drive_bars=6.0,
            super_bars=3,
        )
        plan_ids_ed = {p["action_id"] for p in res_ed["plans"]}
        self.assertIn("jump_in", plan_ids_ed)
        self.assertIn("side_switch_jump", plan_ids_ed)
        jump_plan = next(p for p in res_ed["plans"] if p["action_id"] == "jump_in")
        self.assertIsNotNone(jump_plan["best_route"])
        self.assertTrue(jump_plan["best_route"]["starter"].startswith("j."))

        # Dhalsim has floaty jumpSpd 4+68+3 -> jump_in_connect_f=68, infeasible on +42F
        res_sim = plan_punish_setup(
            "dhalsim",
            punish_window_f=42,
            current_position="midscreen",
            drive_bars=6.0,
            super_bars=3,
        )
        self.assertGreater(res_sim["movement_profile"]["jump_in_connect_f"], 60)
        self.assertIn("jump_in", {x["action_id"] for x in res_sim["infeasible_setups"]})

    def test_move_resolved_punish_plan_ryu_vs_sagat_2hk(self) -> None:
        res = plan_punish_setup(
            "ryu",
            blocked_character="sagat",
            blocked_move="2HK",
            current_position="midscreen",
            drive_bars=6.0,
            super_bars=3,
            target_hp=4500,
        )
        self.assertTrue(res["found"])
        self.assertTrue(res["frame_punishable"])
        self.assertEqual(res["punish_window_f"], 12)
        self.assertTrue(res["recommended_plan"]["best_route"]["lethal"])
        self.assertIn("リーサル圏内", res["summary"])
        inf_ids = {x["action_id"] for x in res["infeasible_setups"]}
        self.assertIn("fwd_dash", inf_ids)
        self.assertIn("raw_drive_rush", inf_ids)

    def test_unpunishable_window_reports_honestly(self) -> None:
        res = plan_punish_setup("ryu", punish_window_f=2)
        self.assertTrue(res["found"])
        self.assertFalse(res["frame_punishable"])
        self.assertIn("最速4F技に届かない", res["summary"])


class TestPunishPlanIntentAndBotE2E(unittest.TestCase):
    def test_deterministic_punish_plan_intent_extraction_and_non_collision(self) -> None:
        i1 = deterministic_punish_plan_intent("エドでOD昇龍（-36F）ガードした時の最大確反プランは？ D6 SA2")
        self.assertIsNotNone(i1)
        self.assertEqual(i1["intent_type"], "punish_plan")
        self.assertEqual(i1["chara"], "Ed")
        self.assertEqual(i1["punish_window_f"], 36)
        self.assertEqual(i1["drive_bars"], 6.0)
        self.assertEqual(i1["super_bars"], 2)

        i2 = deterministic_punish_plan_intent("サガットの2HKをガードした時、リュウで最大コンボは？ D6 SA3")
        self.assertIsNotNone(i2)
        self.assertEqual(i2["intent_type"], "punish_plan")
        self.assertEqual(i2["chara"], "Ryu")
        self.assertEqual(i2["blocked_chara"], "Sagat")
        self.assertEqual(i2["blocked_move"], "2HK")

        i3 = deterministic_punish_plan_intent("エドで-36Fガード、残り体力5000でリーサル取れる最大確反プランは？ D6 SA2")
        self.assertIsNotNone(i3)
        self.assertEqual(i3["intent_type"], "punish_plan")
        self.assertEqual(i3["target_hp"], 5000)
        self.assertEqual(i3["punish_window_f"], 36)

        # Must NOT collide with simple single-move punish_check queries
        self.assertIsNone(deterministic_punish_plan_intent("サガットの2HKガードして反撃できる?"))
        self.assertIsNone(deterministic_punish_plan_intent("ガイルのソニックブームガードして反撃できる?"))
        # Must NOT fabricate window when neither -XXF nor opponent+move is specified
        self.assertIsNone(deterministic_punish_plan_intent("エドで無敵技ガードした時の最大確反プランは？"))

    def test_discord_bot_e2e_zero_llm(self) -> None:
        saved_secret = os.environ.get("SF6_KNOWLEDGE_SUBJECT_SECRET")
        try:
            import discord_bot.bot as bot_mod

            old_provider = bot_mod._provider
            bot_mod._provider = _DummyProvider()
            try:
                ans1 = asyncio.run(
                    bot_mod.handle_question(
                        "エドでOD昇龍（-36F）ガードした時の最大確反プランは？ D6 SA2"
                    )
                )
                self.assertIn("確反セットアップ計画", ans1)
                self.assertIn("エド", ans1)
                self.assertIn("5230", ans1)
                self.assertIn("間に合わない", ans1)

                ans2 = asyncio.run(
                    bot_mod.handle_question(
                        "サガットの2HKをガードした時、リュウで最大コンボは？ D6 SA3"
                    )
                )
                self.assertIn("確反セットアップ計画", ans2)
                self.assertIn("リュウ", ans2)
                self.assertIn("+12F", ans2)
            finally:
                bot_mod._provider = old_provider
        finally:
            if saved_secret is None:
                os.environ.pop("SF6_KNOWLEDGE_SUBJECT_SECRET", None)
            else:
                os.environ["SF6_KNOWLEDGE_SUBJECT_SECRET"] = saved_secret


if __name__ == "__main__":
    unittest.main()
