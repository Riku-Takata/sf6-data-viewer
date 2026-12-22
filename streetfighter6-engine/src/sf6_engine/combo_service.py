"""SF6 コンボ検索・任意レシピ検算サービス (Google Drive `sf6-combo-miner` ベース)。

現行 `combo_engine.py`（ダメージ補正なしの単純ビームサーチ）を置き換え、
Muse が管理する `00_master/`・`03_db/latest/` と `damage_engine` を使って
実戦コンボ検索 (`search_combos`) および任意レシピのダメージ・接続検算 (`evaluate_combo_route`) を提供する。
"""
from __future__ import annotations

import re
from typing import Any

from sf6_engine.combo_constraints import (
    POSITION_LABELS_JA,
    clean_execution_note,
    contains_non_playable_move,
    evaluate_opponent_compatibility,
    normalize_combo_constraints,
    position_matches,
    resolve_opponent_profile,
)
from sf6_engine.combo_validator import build_followup_index, validate_combo_record
from sf6_engine.damage_engine import (
    DRIVE_IMPACT,
    ENGINE_VERSION,
    build_master_index,
    calculate_combo_damage,
    drive_cost_of,
    extract_stored_damage,
    resolve_move_row,
    sa_cost_of,
)
from sf6_engine.spatial_carry import estimate_combo_carry
from sf6_engine.store.memory_store import SF6DataStore, get_store

DRC_COST = 3.0
RAW_DR_COST = 1.0

HIT_ORDER: dict[str, int] = {
    "normal": 0,
    "counter_hit": 1,
    "counter_or_better": 1,
    "punish_counter": 2,
}

HIT_ALIASES: dict[str, str] = {
    "normal": "normal",
    "counter": "counter_hit",
    "counter_hit": "counter_hit",
    "ch": "counter_hit",
    "punish": "punish_counter",
    "punish_counter": "punish_counter",
    "pc": "punish_counter",
}

_KD_NUM_RE = re.compile(r"(?:H?KD)\s*\+?(\d+)", re.IGNORECASE)
_MEDAL_PRE_RE = re.compile(r"medal_lv(\d)")

# 日本語通常技略称 → テンキー表記
_JP_NORMAL_MAP: dict[str, str] = {
    "立ち弱p": "5LP", "立弱p": "5LP", "小パン": "5LP", "コパン": "5LP",
    "立ち中p": "5MP", "立中p": "5MP", "中パン": "5MP",
    "立ち強p": "5HP", "立強p": "5HP", "大パン": "5HP", "大p": "5HP",
    "立ち弱k": "5LK", "立弱k": "5LK", "小キック": "5LK",
    "立ち中k": "5MK", "立中k": "5MK", "中キック": "5MK",
    "立ち強k": "5HK", "立強k": "5HK", "大キック": "5HK", "大k": "5HK",
    "しゃがみ弱p": "2LP", "屈弱p": "2LP",
    "しゃがみ中p": "2MP", "屈中p": "2MP",
    "しゃがみ強p": "2HP", "屈強p": "2HP",
    "しゃがみ弱k": "2LK", "屈弱k": "2LK", "小足": "2LK",
    "しゃがみ中k": "2MK", "屈中k": "2MK", "中足": "2MK",
    "しゃがみ強k": "2HK", "屈強k": "2HK", "大足": "2HK", "足払い": "2HK",
    "ジャンプ弱p": "j.LP", "ジャンプ中p": "j.MP", "ジャンプ強p": "j.HP",
    "ジャンプ弱k": "j.LK", "ジャンプ中k": "j.MK", "ジャンプ強k": "j.HK",
    "j弱p": "j.LP", "j中p": "j.MP", "j強p": "j.HP", "j大p": "j.HP",
    "j弱k": "j.LK", "j中k": "j.MK", "j強k": "j.HK", "j大k": "j.HK",
    "インパクト": "HPHK", "ドライブインパクト": "HPHK", "di": "HPHK",
}

_DIR_STR_RE = re.compile(r"^([1-9])(弱|小|中|強|大)([pk])$", re.IGNORECASE)
_STR_TO_EN = {"弱": "L", "小": "L", "中": "M", "強": "H", "大": "H"}


def normalize_hit_state(hit: str | None) -> str:
    if not hit:
        return "normal"
    return HIT_ALIASES.get(hit.strip().lower(), "normal")


def hit_compatible(recorded_cond: str | None, requested: str) -> bool:
    return HIT_ORDER.get(recorded_cond or "normal", 0) <= HIT_ORDER.get(requested, 0)


