"""SF6 設置弾・インストール SA マクロノード合成エンジン (Layer B)。

エド SA2 サイコキャノン（ドリームコンボ）、ジェイミー SA2/SA3、ブランカ SA2 ライトニングビースト、
豪鬼／リュウ／サガットの壁バウンド SA2、春麗 SA2 鳳翼扇空中追撃、テリー SA2 派生などの
「複数手を一体で機能させる継続可能 SA セットピース」を、`03_db/latest/*_combos.json` の
実戦検証済みコンボから自動抽出し、**原子的なマクロノード (`ComboMacroNode`)** として構造化する。

これにより:
  1. Muse が Google Drive のコンボ DB に新しいドリームコンボ・設置 SA ルートを追加すれば、
     ハードコードなしで自動的にマクロノードライブラリへ反映される。
  2. 任意の始動技（`2MK`, `5HK (PC)`, `j.HP`, `HPHK (DI)` 等）から verified リンクの短い前段
     （深さ 1〜4）を探索し、マクロ入口（直前ランチャー必殺技 or SA 本体）へ接続することで、
     DB に未登録の始動×ドリームコンボ／設置 SA ルートを **厳密な v1.8 ダメージ補正付き** で合成できる。
  3. すべての合成ルートは Tier 1（DB そのまま）と厳格に分離し、出典コンボ ID (`source_combo_id`) と
     `[Tier2 マクロ合成 / 接続要実戦確認]` を必ず明示する (ADR-020/021)。
"""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sf6_engine.combo_constraints import (
    NormalizedComboConstraints,
    OpponentQueryProfile,
    contains_non_playable_move,
    evaluate_opponent_compatibility,
    is_non_playable_move,
    normalize_combo_constraints,
    position_matches,
)
from sf6_engine.combo_validator import build_followup_index, validate_combo_record
from sf6_engine.combo_service import (
    DRC_COST,
    RAW_DR_COST,
    evaluate_route_cost,
    format_route_readable,
    hit_compatible,
)
from sf6_engine.damage_engine import (
    calculate_combo_damage,
    drive_cost_of,
    parse_hit_list,
    resolve_move_row,
    sa_cost_of,
)
from sf6_engine.juggle_model import (
    MoveJuggleProfile,
    build_link_position_map,
    is_super_terminating,
    link_allowed_for_position,
    step_juggle_state,
)

# 継続可能 SA の種別ラベル (UI/サマリ表示用)
_MACRO_KIND_BY_SUPER: dict[tuple[str, str], tuple[str, str]] = {
    ("ed", "214214P"): ("projectile_sa2", "SA2サイコキャノン連係"),
    ("rashid", "214214K"): ("projectile_sa2", "SA2イウサール連係"),
    ("jp", "214214P"): ("projectile_sa2", "SA2ラヴーシュカ連係"),
    ("guile", "214214P"): ("projectile_sa2", "SA2ソリッドパンチャー連係"),
    ("blanka", "214214P"): ("install_sa2", "SA2ライトニングビースト連係"),
    ("juri", "214214P"): ("install_sa2", "SA2風水エンジン連係"),
    ("jamie", "214214P"): ("install_sa2", "SA2絶唱魔身連係"),
    ("jamie", "236236P"): ("continuable_sa3", "SA3月牙叉砲追撃"),
    ("ingrid", "214214P"): ("install_sa2", "SA2インストール連係"),
    ("yasmine", "214214P"): ("install_sa2", "SA2インストール連係"),
    ("akuma", "214214P"): ("wall_bounce_sa2", "SA2壁バウンド追撃"),
    ("ryu", "214214P"): ("wall_bounce_sa2", "SA2壁バウンド追撃"),
    ("sagat", "214214K~6"): ("wall_bounce_sa2", "SA2壁バウンド追撃"),
    ("chunli", "236236K"): ("air_followup_sa2", "SA2鳳翼扇空中追撃"),
    ("terry", "214214P"): ("sa_extension", "SA2パワーゲイザー派生"),
    ("zangief", "236236[P]"): ("sa_extension", "SA2サイクロンラリアット追撃"),
}

_MACRO_KIND_DEFAULT = ("continuable_sa", "SA継続連係")


