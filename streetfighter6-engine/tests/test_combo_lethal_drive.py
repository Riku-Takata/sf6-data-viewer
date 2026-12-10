"""Google Drive Read-Only ストア・v1.8 ダメージエンジン・コンボ/リーサル統合テスト。"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from discord_bot.mcp_router import map_intent  # noqa: E402
from sf6_engine.combo_intent import (  # noqa: E402
    deterministic_combo_search_intent,
    deterministic_evaluate_combo_intent,
    deterministic_lethal_intent,
)
from sf6_engine.combo_service import evaluate_combo_route, search_combos  # noqa: E402
from sf6_engine.damage_engine import (  # noqa: E402
    build_master_index,
    calculate_combo_damage,
    extract_stored_damage,
)
from sf6_engine.db import ReadOnlyStoreError, get_write_client  # noqa: E402
from sf6_engine.intent_parser import parse_intent  # noqa: E402
from sf6_engine.lethal_service import check_lethal  # noqa: E402
from sf6_engine.store.memory_store import DEFAULT_CACHE_DIR, get_store  # noqa: E402

_HAS_MIRROR = (DEFAULT_CACHE_DIR / "00_master" / "ryu_moves.json").exists() and (
    DEFAULT_CACHE_DIR / "03_db" / "latest" / "ryu_combos.json"
).exists()


class _FailIfCalledProvider:
    """決定論パスで解決されるべきクエリで LLM が呼ばれたら失敗させるダミー。"""

    async def generate_structured(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("LLM should not be invoked for deterministic combo/lethal queries")

    async def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("LLM should not be invoked for deterministic answers")


class DriveStoreAndIntentUnitTest(unittest.TestCase):
    def test_write_client_is_blocked_in_readonly_mode(self) -> None:
        with self.assertRaises(ReadOnlyStoreError):
            get_write_client()

    def test_32_characters_resolve_across_all_slug_conventions(self) -> None:
        store = get_store()
        chars = store.list_characters()
        self.assertGreaterEqual(len(chars), 32)
        for query, expected_capcom, expected_miner in (
            ("豪鬼", "gouki_akuma", "akuma"),
            ("Akuma", "gouki_akuma", "akuma"),
            ("ベガ", "vega_mbison", "mbison"),
            ("mbison", "vega_mbison", "mbison"),
            ("アージュン", "arjun", "arjun"),
            ("ヤスミン", "yasmine", "yasmine"),
        ):
            resolved = store.resolve_character(query)
            self.assertIsNotNone(resolved, query)
            self.assertEqual(resolved["capcom_slug"], expected_capcom)
            self.assertEqual(resolved["miner_slug"], expected_miner)

    def test_deterministic_lethal_intent_extracts_all_parameters(self) -> None:
        q = "リュウの中足始動 パニカン 豪鬼の体力3割 D4本 SA3 CAあり 画面端 BOなしでリーサルある？"
        intent = deterministic_lethal_intent(q)
        self.assertIsNotNone(intent)
        self.assertEqual(intent["intent_type"], "lethal_check")
        self.assertEqual(intent["chara"], "Ryu")
        self.assertEqual(intent["opponent_chara"], "Akuma")
        self.assertEqual(intent["starter"], "中足")
        self.assertEqual(intent["hp_percent"], 30.0)
        self.assertEqual(intent["drive_bars"], 4.0)
        self.assertEqual(intent["super_bars"], 3)
        self.assertTrue(intent["prefer_ca"])
        self.assertEqual(intent["position"], "corner")
        self.assertEqual(intent["hit_state"], "punish_counter")
        self.assertFalse(intent["allow_burnout"])

        calls = map_intent(intent)
        self.assertEqual(calls[0][0], "check_lethal")
        self.assertEqual(calls[0][1]["character"], "ryu")
        self.assertEqual(calls[0][1]["opponent_character"], "gouki_akuma")

    def test_deterministic_evaluate_combo_does_not_collide_with_2move_sequence(self) -> None:
        # 2技の連携質問は evaluate_combo にならない
        self.assertIsNone(
            deterministic_evaluate_combo_intent("リュウの5LP→214LPは割り込める？")
        )
        # 3技以上のダメージ検算は evaluate_combo になる
        intent = deterministic_evaluate_combo_intent(
            "リュウ 2MK > DRC > 5HP > 4HP > 623HP って何ダメージ？"
        )
        self.assertIsNotNone(intent)
        self.assertEqual(intent["intent_type"], "evaluate_combo")
        self.assertEqual(intent["combo_moves"], ["2MK", "DRC", "5HP", "4HP", "623HP"])

    def test_deterministic_combo_search_intent_and_no_frame_collision(self) -> None:
        # フレーム質問は combo_search に吸われない
        self.assertIsNone(
            deterministic_combo_search_intent("ルークの5MPをDRキャンセルすると何F有利？")
        )
        intent = deterministic_combo_search_intent("サガットの2MP始動のノーゲージコンボ教えて")
        self.assertIsNotNone(intent)
        self.assertEqual(intent["intent_type"], "combo_search")
        self.assertEqual(intent["chara"], "Sagat")
        self.assertEqual(intent["starter"], "2MP")
        self.assertEqual(intent["drive_bars"], 0.0)
        self.assertEqual(intent["super_bars"], 0)
        self.assertEqual(intent["purpose"], "no_meter")

    def test_parse_intent_routes_new_32_chars_deterministically(self) -> None:
        provider = _FailIfCalledProvider()
        intent = asyncio.run(parse_intent("アージュンの2MK始動の最大コンボ教えて", provider))
        self.assertEqual(intent["intent_type"], "combo_search")
        self.assertEqual(intent["chara"], "Arjun")
        self.assertEqual(intent["starter"], "2MK")


@unittest.skipUnless(_HAS_MIRROR, "Local Google Drive mirror not populated")
class DriveMirrorComboLethalIntegrationTest(unittest.TestCase):
    def test_v18_damage_engine_matches_all_3634_stored_combos(self) -> None:
        store = get_store()
        sc = store.get_scaling_system()
        checked = 0
        exact = 0
        within_one = 0
        medal_checked = 0
        medal_exact = 0

        for slug in store.all_miner_slugs():
            master = store.get_master(slug)
            cb = store.get_combos_bundle(slug)
            if not master or not cb:
                continue
            midx = build_master_index(master)
            for c in cb.get("combos") or []:
                stored = extract_stored_damage(c)
                if stored is None:
                    continue
                checked += 1
                ltypes = [l.get("link_type", "link") for l in (c.get("links") or [])]
                pp = "after_perfect_parry" in (c.get("preconditions") or [])
                mlv = None
                if c.get("damage_by_medal_level"):
                    mlv = 1
                    for p in (c.get("preconditions") or []):
                        mm = re.search(r"medal_lv(\d)", str(p))
                        if mm:
                            mlv = int(mm.group(1))
                res = calculate_combo_damage(
                    c["moves"],
                    master,
                    sc,
                    ltypes,
                    move_overrides=c.get("move_overrides"),
                    after_perfect_parry=pp,
                    medal_level=mlv,
                    master_index=midx,
                )
                self.assertIsNotNone(res, f"{slug} {c['combo_id']} returned None")
                diff = abs(res["total"] - stored)
                if diff == 0:
                    exact += 1
                if diff <= 1:
                    within_one += 1

                if c.get("damage_by_medal_level"):
                    for lv_str, lv_st in c["damage_by_medal_level"].items():
                        medal_checked += 1
                        r_lv = calculate_combo_damage(
                            c["moves"],
                            master,
                            sc,
                            ltypes,
                            move_overrides=c.get("move_overrides"),
                            after_perfect_parry=pp,
                            medal_level=int(lv_str),
                            master_index=midx,
                        )
                        self.assertIsNotNone(r_lv)
                        if r_lv["total"] == lv_st:
                            medal_exact += 1

        self.assertGreaterEqual(checked, 3600)
        self.assertEqual(within_one, checked)
        self.assertGreaterEqual(exact / checked, 0.999)
        self.assertEqual(medal_exact, medal_checked)

    def test_ryu_di_and_parry_calibration_points(self) -> None:
        r_di = evaluate_combo_route("リュウ", ["HPHK", "6HP", "2MP", "236KK", "6HK", "214LK"])
        self.assertTrue(r_di["found"])
        self.assertEqual(r_di["damage"], 3175)

        r_pp = evaluate_combo_route("リュウ", ["4HP", "214HP", "214MK"], after_perfect_parry=True)
        self.assertTrue(r_pp["found"])
        self.assertEqual(r_pp["damage"], 1150)

    def test_lethal_burnout_distinction(self) -> None:
        r_no_bo = check_lethal(
            "リュウ", target_hp=2230, starter="2MK", drive_bars=3.0, super_bars=0, allow_burnout=True
        )
        self.assertEqual(r_no_bo["verdict"], "LETHAL_RECORDED")
        self.assertTrue(r_no_bo["is_lethal_no_burnout"])

        r_bo = check_lethal(
            "リュウ", target_hp=2230, starter="2MK", drive_bars=1.0, super_bars=0, allow_burnout=True
        )
        self.assertEqual(r_bo["verdict"], "LETHAL_RECORDED_BURNOUT")
        self.assertFalse(r_bo["is_lethal_no_burnout"])

    def test_manon_medal_and_akuma_corner_benchmarks(self) -> None:
        m1 = check_lethal("マノン", target_hp=2400, starter="j.MK", allow_burnout=False)
        m5 = check_lethal("マノン", target_hp=2400, starter="j.MK", medal_level=5, allow_burnout=False)
        self.assertEqual(m1["verdict"], "NO_LETHAL")
        self.assertEqual(m5["verdict"], "LETHAL_RECORDED")

        # 画面端限定ベンチマーク (サガット j.HK 5600: 端 sagat-0098=5748 で成立、中央不成立)
        sg_corner = check_lethal("サガット", target_hp=5600, starter="j.HK", position="corner", allow_burnout=False)
        sg_mid = check_lethal("サガット", target_hp=5600, starter="j.HK", position="midscreen", allow_burnout=False)
        self.assertEqual(sg_corner["verdict"], "LETHAL_RECORDED")
        self.assertEqual(sg_mid["verdict"], "NO_LETHAL")

    def test_search_combos_oki_purpose_returns_kd_info(self) -> None:
        res = search_combos("サガット", starter="2MP", purpose="oki", top_k=3)
        self.assertTrue(res["found"])
        self.assertIsNotNone(res["combos"][0]["oki"])
        self.assertIn("締め後KD+", res["summary"])

    def test_lethal_clarification_option_b_and_multiturn_followup(self) -> None:
        prev_secret = os.environ.get("SF6_KNOWLEDGE_SUBJECT_SECRET")
        try:
            import discord_bot.bot as bot_mod
        finally:
            if prev_secret is None:
                os.environ.pop("SF6_KNOWLEDGE_SUBJECT_SECRET", None)
            else:
                os.environ["SF6_KNOWLEDGE_SUBJECT_SECRET"] = prev_secret

        bot_mod._provider = _FailIfCalledProvider()
        key = (999999, 123456)
        bot_mod._pending_lethal.pop(key, None)

        # Case 1: キャラ・ゲージ・位置すべて不足 ("体力5500くらいでリーサルを探したい")
        ans1 = asyncio.run(
            bot_mod.handle_question("体力5500くらいでリーサルを探したい", pending_key=key)
        )
        self.assertIn("追加条件の確認", ans1)
        self.assertIn("使用キャラ", ans1)
        self.assertIn("ゲージ状況", ans1)
        self.assertIn(key, bot_mod._pending_lethal)

        # 無関係な雑談メッセージは奪わない
        ignored = asyncio.run(bot_mod.handle_lethal_followup(key, "なるほどありがとう！"))
        self.assertIsNone(ignored)

        # キャラだけ補足 → 方式B: フルゲージ時の中央/端目安を1行添えてゲージ再確認
        ans2 = asyncio.run(bot_mod.handle_lethal_followup(key, "リュウ"))
        self.assertIsNotNone(ans2)
        self.assertIn("フルゲージ D6/SA3", ans2)
        self.assertIn("画面中央 最大", ans2)
        self.assertIn("画面端 最大", ans2)
        self.assertIn("ゲージ状況", ans2)

        # ゲージ＋画面端＋相手ザンギを返信 → 即座にリーサル判定へ遷移
        ans3 = asyncio.run(bot_mod.handle_lethal_followup(key, "D6 SA3 画面端 相手ザンギ"))
        self.assertIsNotNone(ans3)
        self.assertIn("【リーサル判定】リュウ", ans3)
        self.assertIn("位置: 画面端", ans3)
        self.assertIn("相手: ザンギエフ・デカキャラ・高身長", ans3)
        self.assertNotIn(key, bot_mod._pending_lethal)

    def test_opponent_body_size_and_stance_filtering(self) -> None:
        from sf6_engine.combo_constraints import (
            evaluate_opponent_compatibility,
            normalize_combo_constraints,
            resolve_opponent_profile,
        )

        store = get_store()
        # Ed の ed-0031 ("Desync combo for big bodies") は標準キャラで除外、ザンギで適合
        ed_combos = store.get_combos_bundle("ed")["combos"]
        ed31 = next(c for c in ed_combos if c["combo_id"] == "ed-0031")
        nc = normalize_combo_constraints(ed31)
        self.assertEqual(nc.body_size, "big_body")

        opp_zangief = resolve_opponent_profile(store, opponent_character="ザンギエフ")
        opp_cammy = resolve_opponent_profile(store, opponent_character="キャミィ")
        self.assertEqual(evaluate_opponent_compatibility(nc, opp_zangief)[0], "compatible")
        self.assertEqual(evaluate_opponent_compatibility(nc, opp_cammy)[0], "incompatible")

        # Akuma-0004 (opponent_must_be_standing): キャミィしゃがみ→除外、ザンギしゃがみ→注意
        ak_combos = store.get_combos_bundle("akuma")["combos"]
        ak4 = next(c for c in ak_combos if c["combo_id"] == "Akuma-0004")
        nc_ak4 = normalize_combo_constraints(ak4)
        self.assertEqual(nc_ak4.stance, "standing")

        opp_cammy_cr = resolve_opponent_profile(store, opponent_character="キャミィ", opponent_stance="crouching")
        opp_zangief_cr = resolve_opponent_profile(store, opponent_character="ザンギエフ", opponent_stance="crouching")
        self.assertEqual(evaluate_opponent_compatibility(nc_ak4, opp_cammy_cr)[0], "incompatible")
        self.assertEqual(evaluate_opponent_compatibility(nc_ak4, opp_zangief_cr)[0], "caution")

        # 将来の Muse 構造化 opponent_constraints もそのまま動作する
        future_combo = {
            "position": "corner",
            "side_switch": True,
            "opponent_constraints": {
                "stance": "standing",
                "body_size": "any",
                "height": "tall",
                "specific_characters": ["zangief", "marisa"],
            },
        }
        nc_fut = normalize_combo_constraints(future_combo)
        self.assertTrue(nc_fut.has_structured_opponent_meta)
        self.assertTrue(nc_fut.side_switch)
        self.assertEqual(evaluate_opponent_compatibility(nc_fut, opp_zangief)[0], "compatible")
        self.assertEqual(evaluate_opponent_compatibility(nc_fut, opp_cammy)[0], "incompatible")

    def test_position_separation_marks_corner_only_lethal_when_position_omitted(self) -> None:
        # サガット j.HK HP5600 を位置未指定で判定しても「画面端限定」と明示される
        res = check_lethal(
            "サガット", target_hp=5600, starter="j.HK", drive_bars=6.0, super_bars=3,
            position="anywhere", allow_burnout=False,
        )
        self.assertEqual(res["verdict"], "LETHAL_RECORDED")
        self.assertTrue(res["corner_only_lethal"])
        self.assertIn("画面端限定", res["verdict_ja"])
        self.assertIn("画面中央（登録最大）", res["summary"])


if __name__ == "__main__":
    unittest.main()
