"""SF6 空間・運び距離モデル (Layer D: Spatial & Carry Estimator)。

コンボの横方向運び距離（carry）・位置入れ替え（side_switch）・コンボ後の画面位置遷移
（例: 中央→画面端見込み、端背負い→脱出）を定量評価する。

優先順位 (Muse 将来スキーマ優先 + ADR-020 誠実性原則):
  1. `03_db/latest/{char}_combos.json` に構造化フィールド
     (`carry_units` / `position_delta` / `post_combo_position` / `carry_rating`)
     が存在する場合は最優先で採用 (`source = "structured_db"`)。
  2. 未整備のコンボについては、DB の `notes`（`wall carry`, `no wall carry`, `side-switch` 等）
     と `00_master` の実測移動性能 (`fwdDashDist`)・DRC/生DR回数・前進必殺技数から
     保守的に推定 (`source = "notes_and_model"` / `"heuristic_model"`) し、
     必ず「推定」であることを明示して実測値と区別する。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sf6_engine.combo_constraints import (
    POSITION_LABELS_JA,
    NormalizedComboConstraints,
    normalize_combo_constraints,
)
from sf6_engine.damage_engine import resolve_move_row

# SF6 ステージ幅の正規化基準（全幅 ≈ 15.0u、中央→相手端 ≈ 7.5u）
STAGE_WIDTH_UNITS = 15.0
_START_DIST_TO_CORNER: dict[str, float] = {
    "corner": 0.0,
    "wall_splat": 0.0,
    "stun": 0.0,
    "near_corner": 2.5,
    "midscreen": 7.5,
    "anywhere": 7.5,
    "any": 7.5,
    "back_to_corner": 13.5,
}

_NO_CARRY_RE = re.compile(
    r"\bno\s+(?:wall\s+|corner\s+)?carry\b|\blittle\s+(?:wall\s+|corner\s+)?carry\b|運び(?:なし|少)",
    re.IGNORECASE,
)
_HIGH_CARRY_RE = re.compile(
    r"\b(?:huge|massive|insane|great|amazing|max|high|full|corner[- ]to[- ]corner)\s+(?:wall\s+|corner\s+)?carry\b"
    r"|\bcorner\s+carry\b|\bwall\s+carry\b|端(?:まで)?運|運び重視|運びコン",
    re.IGNORECASE,
)
_DECENT_CARRY_RE = re.compile(
    r"\b(?:decent|good|solid|ok|nice)\s+(?:wall\s+|corner\s+)?carry\b|運び(?:良|あり)",
    re.IGNORECASE,
)
_SIDE_SWITCH_NOTE_RE = re.compile(
    r"side[- ]?switch|swap(?:s|ping)?\s+sides?|cross[- ]?up|位置入(?:れ)?替|端脱出",
    re.IGNORECASE,
)

# 対空・無敵系など縦方向中心で横運びが小さい入力コマンド（DP系）
_VERTICAL_DP_RE = re.compile(r"^(?:623|\[2\]8|28|22)")
# 前進しやすい横突進・竜巻・ブリッツ系入力パターン
_HORIZONTAL_SPECIAL_RE = re.compile(r"^(?:214|236|\[4\]6|46|41236|63214|5/6KK)")


@dataclass(frozen=True)
class CarryAssessment:
    """1コンボの運び距離・画面位置遷移の評価結果。"""
    estimated_carry_units: float
    carry_tier: str                 # high / medium / low
    carry_tier_ja: str
    side_switch: bool
    start_position: str
    projected_end_position: str
    reaches_corner: bool
    escapes_back_to_corner: bool
    source: str                     # structured_db / notes_and_model / heuristic_model
    evidence_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "estimated_carry_units": self.estimated_carry_units,
            "carry_tier": self.carry_tier,
            "carry_tier_ja": self.carry_tier_ja,
            "side_switch": self.side_switch,
            "start_position": self.start_position,
            "projected_end_position": self.projected_end_position,
            "reaches_corner": self.reaches_corner,
            "escapes_back_to_corner": self.escapes_back_to_corner,
            "source": self.source,
            "evidence_note": self.evidence_note,
        }

    def short_badge(self) -> str:
        """コンボ1行表示用の簡潔な運び／位置遷移バッジ。"""
        s_ja = POSITION_LABELS_JA.get(self.start_position, self.start_position)
        e_ja = POSITION_LABELS_JA.get(self.projected_end_position, self.projected_end_position)
        est_prefix = "" if self.source == "structured_db" else "推定"
        if self.side_switch:
            return f"位置入替({s_ja}→{e_ja})"
        if self.start_position != self.projected_end_position:
            return f"運び{est_prefix}:{self.carry_tier_ja}({s_ja}→{e_ja}, 約{self.estimated_carry_units:.1f}u)"
        return f"運び{est_prefix}:{self.carry_tier_ja}(約{self.estimated_carry_units:.1f}u)"


def _normalize_start_pos(pos: str | None) -> str:
    if not pos or pos in ("any", "anywhere"):
        return "midscreen"
    return pos if pos in _START_DIST_TO_CORNER else "midscreen"


def project_end_position(
    start_position: str,
    carry_units: float,
    side_switch: bool,
) -> str:
    """開始画面位置・運び量・位置入れ替え有無からコンボ終了時の画面位置を予測する。"""
    s_pos = _normalize_start_pos(start_position)
    if side_switch:
        if s_pos == "back_to_corner":
            # 端背負いから位置入れ替え → 相手が自分の背にしていた端側へ追い込まれる
            rem = max(0.0, 2.5 - carry_units * 0.35)
            return "corner" if rem <= 1.2 else "near_corner"
        if s_pos in ("corner", "wall_splat", "stun"):
            # 相手端から位置入れ替え → 自分が端背負い側へ回る
            return "midscreen" if carry_units >= 4.0 else "back_to_corner"
        if s_pos == "near_corner":
            return "midscreen"
        # midscreen での入れ替え
        return "near_corner" if carry_units >= 5.0 else "midscreen"

    start_rem = _START_DIST_TO_CORNER.get(s_pos, 7.5)
    rem = max(0.0, start_rem - max(0.0, carry_units))
    if rem <= 1.2:
        return "corner"
    if rem <= 3.5:
        return "near_corner"
    if rem <= 10.5:
        return "midscreen"
    return "back_to_corner"


def _carry_tier(units: float) -> tuple[str, str]:
    if units >= 5.5:
        return "high", "高"
    if units >= 2.5:
        return "medium", "中"
    return "low", "低"


def estimate_combo_carry(
    moves: list[str],
    link_types: list[str],
    *,
    master_json: dict[str, Any] | None,
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    combo_record: dict[str, Any] | None = None,
    constraints: NormalizedComboConstraints | None = None,
    start_position: str = "midscreen",
    setup_distance: float = 0.0,
    raw_dr_starter: bool = False,
    notes: str | None = None,
) -> CarryAssessment:
    """コンボの運び距離・位置入れ替え・画面位置遷移を評価する。"""
    variants, primary = master_index
    cd = (master_json or {}).get("character_data") or {}
    try:
        dash_dist = max(0.8, float(cd.get("fwdDashDist") or 1.25))
    except (TypeError, ValueError):
        dash_dist = 1.25
    s_pos = _normalize_start_pos(start_position)

    nc = constraints or (normalize_combo_constraints(combo_record) if combo_record else NormalizedComboConstraints())
    raw_notes = notes
    if raw_notes is None and combo_record is not None:
        rn = combo_record.get("notes")
        raw_notes = " ".join(str(x) for x in rn) if isinstance(rn, list) else str(rn or "")
    note_text = str(raw_notes or "")

    # 1. Muse 構造化フィールドを最優先採用
    rec = combo_record or {}
    side_switch = bool(
        rec.get("side_switch")
        or nc.side_switch
        or _SIDE_SWITCH_NOTE_RE.search(note_text)
    )
    structured_units = rec.get("carry_units")
    if structured_units is None:
        structured_units = rec.get("position_delta")
    structured_end = rec.get("post_combo_position")
    structured_rating = rec.get("carry_rating")

    if isinstance(structured_units, (int, float)):
        units = round(max(0.0, float(structured_units)) + max(0.0, setup_distance), 2)
        end_pos = str(structured_end) if structured_end in _START_DIST_TO_CORNER else project_end_position(s_pos, units, side_switch)
        tier, tier_ja = _carry_tier(units)
        if structured_rating in ("high", "medium", "low"):
            tier = str(structured_rating)
            tier_ja = {"high": "高", "medium": "中", "low": "低"}[tier]
        return CarryAssessment(
            estimated_carry_units=units,
            carry_tier=tier,
            carry_tier_ja=tier_ja,
            side_switch=side_switch,
            start_position=s_pos,
            projected_end_position=end_pos,
            reaches_corner=(end_pos == "corner"),
            escapes_back_to_corner=(s_pos == "back_to_corner" and end_pos != "back_to_corner"),
            source="structured_db",
            evidence_note=f"DB構造化計測値 ({units:.1f}u)",
        )

    # 2. 物理・構成ベースの保守的運び推定
    units = max(0.0, float(setup_distance))
    if raw_dr_starter:
        units += dash_dist * 1.1

    drc_cnt = 0
    raw_dr_cnt = 0
    for lt in link_types:
        if lt == "drive_rush_cancel":
            drc_cnt += 1
            units += dash_dist * 1.15
        elif lt == "raw_drive_rush":
            raw_dr_cnt += 1
            units += dash_dist * 1.35

    adv_specials = 0
    for idx, mv in enumerate(moves):
        row = resolve_move_row(mv, variants, primary)
        cat = ((row or {}).get("category") or "").lower()
        if cat == "super":
            # 継続可能 SA (途中に挟まる設置/インストール系) は追撃込みで運び増
            if idx < len(moves) - 1:
                units += 1.4
            else:
                units += 0.6
        elif cat == "special":
            if _VERTICAL_DP_RE.match(mv):
                units += 0.55
            elif _HORIZONTAL_SPECIAL_RE.match(mv):
                adv_specials += 1
                units += 1.25
            else:
                units += 0.85
        elif cat == "air_normal":
            units += 0.4
        else:
            units += 0.25

    # 3. DB notes による明示的補正（過大評価・過小評価の双方を防ぐ）
    source = "heuristic_model"
    evidence_bits: list[str] = []
    if drc_cnt:
        evidence_bits.append(f"DRC×{drc_cnt}")
    if raw_dr_cnt:
        evidence_bits.append(f"生DR×{raw_dr_cnt}")
    if adv_specials:
        evidence_bits.append(f"前進必殺技×{adv_specials}")

    if _NO_CARRY_RE.search(note_text):
        units = min(units, 2.0)
        source = "notes_and_model"
        evidence_bits.insert(0, "DB注記:運び少")
    elif _HIGH_CARRY_RE.search(note_text):
        units = max(units, 6.5)
        source = "notes_and_model"
        evidence_bits.insert(0, "DB注記:高運び")
    elif _DECENT_CARRY_RE.search(note_text):
        units = max(units, 4.2)
        source = "notes_and_model"
        evidence_bits.insert(0, "DB注記:運び良")

    if side_switch:
        source = "notes_and_model"
        evidence_bits.insert(0, "位置入れ替え")

    units = round(min(units, STAGE_WIDTH_UNITS), 2)
    end_pos = project_end_position(s_pos, units, side_switch)
    tier, tier_ja = _carry_tier(units)

    if not evidence_bits:
        evidence_bits.append(f"構成技{len(moves)}手から推定")
    evidence_note = f"{' / '.join(evidence_bits)}（推定 約{units:.1f}u）"

    return CarryAssessment(
        estimated_carry_units=units,
        carry_tier=tier,
        carry_tier_ja=tier_ja,
        side_switch=side_switch,
        start_position=s_pos,
        projected_end_position=end_pos,
        reaches_corner=(end_pos == "corner"),
        escapes_back_to_corner=(s_pos == "back_to_corner" and end_pos != "back_to_corner"),
        source=source,
        evidence_note=evidence_note,
    )
