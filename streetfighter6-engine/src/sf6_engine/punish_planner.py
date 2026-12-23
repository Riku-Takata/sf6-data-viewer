"""SF6 確定反撃セットアップ計画 (Layer A: Punish Setup Planner)。

無敵技（例: OD 昇龍拳 -36F）や大硬直技をガードした際に、単なる即時確反（0F セットアップ）
だけでなく、ガード硬直差 `punish_window_f` の範囲内で実行可能な複数セットアップ行動
（即時 / 微歩き / 前ステップ / 生ドライブラッシュ / 位置調整・端背負い移行 /
ジャンプ攻撃・位置入れ替え飛び込み）を `00_master/*_moves.json` の実測移動データ
（`fwdWalkSpd`, `bwdWalkSpd`, `fwdDashSpd`, `bwdDashSpd`, `jumpSpd` 等）から列挙し、
各セットアップ後の最良パニッシュカウンターコンボ（および必要時はリーサル判定）を
決定論で横並び比較する。

重要ポリシー (ADR-020/021/036):
  - フレーム窓上の成立可否（`setup_frames + starter_startup <= punish_window_f`）と、
    実戦のガードバック距離・押し戻し・リーチ到達の検証状況は明確に分離して提示する。
  - DB にないフレーム値やリーチ保証は絶対に捏造しない。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sf6_engine.combo_constraints import (
    POSITION_LABELS_JA,
    OpponentQueryProfile,
    clean_execution_note,
    contains_non_playable_move,
    evaluate_opponent_compatibility,
    is_non_playable_move,
    normalize_combo_constraints,
    position_matches,
    resolve_opponent_profile,
)
from sf6_engine.combo_validator import build_followup_index, validate_combo_record
from sf6_engine.combo_service import (
    RAW_DR_COST,
    build_jp_label_map,
    evaluate_route_cost,
    format_route_readable,
    hit_compatible,
)
from sf6_engine.damage_engine import (
    build_master_index,
    calculate_combo_damage,
    resolve_move_row,
)
from sf6_engine.lethal_service import _resolve_target_hp, _tier2_search
from sf6_engine.macro_nodes import extract_macro_nodes, synthesize_macro_routes
from sf6_engine.punish_service import check_punish_data
from sf6_engine.spatial_carry import estimate_combo_carry
from sf6_engine.spacing_model import spacing_caution, spacing_hint
from sf6_engine.store.memory_store import SF6DataStore, get_store

_JUMP_SPD_RE = re.compile(r"(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)")
_INT_HEAD_RE = re.compile(r"(\d+)")

# SF6 生ドライブラッシュの最短開始フレーム (1F パリィ暗転/入力 + 10F 最短ダッシュ後キャンセル)
RAW_DR_MIN_SETUP_F = 11
MICRO_WALK_SETUP_F = 8
REPOSITION_WALK_F = 12


@dataclass(frozen=True)
class MovementProfile:
    """`00_master/{char}_moves.json` の `character_data` から抽出した移動性能。"""
    fwd_walk_spd: float = 0.045
    bwd_walk_spd: float = 0.032
    fwd_dash_f: int = 19
    bwd_dash_f: int = 23
    fwd_dash_dist: float = 1.25
    bwd_dash_dist: float = 0.85
    jump_pre_f: int = 4
    jump_air_f: int = 38
    jump_land_f: int = 3
    fwd_jump_dist: float = 1.9
    bwd_jump_dist: float = 1.52

    @property
    def jump_in_connect_f(self) -> int:
        """深めジャンプ攻撃が地上硬直中の相手へ到達する目安フレーム (`pre + air - 4`)。"""
        return self.jump_pre_f + max(1, self.jump_air_f - 4)

    @property
    def full_jump_land_f(self) -> int:
        """ジャンプ着地完了までの総フレーム (`pre + air + land`)。"""
        return self.jump_pre_f + self.jump_air_f + self.jump_land_f

    @classmethod
    def from_master(cls, master_json: dict[str, Any] | None) -> "MovementProfile":
        cd = (master_json or {}).get("character_data") or {}
        pre_f, air_f, land_f = parse_jump_speed(cd.get("jumpSpd"))
        return cls(
            fwd_walk_spd=_safe_float(cd.get("fwdWalkSpd"), 0.045),
            bwd_walk_spd=_safe_float(cd.get("bwdWalkSpd"), 0.032),
            fwd_dash_f=_safe_int(cd.get("fwdDashSpd"), 19),
            bwd_dash_f=_safe_int(cd.get("bwdDashSpd"), 23),
            fwd_dash_dist=_safe_float(cd.get("fwdDashDist"), 1.25),
            bwd_dash_dist=_safe_float(cd.get("bwdDashDist"), 0.85),
            jump_pre_f=pre_f,
            jump_air_f=air_f,
            jump_land_f=land_f,
            fwd_jump_dist=_safe_float(cd.get("fwdJumpDist"), 1.9),
            bwd_jump_dist=_safe_float(cd.get("bwdJumpDist"), 1.52),
        )


def _safe_float(val: Any, default: float) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, float):
        return int(round(val))
    if isinstance(val, str):
        m = _INT_HEAD_RE.search(val)
        if m:
            return int(m.group(1))
    return default


def parse_jump_speed(raw: Any) -> tuple[int, int, int]:
    """`jumpSpd` 文字列（例 `'4+38+3'`, `'4+38+3(6+40+3)'`, `'4+68+3'`）を `(pre, air, land)` に分解。"""
    if not raw:
        return 4, 38, 3
    m = _JUMP_SPD_RE.search(str(raw))
    if not m:
        return 4, 38, 3
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def parse_move_startup(row: dict[str, Any] | None) -> int | None:
    """`00_master` 技行の `frame.startup` から発生フレームを整数で抽出する。"""
    if not row:
        return None
    raw = (row.get("frame") or {}).get("startup")
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    m = _INT_HEAD_RE.search(str(raw))
    if m:
        val = int(m.group(1))
        return val if val > 0 else None
    return None


def _is_air_move(notation: str, row: dict[str, Any] | None) -> bool:
    if notation.lower().startswith("j."):
        return True
    if row and (row.get("category") or "").lower() == "air_normal":
        return True
    return False


def _flip_position(pos: str) -> str:
    """位置入れ替え行動後の画面位置を返す。"""
    if pos == "corner":
        return "back_to_corner"
    if pos == "back_to_corner":
        return "corner"
    if pos == "midscreen":
        return "back_to_corner"
    return "corner"


def _build_setup_specs(
    punish_window_f: int,
    current_position: str,
    drive_bars: float,
    allow_burnout: bool,
    mov: MovementProfile,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """フレーム窓内で実行可能なセットアップ行動と、間に合わないセットアップ行動を列挙する。"""
    pos = current_position if current_position in POSITION_LABELS_JA else "midscreen"
    if pos == "any":
        pos = "anywhere"

    feasible: list[dict[str, Any]] = []
    infeasible: list[dict[str, Any]] = []

    # 1. 即時確反 (baseline)
    if punish_window_f >= 4:
        feasible.append({
            "action_id": "immediate",
            "label_ja": "即時確反",
            "setup_frames": 0,
            "setup_drive_cost": 0.0,
            "target_position": pos,
            "starter_mode": "ground",
            "raw_dr_starter": False,
            "distance_moved": 0.0,
            "conditional_spacing": False,
            "note": f"最速発生 {punish_window_f}F 以内の地上始動（基準プラン）",
        })
    else:
        infeasible.append({
            "action_id": "immediate",
            "label_ja": "即時確反",
            "required_frames": 4,
            "reason": f"反撃窓 +{punish_window_f}F は最速4F技に届かない",
        })

    # 2. 微歩き確反 (距離調整・リーチ確保)
    if punish_window_f >= MICRO_WALK_SETUP_F + 4:
        dist = round(mov.fwd_walk_spd * MICRO_WALK_SETUP_F, 2)
        feasible.append({
            "action_id": "micro_walk",
            "label_ja": f"微歩き確反 ({MICRO_WALK_SETUP_F}F前歩き)",
            "setup_frames": MICRO_WALK_SETUP_F,
            "setup_drive_cost": 0.0,
            "target_position": pos,
            "starter_mode": "ground",
            "raw_dr_starter": False,
            "distance_moved": dist,
            "conditional_spacing": False,
            "note": f"{MICRO_WALK_SETUP_F}F 前歩き（約 {dist:.2f} 移動）で近距離始動へ持ち込む",
        })

    # 3. 前ステップ確反 (ガードバック回収)
    if punish_window_f >= mov.fwd_dash_f + 4:
        feasible.append({
            "action_id": "fwd_dash",
            "label_ja": f"前ステ確反 (前ステ{mov.fwd_dash_f}F)",
            "setup_frames": mov.fwd_dash_f,
            "setup_drive_cost": 0.0,
            "target_position": pos,
            "starter_mode": "ground",
            "raw_dr_starter": False,
            "distance_moved": round(mov.fwd_dash_dist, 2),
            "conditional_spacing": False,
            "note": f"前ステップ {mov.fwd_dash_f}F（移動 {mov.fwd_dash_dist:.2f}）でガードバックを詰めてから確反",
        })
    else:
        infeasible.append({
            "action_id": "fwd_dash",
            "label_ja": f"前ステ確反 ({mov.fwd_dash_f}F)",
            "required_frames": mov.fwd_dash_f + 4,
            "reason": f"前ステ {mov.fwd_dash_f}F + 最速4F = {mov.fwd_dash_f + 4}F 必要（現在 +{punish_window_f}F）",
        })

    # 4. 生ドライブラッシュ確反 (D1.0 消費・遠距離対応)
    can_dr_meter = (drive_bars >= RAW_DR_COST) or (allow_burnout and drive_bars > 0)
    if punish_window_f >= RAW_DR_MIN_SETUP_F + 4 and can_dr_meter:
        feasible.append({
            "action_id": "raw_drive_rush",
            "label_ja": f"生ラッシュ確反 (約{RAW_DR_MIN_SETUP_F}F / D1消費)",
            "setup_frames": RAW_DR_MIN_SETUP_F,
            "setup_drive_cost": RAW_DR_COST,
            "target_position": pos,
            "starter_mode": "ground",
            "raw_dr_starter": True,
            "distance_moved": round(mov.fwd_dash_dist * 1.1, 2),
            "conditional_spacing": False,
            "note": "遠距離ガード時にも届きやすい生ラッシュ始動（D1.0消費・2段目以降DR補正-15%適用）",
        })
    elif not can_dr_meter:
        infeasible.append({
            "action_id": "raw_drive_rush",
            "label_ja": "生ラッシュ確反",
            "required_frames": RAW_DR_MIN_SETUP_F + 4,
            "reason": "ドライブゲージ不足のため生ラッシュ不可",
        })
    else:
        infeasible.append({
            "action_id": "raw_drive_rush",
            "label_ja": "生ラッシュ確反",
            "required_frames": RAW_DR_MIN_SETUP_F + 4,
            "reason": f"生ラッシュ最短 {RAW_DR_MIN_SETUP_F}F + 4F = {RAW_DR_MIN_SETUP_F + 4}F 必要（現在 +{punish_window_f}F）",
        })

    # 5. 後ろ歩き / バクステで端背負い・前方スペース確保 (ドリームコンボ等の位置調整)
    if pos in ("midscreen", "corner", "anywhere") and punish_window_f >= REPOSITION_WALK_F + 8:
        dist = round(mov.bwd_walk_spd * REPOSITION_WALK_F, 2)
        feasible.append({
            "action_id": "reposition_back_to_corner",
            "label_ja": f"位置調整→端背負い/前方スペース確保 ({REPOSITION_WALK_F}F後ろ歩き)",
            "setup_frames": REPOSITION_WALK_F,
            "setup_drive_cost": 0.0,
            "target_position": "back_to_corner",
            "starter_mode": "ground",
            "raw_dr_starter": False,
            "distance_moved": dist,
            "conditional_spacing": True,
            "note": (
                f"{REPOSITION_WALK_F}F 後ろ歩き（約 {dist:.2f} 後退）で前方スペース・端背負いルートを狙う"
                "（始動技が届く実距離かは要確認）"
            ),
        })

    # 6. 前ステで画面端ルート圏内へ押し込み (中央/端付近限定)
    if pos in ("midscreen", "anywhere") and punish_window_f >= mov.fwd_dash_f + 4:
        feasible.append({
            "action_id": "reposition_to_corner",
            "label_ja": f"前ステ→画面端コンボ移行 (前ステ{mov.fwd_dash_f}F)",
            "setup_frames": mov.fwd_dash_f,
            "setup_drive_cost": 0.0,
            "target_position": "corner",
            "starter_mode": "ground",
            "raw_dr_starter": False,
            "distance_moved": round(mov.fwd_dash_dist, 2),
            "conditional_spacing": True,
            "note": "相手が画面端付近にいる場合のみ成立（前ステ後に端限定ルートへ移行）",
        })

    # 7. 飛び込み確反 / 8. 位置入れ替え飛び込み (めくり/端脱出)
    j_req = mov.jump_in_connect_f
    if punish_window_f >= j_req:
        feasible.append({
            "action_id": "jump_in",
            "label_ja": f"飛び込み確反 (J攻撃約{j_req}F)",
            "setup_frames": j_req,
            "setup_drive_cost": 0.0,
            "target_position": pos,
            "starter_mode": "air",
            "raw_dr_starter": False,
            "distance_moved": round(mov.fwd_jump_dist, 2),
            "conditional_spacing": False,
            "note": f"ジャンプ移行 {mov.jump_pre_f}F + 滞空 {mov.jump_air_f}F（深当て目安 {j_req}F）でジャンプ攻撃始動",
        })
        flipped = _flip_position(pos)
        feasible.append({
            "action_id": "side_switch_jump",
            "label_ja": f"位置入れ替え飛び込み→{POSITION_LABELS_JA.get(flipped, flipped)} (約{j_req}F)",
            "setup_frames": j_req,
            "setup_drive_cost": 0.0,
            "target_position": flipped,
            "starter_mode": "air",
            "raw_dr_starter": False,
            "distance_moved": round(mov.fwd_jump_dist, 2),
            "conditional_spacing": True,
            "note": (
                f"前ジャンプで位置を入れ替え（{POSITION_LABELS_JA.get(pos, pos)}→"
                f"{POSITION_LABELS_JA.get(flipped, flipped)}）てジャンプ始動コンボ"
                "（飛び越せる間合いかは実戦要確認）"
            ),
        })
    else:
        infeasible.append({
            "action_id": "jump_in",
            "label_ja": f"飛び込み / 位置入れ替え飛び込み (約{j_req}F)",
            "required_frames": j_req,
            "reason": (
                f"ジャンプ攻撃の深当て目安は約 {j_req}F（jumpSpd {mov.jump_pre_f}+{mov.jump_air_f}+{mov.jump_land_f}）"
                f"のため、+{punish_window_f}F 窓ではフレーム上間に合わない"
            ),
        })

    return feasible, infeasible


def _evaluate_best_route_for_setup(
    *,
    setup: dict[str, Any],
    punish_window_f: int,
    mslug: str,
    master_json: dict[str, Any],
    combos_bundle: dict[str, Any],
    links_bundle: dict[str, Any],
    scaling: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    jp_map: dict[str, str],
    drive_bars: float,
    super_bars: int,
    prefer_ca: bool,
    allow_burnout: bool,
    medal_level: int | None,
    opp_profile: OpponentQueryProfile,
    target_hp: int | None,
    include_recombination: bool,
) -> dict[str, Any]:
    """1つのセットアップ行動に対する最良パニッシュカウンターコンボを選定する。"""
    variants, primary = master_index
    setup_f = int(setup["setup_frames"])
    setup_d = float(setup["setup_drive_cost"])
    rem_window = punish_window_f - setup_f
    target_pos = setup["target_position"]
    starter_mode = setup["starter_mode"]
    raw_dr_starter = bool(setup["raw_dr_starter"])

    # セットアップで D を消費した残ゲージ (BO 許容なら 0 超で発動可)
    if setup_d > 0:
        if drive_bars <= 0:
            return {"best_route": None, "spare_frames": None}
        rem_drive = max(0.0, drive_bars - setup_d)
        setup_causes_bo = drive_bars < setup_d
    else:
        rem_drive = drive_bars
        setup_causes_bo = False

    # タイミング成立する始動技マップを構築
    allowed_starters: dict[str, int] = {}
    for notation, row in primary.items():
        if is_non_playable_move(mslug, notation):
            continue
        is_air = _is_air_move(notation, row)
        if starter_mode == "air":
            if not is_air:
                continue
            st_f = parse_move_startup(row) or 8
            allowed_starters[notation] = st_f
        else:
            if is_air:
                continue
            st_f = parse_move_startup(row)
            if st_f is not None and st_f <= rem_window:
                allowed_starters[notation] = st_f

    if not allowed_starters:
        return {"best_route": None, "spare_frames": None}

    candidates: list[dict[str, Any]] = []
    followup_index = build_followup_index(primary)
    for c in combos_bundle.get("combos") or []:
        if c.get("record_type") == "template":
            continue
        moves = c.get("moves") or []
        if not moves or contains_non_playable_move(mslug, moves):
            continue
        vr = validate_combo_record(c, mslug, master_index, followup_index=followup_index)
        if vr.is_rejected or vr.is_needs_review:
            continue
        starter = moves[0]
        if starter not in allowed_starters:
            continue
        if not hit_compatible(c.get("starter_condition"), "punish_counter"):
            continue

        nc = normalize_combo_constraints(c)
        if not position_matches(nc.position, target_pos):
            continue

        opp_status, opp_caution = evaluate_opponent_compatibility(nc, opp_profile)
        if opp_status == "incompatible":
            continue
        if not opp_caution and not opp_profile.has_body_or_stance_filter:
            if nc.body_size == "big_body":
                opp_caution = "デカキャラ限定ルート"
            elif nc.height == "tall":
                opp_caution = "高身長キャラ限定ルート"
            elif nc.specific_characters:
                opp_caution = f"限定キャラ({', '.join(nc.specific_characters)})"

        ltypes = [lk.get("link_type", "link") for lk in (c.get("links") or [])]
        cost = evaluate_route_cost(
            moves,
            ltypes,
            variants,
            primary,
            available_drive=rem_drive,
            available_super=super_bars,
        )
        if cost is None:
            continue
        if setup_causes_bo and cost["drive_cost"] > 0:
            continue
        if not cost["no_burnout_ok"] and not (allow_burnout and cost["burnout_ok"]):
            continue

        calc = calculate_combo_damage(
            moves,
            master_json,
            scaling,
            ltypes,
            move_overrides=c.get("move_overrides"),
            hit_state="punish_counter",
            after_perfect_parry=False,
            prefer_ca=prefer_ca,
            medal_level=medal_level,
            raw_dr_starter=raw_dr_starter,
            master_index=master_index,
        )
        if not calc:
            continue

        st_f = allowed_starters[starter]
        total_drive = round(setup_d + cost["drive_cost"], 2)
        req_bo = setup_causes_bo or cost["requires_burnout"]
        spare_f = (
            punish_window_f - setup_f
            if starter_mode == "air"
            else punish_window_f - (setup_f + st_f)
        )

        candidates.append({
            "source": "template_expansion" if c.get("record_type") == "template_expansion" else "recorded",
            "combo_id": c["combo_id"],
            "starter": starter,
            "starter_startup_f": st_f,
            "moves": moves,
            "link_types": ltypes,
            "route": format_route_readable(moves, ltypes, variants, primary, jp_map),
            "damage": int(calc["total"]),
            "drive_cost": total_drive,
            "super_cost": cost["super_cost"],
            "requires_burnout": req_bo,
            "position": nc.position,
            "side_switch": nc.side_switch,
            "preconditions": nc.clean_preconditions,
            "execution_note": vr.execution_note,
            "opponent_caution": opp_caution,
            "spare_frames": spare_f,
        })

    macro_covered_supers = (
        {m.super_move for m in extract_macro_nodes(mslug, master_json, combos_bundle, master_index)}
        if super_bars >= 1
        else set()
    )
    # Layer B: 設置弾・インストールSAマクロノード合成 (未登録始動 × ドリーム/壁バウンド等)
    if (
        include_recombination
        and super_bars >= 1
        and links_bundle.get("links")
    ):
        recorded_seqs = {tuple(c.get("moves") or []) for c in (combos_bundle.get("combos") or [])}
        macro_routes = synthesize_macro_routes(
            miner_slug=mslug,
            master_json=master_json,
            combos_bundle=combos_bundle,
            links_bundle=links_bundle,
            scaling_system=scaling,
            master_index=master_index,
            jp_map=jp_map,
            drive_bars=rem_drive,
            super_bars=super_bars,
            position=target_pos,
            hit_state="punish_counter",
            allowed_starters=set(allowed_starters.keys()),
            opp_profile=opp_profile,
            prefer_ca=prefer_ca,
            allow_burnout=allow_burnout,
            after_perfect_parry=False,
            raw_dr_starter=raw_dr_starter,
            medal_level=medal_level,
            existing_move_seqs=recorded_seqs,
            time_budget_ms=120,
            top_k=5,
        )
        for mr in macro_routes:
            st_mv = mr["starter"]
            if st_mv not in allowed_starters:
                continue
            if setup_causes_bo and mr["drive_cost"] > 0:
                continue
            st_f = allowed_starters[st_mv]
            spare_f = (
                punish_window_f - setup_f
                if starter_mode == "air"
                else punish_window_f - (setup_f + st_f)
            )
            candidates.append({
                "source": "tier2_macro",
                "combo_id": None,
                "macro_id": mr["macro_id"],
                "macro_source_combo_id": mr["macro_source_combo_id"],
                "starter": st_mv,
                "starter_startup_f": st_f,
                "moves": mr["moves"],
                "link_types": mr["link_types"],
                "route": mr["route"],
                "damage": mr["damage"],
                "drive_cost": round(setup_d + mr["drive_cost"], 2),
                "super_cost": mr["super_cost"],
                "requires_burnout": setup_causes_bo or mr["requires_burnout"],
                "position": mr["position"],
                "side_switch": mr["side_switch"],
                "preconditions": mr["preconditions"],
                "opponent_caution": mr["opponent_caution"],
                "spare_frames": spare_f,
            })

    # Tier 2 補完 (地上始動・BO残Dあり・必要時のみ軽量実行)
    if (
        include_recombination
        and starter_mode == "ground"
        and not raw_dr_starter
        and links_bundle.get("links")
    ):
        best_reg_dmg = max((r["damage"] for r in candidates), default=0)
        # 登録済みで未リーサル、あるいは未登録の位置/窓なら上位始動技3つだけ軽量探索
        need_t2 = (target_hp is not None and best_reg_dmg < target_hp) or (not candidates)
        if need_t2:
            # 始動技の単発ダメージ上位3つ（リンク出次数があるもの）に絞って高速実行
            linked_from = {
                lk["from"]
                for lk in (links_bundle.get("links") or [])
                if lk.get("confidence") == "verified"
            }
            top_starters = sorted(
                (n for n in allowed_starters if n in linked_from),
                key=lambda n: -(
                    sum(
                        [int(x) for x in (primary[n].get("hit_values") or [])]
                        or [0]
                    )
                ),
            )[:3]
            search_hp = target_hp if target_hp is not None else max(best_reg_dmg + 1, 3000)
            for st_mv in top_starters:
                t2_best, t2_cands, _ = _tier2_search(
                    links_bundle,
                    combos_bundle,
                    master_json,
                    scaling,
                    master_index,
                    jp_map,
                    miner_slug=mslug,
                    target_hp=search_hp,
                    starter=st_mv,
                    hit_state="punish_counter",
                    drive_bars=rem_drive,
                    super_bars=super_bars,
                    position=target_pos,
                    prefer_ca=prefer_ca,
                    allow_burnout=allow_burnout,
                    after_perfect_parry=False,
                    include_candidates=False,
                    max_depth=7,
                    time_budget_ms=120,
                    macro_covered_supers=macro_covered_supers,
                )
                pick = t2_cands[0] if t2_cands else (t2_best if t2_best.get("damage", 0) > 0 else None)
                if pick and pick.get("moves"):
                    st_f = allowed_starters[st_mv]
                    candidates.append({
                        "source": "tier2_recombination",
                        "combo_id": None,
                        "starter": st_mv,
                        "starter_startup_f": st_f,
                        "moves": pick["moves"],
                        "link_types": pick["link_types"],
                        "route": pick["route"],
                        "damage": int(pick["damage"]),
                        "drive_cost": round(setup_d + pick["drive_cost"], 2),
                        "super_cost": pick["super_cost"],
                        "requires_burnout": setup_causes_bo or pick["requires_burnout"],
                        "position": target_pos,
                        "side_switch": False,
                        "preconditions": [],
                        "opponent_caution": None,
                        "spacing": pick.get("spacing"),
                        "spare_frames": punish_window_f - (setup_f + st_f),
                    })

    if not candidates:
        return {"best_route": None, "spare_frames": None}

    # 優先順位:
    #   1. 相手未指定時は体格/姿勢限定でない汎用コンボ (opponent_caution is None) を優先
    #   2. 目標HP指定ありなら「リーサル達成(BOなし優先) -> ダメージ降順」
    #   3. 目標HPなしなら「ダメージ降順 -> 登録コンボ優先 -> BOなし優先 -> コスト昇順」
    if target_hp is not None:
        candidates.sort(
            key=lambda r: (
                0 if r["damage"] >= target_hp else 1,
                1 if spacing_caution(r) else 0,
                1 if r["opponent_caution"] else 0,
                1 if r["requires_burnout"] else 0,
                -r["damage"],
                0 if r["source"] == "recorded" else 1,
                r["drive_cost"] + r["super_cost"],
            )
        )
    else:
        candidates.sort(
            key=lambda r: (
                1 if spacing_caution(r) else 0,
                1 if r["opponent_caution"] else 0,
                -r["damage"],
                0 if r["source"] == "recorded" else 1,
                1 if r["requires_burnout"] else 0,
                r["drive_cost"] + r["super_cost"],
            )
        )

    best = candidates[0]
    best["lethal"] = (best["damage"] >= target_hp) if target_hp is not None else None
    setup_dist = float(setup.get("distance_moved") or 0.0) if setup["action_id"] in ("micro_walk", "fwd_dash", "reposition_to_corner") else 0.0
    carry = estimate_combo_carry(
        best["moves"],
        best["link_types"],
        master_json=master_json,
        master_index=master_index,
        start_position=target_pos,
        setup_distance=setup_dist,
        raw_dr_starter=raw_dr_starter,
    )
    best["carry"] = carry.to_dict()
    best["carry_badge"] = carry.short_badge()
    return {
        "best_route": best,
        "spare_frames": best["spare_frames"],
        "candidate_count": len(candidates),
    }


def _route_source_tag(src: str) -> str:
    if src == "recorded":
        return "実戦DB"
    if src == "template_expansion":
        return "テンプレ展開"
    if src == "tier2_macro":
        return "Tier2マクロ合成(要実戦確認)"
    return "Tier2再構成(要実戦確認)"


def _format_plan_summary(
    *,
    char_ja: str,
    window_desc: str,
    punish_window_f: int,
    current_position: str,
    drive_bars: float,
    super_bars: int,
    prefer_ca: bool,
    target_hp: int | None,
    hp_label: str | None,
    opp_profile: OpponentQueryProfile,
    plans: list[dict[str, Any]],
    infeasible: list[dict[str, Any]],
    recommended: dict[str, Any] | None,
) -> str:
    """結論ファースト・Discord 2000字以内・フレーム成立と実距離未検証を明確分離したサマリ。"""
    sa_label = f"CA(SA{super_bars})" if prefer_ca and super_bars >= 3 else f"SA{super_bars}"
    pos_ja = POSITION_LABELS_JA.get(current_position, current_position)
    cond_bits = [
        f"反撃側: {char_ja}",
        f"確反窓: +{punish_window_f}F（{window_desc}）",
        f"現在位置: {pos_ja}",
        f"D{drive_bars:g} / {sa_label}",
    ]
    if hp_label:
        cond_bits.append(f"目標HP: {hp_label}")
    opp_desc = opp_profile.describe_ja()
    if opp_desc:
        cond_bits.append(f"相手: {opp_desc}")

    lines: list[str] = [f"【確反セットアップ計画】{' / '.join(cond_bits)}"]

    if not recommended or not recommended.get("best_route"):
        lines.append("結論: 条件内でフレーム成立するパニッシュカウンターコンボが見つかりませんでした。")
        return "\n".join(lines)

    rec_r = recommended["best_route"]
    rec_dmg = rec_r["damage"]
    delta = recommended.get("damage_delta_vs_immediate")
    delta_txt = (
        f"（即時確反比 {delta:+d}）"
        if isinstance(delta, int) and delta != 0 and recommended["action_id"] != "immediate"
        else ""
    )
    lethal_txt = ""
    if target_hp is not None:
        lethal_txt = "【リーサル圏内】" if rec_r["damage"] >= target_hp else f"【リーサル未達: あと{target_hp - rec_dmg}】"

    lines.append(
        f"結論: 最有力は「{recommended['label_ja']}」{lethal_txt} "
        f"**{rec_dmg} dmg**{delta_txt}"
    )
    bo_tag = " [BO覚悟]" if rec_r["requires_burnout"] else ""
    caut_tag = f" [⚠ {rec_r['opponent_caution']}]" if rec_r.get("opponent_caution") else ""
    lines.append(
        f"  推奨ルート [{_route_source_tag(rec_r['source'])}]{bo_tag}{caut_tag}: "
        f"{rec_r['route']} (始動発生{rec_r['starter_startup_f']}F / 余裕+{rec_r['spare_frames']}F / "
        f"D{rec_r['drive_cost']:g} SA{rec_r['super_cost']})"
    )
    if rec_r.get("execution_note"):
        lines.append(f"  実行注記: {rec_r['execution_note']}")
    if hint := spacing_hint(rec_r):
        lines.append(f"  {hint}")

    lines.append("")
    lines.append("セットアップ別比較（フレーム窓上成立）:")
    shown_keys: set[tuple[str, str, int]] = set()
    for p in plans:
        br = p.get("best_route")
        if not br:
            continue
        dv = p.get("damage_delta_vs_immediate")
        # 間合い条件付きの位置調整プランは、即時確反よりダメージ増・リーサル解禁・端背負い脱出の
        # いずれかに価値がある場合のみ表示してノイズを防ぐ
        if p.get("conditional_spacing"):
            meaningful_escape = (current_position == "back_to_corner" and p["target_position"] == "corner")
            beats_imm = isinstance(dv, int) and dv > 0
            unlocks_lethal = (
                target_hp is not None
                and br["damage"] >= target_hp
                and not any(
                    x["action_id"] == "immediate" and x.get("best_route") and x["best_route"]["damage"] >= target_hp
                    for x in plans
                )
            )
            if not (beats_imm or unlocks_lethal or meaningful_escape):
                continue

        dedup_key = (p["target_position"], br["route"], br["damage"])
        if p["action_id"] not in ("immediate", "fwd_dash", "raw_drive_rush") and dedup_key in shown_keys:
            continue
        shown_keys.add(dedup_key)

        d_str = ""
        if p["action_id"] != "immediate" and isinstance(dv, int):
            d_str = f" ({dv:+d})"
        cond_mark = " ※間合い条件あり" if p.get("conditional_spacing") else ""
        bo_mark = " [BO]" if br["requires_burnout"] else ""
        c_mark = " [⚠条件付]" if br.get("opponent_caution") else ""
        carry_mark = f" / {br['carry_badge']}" if br.get("carry_badge") else ""
        lines.append(
            f"・{p['label_ja']} [{POSITION_LABELS_JA.get(p['target_position'], p['target_position'])}]{cond_mark}: "
            f"{br['damage']}{d_str}{bo_mark}{c_mark} | {br['route']} "
            f"(始動{br['starter_startup_f']}F, 残余+{br['spare_frames']}F, D{br['drive_cost']:g}/SA{br['super_cost']}{carry_mark})"
        )

    if infeasible:
        inf_txt = " / ".join(f"{x['label_ja']}: {x['reason']}" for x in infeasible[:3])
        lines.append("")
        lines.append(f"フレーム上間に合わない行動: {inf_txt}")

    lines.append("")
    lines.append(
        "※注記: 上記はフレーム窓（セットアップF + 始動発生F <= 反撃窓）と移動速度データに基づく候補比較です。"
        "ガードバック距離・押し戻し・位置調整後の実リーチ到達は実戦またはトレモで確認してください。"
    )
    out = "\n".join(lines)
    return out[:1890] + "\n…（省略）" if len(out) > 1900 else out


def plan_punish_setup(
    character: str,
    *,
    punish_window_f: int | None = None,
    blocked_character: str | None = None,
    blocked_move: str | None = None,
    scenario: dict[str, Any] | None = None,
    current_position: str = "midscreen",
    drive_bars: float = 6.0,
    super_bars: int = 3,
    prefer_ca: bool = False,
    allow_burnout: bool = True,
    target_hp: int | None = None,
    hp_percent: float | None = None,
    opponent_character: str | None = None,
    opponent_body_size: str | None = None,
    opponent_height: str | None = None,
    opponent_stance: str | None = None,
    medal_level: int | None = None,
    include_recombination: bool = True,
    store: SF6DataStore | None = None,
) -> dict[str, Any]:
    """ガード硬直差または相手技から、複数セットアップ行動を比較する確定反撃計画を返す。"""
    st = store or get_store()
    char_info = st.resolve_character(character)
    if not char_info:
        return {"found": False, "message": f"キャラクター '{character}' が見つかりません。"}

    mslug = char_info["miner_slug"]
    cslug = char_info["capcom_slug"]
    master_json = st.get_master(mslug)
    combos_bundle = st.get_combos_bundle(mslug)
    links_bundle = st.get_links_bundle(mslug) or {}
    if not master_json or not combos_bundle:
        return {
            "found": False,
            "character": cslug,
            "message": f"{char_info['display_name_ja']} のコンボ・フレームDBが見つかりません。",
        }

    # 1. 反撃窓 (punish_window_f) の確定
    resolved_blocked: dict[str, Any] | None = None
    window: int | None = None
    window_desc = ""

    if punish_window_f is not None:
        window = abs(int(punish_window_f))
        window_desc = f"ガード時 -{window}F 指定"
    elif blocked_character and blocked_move:
        opp_info = st.resolve_character(blocked_character)
        opp_slug = opp_info["capcom_slug"] if opp_info else blocked_character.lower()
        punish_res = check_punish_data(
            opp_slug,
            blocked_move,
            punisher=cslug,
            scenario=scenario,
        )
        resolved_blocked = punish_res
        if not punish_res.get("found"):
            return {
                "found": False,
                "character": cslug,
                "blocked_lookup": punish_res,
                "summary": punish_res.get("message") or f"{blocked_character} の '{blocked_move}' が見つかりません。",
            }
        if punish_res.get("frame_punishable") is not True or not isinstance(punish_res.get("punish_window_f"), int):
            return {
                "found": True,
                "frame_punishable": False,
                "character": cslug,
                "blocked_lookup": punish_res,
                "summary": punish_res.get("summary") or "防御側に反撃可能なフレーム窓はありません。",
            }
        window = int(punish_res["punish_window_f"])
        opp_ja = opp_info["display_name_ja"] if opp_info else blocked_character
        window_desc = f"{opp_ja} {punish_res.get('move_name', blocked_move)} ガード時 {punish_res['block_adv']:+d}F"
        if not opponent_character:
            opponent_character = blocked_character
    else:
        return {
            "found": False,
            "character": cslug,
            "summary": "反撃対象の技（相手キャラ＋技名）またはガード硬直差（例: -36F）を指定してください。",
        }

    if window < 4:
        return {
            "found": True,
            "frame_punishable": False,
            "punish_window_f": window,
            "character": cslug,
            "summary": f"確反窓 +{window}F（{window_desc}）は最速4F技に届かないため、確定反撃はできません。",
        }

    # 2. 相手プロファイル・目標HP・移動プロファイル解決
    opp_profile = resolve_opponent_profile(
        st,
        opponent_character=opponent_character,
        opponent_body_size=opponent_body_size,
        opponent_height=opponent_height,
        opponent_stance=opponent_stance,
    )
    hp_val, hp_label = _resolve_target_hp(st, target_hp, hp_percent, opponent_character)
    mov = MovementProfile.from_master(master_json)
    master_index = build_master_index(master_json)
    scaling = st.get_scaling_system()
    jp_map = build_jp_label_map(st, cslug)

    # 3. セットアップ行動列挙と各プランの評価
    feasible_specs, infeasible_specs = _build_setup_specs(
        window,
        current_position,
        drive_bars,
        allow_burnout,
        mov,
    )

    plans: list[dict[str, Any]] = []
    for spec in feasible_specs:
        ev = _evaluate_best_route_for_setup(
            setup=spec,
            punish_window_f=window,
            mslug=mslug,
            master_json=master_json,
            combos_bundle=combos_bundle,
            links_bundle=links_bundle,
            scaling=scaling,
            master_index=master_index,
            jp_map=jp_map,
            drive_bars=drive_bars,
            super_bars=super_bars,
            prefer_ca=prefer_ca,
            allow_burnout=allow_burnout,
            medal_level=medal_level,
            opp_profile=opp_profile,
            target_hp=hp_val,
            include_recombination=include_recombination,
        )
        plans.append({
            **spec,
            "best_route": ev["best_route"],
            "candidate_count": ev.get("candidate_count", 0),
        })

    # 4. 即時確反とのダメージ差分付与 & 最有力プラン選定
    imm_plan = next((p for p in plans if p["action_id"] == "immediate" and p.get("best_route")), None)
    imm_dmg = imm_plan["best_route"]["damage"] if imm_plan else None
    for p in plans:
        br = p.get("best_route")
        if br and imm_dmg is not None:
            p["damage_delta_vs_immediate"] = br["damage"] - imm_dmg
        else:
            p["damage_delta_vs_immediate"] = None

    valid_plans = [p for p in plans if p.get("best_route")]
    # 推奨プラン選定:
    #   - 目標HP指定ありなら「リーサル達成 > 無条件(間合い条件なし)優先 > BOなし > ダメージ降順 > セットアップF昇順」
    #   - 目標HP指定なしなら「ダメージ降順 > 無条件優先 > 即時優先(同ダメージなら余計な移動不要)」
    if valid_plans:
        if hp_val is not None:
            valid_plans.sort(
                key=lambda p: (
                    0 if p["best_route"]["damage"] >= hp_val else 1,
                    1 if p["best_route"]["requires_burnout"] else 0,
                    1 if p.get("conditional_spacing") else 0,
                    -p["best_route"]["damage"],
                    p["setup_frames"],
                )
            )
        else:
            valid_plans.sort(
                key=lambda p: (
                    -p["best_route"]["damage"],
                    1 if p.get("conditional_spacing") else 0,
                    1 if p["best_route"]["requires_burnout"] else 0,
                    p["setup_frames"],
                )
            )
        recommended = valid_plans[0]
    else:
        recommended = None

    summary = _format_plan_summary(
        char_ja=char_info["display_name_ja"],
        window_desc=window_desc,
        punish_window_f=window,
        current_position=current_position,
        drive_bars=drive_bars,
        super_bars=super_bars,
        prefer_ca=prefer_ca,
        target_hp=hp_val,
        hp_label=hp_label,
        opp_profile=opp_profile,
        plans=plans,
        infeasible=infeasible_specs,
        recommended=recommended,
    )

    return {
        "found": True,
        "frame_punishable": True,
        "character": cslug,
        "character_ja": char_info["display_name_ja"],
        "punish_window_f": window,
        "window_description": window_desc,
        "current_position": current_position,
        "movement_profile": {
            "fwd_walk_spd": mov.fwd_walk_spd,
            "bwd_walk_spd": mov.bwd_walk_spd,
            "fwd_dash_f": mov.fwd_dash_f,
            "bwd_dash_f": mov.bwd_dash_f,
            "fwd_dash_dist": mov.fwd_dash_dist,
            "jump_in_connect_f": mov.jump_in_connect_f,
            "jump_pre_air_land": f"{mov.jump_pre_f}+{mov.jump_air_f}+{mov.jump_land_f}",
        },
        "drive_bars": drive_bars,
        "super_bars": super_bars,
        "target_hp": hp_val,
        "opponent_profile": {
            "character_slug": opp_profile.character_slug,
            "character_ja": opp_profile.character_ja,
            "body_size": opp_profile.body_size,
            "height_class": opp_profile.height_class,
            "stance": opp_profile.stance,
        },
        "blocked_lookup": resolved_blocked,
        "recommended_plan": recommended,
        "plans": plans,
        "infeasible_setups": infeasible_specs,
        "candidate_kind": "timing_and_route_candidates",
        "summary": summary,
    }