def evaluate_route_cost(
    moves: list[str],
    link_types: list[str],
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
    *,
    available_drive: float = 6.0,
    available_super: float = 3.0,
) -> dict[str, Any] | None:
    """ルートの消費リソースと、BOなし / BO覚悟での実行可否をステップ順で判定する。

    SF6 実戦仕様:
      - ドライブ消費アクション (DRC=3, 素ラッシュ=1, OD=2, DI=1) は、
        実行直前の残 D ゲージが > 0 であればバーンアウトしながらでも発動できる。
      - 一度バーンアウトした後は、以降のドライブ消費アクションは発動できない。
      - SA は 1 ルートにつき最大 1 回。
    """
    total_drive = 0.0
    total_super = 0
    supers = 0
    rem_drive = float(available_drive)
    burnout_feasible = True
    will_burnout = False

    for pos, mv in enumerate(moves):
        # 1. 直前のリンクによるドライブ消費 (DRC / 生ラッシュ)
        if pos > 0 and pos - 1 < len(link_types):
            lt = link_types[pos - 1]
            link_d = (
                DRC_COST if lt == "drive_rush_cancel"
                else RAW_DR_COST if lt == "raw_drive_rush"
                else 0.0
            )
            if link_d > 0:
                if rem_drive <= 0:
                    burnout_feasible = False
                rem_drive -= link_d
                if rem_drive <= 0:
                    will_burnout = True
                total_drive += link_d

        # 2. 技自体のコスト (OD / DI / SA)
        row = resolve_move_row(mv, variants, primary)
        if row is None:
            return None
        move_d = drive_cost_of(row)
        if move_d > 0:
            if rem_drive <= 0:
                burnout_feasible = False
            rem_drive -= move_d
            if rem_drive <= 0:
                will_burnout = True
            total_drive += move_d

        sa = sa_cost_of(row)
        if sa > 0:
            total_super += sa
            supers += 1

    if supers > 1 or total_super > available_super:
        return None

    no_burnout_ok = total_drive <= available_drive + 1e-9
    return {
        "drive_cost": round(total_drive, 2),
        "super_cost": total_super,
        "no_burnout_ok": no_burnout_ok,
        "burnout_ok": burnout_feasible,
        "requires_burnout": (not no_burnout_ok) and burnout_feasible,
        "will_burnout": will_burnout,
    }


def resolve_notation_in_master(
    query: str | None,
    master_json: dict[str, Any],
    *,
    capcom_slug: str | None = None,
    store: SF6DataStore | None = None,
) -> str | None:
    """日本語技名・略称・テンキー表記を `00_master` の notation へ解決する。"""
    if not query:
        return None
    raw = query.strip()
    if not raw:
        return None

    variants, primary = build_master_index(master_json)
    if raw in primary:
        return raw

    # 大文字小文字の正規化 (j.hp -> j.HP, 2mk -> 2MK)
    upper_cand = f"j.{raw[2:].upper()}" if raw.lower().startswith("j.") else raw.upper()
    if upper_cand in primary:
        return upper_cand

    low = raw.lower().replace(" ", "")
    if low in _JP_NORMAL_MAP:
        mapped = _JP_NORMAL_MAP[low]
        if mapped in primary:
            return mapped

    m_ds = _DIR_STR_RE.match(low)
    if m_ds:
        cand = f"{m_ds.group(1)}{_STR_TO_EN[m_ds.group(2)]}{m_ds.group(3).upper()}"
        if cand in primary:
            return cand

    # 00_master 内の name_ja / aliases_ja / name_en から検索
    moves = master_json.get("moves") or []
    for mv in moves:
        if mv.get("name_ja") and mv["name_ja"] == raw:
            return mv["notation"]
        for al in (mv.get("aliases_ja") or []):
            if al.lower() == low:
                return mv["notation"]
        if mv.get("name_en") and mv["name_en"].lower() == raw.lower():
            return mv["notation"]

    # 04_bot_assets の special_move_map からも逆引き (リュウ以外の日本語必殺技名対応)
    if store and capcom_slug:
        rows = (
            store.table("special_move_map")
            .select("capcom_move_name,sc_input,sc_name")
            .eq("capcom_slug", capcom_slug)
            .execute()
            .data
            or []
        )
        for r in rows:
            cname = (r.get("capcom_move_name") or "").strip()
            sc_inp = (r.get("sc_input") or "").strip()
            if sc_inp and sc_inp in primary and (cname == raw or raw in cname):
                return sc_inp

    return None


