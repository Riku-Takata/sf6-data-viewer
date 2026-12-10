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


    def test_akuma_excludes_sirn_boss_moves_and_demotes_missing_followup(self) -> None:
        from sf6_engine.combo_validator import build_followup_index, validate_combo_record
        from sf6_engine.macro_nodes import extract_macro_nodes

        res = search_combos("akuma", position="corner", drive_bars=6.0, super_bars=3, purpose="max_damage")
        self.assertTrue(res["found"])
        for c in res["combos"]:
            self.assertNotIn("22PPP", c["moves"])
            self.assertNotIn("214214K", c["moves"])
            self.assertNotIn("j.214PP", c["moves"])
        # Broken Akuma-0142 (214PP -> 4HK missing 214PP~6P) must be demoted below verified Akuma-0028
        self.assertEqual(res["combos"][0]["combo_id"], "Akuma-0028")
        self.assertEqual(res["combos"][0]["validation_status"], "verified")

        # PC corner max: valid Akuma-0089 (6590, D6, with 214PP > 214PP~6P) must beat broken Akuma-0044
        res_pc = search_combos(
            "akuma",
            position="corner",
            hit_state="punish_counter",
            drive_bars=6.0,
            super_bars=3,
            purpose="max_damage",
        )
        self.assertEqual(res_pc["combos"][0]["combo_id"], "Akuma-0089")
        self.assertEqual(res_pc["combos"][0]["damage"], 6590)
        self.assertEqual(res_pc["combos"][0]["drive_cost"], 6.0)
        self.assertIn("214PP~6P", res_pc["combos"][0]["moves"])

        # Direct validator checks for C-01 / C-03 / Muse structured metadata
        m = self.store.get_master("akuma")
        b = self.store.get_combos_bundle("akuma")
        idx = build_master_index(m)
        fmap = build_followup_index(idx[1])

        c44 = next(x for x in b["combos"] if x["combo_id"] == "Akuma-0044")
        vr44 = validate_combo_record(c44, "akuma", idx, followup_index=fmap)
        self.assertEqual(vr44.status, "needs_review")
        self.assertTrue(any("214PP~6P" in w for w in vr44.warnings))

        c88 = next(x for x in b["combos"] if x["combo_id"] == "Akuma-0088")
        vr88 = validate_combo_record(c88, "akuma", idx, followup_index=fmap)
        self.assertEqual(vr88.status, "verified")

        # Future Muse structured fields (difficulty / execution_tags / explicit needs_review)
        muse_rec = {
            "combo_id": "akuma-muse-001",
            "moves": ["5HP", "214PP", "214PP~6P"],
            "links": [{"link_type": "cancel"}, {"link_type": "follow_up"}],
            "validation_status": "verified",
            "source_trust": "verified_training",
            "difficulty": "hard",
            "execution_tags": ["delay", "sweet_spot"],
            "execution_notes": "遅らせ必須",
        }
        vrm = validate_combo_record(muse_rec, "akuma", idx, followup_index=fmap)
        self.assertEqual(vrm.status, "verified")
        self.assertEqual(vrm.source_trust, "verified_training")
        self.assertEqual(vrm.difficulty, "hard")
        self.assertEqual(vrm.execution_tags, ("delay", "sweet_spot"))
        self.assertEqual(vrm.execution_note, "遅らせ必須")
        self.assertIn("難度:高難度", vrm.difficulty_badge())

        macros = extract_macro_nodes("akuma", m, b, idx)
        self.assertTrue(macros)
        for mac in macros:
            self.assertEqual(mac.super_move, "214214P")

    def test_ken_free_quick_dash_od_followup_cost_and_slash_flattening_gate(self) -> None:
        from sf6_engine.combo_validator import validate_combo_record

        m = self.store.get_master("ken")
        b = self.store.get_combos_bundle("ken")
        idx = build_master_index(m)
        _, kp = idx

        # Ken KK (Quick Dash) and OD follow-ups (~6HK / ~623P) must be D0.0; 236KK must be D2.0
        self.assertEqual(drive_cost_of(kp["KK"]), 0.0)
        self.assertEqual(drive_cost_of(kp["KK~623P"]), 0.0)
        self.assertEqual(drive_cost_of(kp["236KK~6HK"]), 0.0)
        self.assertEqual(drive_cost_of(kp["236KK"]), 2.0)

        # ken-0166 (broken '/' flattening 5HP > 2HP > KK > 5HK > 236236P) must be flagged needs_review
        c166 = next(x for x in b["combos"] if x["combo_id"] == "ken-0166")
        vr166 = validate_combo_record(c166, "ken", idx)
        self.assertEqual(vr166.status, "needs_review")

        # ken-0107 (D5, 6080 normal / 6240 PC) must now surface as #1 verified Ken corner combo
        res = search_combos("ken", position="corner", drive_bars=6.0, super_bars=3, purpose="max_damage")
        self.assertEqual(res["combos"][0]["combo_id"], "ken-0107")
        self.assertEqual(res["combos"][0]["damage"], 6080)
        self.assertEqual(res["combos"][0]["drive_cost"], 5.0)


if __name__ == "__main__":
    unittest.main()
