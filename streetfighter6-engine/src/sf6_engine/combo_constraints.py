"""コンボ前提条件（画面位置・相手体格/身長/姿勢・固有リソース）の正規化と適合判定。

Muse が将来 `03_db/latest/{char}_combos.json` に追加する構造化フィールド
(`position`, `side_switch`, `spacing`, `opponent_constraints`, `resource_requirements`)
および `00_master/character_profiles.json` を最優先で読み込み、
未整備のコンボ・キャラについては現行の `preconditions` / `notes` から安全に正規化する。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sf6_engine.store.memory_store import SF6DataStore

# Wiki 抽出残骸として表示・判定から除去するノイズパターン
_NOISE_PRE_RE = re.compile(r"^\s*(?:\|\}\}|anywhere\s*\|\}\}|anywhere\*?\s*\|\}\}|any|\*anywhere|anywhere\s*__\|.*)\s*$", re.IGNORECASE | re.DOTALL)
_NOISE_TAIL_RE = re.compile(r"\s*\|\}\}.*$", re.DOTALL)
_WIKI_BLOCK_TAIL_RE = re.compile(r"(?:\|\}\}|\}\}|</tabber>|==\s*[A-Z0-9 ]+\s*==|\{\{SF6-|\|-\|).*$", re.DOTALL)
_INTERNAL_NOTE_TAG_RE = re.compile(
    r"^(?:sa_strength_ignored|ground_hit|clean_hit|optional_variant|optional_super_cancel_variant|skip:.+|delay)$",
    re.IGNORECASE,
)

_BIG_BODY_NOTE_RE = re.compile(
    r"\b(?:for\s+)?big\s*bod(?:y|ies)\b|\blarge\s*bod(?:y|ies)\b|デカキャラ限定|大柄限定",
    re.IGNORECASE,
)
_TALL_ONLY_RE = re.compile(r"\btall\s+char(?:acter)?s?\s+only\b|高身長限定|背が高いキャラ限定", re.IGNORECASE)
_STANDING_ONLY_RE = re.compile(
    r"opponent_must_be_standing|anywhere_standing|\bstanding\s+only\b|立ち限定|立限定",
    re.IGNORECASE,
)
_CROUCH_WHIFF_RE = re.compile(
    r"whiff\w*\s+on\s+(?:most\s+)?crouching|しゃがみ(?:相手)?(?:には|に)?スカ",
    re.IGNORECASE,
)
_SIDE_SWITCH_RE = re.compile(r"位置入れ替え|side[- ]?switch|cross[- ]?up", re.IGNORECASE)

# Muse の character_profiles.json がまだ未配置の間の最小ベースライン。
# 公開され次第 character_profiles.json 側が完全に優先される。
_BASELINE_BODY_PROFILES: dict[str, dict[str, str]] = {
    "zangief": {"body_size": "big_body", "height_class": "tall", "crouch_hurtbox_class": "tall_crouch"},
    "marisa": {"body_size": "big_body", "height_class": "tall", "crouch_hurtbox_class": "tall_crouch"},
    "ehonda": {"body_size": "big_body", "height_class": "standard", "crouch_hurtbox_class": "tall_crouch"},
    "blanka": {"body_size": "big_body", "height_class": "standard", "crouch_hurtbox_class": "tall_crouch"},
    "sagat": {"body_size": "big_body", "height_class": "tall", "crouch_hurtbox_class": "tall_crouch"},
    "dhalsim": {"body_size": "standard", "height_class": "tall", "crouch_hurtbox_class": "standard"},
    "jp": {"body_size": "standard", "height_class": "tall", "crouch_hurtbox_class": "standard"},
    "alex": {"body_size": "big_body", "height_class": "tall", "crouch_hurtbox_class": "tall_crouch"},
    "mbison": {"body_size": "standard", "height_class": "tall", "crouch_hurtbox_class": "standard"},
    "lily": {"body_size": "small", "height_class": "short", "crouch_hurtbox_class": "low_crouch"},
    "kimberly": {"body_size": "small", "height_class": "short", "crouch_hurtbox_class": "standard"},
    "cammy": {"body_size": "small", "height_class": "short", "crouch_hurtbox_class": "standard"},
    "aki": {"body_size": "small", "height_class": "standard", "crouch_hurtbox_class": "low_crouch"},
    "ingrid": {"body_size": "small", "height_class": "short", "crouch_hurtbox_class": "low_crouch"},
}

POSITION_LABELS_JA: dict[str, str] = {
    "any": "位置不問",
    "anywhere": "位置指定なし",
    "midscreen": "画面中央",
    "corner": "画面端",
    "near_corner": "画面端付近",
    "back_to_corner": "端背負い",
    "wall_splat": "壁やられ",
    "stun": "ピヨリ",
}

BODY_SIZE_LABELS_JA: dict[str, str] = {
    "big_body": "デカキャラ",
    "standard": "通常体格",
    "small": "小柄",
}

HEIGHT_LABELS_JA: dict[str, str] = {
    "tall": "高身長",
    "standard": "標準身長",
    "short": "低身長",
}

STANCE_LABELS_JA: dict[str, str] = {
    "standing": "立ち",
    "crouching": "しゃがみ",
    "airborne": "空中",
}


@dataclass
class OpponentQueryProfile:
    """クエリ側から解決された相手キャラ・体格・身長・姿勢の条件。"""
    character_slug: str | None = None
    character_ja: str | None = None
    max_hp: int | None = None
    body_size: str | None = None              # big_body / standard / small
    height_class: str | None = None           # tall / standard / short
    crouch_hurtbox_class: str | None = None   # tall_crouch / standard / low_crouch
    stance: str | None = None                 # standing / crouching / airborne
    profile_source: str = "unspecified"       # character_profiles / baseline / explicit / unspecified

    @property
    def has_body_or_stance_filter(self) -> bool:
        return any((self.character_slug, self.body_size, self.height_class, self.stance))

    def describe_ja(self) -> str | None:
        parts: list[str] = []
        if self.character_ja:
            parts.append(self.character_ja)
        if self.body_size and self.body_size in BODY_SIZE_LABELS_JA:
            parts.append(BODY_SIZE_LABELS_JA[self.body_size])
        if self.height_class and self.height_class in HEIGHT_LABELS_JA:
            parts.append(HEIGHT_LABELS_JA[self.height_class])
        if self.stance and self.stance in STANCE_LABELS_JA:
            parts.append(f"{STANCE_LABELS_JA[self.stance]}状態")
        return "・".join(parts) if parts else None


@dataclass
class NormalizedComboConstraints:
    """コンボ 1 件分の正規化済み位置・相手・リソース条件。"""
    position: str = "any"                     # any / midscreen / corner / near_corner / back_to_corner / wall_splat / stun
    side_switch: bool = False
    spacing: str = "any"                      # any / point_blank / close / mid / tip
    stance: str = "any"                       # any / standing / crouching / airborne / backturned
    body_size: str = "any"                    # any / big_body / standard_or_larger / not_small
    height: str = "any"                       # any / tall / not_short
    crouch_hurtbox: str = "any"               # any / tall_crouch_only
    specific_characters: list[str] = field(default_factory=list)
    excluded_characters: list[str] = field(default_factory=list)
    crouch_whiff_warning: bool = False
    has_structured_opponent_meta: bool = False
    clean_preconditions: list[str] = field(default_factory=list)


# イベント専用ボス（SiRN 豪鬼など）の非プレイアブル技。
# 通常対戦のコンボ検索・リーサル・マクロ合成・確反計画から一貫して除外する。
NON_PLAYABLE_MOVES: dict[str, frozenset[str]] = {
    "akuma": frozenset({"214214K", "22PPP", "j.214PP"}),
}


def is_non_playable_move(miner_slug: str, notation: str) -> bool:
    """イベント専用ボス技など非プレイアブル技かを判定する。"""
    return notation in NON_PLAYABLE_MOVES.get(miner_slug.lower(), frozenset())


def contains_non_playable_move(miner_slug: str, moves: list[str] | tuple[str, ...]) -> bool:
    """コンボ列に非プレイアブル技が含まれるかを判定する。"""
    banned = NON_PLAYABLE_MOVES.get(miner_slug.lower())
    if not banned:
        return False
    return any(m in banned for m in moves)


def clean_execution_note(raw_notes: Any, *, max_len: int = 160) -> str | None:
    """コンボの `notes` から Wiki 構文残骸や内部タグを除去し、実戦の実行注記（ディレイ・スイートスポット等）を返す。"""
    if not raw_notes:
        return None
    if isinstance(raw_notes, list):
        parts: list[str] = []
        has_delay = False
        for item in raw_notes:
            s = str(item).strip()
            if not s:
                continue
            if s.lower() == "delay":
                has_delay = True
                continue
            if _INTERNAL_NOTE_TAG_RE.match(s):
                continue
            s = _WIKI_BLOCK_TAIL_RE.sub("", s).strip()
            if s and s not in parts:
                parts.append(s)
        if has_delay and not any("delay" in p.lower() or "ディレイ" in p or "遅らせ" in p for p in parts):
            parts.insert(0, "ディレイ(遅らせ)必要")
        text = " / ".join(parts)
    else:
        text = _WIKI_BLOCK_TAIL_RE.sub("", str(raw_notes)).strip()
        text = re.sub(r"\s+", " ", text).strip()

    if not text or _NOISE_PRE_RE.match(text):
        return None
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def clean_preconditions(raw_pre: list[Any] | None) -> list[str]:
    """Wiki 抽出ノイズ (`|}}` 等) を除去した読みやすい precondition リストを返す。"""
    out: list[str] = []
    for item in raw_pre or []:
        s = str(item).strip()
        if not s or _NOISE_PRE_RE.match(s):
            continue
        s = _NOISE_TAIL_RE.sub("", s).strip()
        if not s or s.lower() in ("any", "anywhere", "*anywhere"):
            continue
        if s not in out:
            out.append(s)
    return out


def normalize_combo_constraints(combo: dict[str, Any]) -> NormalizedComboConstraints:
    """コンボJSON（Muse 構造化フィールド優先＋既存 preconditions/notes フォールバック）を正規化する。"""
    raw_pre = combo.get("preconditions") or []
    cleaned_pre = clean_preconditions(raw_pre)
    pre_blob = " ".join(str(p) for p in raw_pre)
    note_blob = str(combo.get("notes") or "")
    combined = f"{pre_blob} {note_blob}"

    # 1. 画面位置
    pos = combo.get("position")
    if not pos or pos not in (
        "any", "midscreen", "corner", "near_corner", "back_to_corner", "wall_splat", "stun"
    ):
        low_pre = pre_blob.lower()
        if "wall_splat" in low_pre:
            pos = "wall_splat"
        elif re.search(r"\bstun\b", low_pre):
            pos = "stun"
        elif "back_to_corner" in low_pre or "端背負い" in pre_blob:
            pos = "back_to_corner"
        elif "画面端付近" in pre_blob or "near_corner" in low_pre:
            pos = "near_corner"
        elif "corner" in low_pre or "画面端" in pre_blob:
            pos = "corner"
        elif "midscreen" in low_pre and "anywhere/midscreen" not in low_pre:
            pos = "midscreen"
        else:
            pos = "any"

    side_switch = bool(combo.get("side_switch")) or bool(_SIDE_SWITCH_RE.search(combined))

    # 2. 距離
    spacing = combo.get("spacing") or "any"
    if spacing == "any":
        low_pre = pre_blob.lower()
        if "point_blank" in low_pre:
            spacing = "point_blank"
        elif "close" in low_pre:
            spacing = "close"
        elif "spaced" in low_pre:
            spacing = "tip"

    # 3. 相手体格・身長・姿勢・キャラ限
    oc = combo.get("opponent_constraints")
    has_struct = isinstance(oc, dict) and bool(oc)
    stance = (oc.get("stance") if has_struct else None) or "any"
    body_size = (oc.get("body_size") if has_struct else None) or "any"
    height = (oc.get("height") if has_struct else None) or "any"
    crouch_hurtbox = (oc.get("crouch_hurtbox") if has_struct else None) or "any"
    specific_chars = [str(c).lower() for c in ((oc.get("specific_characters") if has_struct else None) or [])]
    excluded_chars = [str(c).lower() for c in ((oc.get("excluded_characters") if has_struct else None) or [])]

    if stance == "any":
        if _STANDING_ONLY_RE.search(combined):
            stance = "standing"
        elif "opponent_airborne" in pre_blob.lower():
            stance = "airborne"
        elif "backturned_opponent" in pre_blob.lower():
            stance = "backturned"

    if body_size == "any" and _BIG_BODY_NOTE_RE.search(combined):
        body_size = "big_body"

    if height == "any" and _TALL_ONLY_RE.search(combined):
        height = "tall"

    crouch_whiff_warning = bool(_CROUCH_WHIFF_RE.search(note_blob))

    return NormalizedComboConstraints(
        position=pos,
        side_switch=side_switch,
        spacing=spacing,
        stance=stance,
        body_size=body_size,
        height=height,
        crouch_hurtbox=crouch_hurtbox,
        specific_characters=specific_chars,
        excluded_characters=excluded_chars,
        crouch_whiff_warning=crouch_whiff_warning,
        has_structured_opponent_meta=has_struct,
        clean_preconditions=cleaned_pre,
    )


def position_matches(combo_pos: str, requested_pos: str) -> bool:
    """要求された画面位置で、そのコンボが成立可能かを厳格に判定する。"""
    if requested_pos == "anywhere":
        return True
    if requested_pos == "midscreen":
        return combo_pos in ("any", "midscreen")
    if requested_pos == "corner":
        return combo_pos in ("any", "midscreen", "corner", "near_corner")
    if requested_pos == "near_corner":
        return combo_pos in ("any", "midscreen", "near_corner")
    if requested_pos == "back_to_corner":
        return combo_pos in ("any", "midscreen", "back_to_corner")
    if requested_pos == "wall_splat":
        return combo_pos in ("any", "corner", "wall_splat")
    if requested_pos == "stun":
        return combo_pos in ("any", "corner", "stun")
    return True


def resolve_opponent_profile(
    store: SF6DataStore,
    *,
    opponent_character: str | None = None,
    opponent_body_size: str | None = None,
    opponent_height: str | None = None,
    opponent_stance: str | None = None,
) -> OpponentQueryProfile:
    """相手キャラ名および明示指定された体格・身長・姿勢からプロファイルを組み立てる。"""
    prof = OpponentQueryProfile(stance=opponent_stance)

    if opponent_character:
        opp_info = store.resolve_character(opponent_character)
        if opp_info:
            mslug = opp_info["miner_slug"]
            prof.character_slug = mslug
            prof.character_ja = opp_info["display_name_ja"]
            opp_master = store.get_master(mslug)
            hp_val = ((opp_master or {}).get("character_data") or {}).get("hp")
            if isinstance(hp_val, (int, float)) and hp_val > 0:
                prof.max_hp = int(hp_val)

            # 1. Muse の character_profiles.json を最優先
            cp = store.get_character_profile(mslug)
            if cp:
                prof.body_size = cp.get("body_size")
                prof.height_class = cp.get("height_class")
                prof.crouch_hurtbox_class = cp.get("crouch_hurtbox_class")
                prof.profile_source = "character_profiles"
            else:
                # 2. 未配置時は既知ベースライン (一般キャラは standard)
                base = _BASELINE_BODY_PROFILES.get(mslug)
                if base:
                    prof.body_size = base["body_size"]
                    prof.height_class = base["height_class"]
                    prof.crouch_hurtbox_class = base["crouch_hurtbox_class"]
                else:
                    prof.body_size = "standard"
                    prof.height_class = "standard"
                    prof.crouch_hurtbox_class = "standard"
                prof.profile_source = "baseline"

    # ユーザーが明示した体格・身長があればそちらを優先上書き
    if opponent_body_size:
        prof.body_size = opponent_body_size
        if prof.profile_source == "unspecified":
            prof.profile_source = "explicit"
    if opponent_height:
        prof.height_class = opponent_height
        if prof.profile_source == "unspecified":
            prof.profile_source = "explicit"

    return prof


def evaluate_opponent_compatibility(
    constraints: NormalizedComboConstraints,
    opp: OpponentQueryProfile,
) -> tuple[str, str | None]:
    """コンボの相手制約とクエリの相手プロファイルを照合する。

    Returns:
        ("compatible" | "caution" | "incompatible", 日本語理由 or None)
    """
    if not opp.has_body_or_stance_filter:
        return "compatible", None

    # 1. 特定キャラ限定 / 除外
    if opp.character_slug:
        if constraints.specific_characters and opp.character_slug not in constraints.specific_characters:
            return "incompatible", f"限定キャラ({', '.join(constraints.specific_characters)})対象外"
        if constraints.excluded_characters and opp.character_slug in constraints.excluded_characters:
            return "incompatible", f"{opp.character_ja or opp.character_slug}には不成立"

    # 2. 体格 (big_body / standard / small)
    if opp.body_size:
        if constraints.body_size == "big_body" and opp.body_size != "big_body":
            return "incompatible", "デカキャラ限定ルート"
        if constraints.body_size in ("standard_or_larger", "not_small") and opp.body_size == "small":
            return "incompatible", "小柄キャラには不成立"

    # 3. 身長 (tall / standard / short)
    if opp.height_class:
        if constraints.height == "tall" and opp.height_class != "tall":
            return "incompatible", "高身長キャラ限定ルート"
        if constraints.height == "not_short" and opp.height_class == "short":
            return "incompatible", "低身長キャラには不成立"

    # 4. 姿勢 (standing / crouching / airborne)
    if opp.stance == "crouching":
        if constraints.stance == "standing":
            if opp.crouch_hurtbox_class == "tall_crouch":
                return "caution", "立ち限定表記（ただししゃがみ高判定キャラのため入る可能性あり・要確認）"
            return "incompatible", "立ち限定ルート（しゃがみ不可）"
        if constraints.crouch_whiff_warning:
            if opp.crouch_hurtbox_class == "tall_crouch":
                return "caution", "しゃがみスカり注記あり（高判定キャラは当たる場合あり・要確認）"
            return "caution", "しゃがみ相手にはスカる注記あり"
    elif opp.stance == "standing":
        if constraints.stance == "crouching":
            return "incompatible", "しゃがみ限定ルート"
        if constraints.stance == "airborne":
            return "incompatible", "空中ヒット限定ルート"
    elif opp.stance == "airborne":
        if constraints.stance in ("standing", "crouching"):
            return "incompatible", "地上限定ルート"

    if constraints.crouch_hurtbox == "tall_crouch_only" and opp.crouch_hurtbox_class not in (None, "tall_crouch"):
        return "incompatible", "しゃがみ高判定キャラ限定"

    return "compatible", None