def _short_jp_label(
    notation: str,
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
    jp_map: dict[str, str],
) -> str:
    """`2MK(中足)` / `214HP(強波掌撃)` のような短い日本語併記ラベルを返す。"""
    if notation in jp_map:
        return f"{notation}({jp_map[notation]})"
    row = resolve_move_row(notation, variants, primary)
    if not row:
        return notation
    if row.get("name_ja"):
        return f"{notation}({row['name_ja']})"
    aliases = row.get("aliases_ja") or []
    if aliases:
        # 通称（中足・足払い等）があれば優先
        short = min(aliases, key=len)
        return f"{notation}({short})"
    return notation


def build_jp_label_map(store: SF6DataStore, capcom_slug: str) -> dict[str, str]:
    """`special_move_map` から notation → 日本語技名 の簡易マップを作る。"""
    out: dict[str, str] = {"2MK": "中足", "2HK": "足払い", "HPHK": "DI"}
    rows = (
        store.table("special_move_map")
        .select("capcom_move_name,sc_input")
        .eq("capcom_slug", capcom_slug)
        .execute()
        .data
        or []
    )
    for r in rows:
        inp = (r.get("sc_input") or "").strip()
        cname = (r.get("capcom_move_name") or "").strip()
        if inp and cname and inp not in out:
            out[inp] = cname
    return out


def format_route_readable(
    moves: list[str],
    link_types: list[str],
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
    jp_map: dict[str, str],
) -> str:
    """`2MK(中足) > DRC > 5HP > 214HP(強波掌撃)` 形式でコンボ表記を整形する。"""
    parts: list[str] = []
    for pos, mv in enumerate(moves):
        if pos > 0 and pos - 1 < len(link_types):
            lt = link_types[pos - 1]
            if lt == "drive_rush_cancel":
                parts.append("DRC")
            elif lt == "raw_drive_rush":
                parts.append("生DR")
        parts.append(_short_jp_label(mv, variants, primary, jp_map))
    return " > ".join(parts)


