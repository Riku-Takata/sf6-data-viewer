"""SF6 リーサル判定サービス (3層分離 + BO許容 + 画面位置厳格分離 + 相手体格/姿勢 + 方式B聞き返し)。

`01_artifacts/lethal.py` (v1.1 / エンジン v1.8) の思想を継承・拡張し、
以下の3層を厳格に分離して決定論でリーサル可否を判定する:

  Tier 1a  登録コンボ (バーンアウトなし)
  Tier 1b  登録コンボ (バーンアウト覚悟: 最終ドライブ消費前の残D > 0)
  Tier 1c  テンプレート展開 (`template_expansion`: 始動接続のみフレーム計算)
  Tier 2   verified リンク再構成 (Branch-and-Bound + ジャグル状態機械 + 時間予算)
  Tier 3   candidate リンク込み (`include_candidates=True` 時のみ、参考表示)

さらに、必須条件（キャラ・目標HP・ゲージ状況）が不足している質問に対しては、
方式B（不足条件を1回で聞き返しつつ、キャラ特定済みならフルゲージ時の中央／端目安を1行添える）
による確認メッセージを返す `build_lethal_clarification()` を提供する。
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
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
    DRC_COST,
    RAW_DR_COST,
    _combo_damage_for_query,
    build_jp_label_map,
    evaluate_route_cost,
    format_route_readable,
    hit_compatible,
    normalize_hit_state,
    resolve_notation_in_master,
)
from sf6_engine.damage_engine import (
    ENGINE_VERSION,
    build_master_index,
    calculate_combo_damage,
    combo_extra_hits_of,
    drive_cost_of,
    parse_hit_list,
    resolve_move_row,
    sa_cost_of,
)
from sf6_engine.juggle_model import (
    MoveJuggleProfile,
    build_link_position_map,
    is_projectile_or_install_super,
    is_super_terminating,
    link_allowed_for_position,
    step_juggle_state,
)
from sf6_engine.macro_nodes import extract_macro_nodes, synthesize_macro_routes
from sf6_engine.spacing_model import SpacingModel, spacing_caution, spacing_hint
from sf6_engine.store.memory_store import SF6DataStore, get_store

_JUGGLE_INT_RE = re.compile(r"\[?(\d+)")

_RESOURCE_PRECONDITION_KEYS = (
    "denjin", "windclad", "drink", "medal", "flame_stock", "poison", "crest",
    "fuha", "bomb", "install", "stock",
)

_CORNER_ONLY_POSITIONS = frozenset({"corner", "near_corner", "wall_splat", "stun"})


def _parse_juggle_num(val: Any) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str):
        m = _JUGGLE_INT_RE.match(val.strip())
        if m:
            return int(m.group(1))
    return 0


def _resolve_target_hp(
    store: SF6DataStore,
    target_hp: int | None,
    hp_percent: float | None,
    opponent_character: str | None,
) -> tuple[int | None, str]:
    """絶対HP または 割合% + 相手キャラ最大体力から目標HPを算出する。"""
    if target_hp is not None and target_hp > 0:
        return int(target_hp), f"{int(target_hp):,}"

    if hp_percent is not None and hp_percent > 0:
        max_hp = 10000
        opp_label = "標準(10,000)"
        if opponent_character:
            opp_info = store.resolve_character(opponent_character)
            if opp_info:
                opp_master = store.get_master(opp_info["miner_slug"])
                hp_val = ((opp_master or {}).get("character_data") or {}).get("hp")
                if isinstance(hp_val, (int, float)) and hp_val > 0:
                    max_hp = int(hp_val)
                    opp_label = f"{opp_info['display_name_ja']}({max_hp:,})"
        computed = round(max_hp * (float(hp_percent) / 100.0))
        return computed, f"{computed:,}（{opp_label}の{hp_percent:g}%）"

    return None, ""


def _tier1_search(
    combos_bundle: dict[str, Any],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    jp_map: dict[str, str],
    opp_profile: OpponentQueryProfile,
    *,
    starter: str | None,
    hit_state: str,
    drive_bars: float,
    super_bars: int,
    position: str,
    prefer_ca: bool,
    allow_burnout: bool,
    after_perfect_parry: bool,
    medal_level: int | None,
    exclude_resource_gated: bool,
) -> tuple[list[dict[str, Any]], int]:
    variants, primary = master_index
    followup_index = build_followup_index(primary)
    out: list[dict[str, Any]] = []
    excluded_by_opponent = 0

    for c in combos_bundle.get("combos") or []:
        rt = c.get("record_type")
        if rt and rt != "template_expansion":
            continue
        is_exp = rt == "template_expansion"
        moves = c.get("moves") or []
        if not moves or contains_non_playable_move(c.get("character") or "", moves):
            continue
        vr = validate_combo_record(
            c,
            c.get("character") or "",
            master_index,
            followup_index=followup_index,
        )
        if vr.is_rejected or vr.is_needs_review:
            continue
        if starter and moves[0] != starter:
            continue
        if not hit_compatible(c.get("starter_condition"), hit_state):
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

        if exclude_resource_gated and any(
            any(rk in p.lower() for rk in _RESOURCE_PRECONDITION_KEYS)
            for p in nc.clean_preconditions
            if not (medal_level is not None and "medal" in p.lower())
        ):
            continue

        ltypes = [l.get("link_type", "link") for l in (c.get("links") or [])]
        cost = evaluate_route_cost(
            moves,
            ltypes,
            variants,
            primary,
            available_drive=drive_bars,
            available_super=super_bars,
        )
        if cost is None:
            continue
        if not cost["no_burnout_ok"] and not (allow_burnout and cost["burnout_ok"]):
            continue

        dmg, used_medal = _combo_damage_for_query(
            c,
            master_json,
            scaling_system,
            master_index,
            hit_state=hit_state,
            prefer_ca=prefer_ca,
            medal_level=medal_level,
        )
        if dmg is None:
            continue

        out.append({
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
            "side_switch": nc.side_switch,
            "preconditions": nc.clean_preconditions,
            "execution_note": vr.execution_note,
            "difficulty": vr.difficulty,
            "execution_tags": list(vr.execution_tags),
            "source_trust": vr.source_trust,
            "opponent_caution": opp_caution,
            "has_structured_opponent_meta": nc.has_structured_opponent_meta,
            "expansion": is_exp,
            "expanded_from": c.get("expanded_from"),
            "spec_reason": c.get("spec_reason"),
            "medal_level": used_medal,
        })

    # 同一ムーブ列が登録済みにもあれば template_expansion を落とす
    rec_seqs = {tuple(r["moves"]) for r in out if not r["expansion"]}
    out = [r for r in out if not (r["expansion"] and tuple(r["moves"]) in rec_seqs)]
    out.sort(
        key=lambda r: (
            -r["damage"],
            1 if r["requires_burnout"] else 0,
            r["drive_cost"] + r["super_cost"],
        )
    )
    return out, excluded_by_opponent


def _tier2_search(
    links_bundle: dict[str, Any],
    combos_bundle: dict[str, Any] | None,
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    jp_map: dict[str, str],
    *,
    miner_slug: str,
    target_hp: int,
    starter: str | None,
    hit_state: str,
    drive_bars: float,
    super_bars: int,
    position: str,
    prefer_ca: bool,
    allow_burnout: bool,
    after_perfect_parry: bool,
    include_candidates: bool,
    max_depth: int,
    time_budget_ms: int,
    macro_covered_supers: set[str] | None = None,
    edge_priority: dict[tuple[str, str, str], int] | None = None,
    node_budget: int | None = None,
    excluded_sequences: set[tuple[str, ...]] | None = None,
    search_stats: dict[str, Any] | None = None,
    require_hit_evidence: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Branch-and-Bound + 多段ジャグル状態機械 + SA終了ガード + 位置別リンク制約による再構成探索。"""
    variants, primary = master_index
    link_pos_map = build_link_position_map(combos_bundle)
    links = links_bundle.get("links") or []
    edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    verified_self_loops: set[str] = set()
    launches_when_cancelled = set(
        ((master_json.get("corrections") or {}).get("links") or {}).get("launches_when_cancelled") or []
    )
    _kd_re = re.compile(r"\b(?:H?KD|Launch|Crumple|Stagger|Spin)\b", re.IGNORECASE)
    _num_re = re.compile(r"([+-]?\d+)")
    _startup_re = re.compile(r"(\d+)(?:\s*\(\s*(\d+)\s*\))?")
    _stagger_adv_re = re.compile(r"([+-]\d+)\s+Stagger", re.IGNORECASE)

    def _p_int(val: Any) -> int | None:
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        m = _num_re.fullmatch(str(val or "").strip())
        return int(m.group(1)) if m else None

    for lk in links:
        conf = lk.get("confidence")
        if not (conf == "verified" or (include_candidates and conf == "candidate")):
            continue
        frm, to = lk.get("from", ""), lk.get("to", "")
        if is_non_playable_move(miner_slug, frm) or is_non_playable_move(miner_slug, to):
            continue
        if not link_allowed_for_position(lk, position, link_pos_map):
            continue
        # 汚染リンク（'/' 誤展開由来の接続不能 ground_normal link / キャンセル不可技 cancel / 地上通常技生DR）を除外
        r_from = primary.get(frm)
        lt = lk.get("link_type", "link")
        if r_from and (r_from.get("category") or "").lower() == "ground_normal":
            cancels = [str(x).strip() for x in (r_from.get("cancel_routes") or []) if str(x).strip()]
            if lt == "cancel" and cancels == ["-"]:
                continue
            ha_raw = str((r_from.get("frame") or {}).get("hit_adv") or "")
            pa_raw = str((r_from.get("frame") or {}).get("punish_adv") or "")
            is_kd = bool(_kd_re.search(ha_raw) or _kd_re.search(pa_raw))
            if lt == "raw_drive_rush" and not is_kd:
                continue
        edges[frm].append(lk)
        if conf == "verified" and frm == to:
            verified_self_loops.add(frm)

    if edge_priority:
        for outgoing in edges.values():
            outgoing.sort(key=lambda edge: edge_priority.get(
                (edge["from"], edge["to"], edge.get("link_type", "link")), len(edge_priority)
            ))

    starters = (
        [starter]
        if starter
        else sorted({
            lk["from"] for lk in links
            if lk.get("confidence") == "verified"
            # 派生技だけを単独で始動にはできない
            and not (launches_when_cancelled and "~" in lk["from"])
        })
    )

    hit_count: dict[str, int] = {}
    move_dmg: dict[str, int] = {}
    juggle_profiles: dict[str, MoveJuggleProfile] = {}
    for notation, row in primary.items():
        hv = row.get("hit_values")
        hits = (
            hv
            if (hv is not None and row.get("hit_values_for_damage") == row.get("damage"))
            else parse_hit_list(row.get("damage"))
        )
        hit_count[notation] = max(1, len(hits)) if hits is not None else 1
        move_dmg[notation] = sum(hits) if hits else 0
        juggle_profiles[notation] = MoveJuggleProfile.from_master_row(row)

    # Key evidence by the route up to contact, including rush and cancel inputs.
    # A hit annotation from a different prefix cannot establish this contact.
    partial_moves = {
        name for name, row in primary.items() if (row.get("properties") or {}).get("partial_hit")
    }
    hit_evidence = defaultdict(dict)
    if require_hit_evidence:
        for record in (combos_bundle or {}).get("combos", []):
            sequence = record.get("moves") or []
            types = tuple(link.get("link_type", "link") for link in record.get("links") or [])
            constraints = normalize_combo_constraints(record)
            usable = (
                record.get("validation_status") == "verified"
                and not record.get("record_type")
                and normalize_hit_state(record.get("starter_condition")) == hit_state
                and constraints.position in {"any", position}
                and constraints.spacing == constraints.stance == constraints.body_size
                    == constraints.height == constraints.crouch_hurtbox == "any"
                and not (constraints.specific_characters or constraints.excluded_characters)
                and not record.get("resource_requirements")
                and all(tag in {"any", "anywhere", position} for tag in record.get("preconditions") or [])
                and len(types) == len(sequence) - 1
            )
            for i, move in enumerate(sequence):
                override = (record.get("move_overrides") or {}).get(str(i)) or {}
                stages = override.get("hits_connected")
                if not isinstance(stages, list) or not stages or any(
                    type(stage) is not int or not 1 <= stage <= hit_count.get(move, 1) for stage in stages
                ) or stages != sorted(set(stages)):
                    continue
                if len(stages) < hit_count.get(move, 1):
                    partial_moves.add(move)
                if not usable:
                    continue
                key = (tuple(sequence[:i + 1]), types[:i])
                evidence = hit_evidence[key].setdefault(tuple(stages), {"records": set(), "next": set()})
                evidence["records"].add(record["combo_id"])
                if i < len(types):
                    evidence["next"].add((sequence[i + 1], types[i]))

    contacts_excluded = 0

    def contact(moves: list[str], types: list[str]) -> tuple[int, ...]:
        evidence = hit_evidence.get((tuple(moves), tuple(types)), {})
        return next(iter(evidence)) if len(evidence) == 1 else ()

    def transition(
        airborne: bool,
        jc: int,
        notation: str,
        *,
        row: dict[str, Any] | None = None,
        step_hit_state: str = "normal",
        next_link: str | None = None,
        stages: tuple[int, ...] = (),
    ) -> tuple[bool, int] | None:
        prof = juggle_profiles.get(notation)
        if prof is None:
            return airborne, jc
        return step_juggle_state(
            airborne,
            jc,
            prof,
            hit_count.get(notation, 1),
            row=row if row is not None else primary.get(notation),
            hit_state=step_hit_state,
            next_link=next_link,
            hit_indices=tuple(stage - 1 for stage in stages) if stages else None,
        )

    normal_dmg = sorted(
        (d for n, d in move_dmg.items() if not sa_cost_of(primary.get(n))),
        reverse=True,
    )
    super_dmg = max(
        (d for n, d in move_dmg.items() if sa_cost_of(primary.get(n))),
        default=0,
    )
    rates = [int(r["general_pct"]) for r in (scaling_system.get("hit_count_scaling") or [])] or [
        100, 100, 80, 70, 60, 50, 40, 30, 20, 10
    ]

    def rate(idx: int) -> float:
        return (rates[idx] if idx < len(rates) else 10) / 100.0

    def bound(total: int, idx: int, depth: int, supers_used: int) -> float:
        rem = max_depth - depth
        if rem <= 0:
            return float(total)
        r = rate(idx)
        extra = sum(normal_dmg[:rem]) * r
        if not supers_used:
            extra = max(
                extra,
                super_dmg * max(r, 0.5) + (sum(normal_dmg[: rem - 1]) * r if rem > 1 else 0.0),
            )
        return total + extra

    _cache: dict[tuple[tuple[str, ...], tuple[str, ...]], int | None] = {}

    def eval_dmg(moves: list[str], ltypes: list[str]) -> int | None:
        key = (tuple(moves), tuple(ltypes))
        if key not in _cache:
            overrides = {
                str(i): {"hits_connected": list(stages)}
                for i, move in enumerate(moves)
                if require_hit_evidence and move in partial_moves
                if (stages := contact(moves[:i + 1], ltypes[:i]))
            }
            res = calculate_combo_damage(
                moves,
                master_json,
                scaling_system,
                ltypes,
                move_overrides=overrides,
                hit_state=hit_state,
                after_perfect_parry=after_perfect_parry,
                prefer_ca=prefer_ca,
                master_index=master_index,
            )
            _cache[key] = res["total"] if res else None
        return _cache[key]

    def is_special_or_di(notation: str, row: dict[str, Any]) -> bool:
        return (row.get("category") or "").lower() in ("special", "super") or notation == "HPHK"

    def step_drive(edge: dict[str, Any], to_row: dict[str, Any]) -> float:
        lt = edge.get("link_type", "link")
        ld = DRC_COST if lt == "drive_rush_cancel" else RAW_DR_COST if lt == "raw_drive_rush" else 0.0
        return ld + drive_cost_of(to_row)

    def can_spend_drive(rem_drive: float, cost_d: float) -> tuple[bool, float]:
        if cost_d <= 0:
            return True, rem_drive
        if not allow_burnout:
            return (cost_d <= rem_drive + 1e-9), rem_drive - cost_d
        return (rem_drive > 1e-9), rem_drive - cost_d

    deadline = time.monotonic() + (time_budget_ms / 1000.0)
    timed_out = False
    best: dict[str, Any] = {"damage": -1, "moves": None, "link_types": None, "cost": None}
    lethal_paths: list[dict[str, Any]] = []
    seen_routes: set[tuple[str, ...]] = set()
    node_visits = 0

    def feasible_edges(
        moves: list[str],
        ltypes: list[str],
        rem_drive: float,
        super_used: int,
        supers_used: int,
        pre_airborne: bool,
        pre_jc: int,
        specials_used: dict[str, int],
        install_active: bool,
    ):
        nonlocal contacts_excluded
        last_mv = moves[-1]
        last_row = resolve_move_row(last_mv, variants, primary, prefer_ca=prefer_ca)
        # シネマティック SA (SA3/CA 等) および Layer B マクロで原子的管理される SA は
        # 素の辺単位 DFS で追撃しない（地上SA2と空中専用追撃の誤結合を防止）
        if is_super_terminating(miner_slug, last_mv, last_row):
            return
        if macro_covered_supers and last_mv in macro_covered_supers:
            return

        # SF6 仕様: CH/PC 補正 (+2F/+4F) は始動1段目のみ適用。
        # 2段目以降は通常ヒット扱い（ただし DRC/生DR 直後の通常技のみ +4F = PC 相当を許可）。
        if len(moves) == 1:
            eff_hit = hit_state
        elif ltypes and ltypes[-1] in ("drive_rush_cancel", "raw_drive_rush"):
            eff_hit = "punish_counter"
        else:
            eff_hit = "normal"

        last_step_hit = hit_state if len(moves) == 1 else "normal"
        last_cat = ((last_row or {}).get("category") or "").lower()
        last_stages = contact(moves, ltypes) if require_hit_evidence and last_mv in partial_moves else ()

        for e in edges.get(last_mv, []):
            to_mv = e["to"]
            lt = e.get("link_type", "link")
            if last_stages:
                continuations = hit_evidence[(tuple(moves), tuple(ltypes))][last_stages]["next"]
                if (to_mv, lt) not in continuations:
                    contacts_excluded += 1
                    continue
            to_stages = ()
            if require_hit_evidence and to_mv in partial_moves:
                to_stages = contact(moves + [to_mv], ltypes + [lt])
                if not to_stages:
                    contacts_excluded += 1
                    continue
            # 非現実的な同一通常技の連続ループを抑制:
            # - 設置SA中の必殺技: 最大3回
            # - DRC 経由の通常技ループ (例: 5HK > DRC > 5HK > DRC > 5HK): D3消費を伴うため最大3回許可
            # - それ以外: verified 自己ループを含め最大2回
            if to_mv == last_mv and to_mv not in verified_self_loops and not install_active:
                continue
            if (install_active and to_mv in specials_used) or lt == "drive_rush_cancel":
                max_repeat = 3
            else:
                max_repeat = 2
            if moves.count(to_mv) >= max_repeat:
                continue
            cond = (e.get("conditions") or {}).get("hit_type", "normal")
            if not hit_compatible(cond, eff_hit):
                # 元コンボの starter_condition (PC) が全辺へコピーされた DB データの救済:
                # DRC (D3) および必殺技/浮き後からの生DR (D1) は中段でも接続可能
                if lt == "drive_rush_cancel":
                    pass
                elif lt == "raw_drive_rush" and (last_cat == "special" or pre_airborne):
                    pass
                else:
                    continue
            row = resolve_move_row(to_mv, variants, primary, prefer_ca=prefer_ca)
            if row is None:
                continue
            if is_special_or_di(to_mv, row):
                # 通常は必殺技1回まで。ただし設置弾/インストールSA発動中は同一必殺技を最大3回まで許可 (例: Ed 623HPx3)
                sp_cap = 3 if (install_active and (row.get("category") or "").lower() == "special") else 1
                if specials_used.get(to_mv, 0) >= sp_cap:
                    continue
            # last_mv のジャグル遷移を実際の次リンク種別 (cancel/drc/link) 付きで評価
            post_last = transition(
                pre_airborne,
                pre_jc,
                last_mv,
                row=last_row,
                step_hit_state=last_step_hit,
                next_link=lt,
                stages=last_stages,
            )
            if post_last is None:
                continue
            if e.get("ground_only") and (pre_airborne or post_last[0]):
                continue
            if e.get("air_only") and not (pre_airborne or post_last[0]):
                continue
            # 状態機械は多段通常技のキャンセルを地上維持とみなすが、実際には浮く技がある
            # (サガット 4HP)。浮いた相手に、空中では当たらない通常技をつながない
            if launches_when_cancelled and not (pre_airborne or post_last[0]):
                launched = bool(launches_when_cancelled.intersection(moves[:-1]))
                if (launched and lt in ("link", "drive_rush_cancel") and last_cat == "ground_normal"
                        and (row.get("category") or "").lower() == "ground_normal"
                        and max(juggle_profiles[to_mv].air_limit) < 1):
                    continue
                # 必殺技の後の生ラッシュが間に合うのは、相手が浮いているときだけ
                if not launched and lt == "raw_drive_rush" and last_cat == "special":
                    continue
            # A graph edge may come from a different setup. Use the current
            # route's hit advantage for an ordinary grounded link.
            if (lt == "link" and not last_stages and not pre_airborne and not post_last[0]
                    and last_cat == "ground_normal"
                    and (row.get("category") or "").lower() == "ground_normal"
                    and "~" not in to_mv):
                frame = (last_row or {}).get("frame") or {}
                advantage = _p_int(frame.get("hit_adv"))
                startup = _startup_re.fullmatch(str((row.get("frame") or {}).get("startup")).strip())
                if advantage is not None and startup:
                    # For a two-hit notation such as 10(12), stage 2 first
                    # makes contact on 12, not on the first active frame.
                    startup_frames = int(startup.group(1))
                    if to_stages and to_stages[0] > 1:
                        if to_stages[0] != 2 or not startup.group(2):
                            contacts_excluded += 1
                            continue
                        startup_frames = int(startup.group(2))
                    if last_step_hit == "punish_counter":
                        punish_raw = str(frame.get("punish_adv") or "").strip()
                        stagger = _stagger_adv_re.fullmatch(punish_raw)
                        punish_adv = int(stagger.group(1)) if stagger else _p_int(punish_raw)
                        advantage = punish_adv if punish_adv is not None else advantage + 4
                    elif last_step_hit == "counter_hit":
                        advantage += 2
                    if ltypes and ltypes[-1] in ("drive_rush_cancel", "raw_drive_rush"):
                        advantage += 4
                    if advantage < startup_frames:
                        continue
            # to_mv がこの時点でヒット可能かを仮評価（最終段として成立するかも確認）
            if transition(post_last[0], post_last[1], to_mv, row=row, stages=to_stages) is None:
                continue
            d = step_drive(e, row)
            ok_d, next_rem_d = can_spend_drive(rem_drive, d)
            if not ok_d:
                continue
            s = sa_cost_of(row)
            ns = 1 if s else 0
            if super_used + s > super_bars or supers_used + ns > 1:
                continue
            yield e, row, d, next_rem_d, s, ns, post_last

    def dfs(
        moves: list[str],
        ltypes: list[str],
        drive_used: float,
        rem_drive: float,
        super_used: int,
        supers_used: int,
        idx: int,
        total: int | None,
        airborne: bool,
        jc: int,
        specials_used: dict[str, int],
        install_active: bool,
    ) -> None:
        nonlocal timed_out, node_visits
        if node_budget is not None and node_visits >= node_budget:
            timed_out = True
            return
        node_visits += 1
        if node_visits % 128 == 0 and time.monotonic() > deadline:
            timed_out = True
            return
        if timed_out or total is None:
            return

        key = tuple(moves)
        if len(moves) >= 2 and (not excluded_sequences or key not in excluded_sequences):
            if total > best["damage"]:
                best.update({
                    "damage": total,
                    "moves": list(moves),
                    "link_types": list(ltypes),
                    "drive_cost": round(drive_used, 2),
                    "super_cost": super_used,
                    "requires_burnout": drive_used > drive_bars + 1e-9,
                })
            if total >= target_hp and key not in seen_routes:
                seen_routes.add(key)
                lethal_paths.append({
                    "moves": list(moves),
                    "link_types": list(ltypes),
                    "route": format_route_readable(moves, ltypes, variants, primary, jp_map),
                    "damage": total,
                    "drive_cost": round(drive_used, 2),
                    "super_cost": super_used,
                    "requires_burnout": drive_used > drive_bars + 1e-9,
                })

        if len(moves) >= max_depth:
            return
        if bound(total, idx, len(moves), supers_used) <= best["damage"]:
            return

        for e, row, d, next_rem_d, s, ns, state in feasible_edges(
            moves, ltypes, rem_drive, super_used, supers_used, airborne, jc, specials_used, install_active
        ):
            nm = moves + [e["to"]]
            nlt = ltypes + [e.get("link_type", "link")]
            ntotal = eval_dmg(nm, nlt)
            nsu = dict(specials_used)
            if is_special_or_di(e["to"], row):
                nsu[e["to"]] = nsu.get(e["to"], 0) + 1
            next_install = install_active or is_projectile_or_install_super(miner_slug, e["to"], row)
            step_inc = combo_extra_hits_of(row)
            dfs(
                nm, nlt, drive_used + d, next_rem_d, super_used + s, supers_used + ns,
                idx + step_inc, ntotal, state[0], state[1], nsu, next_install,
            )
            if timed_out:
                return

    for st_mv in starters:
        if timed_out:
            break
        if require_hit_evidence and st_mv in partial_moves and not contact([st_mv], []):
            contacts_excluded += 1
            continue
        row = resolve_move_row(st_mv, variants, primary, prefer_ca=prefer_ca)
        if row is None:
            continue
        d0 = drive_cost_of(row)
        ok_d, rem0 = can_spend_drive(float(drive_bars), d0)
        s0 = sa_cost_of(row)
        if not ok_d or s0 > super_bars:
            continue
        total0 = eval_dmg([st_mv], [])
        inc0 = 1  # 追加補正はコンボに組み込んだときだけで、始動技には掛からない
        init_sp = {st_mv: 1} if is_special_or_di(st_mv, row) else {}
        init_inst = is_projectile_or_install_super(miner_slug, st_mv, row)
        dfs(
            [st_mv], [], d0, rem0, s0, 1 if s0 else 0, inc0, total0,
            False, 0, init_sp, init_inst,
        )

    if best["moves"]:
        best["route"] = format_route_readable(best["moves"], best["link_types"], variants, primary, jp_map)
        if require_hit_evidence:
            best["hit_evidence"] = []
            for i, move in enumerate(best["moves"]):
                if move not in partial_moves:
                    continue
                key = (tuple(best["moves"][:i + 1]), tuple(best["link_types"][:i]))
                stages = next(iter(hit_evidence[key]))
                best["hit_evidence"].append({
                    "move": move, "index": i, "hits_connected": list(stages),
                    "records": sorted(hit_evidence[key][stages]["records"]),
                })

    spacing = SpacingModel.from_master(master_json)
    if spacing:
        for r in ([best] if best["moves"] else []) + lethal_paths:
            r["spacing"] = spacing.assess(r["moves"], r["link_types"])

    # 間合いの上で届かない見込みのルートは、消さずに後ろへ回す
    lethal_paths.sort(
        key=lambda r: (
            1 if spacing_caution(r) else 0,
            1 if r["requires_burnout"] else 0,
            -r["damage"],
            r["drive_cost"] + r["super_cost"],
        )
    )
    if search_stats is not None:
        search_stats.update(nodes=node_visits, budget_exhausted=timed_out)
        if require_hit_evidence:
            search_stats["hit_context_exclusions"] = contacts_excluded
    return best, lethal_paths, timed_out


