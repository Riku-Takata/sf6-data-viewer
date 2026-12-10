"""Step 2 テスト: Layer B 設置弾・インストール SA マクロノード抽出・合成と統合E2E。"""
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

from sf6_engine.combo_constraints import resolve_opponent_profile  # noqa: E402
from sf6_engine.combo_service import build_jp_label_map  # noqa: E402
from sf6_engine.damage_engine import build_master_index, sa_cost_of  # noqa: E402
from sf6_engine.lethal_service import check_lethal  # noqa: E402
from sf6_engine.macro_nodes import extract_macro_nodes, synthesize_macro_routes  # noqa: E402
from sf6_engine.punish_planner import plan_punish_setup  # noqa: E402
from sf6_engine.store import get_store  # noqa: E402


class _DummyProvider:
    model = "dummy-no-llm"

    async def generate_structured(self, *args, **kwargs):
        raise AssertionError("決定論パスが機能していれば LLM は呼ばれないはず")

    async def generate(self, *args, **kwargs):
        raise AssertionError("決定論サマリが機能していれば LLM は呼ばれないはず")


class TestMacroNodeExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()

    def test_install_sa2_cost_fallback_for_jamie_juri_and_blanka_followup(self) -> None:
        _, jamie_p = build_master_index(self.store.get_master("jamie"))
        _, juri_p = build_master_index(self.store.get_master("juri"))
        _, blanka_p = build_master_index(self.store.get_master("blanka"))

        self.assertEqual(sa_cost_of(jamie_p["214214P"]), 2)
        self.assertEqual(sa_cost_of(juri_p["214214P"]), 2)
        self.assertEqual(sa_cost_of(blanka_p["Direction + P (during SA2)"]), 0)

    def test_auto_mined_macros_across_roster_and_no_terminating_sa_artifacts(self) -> None:
        total = 0
        by_char: dict[str, list] = {}
        for ch in self.store.list_characters():
            ms = ch["miner_slug"]
            m = self.store.get_master(ms)
            b = self.store.get_combos_bundle(ms)
            if not m or not b:
                continue
            nodes = extract_macro_nodes(ms, m, b, build_master_index(m))
            if nodes:
                by_char[ms] = nodes
                total += len(nodes)

        self.assertGreaterEqual(total, 40)
        for expected_char in ("ed", "akuma", "blanka", "jamie", "ryu", "chunli"):
            self.assertIn(expected_char, by_char)

        # Terminating SA3 artifacts must NEVER be extracted as macros
        ryu_supers = {n.super_move for n in by_char.get("ryu", [])}
        self.assertNotIn("236236K", ryu_supers)
        self.assertNotIn("mbison", by_char)
        self.assertNotIn("ken", by_char)

        # Ed dream combo ed-0029 must be extracted with 214PP launcher entry
        ed_0029 = next((n for n in by_char["ed"] if n.source_combo_id == "ed-0029"), None)
        self.assertIsNotNone(ed_0029)
        self.assertEqual(ed_0029.entry_move, "214PP")
        self.assertEqual(ed_0029.macro_drive_cost, 2.0)
        self.assertEqual(ed_0029.macro_super_cost, 2)
        self.assertEqual(ed_0029.position, "midscreen")