@dataclass(frozen=True)
class ComboMacroNode:
    """実戦検証済みコンボから抽出した、継続可能 SA の原子的マクロノード。"""
    macro_id: str
    character_slug: str
    source_combo_id: str
    kind: str
    label_ja: str
    super_move: str
    entry_move: str
    entry_link_type: str
    moves: tuple[str, ...]
    link_types: tuple[str, ...]
    position: str
    constraints: NormalizedComboConstraints
    macro_drive_cost: float
    macro_super_cost: int
    requires_airborne_entry: bool = False
    move_overrides: dict[int, dict[str, Any]] = field(default_factory=dict)
    notes: str = ""


def _hit_count_of(row: dict[str, Any] | None) -> int:
    if not row:
        return 1
    hv = row.get("hit_values")
    hits = (
        hv
        if (hv is not None and row.get("hit_values_for_damage") == row.get("damage"))
        else parse_hit_list(row.get("damage"))
    )
    return max(1, len(hits)) if hits else 1


def _prefix_ends_airborne(
    prefix_moves: list[str],
    primary: dict[str, dict[str, Any]],
) -> bool:
    """元コンボで entry_move の直前時点が空中状態だったかを判定する。"""
    air, jc = False, 0
    for mv in prefix_moves:
        row = primary.get(mv)
        if not row:
            continue
        nxt = step_juggle_state(air, jc, MoveJuggleProfile.from_master_row(row), _hit_count_of(row))
        if nxt is None:
            return air
        air, jc = nxt
    return air


def extract_macro_nodes(
    miner_slug: str,
    master_json: dict[str, Any] | None,
    combos_bundle: dict[str, Any] | None,
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
) -> list[ComboMacroNode]:
    """キャラの検証済みコンボ DB から継続可能 SA のマクロノード一覧を自動抽出する。"""
    if not master_json or not combos_bundle:
        return []

    variants, primary = master_index
    followup_index = build_followup_index(primary)
    slug = miner_slug.lower()
    nodes: list[ComboMacroNode] = []
    seen_sigs: set[tuple[tuple[str, ...], str, str]] = set()

    for c in combos_bundle.get("combos") or []:
        if c.get("record_type") in ("template", "template_expansion"):
            continue
        moves = c.get("moves") or []
        if len(moves) < 2 or contains_non_playable_move(slug, moves):
            continue
        vr = validate_combo_record(c, slug, master_index, followup_index=followup_index)
        if vr.is_rejected or vr.is_needs_review:
            continue
        ltypes = [lk.get("link_type", "link") for lk in (c.get("links") or [])]
        while len(ltypes) < len(moves) - 1:
            ltypes.append("link")

        # コンボ末尾以外に出現する継続可能 Super を探す
        sa_idx: int | None = None
        sa_mv: str | None = None
        for idx, mv in enumerate(moves[:-1]):
            row = resolve_move_row(mv, variants, primary)
            if row is None or (row.get("category") or "").lower() != "super":
                continue
            if is_super_terminating(slug, mv, row):
                continue
            if sa_cost_of(row) <= 0:
                continue
            sa_idx = idx
            sa_mv = mv
            break

        if sa_idx is None or sa_mv is None:
            continue

        # 入口決定: SA 直前が必殺技（例: エド 214PP, リュウ 214PP）ならランチャー込みで原子化
        entry_idx = sa_idx
        if sa_idx >= 1:
            prev_row = resolve_move_row(moves[sa_idx - 1], variants, primary)
            if prev_row and (prev_row.get("category") or "").lower() == "special":
                entry_idx = sa_idx - 1

        macro_moves = tuple(moves[entry_idx:])
        macro_links = tuple(ltypes[entry_idx : len(moves) - 1])
        if len(macro_moves) < 2:
            continue

        # 2回以上 SA 消費する展示用ゲージ回収ループは単一マクロから除外
        super_count = 0
        macro_sa_cost = 0
        macro_d_cost = 0.0
        valid_macro = True
        for i, mv in enumerate(macro_moves):
            row = resolve_move_row(mv, variants, primary)
            if row is None:
                valid_macro = False
                break
            sc = sa_cost_of(row)
            if sc > 0:
                super_count += 1
                macro_sa_cost += sc
            macro_d_cost += drive_cost_of(row)
            if i > 0 and i - 1 < len(macro_links):
                lt = macro_links[i - 1]
                if lt == "drive_rush_cancel":
                    macro_d_cost += DRC_COST
                elif lt == "raw_drive_rush":
                    macro_d_cost += RAW_DR_COST
        if not valid_macro or super_count != 1 or macro_sa_cost <= 0:
            continue

        nc = normalize_combo_constraints(c)
        sig = (macro_moves, nc.position, nc.body_size)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        # move_overrides をマクロ先頭基準の相対インデックスへ再配置
        rel_ov: dict[int, dict[str, Any]] = {}
        raw_ov = c.get("move_overrides") or {}
        for k, v in raw_ov.items():
            try:
                ik = int(k)
            except (TypeError, ValueError):
                continue
            if ik >= entry_idx:
                rel_ov[ik - entry_idx] = dict(v)

        kind, label = _MACRO_KIND_BY_SUPER.get((slug, sa_mv), _MACRO_KIND_DEFAULT)
        entry_lt = ltypes[entry_idx - 1] if entry_idx >= 1 else "cancel"
        req_air = _prefix_ends_airborne(moves[:entry_idx], primary) if entry_idx > 0 else False
        raw_notes = c.get("notes")
        note_str = (
            ", ".join(str(x) for x in raw_notes)
            if isinstance(raw_notes, list)
            else str(raw_notes or "")
        ).strip()

        nodes.append(
            ComboMacroNode(
                macro_id=f"{slug}:{c['combo_id']}@{macro_moves[0]}",
                character_slug=slug,
                source_combo_id=str(c["combo_id"]),
                kind=kind,
                label_ja=label,
                super_move=sa_mv,
                entry_move=macro_moves[0],
                entry_link_type=entry_lt,
                moves=macro_moves,
                link_types=macro_links,
                position=nc.position,
                constraints=nc,
                macro_drive_cost=round(macro_d_cost, 2),
                macro_super_cost=macro_sa_cost,
                requires_airborne_entry=req_air,
                move_overrides=rel_ov,
                notes=note_str[:120],
            )
        )

    return nodes


