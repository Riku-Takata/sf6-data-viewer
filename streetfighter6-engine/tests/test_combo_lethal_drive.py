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
from sf6_engine.combo_service import (  # noqa: E402
    _combo_damage_for_query,
    evaluate_combo_route,
    search_combos,
)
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


class StarterScalingRuleTest(unittest.TestCase):
    """対戦映像で測った補正率 (2MP 始動: 85/75/65/55%、キャンセルラッシュ直後 72%) を固定する。"""

    MASTER = {"moves": [
        {"notation": n, "category": "ground_normal", "damage": 1000, "scaling": sc}
        for n, sc in (
            ("S15", {"starter_scaling_pct": 15}),
            ("2LP", {"starter_scaling_pct": 20}),
            ("6LK", {"starter_scaling_pct": 30}),
            ("EX", {"starter_scaling_pct": 10, "combo_extra_pct": 5}),
            ("TWO", {"starter_scaling_pct": 20, "combo_extra_hits": 2}),
            ("N", {}),
            ("j.LK", {}),
            ("HPHK", {"starter_scaling_pct": 20}),
        )
    ]}

    def rates(self, moves: list[str], links: list[str] | None = None) -> list[float]:
        res = calculate_combo_damage(moves, self.MASTER, {}, links)
        return [m["effective_rate_pct"] for m in res["per_move"]]

    def test_penalty_persists_after_the_second_hit(self) -> None:
        self.assertEqual(self.rates(["N"] * 5), [100, 100, 80, 70, 60])
        self.assertEqual(self.rates(["S15"] + ["N"] * 4), [100, 85, 75, 65, 55])
        self.assertEqual(self.rates(["2LP"] + ["N"] * 4), [100, 80, 70, 60, 50])
        self.assertEqual(self.rates(["6LK"] + ["N"] * 4), [100, 70, 60, 50, 40])

    def test_drive_rush_does_not_consume_the_penalty(self) -> None:
        for rush in ("drive_rush_cancel", "raw_drive_rush"):
            self.assertEqual(self.rates(["S15", "N", "N"], [rush, "link"]), [100, 72, 63])

    def test_combo_only_penalties_do_not_apply_to_the_opener(self) -> None:
        self.assertEqual(self.rates(["EX", "N", "N"]), [100, 90, 80])
        self.assertEqual(self.rates(["TWO", "N", "N"]), [100, 80, 70])
        self.assertEqual(self.rates(["N", "EX", "N"]), [100, 100, 75])
        self.assertEqual(self.rates(["N", "TWO", "N"]), [100, 100, 70])

    def test_jump_light_opener_uses_the_general_table(self) -> None:
        self.assertEqual(self.rates(["j.LK", "N", "N"]), [100, 100, 80])

    def test_drive_impact_on_hit_has_starter_scaling(self) -> None:
        self.assertEqual(self.rates(["HPHK", "N", "N"]), [100, 80, 70])

    def test_blocked_drive_impact_starts_from_the_next_hit_at_80_percent(self) -> None:
        res = calculate_combo_damage(["HPHK", "N", "S15", "N"], self.MASTER, {}, di_blocked=True)
        self.assertEqual([m["effective_rate_pct"] for m in res["per_move"]], [None, 80, 80, 64])
        self.assertEqual(res["total"], 2240)
        self.assertEqual(len(res["per_move"]), 4)
        res = calculate_combo_damage(
            ["HPHK", "N", "N"], self.MASTER, {}, di_blocked=True, move_overrides={"2": {"hit_values": [500]}}
        )
        self.assertEqual(res["total"], 1200)

    def test_rate_never_drops_below_ten_percent(self) -> None:
        self.assertEqual(self.rates(["6LK"] + ["N"] * 12)[-1], 10)


