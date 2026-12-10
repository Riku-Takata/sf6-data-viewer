"""Bot 側コンボ妥当性バリデータ＆Muse 検証メタデータ受入レイヤー (Sanity Gate)。

`muse_data_validation_spec.md` (v1.0) の C-01〜C-10 ルールを Read-Only Bot 側でも
受け入れ・フォールバック検証する。

役割:
  1. Muse が付与する構造化フィールドを最優先で読み取る:
     - `validation_status`: `"verified" | "needs_review" | "rejected"`
     - `source_trust`: `"verified_training" | "community_wiki" | "article_extracted" | "template_expansion"`
     - `difficulty`: `"easy" | "medium" | "hard" | "very_hard"`
     - `execution_tags`: `["delay", "variable_delay", "sweet_spot", "microwalk", "low_juggle", ...]`
     - `execution_notes`: 人間向け実行注記（存在時は生 `notes` より優先）
  2. Muse 未検証の現行レコードに対しても、以下の決定論 Sanity Gate を実行し、
     豪鬼 `Akuma-0142` (`214PP(+1F) -> 4HK(12F)` の 2段目派生 `214PP~6P` 抜け) のような
     明らかにフレーム破綻したコンボが Tier 1 の 1位を乗っ取る事故を防止する:
     - `C-01`: マスター未解決記法 (`<強SA2>` 等) → `rejected`
     - `C-02`: 非プレイアブル技（SiRNボス豪鬼等）や終了 SA 後追撃 → `rejected`
     - `C-03`: 派生技 `M~*` を持つ必殺技 `M` から `link` で次技へ繋いでいるのに、
       `M` 単体の有効有利フレーム < 次技 `startup` → `needs_review` (`missing_followup`)
     - `C-06`: `requires_meter_gain` 明示なしで SA を2回以上消費 → `needs_review` (`multi_sa`)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sf6_engine.combo_constraints import clean_execution_note, contains_non_playable_move
from sf6_engine.damage_engine import resolve_move_row, sa_cost_of
from sf6_engine.juggle_model import is_super_terminating

_INT_HEAD_RE = re.compile(r"([+-]?\d+)")
_KD_OR_SPECIAL_STATE_RE = re.compile(r"\b(?:H?KD|Launch|Crumple|Stagger|Spin)\b", re.IGNORECASE)

# ソース信頼度の優先ランク（小さいほど高信頼）
SOURCE_TRUST_RANK: dict[str, int] = {
    "verified_training": 0,
    "community_wiki": 1,
    "article_extracted": 2,
    "template_expansion": 3,
}

DIFFICULTY_LABELS_JA: dict[str, str] = {
    "easy": "易",
    "medium": "標準",
    "hard": "高難度",
    "very_hard": "超高難度",
}

EXECUTION_TAG_LABELS_JA: dict[str, str] = {
    "delay": "ディレイ",
    "variable_delay": "可変ディレイ",
    "sweet_spot": "先端/スイートスポット",
    "microwalk": "微歩き",
    "low_juggle": "低め当て",
    "tight_timing": "シビア",
}


@dataclass(frozen=True)
class ComboValidationResult:
    """1コンボに対する妥当性・信頼度・実行難度の統合評価。"""
    status: str                         # verified / needs_review / rejected
    source_trust: str                   # verified_training / community_wiki / article_extracted / template_expansion
    warnings: tuple[str, ...]
    difficulty: str | None = None
    execution_tags: tuple[str, ...] = ()
    execution_note: str | None = None

    @property
    def is_rejected(self) -> bool:
        return self.status == "rejected"

    @property
    def is_needs_review(self) -> bool:
        return self.status == "needs_review"

    @property
    def trust_rank(self) -> int:
        return SOURCE_TRUST_RANK.get(self.source_trust, 2)

    def difficulty_badge(self) -> str | None:
        parts: list[str] = []
        if self.difficulty and self.difficulty in DIFFICULTY_LABELS_JA:
            parts.append(f"難度:{DIFFICULTY_LABELS_JA[self.difficulty]}")
        if self.execution_tags:
            tags_ja = [EXECUTION_TAG_LABELS_JA.get(t, t) for t in self.execution_tags[:3]]
            parts.append("/".join(tags_ja))
        return "・".join(parts) if parts else None


def _parse_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    m = _INT_HEAD_RE.match(str(val or "").strip())
    return int(m.group(1)) if m else None


def _infer_source_trust(combo: dict[str, Any]) -> str:
    explicit = str(combo.get("source_trust") or "").strip().lower()
    if explicit in SOURCE_TRUST_RANK:
        return explicit
    if combo.get("record_type") == "template_expansion":
        return "template_expansion"
    if combo.get("damage_reported") is not None:
        return "verified_training"
    src = str(combo.get("source") or "").lower()
    if "supercombo" in src or "sf6-lab" in src:
        return "community_wiki"
    if src.startswith("http"):
        return "article_extracted"
    return "community_wiki"


def _infer_execution_tags(combo: dict[str, Any], exec_note: str | None) -> tuple[str, ...]:
    raw_tags = combo.get("execution_tags")
    if isinstance(raw_tags, list) and raw_tags:
        return tuple(str(t).strip() for t in raw_tags if str(t).strip())
    if not exec_note:
        return ()
    low = exec_note.lower()
    tags: list[str] = []
    if "delay" in low or "ディレイ" in exec_note or "遅らせ" in exec_note:
        tags.append("delay")
    if "sweet spot" in low or "スイートスポット" in exec_note:
        tags.append("sweet_spot")
    if "microwalk" in low or "micro-walk" in low or "微歩き" in exec_note:
        tags.append("microwalk")
    if "close as possible to the ground" in low or "low to the ground" in low or "低め" in exec_note:
        tags.append("low_juggle")
    return tuple(tags)


def build_followup_index(primary: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    """`M~*` 派生技を持つベース技の索引を構築する (例: `214PP` -> `['214PP~6P']`)。"""
    out: dict[str, list[str]] = {}
    for notation in primary:
        if "~" in notation:
            base = notation.split("~", 1)[0]
            out.setdefault(base, []).append(notation)
    return out


def validate_combo_record(
    combo: dict[str, Any],
    miner_slug: str,
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    *,
    followup_index: dict[str, list[str]] | None = None,
    note_max_len: int = 120,
) -> ComboValidationResult:
    """1コンボの検証状態・信頼度・実行注記を評価する (Muse 構造化フィールド優先 + 自動 Sanity Gate)。"""
    variants, primary = master_index
    slug = miner_slug.lower()
    moves = combo.get("moves") or []
    ltypes = [lk.get("link_type", "link") for lk in (combo.get("links") or [])]

    source_trust = _infer_source_trust(combo)
    raw_note = combo.get("execution_notes") if combo.get("execution_notes") is not None else combo.get("notes")
    exec_note = clean_execution_note(raw_note, max_len=note_max_len)
    exec_tags = _infer_execution_tags(combo, exec_note)
    difficulty = str(combo.get("difficulty")).strip().lower() if combo.get("difficulty") else None
    if difficulty not in DIFFICULTY_LABELS_JA:
        difficulty = None

    warnings: list[str] = [str(w) for w in (combo.get("validation_warnings") or []) if str(w).strip()]

    # Muse 側が明示的に rejected を付けていればそのまま尊重
    explicit_status = str(combo.get("validation_status") or "").strip().lower()
    if explicit_status == "rejected":
        return ComboValidationResult(
            status="rejected",
            source_trust=source_trust,
            warnings=tuple(warnings or ["muse_rejected"]),
            difficulty=difficulty,
            execution_tags=exec_tags,
            execution_note=exec_note,
        )

    # C-01 / C-02: 空・非プレイアブル・未解決記法・終了SA追撃は即 rejected
    if not moves or contains_non_playable_move(slug, moves):
        return ComboValidationResult(
            status="rejected",
            source_trust=source_trust,
            warnings=("non_playable_or_empty",),
            difficulty=difficulty,
            execution_tags=exec_tags,
            execution_note=exec_note,
        )

    resolved_rows: list[dict[str, Any]] = []
    sa_count = 0
    for idx, mv in enumerate(moves):
        row = resolve_move_row(mv, variants, primary)
        if row is None:
            return ComboValidationResult(
                status="rejected",
                source_trust=source_trust,
                warnings=(f"unresolved_move:{mv}",),
                difficulty=difficulty,
                execution_tags=exec_tags,
                execution_note=exec_note,
            )
        resolved_rows.append(row)
        if sa_cost_of(row) > 0:
            sa_count += 1
        if idx < len(moves) - 1 and is_super_terminating(slug, mv, row):
            return ComboValidationResult(
                status="rejected",
                source_trust=source_trust,
                warnings=(f"followup_after_terminating_sa:{mv}",),
                difficulty=difficulty,
                execution_tags=exec_tags,
                execution_note=exec_note,
            )

    # Muse 側が明示的に needs_review なら維持
    status = "needs_review" if explicit_status == "needs_review" else "verified"

    # C-06: ゲージ回収明示なしで SA を 2 回以上消費
    if sa_count >= 2 and not combo.get("requires_meter_gain"):
        status = "needs_review"
        warnings.append("multi_sa_without_meter_gain")

    # C-03 & C-04: 派生抜け検出 + 地上通常技のフレーム接続不能 / キャンセル不可技のキャンセル検出
    fmap = followup_index if followup_index is not None else build_followup_index(primary)
    starter_cond = str(combo.get("starter_condition") or "normal").lower()
    has_launched = False
    for i in range(min(len(moves) - 1, len(ltypes))):
        lt = ltypes[i]
        m1, m2 = moves[i], moves[i + 1]
        r1, r2 = resolved_rows[i], resolved_rows[i + 1]
        cat1 = (r1.get("category") or "").lower()
        cat2 = (r2.get("category") or "").lower()
        fr1 = r1.get("frame") or {}
        ha1_raw = str(fr1.get("hit_adv") or "")
        if _KD_OR_SPECIAL_STATE_RE.search(ha1_raw) or cat1 == "super":
            has_launched = True

        # C-04b: キャンセル不可の地上通常技（例: ケン 5HK cancel=['-']）から cancel している破綻
        if lt == "cancel" and cat1 == "ground_normal":
            cancels = [str(x).strip() for x in (r1.get("cancel_routes") or []) if str(x).strip()]
            if cancels == ["-"]:
                status = "needs_review"
                warnings.append(f"キャンセル不可技からのキャンセル:{m1}→{m2}")
                continue

        if lt != "link":
            continue

        if i == 0 and starter_cond == "punish_counter":
            adv_raw = str(fr1.get("punish_adv") or ha1_raw)
            eff_adv = _parse_int(fr1.get("punish_adv"))
            if eff_adv is None:
                base_ha = _parse_int(ha1_raw)
                eff_adv = (base_ha + 4) if base_ha is not None else None
        elif i == 0 and starter_cond in ("counter_hit", "counter_or_better"):
            adv_raw = ha1_raw
            base_ha = _parse_int(adv_raw)
            eff_adv = (base_ha + 2) if base_ha is not None else None
        elif i >= 1 and ltypes[i - 1] in ("drive_rush_cancel", "raw_drive_rush"):
            adv_raw = ha1_raw
            base_ha = _parse_int(adv_raw)
            eff_adv = (base_ha + 4) if base_ha is not None else None
        else:
            adv_raw = ha1_raw
            eff_adv = _parse_int(adv_raw)

        if _KD_OR_SPECIAL_STATE_RE.search(adv_raw):
            continue
        st2 = _parse_int((r2.get("frame") or {}).get("startup"))
        if eff_adv is None or st2 is None or eff_adv >= st2:
            continue

        # C-03: 派生技を持つ必殺技の派生抜け (例: 豪鬼 214PP(+1F) -> 4HK(12F))
        if cat1 == "special":
            if cat2 == "super":
                cancels = {str(x).lower() for x in (r1.get("cancel_routes") or [])}
                if any(k in cancels for k in ("super", "sa3", "sa2", "sa1", "all")):
                    continue
            if m1 in fmap:
                status = "needs_review"
                fup_hint = "/".join(fmap[m1][:2])
                warnings.append(f"派生抜け疑い:{m1}({adv_raw})→{m2}(発生{st2}F) ※{fup_hint}欠落の可能性")
        # C-04a: 地上状態での 地上通常技→地上通常技 のフレーム不能 link (例: ケン 5HP(+3F) -> 2HP(8F), '/' 誤展開)
        # ※必殺技/SA への link 表記（cancel の誤記）および空中ジャグル中の通常技拾い（例: Ed 6HP>6HP）は除外
        elif cat1 == "ground_normal" and cat2 == "ground_normal" and not has_launched and "~" not in m2:
            if eff_adv + 2 < st2:
                status = "needs_review"
                warnings.append(f"フレーム接続不可疑い:{m1}({adv_raw})→{m2}(発生{st2}F)")

    return ComboValidationResult(
        status=status,
        source_trust=source_trust,
        warnings=tuple(dict.fromkeys(warnings)),
        difficulty=difficulty,
        execution_tags=exec_tags,
        execution_note=exec_note,
    )