# ============================================================
# 方式B: 不足条件の聞き返し + フルゲージ時の中央/端1行目安
# ============================================================

def build_lethal_clarification(
    intent: dict[str, Any],
    *,
    store: SF6DataStore | None = None,
) -> dict[str, Any] | None:
    """リーサル判定に必要な必須情報が不足している場合、方式Bの聞き返しを返す。

    不足していない場合は `None` を返す。
    聞き返し対象:
      - 使用キャラ (`chara`) が未指定
      - 目標 HP (`target_hp` / `hp_percent`) が未指定
      - Dゲージ・SAゲージが両方とも未指定 (例: 「リュウで体力5500くらいでリーサル探したい」)
    """
    st = store or get_store()
    chara = intent.get("chara")
    has_hp = intent.get("target_hp") is not None or intent.get("hp_percent") is not None
    has_gauge = (
        intent.get("drive_bars") is not None
        or intent.get("super_bars") is not None
        or bool(intent.get("prefer_ca"))
    )
    has_pos = intent.get("position") is not None

    missing: list[str] = []
    if not chara:
        missing.append("character")
    if not has_hp:
        missing.append("target_hp")
    if not has_gauge:
        missing.append("gauge")
    if not has_pos:
        missing.append("position")

    # キャラ・HP・ゲージが揃っていればそのまま実行 (位置未指定でも中央/端を分離表示して回答可能)
    if chara and has_hp and has_gauge:
        return None

    char_info = st.resolve_character(chara) if chara else None
    char_ja = char_info["display_name_ja"] if char_info else None
    hp_val, hp_label = _resolve_target_hp(
        st,
        intent.get("target_hp"),
        intent.get("hp_percent"),
        intent.get("opponent_chara"),
    )

    known_parts: list[str] = []
    if char_ja:
        known_parts.append(f"使用キャラ: {char_ja}")
    if hp_label:
        known_parts.append(f"目標HP: {hp_label}")
    if intent.get("starter"):
        known_parts.append(f"始動: {intent['starter']}")
    if intent.get("position"):
        known_parts.append(f"位置: {POSITION_LABELS_JA.get(intent['position'], intent['position'])}")

    header = "【リーサル判定：追加条件の確認】"
    if known_parts:
        header += f"（{' / '.join(known_parts)}）"

    lines = [header]

    # 方式B: キャラとHPが分かっていれば、フルゲージ (D6/SA3) 時の中央・端の1行目安を添える
    preview: dict[str, int | None] | None = None
    if char_info and hp_val is not None:
        mslug = char_info["miner_slug"]
        cslug = char_info["capcom_slug"]
        master_json = st.get_master(mslug)
        combos_bundle = st.get_combos_bundle(mslug)
        if master_json and combos_bundle:
            midx = build_master_index(master_json)
            sc = st.get_scaling_system()
            jp_map = build_jp_label_map(st, cslug)
            opp_prof = resolve_opponent_profile(
                st,
                opponent_character=intent.get("opponent_chara"),
                opponent_body_size=intent.get("opponent_body_size"),
                opponent_height=intent.get("opponent_height"),
                opponent_stance=intent.get("opponent_stance"),
            )
            hit_norm = normalize_hit_state(intent.get("hit_state"))
            resolved_st = (
                resolve_notation_in_master(intent["starter"], master_json, capcom_slug=cslug, store=st)
                if intent.get("starter")
                else None
            )
            mid_list, _ = _tier1_search(
                combos_bundle, master_json, sc, midx, jp_map, opp_prof,
                starter=resolved_st, hit_state=hit_norm, drive_bars=6.0, super_bars=3,
                position="midscreen", prefer_ca=False, allow_burnout=True,
                after_perfect_parry=bool(intent.get("after_perfect_parry")),
                medal_level=intent.get("medal_level"), exclude_resource_gated=False,
            )
            cor_list, _ = _tier1_search(
                combos_bundle, master_json, sc, midx, jp_map, opp_prof,
                starter=resolved_st, hit_state=hit_norm, drive_bars=6.0, super_bars=3,
                position="corner", prefer_ca=False, allow_burnout=True,
                after_perfect_parry=bool(intent.get("after_perfect_parry")),
                medal_level=intent.get("medal_level"), exclude_resource_gated=False,
            )
            mid_max = mid_list[0]["damage"] if mid_list else None
            cor_max = cor_list[0]["damage"] if cor_list else None
            preview = {"midscreen_max": mid_max, "corner_max": cor_max}

            def _fmt_prev(label: str, dmg: int | None) -> str:
                if dmg is None:
                    return f"{label}: 該当なし"
                tag = "圏内" if dmg >= hp_val else f"あと{hp_val - dmg:,}不足"
                return f"{label} 最大 **{dmg:,}**（{tag}）"

            lines.append(
                f"※参考（フルゲージ D6/SA3・{hit_norm} 登録コンボ目安）: "
                f"{_fmt_prev('画面中央', mid_max)} / {_fmt_prev('画面端', cor_max)}"
            )

    lines.append("正確に判定するため、不足している条件を返信してください（`!sf6` なしでそのまま返信OKです）：")
    if "character" in missing:
        lines.append("- **使用キャラ**（必須 / 例: `リュウ`）")
    if "target_hp" in missing:
        lines.append("- **相手の残り体力**（必須 / 例: `HP5500`・`体力3割`）")
    if "gauge" in missing:
        lines.append("- **ゲージ状況**（Dゲージ本数・SAゲージ・CA可否 / 例: `D4 SA3 CAあり`・`ノーゲージ`）")
    if "position" in missing:
        lines.append("- **画面位置**（`中央` / `画面端` / `端背負い`）")
    lines.append("- （任意）**始動技・ヒット状況**（パニカン等）・**相手キャラ／体格・立ちしゃがみ**（例: `相手ザンギ`・`しゃがみ`）")

    example = "D4 SA3 画面端 パニカン 相手ザンギ" if char_ja else "リュウ D4 SA3 画面端 パニカン 相手ザンギ"
    lines.append(f"返信例: `{example}`")

    return {
        "needs_clarification": True,
        "missing_fields": missing,
        "preview": preview,
        "summary": "\n".join(lines),
    }