class TestMacroNodeSynthesis(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store = get_store()
        cls.scaling = cls.store.get_scaling_system()

    def _run_synth(self, char: str, **kwargs):
        ci = self.store.resolve_character(char)
        m = self.store.get_master(char)
        b = self.store.get_combos_bundle(char)
        l = self.store.get_links_bundle(char)
        idx = build_master_index(m)
        jp = build_jp_label_map(self.store, ci["capcom_slug"])
        existing = {tuple(c.get("moves") or []) for c in (b.get("combos") or [])}
        return synthesize_macro_routes(
            miner_slug=char,
            master_json=m,
            combos_bundle=b,
            links_bundle=l,
            scaling_system=self.scaling,
            master_index=idx,
            jp_map=jp,
            existing_move_seqs=existing,
            **kwargs,
        )

    def test_ed_2mp_synthesizes_dream_macro_without_mid_di_or_raw_dr(self) -> None:
        routes = self._run_synth(
            "ed",
            drive_bars=6.0,
            super_bars=2,
            position="midscreen",
            hit_state="normal",
            starter="2MP",
        )
        self.assertTrue(routes)
        top = routes[0]
        self.assertEqual(top["macro_source_combo_id"], "ed-0029")
        self.assertEqual(top["damage"], 4064)
        self.assertEqual(top["drive_cost"], 5.0)
        self.assertEqual(top["super_cost"], 2)
        self.assertIn("SA2サイコキャノン連係", top["route"])
        for r in routes:
            # No mid-prefix DI
            self.assertNotIn("HPHK", r["prefix_moves"][1:])
            # No raw_drive_rush out of grounded prefix moves
            prefix_links = r["link_types"][: max(0, len(r["prefix_moves"]) - 1)]
            self.assertNotIn("raw_drive_rush", prefix_links)

    def test_akuma_corner_wall_bounce_macro_excluded_in_midscreen(self) -> None:
        corner_routes = self._run_synth(
            "akuma",
            drive_bars=6.0,
            super_bars=2,
            position="corner",
            hit_state="normal",
            starter="2MK",
        )
        self.assertTrue(corner_routes)
        self.assertTrue(any(r["macro_kind"] == "wall_bounce_sa2" for r in corner_routes))

        mid_routes = self._run_synth(
            "akuma",
            drive_bars=6.0,
            super_bars=2,
            position="midscreen",
            hit_state="normal",
            starter="2MK",
        )
        self.assertEqual(mid_routes, [])

    def test_opponent_body_size_filtering_on_macros(self) -> None:
        gief = resolve_opponent_profile(self.store, opponent_character="zangief")
        cammy = resolve_opponent_profile(self.store, opponent_character="cammy")

        r_gief = self._run_synth(
            "ed",
            drive_bars=6.0,
            super_bars=2,
            position="midscreen",
            hit_state="normal",
            starter="2MP",
            opp_profile=gief,
        )
        r_cammy = self._run_synth(
            "ed",
            drive_bars=6.0,
            super_bars=2,
            position="midscreen",
            hit_state="normal",
            starter="2MP",
            opp_profile=cammy,
        )
        # ed-0031 (big bodies) is allowed vs Zangief, excluded vs Cammy
        self.assertTrue(any(r["macro_source_combo_id"] == "ed-0031" for r in r_gief))
        self.assertFalse(any(r["macro_source_combo_id"] == "ed-0031" for r in r_cammy))


class TestStep2IntegrationAndBotE2E(unittest.TestCase):
    def test_check_lethal_uses_ed_dream_macro_and_avoids_fake_grounded_sa2_splice(self) -> None:
        res = check_lethal(
            "ed",
            target_hp=4000,
            starter="2MP",
            position="midscreen",
            drive_bars=6.0,
            super_bars=2,
        )
        self.assertEqual(res["verdict"], "LETHAL_RECOMBINED")
        self.assertTrue(res["tier2_recombined"])
        top = res["tier2_recombined"][0]
        self.assertEqual(top.get("macro_source_combo_id"), "ed-0029")
        self.assertEqual(top["damage"], 4064)
        self.assertIn("[SAマクロ合成]", res["summary"])
        self.assertIn("マクロ出典:ed-0029", res["summary"])
        # Ensure raw DFS did NOT splice grounded 5HP -> 214214P -> 214HP without 214PP
        for r in res["tier2_recombined"]:
            mvs = r["moves"]
            for i in range(len(mvs) - 2):
                self.assertFalse(
                    mvs[i] == "5HP" and mvs[i + 1] == "214214P" and mvs[i + 2] == "214HP",
                    f"Must not splice grounded 5HP > 214214P > airborne-only 214HP: {mvs}",
                )

    def test_check_lethal_d3_no_bo_falls_back_to_grounded_sa2_macro(self) -> None:
        res = check_lethal(
            "ed",
            target_hp=3000,
            starter="2MP",
            position="midscreen",
            drive_bars=3.0,
            super_bars=2,
            allow_burnout=False,
        )
        self.assertEqual(res["verdict"], "LETHAL_RECOMBINED")
        top = res["tier2_recombined"][0]
        self.assertLessEqual(top["drive_cost"], 3.0)
        self.assertFalse(top["requires_burnout"])
        self.assertIsNotNone(top.get("macro_source_combo_id"))

    def test_punish_planner_unlocks_macro_on_jump_in_and_corner_reposition(self) -> None:
        res_ryu = plan_punish_setup(
            "ryu",
            punish_window_f=36,
            current_position="midscreen",
            drive_bars=6.0,
            super_bars=2,
        )
        corner_plan = next(p for p in res_ryu["plans"] if p["action_id"] == "reposition_to_corner")
        self.assertGreater(corner_plan["damage_delta_vs_immediate"], 1000)

        res_ed = plan_punish_setup(
            "ed",
            punish_window_f=42,
            current_position="back_to_corner",
            drive_bars=6.0,
            super_bars=2,
        )
        jump_plan = next(p for p in res_ed["plans"] if p["action_id"] == "jump_in")
        self.assertIsNotNone(jump_plan["best_route"])
        self.assertEqual(jump_plan["best_route"]["source"], "tier2_macro")
        self.assertEqual(jump_plan["best_route"]["damage"], 5170)

    def test_discord_bot_e2e_ed_2mp_dream_macro_zero_llm(self) -> None:
        saved_secret = os.environ.get("SF6_KNOWLEDGE_SUBJECT_SECRET")
        try:
            import discord_bot.bot as bot_mod

            old_provider = bot_mod._provider
            bot_mod._provider = _DummyProvider()
            try:
                ans = asyncio.run(
                    bot_mod.handle_question(
                        "エドで2MP始動 中央 体力4000 D6 SA2 リーサル"
                    )
                )
                self.assertIn("SAマクロ合成", ans)
                self.assertIn("4064", ans)
                self.assertIn("ed-0029", ans)
            finally:
                bot_mod._provider = old_provider
        finally:
            if saved_secret is None:
                os.environ.pop("SF6_KNOWLEDGE_SUBJECT_SECRET", None)
            else:
                os.environ["SF6_KNOWLEDGE_SUBJECT_SECRET"] = saved_secret


if __name__ == "__main__":
    unittest.main()