@unittest.skipUnless(_HAS_MIRROR, "Local Google Drive mirror not populated")
class DriveMirrorComboLethalIntegrationTest(unittest.TestCase):
    def test_engine_matches_stored_combos_without_starter_scaling(self) -> None:
        # 保存値 (v1.8) は始動補正の規則が古いので、始動補正・始動技の追加補正が無いコンボだけで照合する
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
            # 保存値は当たり方の補正 (data/corrections) より前の計算なので、補正を外して補正率だけを照合する
            master = {**master, "corrections": {}}
            midx = build_master_index(master)
            for c in cb.get("combos") or []:
                stored = extract_stored_damage(c)
                if stored is None:
                    continue
                opener = (midx[1].get(c["moves"][0]) or {}).get("scaling") or {}
                if any(opener.get(k) for k in ("starter_scaling_pct", "combo_extra_hits", "combo_extra_pct")):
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

        self.assertGreaterEqual(checked, 2000)
        # ミラー側で技データだけ更新され、保存値が古いままの行 (リリー W.623PP 締め 16 件) があるため 99% とする
        self.assertGreaterEqual(within_one / checked, 0.99)
        self.assertGreaterEqual(exact / checked, 0.99)
        self.assertEqual(medal_exact, medal_checked)

    def test_starter_scaling_matches_reported_damage(self) -> None:
        """エンジンの計算値ではなく、外部で報告されたダメージ (`damage_reported`) と照合する。"""
        store = get_store()
        sc = store.get_scaling_system()
        cases = {
            "kimberly": ["kimberly-0014", "kimberly-0016", "kimberly-0027"],
            "akuma": ["Akuma-0050", "Akuma-0056"],  # 0056: 途中に生ラッシュ
            "ken": ["ken-0109", "ken-0112", "ken-0113", "ken-0115"],  # 始動直後に生ラッシュ
            "mai": ["mai-0006", "mai-0108"],
            "jp": ["jp-0060"],  # 始動直後にキャンセルラッシュ
            "ingrid": ["Ingrid-0093"],  # Combo (2 hits) 付きの技で始動
            "lily": ["Lily-0116", "Lily-0126"],
            "sagat": ["sagat-0010", "sagat-0064", "sagat-0070", "sagat-0086"],
        }
        for slug, ids in cases.items():
            master = store.get_master(slug)
            by_id = {c["combo_id"]: c for c in store.get_combos_bundle(slug)["combos"]}
            for cid in ids:
                c = by_id.get(cid)
                if c is None:
                    self.skipTest(f"{cid} is not in this mirror version")
                with self.subTest(cid):
                    res = calculate_combo_damage(
                        c["moves"], master, sc, [lk["link_type"] for lk in c["links"]],
                        move_overrides=c.get("move_overrides"), hit_state=c["starter_condition"],
                    )
                    self.assertAlmostEqual(res["total"], c["damage_reported"], delta=1)

    def test_drive_impact_opener_matches_reported_damage(self) -> None:
        """通常始動のインパクトは、命中とガード (壁やられ) を報告値から選び分ける。"""
        store = get_store()
        sc = store.get_scaling_system()
        cases = {
            "cammy": ["cammy-0052"], "ken": ["ken-0147", "ken-0149", "ken-0151"],  # 命中
            "blanka": ["blanka-0050"], "ehonda": ["ehonda-0089"],  # ガード
            "sagat": ["sagat-0094", "sagat-0095", "sagat-0141"],
        }
        for slug, ids in cases.items():
            master = store.get_master(slug)
            by_id = {c["combo_id"]: c for c in store.get_combos_bundle(slug)["combos"]}
            for cid in ids:
                c = by_id.get(cid)
                if c is None:
                    self.skipTest(f"{cid} is not in this mirror version")
                with self.subTest(cid):
                    dmg, _ = _combo_damage_for_query(
                        c, master, sc, build_master_index(master),
                        hit_state="normal", prefer_ca=False, medal_level=None,
                    )
                    self.assertAlmostEqual(dmg, c["damage_reported"], delta=1)

    def test_blocked_drive_impact_gets_no_counter_bonus(self) -> None:
        store = get_store()
        master = store.get_master("sagat")
        by_id = {c["combo_id"]: c for c in store.get_combos_bundle("sagat")["combos"]}
        if not {"sagat-0086", "sagat-0094"} <= by_id.keys():
            self.skipTest("sagat combos are not in this mirror version")
        # 同じ技順でも、壁やられ (ガード) の行は 2656、パニカン命中の行は 3560
        for cid, expected in (("sagat-0094", 2656), ("sagat-0086", 3560)):
            dmg, _ = _combo_damage_for_query(
                by_id[cid], master, store.get_scaling_system(), build_master_index(master),
                hit_state="punish_counter", prefer_ca=False, medal_level=None,
            )
            self.assertAlmostEqual(dmg, expected, delta=1)

    def test_ryu_di_and_parry_calibration_points(self) -> None:
        # トレモ実測 3175 はパニカンのインパクト始動 (初段 +20% を含む)
        r_di = evaluate_combo_route(
            "リュウ", ["HPHK", "6HP", "2MP", "236KK", "6HK", "214LK"], hit_state="punish_counter"
        )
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
        self.assertIn("締め後: ダウン", res["summary"])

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