# ============================================================
# 公開 API: check_lethal
# ============================================================

def check_lethal(
    character: str,
    *,
    target_hp: int | None = None,
    hp_percent: float | None = None,
    opponent_character: str | None = None,
    opponent_body_size: str | None = None,
    opponent_height: str | None = None,
    opponent_stance: str | None = None,
    starter: str | None = None,
    hit_state: str = "normal",
    drive_bars: float = 6.0,
    super_bars: int = 3,
    position: str = "anywhere",
    prefer_ca: bool = False,
    allow_burnout: bool = True,
    after_perfect_parry: bool = False,
    medal_level: int | None = None,
    exclude_resource_gated: bool = False,
    include_recombination: bool = True,
    include_candidates: bool = False,
    max_depth: int = 10,
    time_budget_ms: int = 2500,
    top_k: int = 3,
    store: SF6DataStore | None = None,
) -> dict[str, Any]:
    """3層分離＋BO許容＋画面位置厳格分離＋相手体格/姿勢対応の決定論リーサル判定を実行する。"""
    st = store or get_store()
    char_info = st.resolve_character(character)
    if not char_info:
        return {"found": False, "message": f"キャラクター '{character}' が見つかりません。"}

    hp_val, hp_label = _resolve_target_hp(st, target_hp, hp_percent, opponent_character)
    if hp_val is None:
        return {
            "found": False,
            "message": "目標HP（例: 残HP 3500 / 体力3割）を指定してください。",
        }

    mslug = char_info["miner_slug"]
    cslug = char_info["capcom_slug"]
    master_json = st.get_master(mslug)
    combos_bundle = st.get_combos_bundle(mslug)
    links_bundle = st.get_links_bundle(mslug) or {}
    if not master_json or not combos_bundle:
        return {
            "found": False,
            "character": cslug,
            "message": f"{char_info['display_name_ja']} のコンボ・リンクDBが見つかりません。",
        }

    hit_norm = normalize_hit_state(hit_state)
    master_index = build_master_index(master_json)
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

    # Tier 1: 登録コンボ + テンプレート展開
    t1_all, excluded_by_opponent = _tier1_search(
        combos_bundle,
        master_json,
        scaling,
        master_index,
        jp_map,
        opp_profile,
        starter=resolved_starter,
        hit_state=hit_norm,
        drive_bars=drive_bars,
        super_bars=super_bars,
        position=position,
        prefer_ca=prefer_ca,
        allow_burnout=allow_burnout,
        after_perfect_parry=after_perfect_parry,
        medal_level=medal_level,
        exclude_resource_gated=exclude_resource_gated,
    )
    t1_rec = [r for r in t1_all if not r["expansion"]]
    t1_exp = [r for r in t1_all if r["expansion"]]

    # 位置未指定 (anywhere) の場合、中央でも成立するルートと端限定ルートを厳格に区別する
    t1_rec_mid = [r for r in t1_rec if r["position"] not in _CORNER_ONLY_POSITIONS]
    t1_rec_no_bo = [r for r in t1_rec if r["damage"] >= hp_val and not r["requires_burnout"]]
    t1_rec_bo = [r for r in t1_rec if r["damage"] >= hp_val and r["requires_burnout"]]
    t1_exp_lethal = [r for r in t1_exp if r["damage"] >= hp_val]

    corner_only_warning = (
        position == "anywhere"
        and bool(t1_rec_no_bo or t1_rec_bo)
        and not any(r["position"] not in _CORNER_ONLY_POSITIONS for r in (t1_rec_no_bo + t1_rec_bo))
    )

    # Tier 2: verified リンク再構成 + 設置弾/インストールSAマクロ合成 (Layer B)
    recorded_seqs = {tuple(c["moves"]) for c in (combos_bundle.get("combos") or [])}
    t2_best: dict[str, Any] = {"damage": -1, "moves": None}
    t2_lethal: list[dict[str, Any]] = []
    t2_macro_routes: list[dict[str, Any]] = []
    t2_timed_out = False
    should_run_t2 = include_recombination and (not t1_rec_no_bo or resolved_starter is not None)
    if should_run_t2 and links_bundle:
        macro_nodes = extract_macro_nodes(mslug, master_json, combos_bundle, master_index)
        macro_covered_supers = {m.super_move for m in macro_nodes} if super_bars >= 1 else set()

        t2_best, raw_t2_lethal, t2_timed_out = _tier2_search(
            links_bundle,
            combos_bundle,
            master_json,
            scaling,
            master_index,
            jp_map,
            miner_slug=mslug,
            target_hp=hp_val,
            starter=resolved_starter,
            hit_state=hit_norm,
            drive_bars=drive_bars,
            super_bars=super_bars,
            position=position,
            prefer_ca=prefer_ca,
            allow_burnout=allow_burnout,
            after_perfect_parry=after_perfect_parry,
            include_candidates=False,
            max_depth=max_depth,
            time_budget_ms=time_budget_ms,
            macro_covered_supers=macro_covered_supers,
        )
        t2_lethal = [r for r in raw_t2_lethal if tuple(r["moves"]) not in recorded_seqs]

        if super_bars >= 1 and macro_nodes:
            t2_macro_routes = synthesize_macro_routes(
                miner_slug=mslug,
                master_json=master_json,
                combos_bundle=combos_bundle,
                links_bundle=links_bundle,
                scaling_system=scaling,
                master_index=master_index,
                jp_map=jp_map,
                drive_bars=drive_bars,
                super_bars=super_bars,
                position=position,
                hit_state=hit_norm,
                starter=resolved_starter,
                opp_profile=opp_profile,
                prefer_ca=prefer_ca,
                allow_burnout=allow_burnout,
                after_perfect_parry=after_perfect_parry,
                medal_level=medal_level,
                existing_move_seqs=recorded_seqs,
                time_budget_ms=min(time_budget_ms, 250),
                top_k=max(top_k * 2, 6),
            )
            seen_t2 = {tuple(r["moves"]) for r in t2_lethal}
            for mr in t2_macro_routes:
                if mr["damage"] > t2_best.get("damage", -1):
                    t2_best = {
                        "damage": mr["damage"],
                        "moves": list(mr["moves"]),
                        "link_types": list(mr["link_types"]),
                        "route": mr["route"],
                        "drive_cost": mr["drive_cost"],
                        "super_cost": mr["super_cost"],
                        "requires_burnout": mr["requires_burnout"],
                        "macro_source_combo_id": mr.get("macro_source_combo_id"),
                    }
                if mr["damage"] >= hp_val and tuple(mr["moves"]) not in seen_t2:
                    seen_t2.add(tuple(mr["moves"]))
                    t2_lethal.append(mr)
            t2_lethal.sort(
                key=lambda r: (
                    1 if spacing_caution(r) else 0,
                    0 if r.get("macro_source_combo_id") else 1,
                    1 if r.get("requires_burnout") else 0,
                    1 if r.get("opponent_caution") else 0,
                    -r["damage"],
                    r["drive_cost"] + r["super_cost"],
                )
            )

    # Tier 3: candidate 込み
    t3_best: dict[str, Any] = {"damage": -1, "moves": None}
    t3_lethal: list[dict[str, Any]] = []
    if include_candidates and links_bundle:
        t3_best, raw_t3_lethal, _ = _tier2_search(
            links_bundle,
            combos_bundle,
            master_json,
            scaling,
            master_index,
            jp_map,
            miner_slug=mslug,
            target_hp=hp_val,
            starter=resolved_starter,
            hit_state=hit_norm,
            drive_bars=drive_bars,
            super_bars=super_bars,
            position=position,
            prefer_ca=prefer_ca,
            allow_burnout=allow_burnout,
            after_perfect_parry=after_perfect_parry,
            include_candidates=True,
            max_depth=min(max_depth, 7),
            time_budget_ms=min(time_budget_ms, 1500),
        )
        t3_lethal = [r for r in raw_t3_lethal if tuple(r["moves"]) not in recorded_seqs]

    # 判定コード決定 (層・位置を絶対に混ぜない)
    corner_suffix = " ※画面端限定" if corner_only_warning else ""
    if t1_rec_no_bo:
        verdict = "LETHAL_RECORDED"
        verdict_ja = f"✅ リーサルあり（登録コンボ / バーンアウトなし{corner_suffix}）"
    elif t1_rec_bo:
        verdict = "LETHAL_RECORDED_BURNOUT"
        verdict_ja = f"✅ リーサルあり（登録コンボ / ※バーンアウト覚悟{corner_suffix}）"
    elif t1_exp_lethal:
        verdict = "LETHAL_TEMPLATE_EXPANSION"
        exp_corner = (
            " ※画面端限定"
            if position == "anywhere" and all(r["position"] in _CORNER_ONLY_POSITIONS for r in t1_exp_lethal)
            else ""
        )
        verdict_ja = f"⚠️ リーサル圏内（テンプレート展開：始動接続のみフレーム計算{exp_corner}）"
    elif t2_lethal:
        verdict = "LETHAL_RECOMBINED"
        verdict_ja = "⚠️ リーサル候補あり（verifiedリンク再構成：ルート自体は未登録のため距離・実戦要確認）"
    else:
        verdict = "NO_LETHAL"
        verdict_ja = "❌ リーサルなし（登録コンボ・テンプレート展開・verifiedリンク範囲内）"

    # 結論先行の決定論サマリー整形 (ADR-036 / Discord 1,900字安全枠内)
    char_ja = char_info["display_name_ja"]
    header_conds = [
        f"残HP {hp_label}",
        f"始動: {resolved_starter or '指定なし'}",
        f"ヒット: {hit_norm}",
        f"D{drive_bars:g}/SA{super_bars}",
        f"位置: {POSITION_LABELS_JA.get(position, position)}",
    ]
    if opp_profile.describe_ja():
        header_conds.append(f"相手: {opp_profile.describe_ja()}")
    if prefer_ca:
        header_conds.append("CA可")
    if after_perfect_parry:
        header_conds.append("ジャスパ後")
    if medal_level:
        header_conds.append(f"メダルLv{medal_level}")

    lines = [
        f"【リーサル判定】{char_ja}（{' / '.join(header_conds)}）",
        f"結論: **{verdict_ja}**",
    ]

    def _fmt_entry(r: dict[str, Any], label: str) -> list[str]:
        pos_tag = f"[{POSITION_LABELS_JA[r['position']]}]" if r.get("position") in _CORNER_ONLY_POSITIONS else ""
        ss_tag = "[位置入替]" if r.get("side_switch") else ""
        bo = " ※要BO" if r.get("requires_burnout") else ""
        cid = (
            f" [{r['combo_id']}]"
            if r.get("combo_id")
            else f" [マクロ出典:{r['macro_source_combo_id']}]"
            if r.get("macro_source_combo_id")
            else ""
        )
        entry_lines = [
            f"- {label}{pos_tag}{ss_tag} {r['route']}\n"
            f"  ダメージ: **{r['damage']}** / 消費: D{r['drive_cost']:g}・SA{r['super_cost']}{bo}{cid}"
        ]
        if r.get("preconditions"):
            entry_lines.append(f"  前提: {', '.join(r['preconditions'])}")
        if r.get("execution_note"):
            entry_lines.append(f"  実行注記: {r['execution_note']}")
        if r.get("opponent_caution"):
            entry_lines.append(f"  ⚠️ 相手条件注意: {r['opponent_caution']}")
        if hint := spacing_hint(r):
            entry_lines.append(f"  {hint}")
        return entry_lines

    shown_entries: list[dict[str, Any]] = []
    if t1_rec_no_bo:
        lines.append("\n■ 登録コンボ（BOなし）")
        for r in t1_rec_no_bo[:top_k]:
            shown_entries.append(r)
            lines.extend(_fmt_entry(r, "[登録]"))
    if t1_rec_bo:
        lines.append("\n■ 登録コンボ（BO覚悟）")
        for r in t1_rec_bo[:top_k]:
            shown_entries.append(r)
            lines.extend(_fmt_entry(r, "[登録/BO]"))
    if t1_exp_lethal and not t1_rec_no_bo:
        lines.append("\n■ テンプレート展開（始動接続はフレーム計算）")
        for r in t1_exp_lethal[:top_k]:
            shown_entries.append(r)
            lines.extend(_fmt_entry(r, "[展開]"))
    if t2_lethal and not (t1_rec_no_bo or t1_rec_bo):
        lines.append("\n■ verifiedリンク再構成・SAマクロ合成（未登録ルート）")
        for r in t2_lethal[:top_k]:
            tag = "[SAマクロ合成]" if r.get("macro_source_combo_id") else "[再構成]"
            lines.extend(_fmt_entry(r, tag))

    lines.append("\n■ 参考最大ダメージ")
    if position == "anywhere":
        if t1_rec_mid:
            lines.append(f"- 画面中央（登録最大）: {t1_rec_mid[0]['damage']}（{t1_rec_mid[0]['route']}）")
        else:
            lines.append("- 画面中央（登録最大）: 条件一致なし")
        if t1_rec and (not t1_rec_mid or t1_rec[0]["damage"] > t1_rec_mid[0]["damage"]):
            lines.append(f"- 画面端込み（登録最大）: {t1_rec[0]['damage']}（{t1_rec[0]['route']}）")
    elif t1_rec:
        lines.append(f"- 登録コンボ最大: {t1_rec[0]['damage']}（{t1_rec[0]['route']}）")
    else:
        lines.append("- 登録コンボ最大: 条件一致なし")
    if t1_exp:
        lines.append(f"- テンプレ展開最大: {t1_exp[0]['damage']}（{t1_exp[0]['route']}）")
    if t2_best.get("moves"):
        to_note = " ※時間上限到達" if t2_timed_out else ""
        lines.append(f"- verified再構成最大: {t2_best['damage']}（{t2_best['route']}）{to_note}")
        if hint := spacing_hint(t2_best):
            lines.append(f"  {hint}")

    if include_candidates and t3_best.get("moves"):
        lines.append(f"- [参考/candidate込み] 最大: {t3_best['damage']}（{t3_best['route']}）")
        if hint := spacing_hint(t3_best):
            lines.append(f"  {hint}")

    engine_ver = ENGINE_VERSION
    foot_notes = [f"計算基準: エンジン {engine_ver} / コンボ中ゲージ回収は未計上（保守側）"]
    if opp_profile.has_body_or_stance_filter and (
        not shown_entries or any(not r.get("has_structured_opponent_meta") for r in shown_entries)
    ):
        foot_notes.append(
            f"相手体格・身長・姿勢の可否はDB注記があるルートのみ自動判定（除外 {excluded_by_opponent} 件 / 未記載ルートは体格依存未検証）"
        )
    lines.append("※" + "。".join(foot_notes) + "。")

    return {
        "found": True,
        "character": cslug,
        "character_ja": char_ja,
        "target_hp": hp_val,
        "starter": resolved_starter,
        "hit_state": hit_norm,
        "position": position,
        "opponent": opp_profile.describe_ja(),
        "excluded_by_opponent": excluded_by_opponent,
        "corner_only_lethal": corner_only_warning,
        "verdict": verdict,
        "verdict_ja": verdict_ja,
        "is_lethal_recorded": bool(t1_rec_no_bo or t1_rec_bo),
        "is_lethal_no_burnout": bool(t1_rec_no_bo),
        "tier1_recorded_no_burnout": t1_rec_no_bo[:top_k],
        "tier1_recorded_burnout": t1_rec_bo[:top_k],
        "tier1_template_expansion": t1_exp_lethal[:top_k],
        "tier2_recombined": t2_lethal[:top_k],
        "tier2_macro_routes": t2_macro_routes[:top_k],
        "tier2_timed_out": t2_timed_out,
        "tier3_candidates": t3_lethal[:top_k],
        "max_recorded": t1_rec[0] if t1_rec else None,
        "max_recorded_midscreen": t1_rec_mid[0] if t1_rec_mid else None,
        "max_template_expansion": t1_exp[0] if t1_exp else None,
        "max_recombined": t2_best if t2_best.get("moves") else None,
        "summary": "\n".join(lines),
    }
