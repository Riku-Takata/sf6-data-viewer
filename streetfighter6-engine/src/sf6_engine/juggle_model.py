"""SF6 多段ジャグル状態機械・継続可能 SA 判定・位置別 verified リンク分類 (Layer C)。

全 32 キャラの `00_master/*_moves.json` に実在する 404 種の非単純ジャグル表記
（例: `'0x6,1'`, `'1 ground / 1x9 air'`, `'12x9'`, `'0,0,1'`, `'-1 ground / 1 air'`）
をヒット段ごとに正確にパースし、Tier 2 自律合成の非現実ルートを排除する。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sf6_engine.combo_constraints import normalize_combo_constraints
from sf6_engine.damage_engine import sa_cost_of

_TOKEN_RE = re.compile(r"([+-]?\d+)(?:\s*[xX×]\s*(\d+))?")
_GROUND_AIR_SPLIT_RE = re.compile(r"\s*/\s*")
_PARENS_AIR_RE = re.compile(r"\(([^)]*air[^)]*)\)", re.IGNORECASE)
_GROUND_LAUNCH_ADV_RE = re.compile(r"\b(?:H?KD|Launch)\b", re.IGNORECASE)
_GROUND_STAGGER_ADV_RE = re.compile(r"\b(?:Stagger|Crumple|Spin)\b", re.IGNORECASE)

# コンボ継続が可能な非シネマティック SA（設置弾・インストール・壁バウンド等）。
# これ以外の SA3/CA はすべてシネマティック終了として追撃を禁止する。
# (capcom_slug or miner_slug, notation)
_CONTINUABLE_SA3: frozenset[tuple[str, str]] = frozenset({
    ("jamie", "236236P"),  # Getsuga Saiho (通常版 SA3 のみ追撃可)
})

# 設置弾・インストール系 SA（発動中に同一必殺技の複数回ジャグルを許可する対象）
_PROJECTILE_OR_INSTALL_SUPERS: frozenset[tuple[str, str]] = frozenset({
    ("ed", "214214P"),       # Psycho Cannon (ドリームコンボ)
    ("rashid", "214214K"),   # Ysaar
    ("blanka", "214214P"),   # Lightning Beast
    ("jp", "214214P"),       # Lovushka
    ("juri", "214214P"),     # Feng Shui Engine
    ("jamie", "214214P"),    # The Devil's Song
    ("guile", "214214P"),    # Solid Puncher
    ("ingrid", "214214P"),   # Order of the Sun
    ("yasmine", "214214P"),  # Nakatagong Lakas
    ("akuma", "214214P"),    # SA2 (壁バウンド)
    ("ryu", "214214P"),      # SA2 (壁バウンド)
    ("chunli", "236236K"),   # SA2 (空中追撃)
    ("zangief", "236236[P]"),  # Cyclone Lariat hold
    ("sagat", "214214K~6"),  # SA2 wall bounce
    ("terry", "214214P"),    # SA2 extensions
    ("terry", "214214P~PP"),
})

_CORNER_ONLY_POS = frozenset({"corner", "near_corner", "wall_splat", "stun"})


def _expand_number_seq(segment: str) -> list[int]:
    """`'0x6,1'` -> `[0, 0, 0, 0, 0, 0, 1]` のように数値列を展開する。"""
    # `1 (2nd)` のような順序注記や `[...]` を除く
    cleaned = re.sub(r"\([^)]*\)", "", segment)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    out: list[int] = []
    for part in cleaned.split(","):
        m = _TOKEN_RE.search(part.strip())
        if not m:
            continue
        val = int(m.group(1))
        cnt = int(m.group(2)) if m.group(2) else 1
        out.extend([val] * min(cnt, 20))
    return out


def parse_juggle_field(raw: Any) -> tuple[list[int], list[int]]:
    """SuperCombo の juggle フィールドを `(ground_per_hit, air_per_hit)` に分解する。

    Returns:
        `(ground_seq, air_seq)`: 各ヒットの整数リスト。空の場合は `[0]` を返す。
    """
    if raw is None:
        return [0], [0]
    if isinstance(raw, int) and not isinstance(raw, bool):
        return [raw], [raw]

    s = str(raw).strip()
    if not s or s == "-":
        return [0], [0]

    # パターン1: `'0 (1 air)'` のように括弧内に air 値が併記されている場合
    m_pa = _PARENS_AIR_RE.search(s)
    if m_pa and "/" not in s:
        ground_part = s[: m_pa.start()]
        air_part = m_pa.group(1)
        g = _expand_number_seq(ground_part) or [0]
        a = _expand_number_seq(air_part) or g
        return g, a

    # パターン2: `'1 ground / 1x9 air'` / `'0 / 1 air'` のように `/` 区切り
    if "/" in s:
        parts = _GROUND_AIR_SPLIT_RE.split(s)
        ground_seg = next((p for p in parts if "ground" in p.lower()), None)
        air_seg = next((p for p in parts if "air" in p.lower()), None)
        if ground_seg or air_seg:
            g = _expand_number_seq(ground_seg or parts[0]) or [0]
            a = _expand_number_seq(air_seg or parts[-1]) or g
            return g, a
        # 両方ラベルなし: 先頭を基本列とする
        base = _expand_number_seq(parts[0]) or [0]
        return base, base

    # パターン3: `'0 air'` 単体
    seq = _expand_number_seq(s) or [0]
    return seq, seq


@dataclass(frozen=True)
class MoveJuggleProfile:
    """1技のヒット段別ジャグル仕様。"""
    ground_start: tuple[int, ...]
    air_start: tuple[int, ...]
    ground_inc: tuple[int, ...]
    air_inc: tuple[int, ...]
    ground_limit: tuple[int, ...]
    air_limit: tuple[int, ...]

    @classmethod
    def from_master_row(cls, row: dict[str, Any] | None) -> "MoveJuggleProfile":
        j = ((row or {}).get("properties") or {}).get("juggle") or {}
        gs, as_ = parse_juggle_field(j.get("start"))
        gi, ai = parse_juggle_field(j.get("increase"))
        gl, al = parse_juggle_field(j.get("limit"))
        return cls(
            ground_start=tuple(gs),
            air_start=tuple(as_),
            ground_inc=tuple(gi),
            air_inc=tuple(ai),
            ground_limit=tuple(gl),
            air_limit=tuple(al),
        )


def _at(seq: tuple[int, ...], idx: int) -> int:
    if not seq:
        return 0
    return seq[idx] if idx < len(seq) else seq[-1]


def is_ground_launcher(row: dict[str, Any] | None, hit_state: str = "normal") -> bool:
    """地上ヒット時に相手を空中（浮き）状態へ遷移させる技かを `frame.hit_adv` / `punish_adv` から判定する。

    - サガット `6HK` (`hit_adv='+7'`, `punish_adv='+21 Stagger'`, `juggle.start='1[0 PC]'`) のように
      地上有利または膝崩れ (Stagger / Crumple / Spin) になる技は空中遷移させない。
    - `KD` / `Launch` を持つ浮かせ・ダウン技のみ空中遷移候補とする。
    """
    if not row:
        return False
    fr = row.get("frame") or {}
    adv = str(
        fr.get("punish_adv")
        if (hit_state == "punish_counter" and fr.get("punish_adv"))
        else fr.get("hit_adv") or ""
    )
    if not adv:
        return True  # frame 情報欠損時は juggle プロファイル判定へフォールバック
    if _GROUND_STAGGER_ADV_RE.search(adv):
        return False
    return bool(_GROUND_LAUNCH_ADV_RE.search(adv))


def step_juggle_state(
    airborne: bool,
    juggle_count: int,
    profile: MoveJuggleProfile,
    hit_count: int,
    *,
    row: dict[str, Any] | None = None,
    hit_state: str = "normal",
    next_link: str | None = None,
    hit_indices: tuple[int, ...] | None = None,
) -> tuple[bool, int] | None:
    """1技の全ヒットを通してジャグル状態を遷移させる。接続不可なら None を返す。"""
    hits = max(1, hit_count)
    cur_air = airborne
    jc = juggle_count

    if not cur_air:
        if row is not None:
            cat = (row.get("category") or "").lower()
            # 多段の地上通常技（例: サガット 4HP, 5HK）を cancel / DRC する場合は
            # 浮かせ段の前に地上キャンセルされるため地上状態を維持する
            if hit_indices is None and cat == "ground_normal" and hits > 1 and next_link in ("cancel", "drive_rush_cancel"):
                return False, 0
            if not is_ground_launcher(row, hit_state=hit_state):
                return False, 0

    for h in hit_indices if hit_indices is not None else range(hits):
        if cur_air:
            st = _at(profile.air_start, h)
            inc = _at(profile.air_inc, h)
            lim = _at(profile.air_limit, h)
            # 多段技で初段 limit=0 だが後段 limit>=1（例: サガット 4HP limit='0,2' / 5HK limit='0,1' の
            # 遅らせ2段目空中当て）は初段スカしを許容する
            if hit_indices is None and lim == 0 and hits > 1 and max(profile.air_limit) >= 1:
                continue
            if lim < 0 or st < 0:
                return None
            if not (st <= jc <= lim):
                return None
            jc += max(0, inc)
        else:
            inc = _at(profile.ground_inc, h)
            lim = _at(profile.ground_limit, h)
            st = _at(profile.ground_start, h)
            # 地上ヒットで浮かせ条件を満たせば空中遷移
            if lim >= 1 and (inc >= 1 or st >= 1):
                cur_air = True
                jc = max(st, inc, 1)

    return cur_air, jc


def is_super_terminating(miner_slug: str, notation: str, row: dict[str, Any] | None) -> bool:
    """その Super Art がシネマティック終了（追撃不可）かを判定する。"""
    if row is None or (row.get("category") or "").lower() != "super":
        return False
    slug = miner_slug.lower()
    sa_lv = sa_cost_of(row)
    if sa_lv <= 0:
        # Blanka `Direction + P (during SA2)` 等の 0 コスト SA 中派生は終了扱いしない
        return False
    if sa_lv >= 3:
        # SA3 / CA は Jamie の通常 SA3 を除きすべてコンボ終了
        if row.get("variant_label") == "critical_art":
            return True
        return (slug, notation) not in _CONTINUABLE_SA3
    # SA1 / SA2 は継続可能リストにある場合のみ継続許可
    return (slug, notation) not in _PROJECTILE_OR_INSTALL_SUPERS


def is_projectile_or_install_super(miner_slug: str, notation: str, row: dict[str, Any] | None) -> bool:
    """設置弾・インストール系の継続可能 SA か（ヒット中の必殺技リピート緩和判定用）。"""
    if row is None or (row.get("category") or "").lower() != "super":
        return False
    return (miner_slug.lower(), notation) in _PROJECTILE_OR_INSTALL_SUPERS


def build_link_position_map(combos_bundle: dict[str, Any] | None) -> dict[tuple[str, str, str], set[str]]:
    """各 `(from, to, link_type)` がどの画面位置の登録コンボで観測されたかを集計する。

    これにより `position="midscreen"` の Tier 2 探索で、画面端限定コンボでしか
    観測されていない verified リンクを誤って中央ルートへ混ぜるのを防ぐ。
    """
    pos_map: dict[tuple[str, str, str], set[str]] = {}
    if not combos_bundle:
        return pos_map
    for c in combos_bundle.get("combos") or []:
        if c.get("record_type") == "template":
            continue
        nc = normalize_combo_constraints(c)
        for lk in c.get("links") or []:
            frm = lk.get("from")
            to = lk.get("to")
            lt = lk.get("link_type", "link")
            if frm and to:
                pos_map.setdefault((frm, to, lt), set()).add(nc.position)
    return pos_map


def link_allowed_for_position(
    edge: dict[str, Any],
    requested_position: str,
    link_pos_map: dict[tuple[str, str, str], set[str]],
) -> bool:
    """そのリンクが要求された画面位置（特に中央 / 端背負い）で使用可能かを判定する。"""
    if requested_position in ("anywhere", "corner", "wall_splat", "stun"):
        return True
    # midscreen / back_to_corner: 画面端限定コンボのみで観測された verified リンクは除外
    if edge.get("confidence") != "verified":
        return True
    key = (edge.get("from", ""), edge.get("to", ""), edge.get("link_type", "link"))
    observed = link_pos_map.get(key)
    if not observed:
        return True
    return not observed.issubset(_CORNER_ONLY_POS)