def finisher_oki_summary(
    last_move: str,
    master_json: dict[str, Any],
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """締め技のヒット時 KD 有利と前ステップF (character_data.fwdDashSpd) から起き攻め情報を算出する。"""
    row = resolve_move_row(last_move, variants, primary)
    if not row:
        return None
    hit_adv = str((row.get("frame") or {}).get("hit_adv") or "")
    m = _KD_NUM_RE.search(hit_adv)
    if not m:
        return None
    kd_adv = int(m.group(1))
    dash_f = (master_json.get("character_data") or {}).get("fwdDashSpd")
    after_dash = (kd_adv - int(dash_f)) if isinstance(dash_f, (int, float)) else None
    return {
        "finisher": last_move,
        "kd_adv": kd_adv,
        "fwd_dash_f": int(dash_f) if isinstance(dash_f, (int, float)) else None,
        "after_fwd_dash_adv": after_dash,
    }


def _combo_damage_for_query(
    combo: dict[str, Any],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    *,
    hit_state: str,
    prefer_ca: bool,
    medal_level: int | None,
) -> tuple[int | None, int | None]:
    """クエリ条件 (hit_state / CA / メダルLv) を反映したダメージと採用メダルLvを返す。"""
    by_level = combo.get("damage_by_medal_level")
    used_medal: int | None = None
    if by_level:
        if medal_level is not None:
            used_medal = medal_level
            base_dmg = by_level.get(str(medal_level))
        else:
            base_dmg = extract_stored_damage(combo)
            used_medal = 1
            for p in (combo.get("preconditions") or []):
                mm = _MEDAL_PRE_RE.search(str(p))
                if mm:
                    used_medal = int(mm.group(1))
    else:
        base_dmg = extract_stored_damage(combo)

    if base_dmg is None:
        return None, used_medal

    ltypes = [l.get("link_type", "link") for l in (combo.get("links") or [])]
    pp = "after_perfect_parry" in (combo.get("preconditions") or [])

    # DB の保存値は旧規則 (v1.8) なので常に現行エンジンで計算し、計算できないときだけ保存値を使う
    def calculate(*, di_blocked: bool, state: str = hit_state, ca: bool = prefer_ca) -> dict[str, Any] | None:
        return calculate_combo_damage(
            combo["moves"],
            master_json,
            scaling_system,
            ltypes,
            move_overrides=combo.get("move_overrides"),
            hit_state=state,
            after_perfect_parry=pp,
            prefer_ca=ca,
            medal_level=used_medal,
            di_blocked=di_blocked,
            master_index=master_index,
        )

    # 通常始動のインパクトは、命中とガード後の壁やられが記録上区別されていない。
    # 報告ダメージがあれば近い方、無ければ壁やられの記録がある行だけをガードとみなす。
    # ガードはカウンターにならないので、検索条件がカウンター / パニカンでも判定は変えない
    di_blocked = False
    if combo["moves"][0] == DRIVE_IMPACT and (combo.get("starter_condition") or "normal") == "normal":
        reported = combo.get("damage_reported")
        on_hit, on_block = (calculate(di_blocked=b, state="normal", ca=False) for b in (False, True))
        if reported and on_hit and on_block:
            di_blocked = abs(on_block["total"] - reported) < abs(on_hit["total"] - reported)
        else:
            di_blocked = "wall_splat" in (combo.get("preconditions") or [])

    calc = calculate(di_blocked=di_blocked)
    if calc is not None:
        return calc["total"], used_medal
    return int(base_dmg), used_medal


# ============================================================
# 公開 API 1: search_combos
# ============================================================

def search_combos(
    character: str,
    *,
    starter: str | None = None,
    hit_state: str = "normal",
    drive_bars: float = 6.0,
    super_bars: int = 3,
    position: str = "anywhere",
    purpose: str = "damage",
    prefer_ca: bool = False,
    allow_burnout: bool = False,
    after_perfect_parry: bool = False,
    medal_level: int | None = None,
    opponent_character: str | None = None,
    opponent_body_size: str | None = None,
    opponent_height: str | None = None,
    opponent_stance: str | None = None,
    top_k: int = 5,
    store: SF6DataStore | None = None,
) -> dict[str, Any]:
    """登録コンボおよびテンプレート展開から条件に合う実戦コンボを検索する。"""
    st = store or get_store()
    char_info = st.resolve_character(character)
    if not char_info:
        return {"found": False, "message": f"キャラクター '{character}' が見つかりません。"}

    mslug = char_info["miner_slug"]
    cslug = char_info["capcom_slug"]
    master_json = st.get_master(mslug)
    combos_bundle = st.get_combos_bundle(mslug)
    if not master_json or not combos_bundle:
        return {
            "found": False,
            "character": cslug,
            "message": f"{char_info['display_name_ja']} のコンボDBが見つかりません。",
        }

    hit_norm = normalize_hit_state(hit_state)
    master_index = build_master_index(master_json)
    variants, primary = master_index
    scaling = st.get_scaling_system()
    jp_map = build_jp_label_map(st, cslug)
    opp_profile = resolve_opponent_profile(
        st,
        opponent_character=opponent_character,
        opponent_body_size=opponent_body_size,
        opponent_height=opponent_height,
        opponent_stance=opponent_stance,
    )

    resolved_starter: str | None = None
    if starter:
        resolved_starter = resolve_notation_in_master(
            starter, master_json, capcom_slug=cslug, store=st
        )
        if not resolved_starter:
            return {
                "found": False,
                "character": cslug,
                "message": f"{char_info['display_name_ja']} の始動技 '{starter}' をコンボDB表記へ解決できませんでした。",
            }

    eff_drive = 0.0 if purpose == "no_meter" else float(drive_bars)
    eff_super = 0 if purpose == "no_meter" else int(super_bars)

    candidates: list[dict[str, Any]] = []
    excluded_by_opponent = 0
    followup_index = build_followup_index(primary)
    for c in combos_bundle.get("combos") or []:
        rt = c.get("record_type")
        if rt and rt != "template_expansion":
            continue
        is_exp = rt == "template_expansion"
        moves = c.get("moves") or []
        if not moves or contains_non_playable_move(mslug, moves):
            continue
        vr = validate_combo_record(
            c,
            mslug,
            master_index,
            followup_index=followup_index,
            note_max_len=110,
        )
        if vr.is_rejected:
            continue
        if resolved_starter and moves[0] != resolved_starter:
            continue
        if not hit_compatible(c.get("starter_condition"), hit_norm):
            continue

        nc = normalize_combo_constraints(c)
        is_pp = "after_perfect_parry" in (c.get("preconditions") or [])
        if not position_matches(nc.position, position):
            continue
        if after_perfect_parry and not is_pp:
            continue
        if not after_perfect_parry and is_pp:
            continue

        compat, opp_caution = evaluate_opponent_compatibility(nc, opp_profile)
        if compat == "incompatible":
            excluded_by_opponent += 1
            continue

        ltypes = [l.get("link_type", "link") for l in (c.get("links") or [])]
        cost = evaluate_route_cost(
            moves,
            ltypes,
            variants,
            primary,
            available_drive=eff_drive,
            available_super=eff_super,
        )
        if cost is None:
            continue
        if not cost["no_burnout_ok"] and not (allow_burnout and cost["burnout_ok"]):
            continue

        dmg, used_medal = _combo_damage_for_query(
            c,
            master_json,
            scaling,
            master_index,
            hit_state=hit_norm,
            prefer_ca=prefer_ca,
            medal_level=medal_level,
        )
        if dmg is None:
            continue

        oki = finisher_oki_summary(moves[-1], master_json, variants, primary)
        carry = estimate_combo_carry(
            moves,
            ltypes,
            master_json=master_json,
            master_index=master_index,
            combo_record=c,
            constraints=nc,
            start_position=position,
        )
        candidates.append({
            "combo_id": c["combo_id"],
            "moves": moves,
            "link_types": ltypes,
            "route": format_route_readable(moves, ltypes, variants, primary, jp_map),
            "damage": dmg,
            "drive_cost": cost["drive_cost"],
            "super_cost": cost["super_cost"],
            "requires_burnout": cost["requires_burnout"],
            "starter_condition": c.get("starter_condition") or "normal",
            "position": nc.position,
            "side_switch": carry.side_switch,
            "preconditions": nc.clean_preconditions,
            "execution_note": vr.execution_note,
            "validation_status": vr.status,
            "validation_warnings": list(vr.warnings),
            "source_trust": vr.source_trust,
            "difficulty": vr.difficulty,
            "execution_tags": list(vr.execution_tags),
            "_difficulty_badge": vr.difficulty_badge(),
            "opponent_caution": opp_caution,
            "has_structured_opponent_meta": nc.has_structured_opponent_meta,
            "is_template_expansion": is_exp,
            "expanded_from": c.get("expanded_from"),
            "medal_level": used_medal,
            "oki": oki,
            "carry": carry.to_dict(),
            "_carry_badge": carry.short_badge(),
        })

    # 登録コンボと同一ムーブ列の template_expansion を除去 (登録側を優先)
    rec_seqs = {tuple(r["moves"]) for r in candidates if not r["is_template_expansion"]}
    candidates = [
        r for r in candidates
        if not (r["is_template_expansion"] and tuple(r["moves"]) in rec_seqs)
    ]

    if purpose == "oki":
        candidates.sort(
            key=lambda r: (
                0 if r["validation_status"] == "verified" else 1,
                0 if (r["oki"] and (r["oki"].get("after_fwd_dash_adv") or 0) >= 0) else 1,
                -(r["oki"]["kd_adv"] if r["oki"] else -999),
                -r["damage"],
            )
        )
    elif purpose == "carry":
        candidates.sort(
            key=lambda r: (
                0 if r["validation_status"] == "verified" else 1,
                0 if r["carry"]["reaches_corner"] else 1,
                -r["carry"]["estimated_carry_units"],
                1 if r["is_template_expansion"] else 0,
                -r["damage"],
            )
        )
    elif purpose == "side_switch" or position == "back_to_corner":
        candidates.sort(
            key=lambda r: (
                0 if r["validation_status"] == "verified" else 1,
                0 if r["side_switch"] else 1,
                0 if r["carry"]["escapes_back_to_corner"] else 1,
                1 if r["is_template_expansion"] else 0,
                -r["damage"],
            )
        )
    elif purpose == "max_damage":
        # 最大コンボ検索では verified を最優先しつつ、BO 覚悟ルートも含めて純粋にダメージ降順で比較
        candidates.sort(
            key=lambda r: (
                0 if r["validation_status"] == "verified" else 1,
                -r["damage"],
                1 if r["is_template_expansion"] else 0,
                1 if r["requires_burnout"] else 0,
                r["drive_cost"] + r["super_cost"],
            )
        )
    else:
        candidates.sort(
            key=lambda r: (
                0 if r["validation_status"] == "verified" else 1,
                1 if r["is_template_expansion"] else 0,
                1 if r["requires_burnout"] else 0,
                -r["damage"],
                r["drive_cost"] + r["super_cost"],
            )
        )

    top = candidates[: max(1, top_k)]
    engine_ver = ENGINE_VERSION

    # purpose == "max_damage" 時のみ、DB 未登録の高火力 verified リンク再構成ルートを別枠で探索
    tier2_max_candidates: list[dict[str, Any]] = []
    if purpose == "max_damage":
        links_bundle = st.get_links_bundle(mslug)
        if links_bundle and (links_bundle.get("links") or []):
            from sf6_engine.lethal_service import _tier2_search
            from sf6_engine.macro_nodes import extract_macro_nodes, synthesize_macro_routes

            rec_all_seqs = {tuple(c.get("moves") or []) for c in (combos_bundle.get("combos") or [])}
            best_t1_dmg = top[0]["damage"] if top else 0
            # 通常技始動最大も比較できるよう、HPHK(DI) 以外の Tier 1 最大を基準に探索
            best_non_di_dmg = max(
                (r["damage"] for r in candidates if r["moves"] and r["moves"][0] != "HPHK"),
                default=0,
            )
            search_target = max(best_non_di_dmg + 1, 1)
            macro_nodes = extract_macro_nodes(mslug, master_json, combos_bundle, master_index)
            macro_covered = {m.super_move for m in macro_nodes} if eff_super >= 1 else set()
            t2_best, t2_hits, _ = _tier2_search(
                links_bundle,
                combos_bundle,
                master_json,
                scaling,
                master_index,
                jp_map,
                miner_slug=mslug,
                target_hp=search_target,
                starter=resolved_starter,
                hit_state=hit_norm,
                drive_bars=eff_drive,
                super_bars=eff_super,
                position=position,
                prefer_ca=prefer_ca,
                allow_burnout=allow_burnout,
                after_perfect_parry=after_perfect_parry,
                include_candidates=False,
                max_depth=10,
                time_budget_ms=650,
                macro_covered_supers=macro_covered,
            )
            pool: list[dict[str, Any]] = []
            seen_t2: set[tuple[str, ...]] = set()
            for r in t2_hits:
                key = tuple(r["moves"])
                if key not in rec_all_seqs and key not in seen_t2:
                    seen_t2.add(key)
                    pool.append(r)
            if t2_best.get("moves"):
                key = tuple(t2_best["moves"])
                if key not in rec_all_seqs and key not in seen_t2 and t2_best["damage"] > best_non_di_dmg:
                    seen_t2.add(key)
                    pool.append(t2_best)
            if eff_super >= 1 and macro_nodes:
                m_routes = synthesize_macro_routes(
                    miner_slug=mslug,
                    master_json=master_json,
                    combos_bundle=combos_bundle,
                    links_bundle=links_bundle,
                    scaling_system=scaling,
                    master_index=master_index,
                    jp_map=jp_map,
                    drive_bars=eff_drive,
                    super_bars=eff_super,
                    position=position,
                    hit_state=hit_norm,
                    starter=resolved_starter,
                    opp_profile=opp_profile,
                    prefer_ca=prefer_ca,
                    allow_burnout=allow_burnout,
                    after_perfect_parry=after_perfect_parry,
                    medal_level=medal_level,
                    existing_move_seqs=rec_all_seqs,
                    time_budget_ms=200,
                    top_k=3,
                )
                for mr in m_routes:
                    key = tuple(mr["moves"])
                    if key not in seen_t2 and mr["damage"] > best_non_di_dmg:
                        seen_t2.add(key)
                        pool.append(mr)
            pool.sort(
                key=lambda r: (
                    -r["damage"],
                    1 if r.get("requires_burnout") else 0,
                    r["drive_cost"] + r["super_cost"],
                )
            )
            # 最高火力（全体最大または通常技最大）を上回る未登録候補を最大2件提示
            tier2_max_candidates = [
                r for r in pool if r["damage"] > best_non_di_dmg or r["damage"] > best_t1_dmg
            ][:2]

    # 結論先行の決定論サマリー生成 (ADR-036)
    char_ja = char_info["display_name_ja"]
    cond_parts = [
        f"始動: {resolved_starter or '指定なし'}",
        f"ヒット: {hit_norm}",
        f"D{eff_drive:g}/SA{eff_super}",
        f"位置: {POSITION_LABELS_JA.get(position, position)}",
    ]
    if opp_profile.describe_ja():
        cond_parts.append(f"相手: {opp_profile.describe_ja()}")
    if prefer_ca:
        cond_parts.append("CA可")
    if after_perfect_parry:
        cond_parts.append("ジャストパリィ後")
    if medal_level:
        cond_parts.append(f"メダルLv{medal_level}")

    lines = [f"【コンボ検索】{char_ja}（{' / '.join(cond_parts)}）"]
    if not top:
        lines.append("条件に一致する登録コンボは見つかりませんでした。")
    else:
        display_top = top[:3] if (purpose == "max_damage" and tier2_max_candidates) else top
        lines.append(f"該当 {len(candidates)} 件中 上位 {len(display_top)} 件（計算基準: エンジン {engine_ver}）:")
        for i, r in enumerate(display_top, 1):
            tag = "[テンプレ展開]" if r["is_template_expansion"] else "[登録]"
            val_tag = "[⚠️要検証]" if r["validation_status"] != "verified" else ""
            pos_tag = f"[{POSITION_LABELS_JA[r['position']]}]" if r["position"] in ("corner", "near_corner", "wall_splat", "stun") else ""
            ss_tag = "[位置入替]" if r["side_switch"] else ""
            diff_tag = f"[{r['_difficulty_badge']}]" if r.get("_difficulty_badge") else ""
            bo = " ※要BO" if r["requires_burnout"] else ""
            oki_str = ""
            if r["oki"]:
                kd = r["oki"]["kd_adv"]
                ad = r["oki"]["after_fwd_dash_adv"]
                oki_str = f" / 締め後KD+{kd}F" + (f"(前ステ{ad:+d}F)" if ad is not None else "")
            carry_str = (
                f" / {r['_carry_badge']}"
                if (purpose in ("carry", "side_switch") or r["side_switch"] or r["carry"]["reaches_corner"])
                else ""
            )
            lines.append(
                f"{i}. {tag}{val_tag}{pos_tag}{ss_tag}{diff_tag} {r['route']}\n"
                f"   ダメージ: **{r['damage']}** / 消費: D{r['drive_cost']:g}・SA{r['super_cost']}{bo}{oki_str}{carry_str} [{r['combo_id']}]"
            )
            if r["preconditions"]:
                lines.append(f"   前提条件: {', '.join(r['preconditions'])}")
            if r.get("validation_warnings"):
                lines.append(f"   ⚠️ データ警告: {' / '.join(r['validation_warnings'])}")
            if r.get("execution_note"):
                lines.append(f"   実行注記: {r['execution_note']}")
            if r["opponent_caution"]:
                lines.append(f"   ⚠️ 相手条件注意: {r['opponent_caution']}")
        if tier2_max_candidates:
            lines.append("\n■ verifiedリンク再構成（未登録・高火力候補／ディレイ・距離は実戦要確認）")
            for r in tier2_max_candidates:
                bo = " ※要BO" if r.get("requires_burnout") else ""
                mtag = f" [マクロ出典:{r['macro_source_combo_id']}]" if r.get("macro_source_combo_id") else ""
                lines.append(
                    f"- [再構成] {r['route']}\n"
                    f"  ダメージ: **{r['damage']}** / 消費: D{r['drive_cost']:g}・SA{r['super_cost']}{bo}{mtag}"
                )
        if any(r["is_template_expansion"] for r in top):
            lines.append("※[テンプレ展開]は始動→2手目の接続のみフレーム計算由来です。")
        if purpose in ("carry", "side_switch") and any(r["carry"]["source"] != "structured_db" for r in top):
            lines.append("※運び距離・終了位置はDB注記および移動速度・DRC回数からの推定値です（実戦の距離はトレモで確認してください）。")
        if opp_profile.has_body_or_stance_filter and any(not r["has_structured_opponent_meta"] for r in top):
            lines.append("※相手体格・身長・姿勢の可否はDBに注記があるルートのみ自動判定しています（未記載ルートは体格依存未検証）。")

    clean_top = [{k: v for k, v in r.items() if not k.startswith("_")} for r in top]

    return {
        "found": bool(clean_top),
        "character": cslug,
        "character_ja": char_ja,
        "starter": resolved_starter,
        "hit_state": hit_norm,
        "position": position,
        "opponent": opp_profile.describe_ja(),
        "excluded_by_opponent": excluded_by_opponent,
        "damage_engine": engine_ver,
        "total_matches": len(candidates),
        "combos": clean_top,
        "tier2_max_candidates": tier2_max_candidates,
        "summary": "\n".join(lines),
    }


# ============================================================
# 公開 API 2: evaluate_combo_route
# ============================================================

def evaluate_combo_route(
    character: str,
    moves: list[str],
    *,
    link_types: list[str] | None = None,
    hit_state: str = "normal",
    after_perfect_parry: bool = False,
    prefer_ca: bool = False,
    medal_level: int | None = None,
    store: SF6DataStore | None = None,
) -> dict[str, Any]:
    """ユーザー指定の任意コンボレシピを解決し、接続確度・リソース・各段ダメージを算出する。"""
    st = store or get_store()
    char_info = st.resolve_character(character)
    if not char_info:
        return {"found": False, "message": f"キャラクター '{character}' が見つかりません。"}

    mslug = char_info["miner_slug"]
    cslug = char_info["capcom_slug"]
    master_json = st.get_master(mslug)
    if not master_json:
        return {"found": False, "message": f"{char_info['display_name_ja']} の技マスターが見つかりません。"}

    # DRC / 生DR トークンが moves 内に混在している場合はリンク種別として抽出
    cleaned_moves: list[str] = []
    inferred_links: list[str] = []
    pending_link = "link"
    for tok in moves:
        t = tok.strip()
        low = t.lower()
        if low in ("drc", "drキャンセル", "キャンセルラッシュ", "cr", "ラッシュキャンセル"):
            pending_link = "drive_rush_cancel"
            continue
        if low in ("dr", "生dr", "生ラッシュ", "素ラッシュ", "ドライブラッシュ"):
            pending_link = "raw_drive_rush"
            continue
        resolved = resolve_notation_in_master(t, master_json, capcom_slug=cslug, store=st)
        if not resolved:
            return {
                "found": False,
                "character": cslug,
                "message": f"{char_info['display_name_ja']} の技 '{t}' をマスター表記へ解決できませんでした。",
            }
        if cleaned_moves:
            inferred_links.append(pending_link)
            pending_link = "link"
        cleaned_moves.append(resolved)

    if not cleaned_moves:
        return {"found": False, "message": "評価対象の技が指定されていません。"}

    use_links = link_types if (link_types and len(link_types) == len(cleaned_moves) - 1) else inferred_links
    hit_norm = normalize_hit_state(hit_state)
    master_index = build_master_index(master_json)
    variants, primary = master_index
    scaling = st.get_scaling_system()
    jp_map = build_jp_label_map(st, cslug)

    # リンクグラフで各ステップの検証状態を確認
    links_bundle = st.get_links_bundle(mslug) or {}
    link_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for lk in links_bundle.get("links") or []:
        link_index.setdefault((lk.get("from", ""), lk.get("to", "")), []).append(lk)

    step_verifications: list[dict[str, Any]] = []
    for i in range(len(cleaned_moves) - 1):
        a, b = cleaned_moves[i], cleaned_moves[i + 1]
        matches = link_index.get((a, b), [])
        ver = next((m for m in matches if m.get("confidence") == "verified"), None)
        cand = next((m for m in matches if m.get("confidence") == "candidate"), None)
        if ver:
            conf = "verified"
            detected_lt = ver.get("link_type", use_links[i])
        elif cand:
            conf = "candidate"
            detected_lt = cand.get("link_type", use_links[i])
        else:
            conf = "unverified"
            detected_lt = use_links[i]
        # ユーザーが DRC/生DR を明示していなければ DB の link_type を採用
        if use_links[i] == "link" and detected_lt in ("cancel", "chain", "juggle", "follow_up"):
            use_links[i] = detected_lt
        step_verifications.append({
            "from": a,
            "to": b,
            "link_type": use_links[i],
            "confidence": conf,
        })

    calc = calculate_combo_damage(
        cleaned_moves,
        master_json,
        scaling,
        use_links,
        hit_state=hit_norm,
        after_perfect_parry=after_perfect_parry,
        prefer_ca=prefer_ca,
        medal_level=medal_level,
        master_index=master_index,
    )
    if calc is None:
        return {
            "found": False,
            "character": cslug,
            "moves": cleaned_moves,
            "message": "ダメージ未確定または変動値の技が含まれるため計算できませんでした。",
        }

    cost = evaluate_route_cost(
        cleaned_moves, use_links, variants, primary, available_drive=6.0, available_super=3
    )
    route_str = format_route_readable(cleaned_moves, use_links, variants, primary, jp_map)

    lines = [
        f"【コンボ検算】{char_info['display_name_ja']} / {route_str}",
        f"総ダメージ: **{calc['total']}**"
        + (f"（通常 {calc['base_total']} + 初段+20%補正 {calc['counter_bonus']}）" if calc["counter_bonus"] else ""),
    ]
    if cost:
        lines.append(f"消費リソース: D{cost['drive_cost']:g} / SA{cost['super_cost']}")
    lines.append(f"■ 各段内訳（エンジン {ENGINE_VERSION}）:")
    for idx, pm in enumerate(calc["per_move"], 1):
        rate = f"{pm['effective_rate_pct']:g}%" if pm["effective_rate_pct"] is not None else "0hit"
        lines.append(f"  {idx}. {pm['notation']}: {pm['scaled_damage']} ({rate})")
    unver = [s for s in step_verifications if s["confidence"] != "verified"]
    if unver:
        notes = [f"{s['from']}→{s['to']}({s['confidence']})" for s in unver]
        lines.append(f"■ 接続確認注意: {', '.join(notes)}")
    else:
        lines.append("■ 接続確認: 全ステップ verified リンク一致")

    return {
        "found": True,
        "character": cslug,
        "character_ja": char_info["display_name_ja"],
        "moves": cleaned_moves,
        "link_types": use_links,
        "route": route_str,
        "damage": calc["total"],
        "base_damage": calc["base_total"],
        "counter_bonus": calc["counter_bonus"],
        "cost": cost,
        "per_move": calc["per_move"],
        "step_verifications": step_verifications,
        "summary": "\n".join(lines),
    }