def _format_macro_route_readable(
    prefix_moves: list[str],
    prefix_links: list[str],
    bridge_link: str,
    macro: ComboMacroNode,
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
    jp_map: dict[str, str],
) -> str:
    """前段とマクロノード境界がひと目で分かる表記を生成する。"""
    pre_str = format_route_readable(prefix_moves, prefix_links, variants, primary, jp_map)
    mac_str = format_route_readable(
        list(macro.moves), list(macro.link_types), variants, primary, jp_map
    )
    bridge_sep = (
        " > DRC > "
        if bridge_link == "drive_rush_cancel"
        else " > DR > "
        if bridge_link == "raw_drive_rush"
        else " > "
    )
    return f"{pre_str}{bridge_sep}[{macro.label_ja}: {mac_str}]"


def synthesize_macro_routes(
    *,
    miner_slug: str,
    master_json: dict[str, Any],
    combos_bundle: dict[str, Any],
    links_bundle: dict[str, Any] | None,
    scaling_system: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    jp_map: dict[str, str],
    drive_bars: float,
    super_bars: int,
    position: str = "anywhere",
    hit_state: str = "normal",
    starter: str | None = None,
    allowed_starters: set[str] | None = None,
    opp_profile: OpponentQueryProfile | None = None,
    prefer_ca: bool = False,
    allow_burnout: bool = True,
    after_perfect_parry: bool = False,
    raw_dr_starter: bool = False,
    medal_level: int | None = None,
    existing_move_seqs: set[tuple[str, ...]] | None = None,
    max_prefix_len: int = 4,
    time_budget_ms: int = 200,
    top_k: int = 10,
) -> list[dict[str, Any]]:
    """verified リンク前段（深さ 1〜max_prefix_len）× 継続可能 SA マクロノードを合成する。"""
    if super_bars <= 0 or not links_bundle or not (links_bundle.get("links") or []):
        return []

    variants, primary = master_index
    all_macros = extract_macro_nodes(miner_slug, master_json, combos_bundle, master_index)
    if not all_macros:
        return []

    opp = opp_profile or OpponentQueryProfile()

    # 1. 条件に適合するマクロノードを絞り込み、entry_move 単位で索引化
    macros_by_entry: dict[str, list[tuple[ComboMacroNode, str | None]]] = defaultdict(list)
    for m in all_macros:
        if m.macro_super_cost > super_bars:
            continue
        if not position_matches(m.position, position):
            continue
        opp_status, opp_caution = evaluate_opponent_compatibility(m.constraints, opp)
        if opp_status == "incompatible":
            continue
        if not opp_caution and not opp.has_body_or_stance_filter:
            if m.constraints.body_size == "big_body":
                opp_caution = "デカキャラ限定ルート"
            elif m.constraints.height == "tall":
                opp_caution = "高身長キャラ限定ルート"
            elif m.constraints.specific_characters:
                opp_caution = f"限定キャラ({', '.join(m.constraints.specific_characters)})"
        # マクロ単体で必要な最低 D が絶対無理なら除外
        if m.macro_drive_cost > 0:
            if not allow_burnout and m.macro_drive_cost > drive_bars + 1e-9:
                continue
            if allow_burnout and drive_bars <= 0:
                continue
        macros_by_entry[m.entry_move].append((m, opp_caution))

    if not macros_by_entry:
        return []

    # 2. 位置別フィルタ済みの verified リンク隣接リストを構築
    link_pos_map = build_link_position_map(combos_bundle)
    edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    verified_self_loops: set[str] = set()
    for lk in links_bundle.get("links") or []:
        if lk.get("confidence") != "verified":
            continue
        if is_non_playable_move(miner_slug, lk.get("from", "")) or is_non_playable_move(miner_slug, lk.get("to", "")):
            continue
        if not link_allowed_for_position(lk, position, link_pos_map):
            continue
        edges[lk["from"]].append(lk)
        if lk["from"] == lk["to"]:
            verified_self_loops.add(lk["from"])

    # 始動技の決定
    if starter:
        starters = [starter]
    elif allowed_starters is not None:
        starters = sorted(s for s in allowed_starters if s in edges)
    else:
        starters = sorted(edges.keys())
    if not starters:
        return []

    juggle_profiles: dict[str, MoveJuggleProfile] = {
        n: MoveJuggleProfile.from_master_row(r) for n, r in primary.items()
    }
    hit_counts: dict[str, int] = {n: _hit_count_of(r) for n, r in primary.items()}

    existing = existing_move_seqs or set()
    seen_full: set[tuple[str, ...]] = set()
    results: list[dict[str, Any]] = []
    deadline = time.monotonic() + (time_budget_ms / 1000.0)
    timed_out = False

    def _try_attach(
        pre_moves: list[str],
        pre_links: list[str],
        bridge_edge: dict[str, Any],
        pre_airborne: bool,
    ) -> None:
        entry = bridge_edge["to"]
        bridge_lt = bridge_edge.get("link_type", "link")
        for macro, opp_caution in macros_by_entry.get(entry, []):
            if macro.requires_airborne_entry != pre_airborne:
                continue
            full_moves = pre_moves + list(macro.moves)
            seq_key = tuple(full_moves)
            if seq_key in existing or seq_key in seen_full:
                continue

            full_links = pre_links + [bridge_lt] + list(macro.link_types)
            cost = evaluate_route_cost(
                full_moves,
                full_links,
                variants,
                primary,
                available_drive=drive_bars,
                available_super=super_bars,
            )
            if cost is None:
                continue
            if not cost["no_burnout_ok"] and not (allow_burnout and cost["burnout_ok"]):
                continue

            shifted_ov: dict[str, Any] | None = None
            if macro.move_overrides:
                offset = len(pre_moves)
                shifted_ov = {str(offset + k): v for k, v in macro.move_overrides.items()}

            calc = calculate_combo_damage(
                full_moves,
                master_json,
                scaling_system,
                full_links,
                move_overrides=shifted_ov,
                hit_state=hit_state,
                after_perfect_parry=after_perfect_parry,
                prefer_ca=prefer_ca,
                medal_level=medal_level,
                raw_dr_starter=raw_dr_starter,
                master_index=master_index,
            )
            if not calc:
                continue

            seen_full.add(seq_key)
            results.append({
                "source": "tier2_macro",
                "tier": "tier2_macro",
                "combo_id": None,
                "macro_id": macro.macro_id,
                "macro_kind": macro.kind,
                "macro_label": macro.label_ja,
                "macro_source_combo_id": macro.source_combo_id,
                "starter": full_moves[0],
                "prefix_moves": list(pre_moves),
                "macro_moves": list(macro.moves),
                "moves": full_moves,
                "link_types": full_links,
                "route": _format_macro_route_readable(
                    pre_moves, pre_links, bridge_lt, macro, variants, primary, jp_map
                ),
                "damage": int(calc["total"]),
                "drive_cost": cost["drive_cost"],
                "super_cost": cost["super_cost"],
                "requires_burnout": cost["requires_burnout"],
                "position": macro.position,
                "side_switch": macro.constraints.side_switch,
                "preconditions": macro.constraints.clean_preconditions,
                "opponent_caution": opp_caution,
                "notes": macro.notes,
            })

    def _dfs_prefix(
        moves: list[str],
        ltypes: list[str],
        d_used: float,
        airborne: bool,
        jc: int,
    ) -> None:
        nonlocal timed_out
        if timed_out or time.monotonic() > deadline:
            timed_out = True
            return

        last_mv = moves[-1]
        if len(moves) == 1:
            eff_hit = hit_state
        elif ltypes and ltypes[-1] in ("drive_rush_cancel", "raw_drive_rush"):
            eff_hit = "punish_counter"
        else:
            eff_hit = "normal"

        for e in edges.get(last_mv, []):
            to_mv = e["to"]
            cond = (e.get("conditions") or {}).get("hit_type", "normal")
            if not hit_compatible(cond, eff_hit):
                continue
            if e.get("air_only") and not airborne:
                continue

            # 1. マクロ入口に到達できるなら即座にマクロ合成を試行
            if to_mv in macros_by_entry:
                _try_attach(moves, ltypes, e, airborne)

            # 2. さらに前段を伸ばす (Super / DI は前段途中に含めない / 地上通常技からの生DR不可)
            if len(moves) >= max_prefix_len:
                continue
            if to_mv == "HPHK":
                continue
            if to_mv == last_mv and to_mv not in verified_self_loops:
                continue
            if moves.count(to_mv) >= 2:
                continue
            to_row = resolve_move_row(to_mv, variants, primary, prefer_ca=prefer_ca)
            if to_row is None:
                continue
            if (to_row.get("category") or "").lower() == "super":
                continue

            lt = e.get("link_type", "link")
            if lt == "raw_drive_rush" and not airborne:
                continue
            step_d = (
                (DRC_COST if lt == "drive_rush_cancel" else RAW_DR_COST if lt == "raw_drive_rush" else 0.0)
                + drive_cost_of(to_row)
            )
            # 前段でバーンアウト済みなら以降のD消費不可、かつマクロ分の余力を軽く枝刈り
            if step_d > 0:
                if not allow_burnout and d_used + step_d > drive_bars + 1e-9:
                    continue
                if allow_burnout and d_used >= drive_bars - 1e-9:
                    continue

            prof = juggle_profiles.get(to_mv)
            nxt_state = (
                step_juggle_state(airborne, jc, prof, hit_counts.get(to_mv, 1))
                if prof is not None
                else (airborne, jc)
            )
            if nxt_state is None:
                continue
            _dfs_prefix(moves + [to_mv], ltypes + [lt], d_used + step_d, nxt_state[0], nxt_state[1])
            if timed_out:
                return

    for st_mv in starters:
        if timed_out:
            break
        row0 = resolve_move_row(st_mv, variants, primary, prefer_ca=prefer_ca)
        if row0 is None or (row0.get("category") or "").lower() == "super":
            continue
        d0 = drive_cost_of(row0)
        if d0 > 0 and (not allow_burnout and d0 > drive_bars + 1e-9):
            continue
        prof0 = juggle_profiles.get(st_mv)
        st0 = (
            step_juggle_state(False, 0, prof0, hit_counts.get(st_mv, 1))
            if prof0 is not None
            else (False, 0)
        )
        if st0 is None:
            continue
        _dfs_prefix([st_mv], [], d0, st0[0], st0[1])

    results.sort(
        key=lambda r: (
            1 if r.get("opponent_caution") else 0,
            -r["damage"],
            1 if r["requires_burnout"] else 0,
            r["drive_cost"] + r["super_cost"],
        )
    )
    return results[:top_k]
