"""保存済みの「ダメージ不一致」警告を、現行エンジンで再判定する。

`damage_mismatch` は旧エンジン (v1.8) の計算値と報告値を比べて付いた印で、補正規則を直した後も残る。
報告ダメージと現行の計算が一致した行からこの警告を外し、ほかに警告が無ければ `verified` に戻す。
読み込んだデータだけを書き換え、ミラーのファイルは変更しない。

キャラ別の補正データ (`data/corrections/<slug>.json`) があれば、報告値の側の事情
(締めの SA を含まない・調整前の技の値で計算されている) も確かめ、`damage_note` に理由を残す。
"""
from __future__ import annotations

import copy
from typing import Any

from sf6_engine.combo_service import _combo_damage_for_query
from sf6_engine.damage_engine import build_master_index

_FLAG = "damage_mismatch"
_TOLERANCE = 1  # 端数処理の差
_HIT_STATES = {"counter_hit": "counter_hit", "counter_or_better": "counter_hit", "punish_counter": "punish_counter"}


def _master_with_previous_values(master_json: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    old = {**master_json, "moves": copy.deepcopy(master_json.get("moves") or [])}
    for row in old["moves"]:
        change = previous.get(row.get("notation")) or {}
        if "starter_scaling_pct" in change:
            row.setdefault("scaling", {})["starter_scaling_pct"] = change["starter_scaling_pct"]
        if "hit_values" in change:
            row["hit_values"] = list(change["hit_values"])
            row["hit_values_for_damage"] = row.get("damage")
    return old


def recheck_damage_flags(
    combos: list[dict[str, Any]],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
) -> int:
    """一致した行の警告を外す。`verified` に戻した行数を返す。"""
    corrections = master_json.get("corrections") or {}
    fixes = corrections.get("combos") or {}
    rules = corrections.get("reported_damage") or {}
    supers = rules.get("optional_final_supers") or []
    previous = rules.get("previous_values") or {}
    masters: dict[bool, tuple[dict[str, Any], Any]] = {}

    def damage(combo: dict[str, Any], *, old_values: bool) -> int | None:
        if old_values not in masters:
            m = _master_with_previous_values(master_json, previous) if old_values else master_json
            masters[old_values] = (m, build_master_index(m))
        m, index = masters[old_values]
        return _combo_damage_for_query(
            combo, m, scaling_system, index,
            hit_state=_HIT_STATES.get(str(combo.get("starter_condition")), "normal"),
            prefer_ca=False, medal_level=None,
        )[0]

    def explanation(combo: dict[str, Any], reported: int) -> str | None:
        """報告値と一致する条件。一致しなければ None、そのままで一致すれば空文字列。"""
        moves = combo["moves"]
        without_super = {**combo, "moves": moves[:-1], "links": (combo.get("links") or [])[:-1]}
        for old_values in (False, True) if any(m in previous for m in moves) else (False,):
            for drop in (False, True) if len(moves) > 1 and moves[-1] in supers else (False,):
                value = damage(without_super if drop else combo, old_values=old_values)
                if value is not None and abs(value - reported) <= _TOLERANCE:
                    return "、".join(
                        ["報告値は締めの SA を含まない"] * drop + ["報告値は調整前の技の値による"] * old_values
                    )
        return None

    restored = 0
    for c in combos:
        warnings = c.get("validation_warnings") or []
        kept = [w for w in warnings if str(w).split(":", 1)[0] != _FLAG]
        reported = c.get("damage_reported")
        fix = fixes.get(c.get("combo_id")) or {}
        if fix and (fix["moves"] != c.get("moves") or fix["damage_reported"] != reported):
            fix = {}  # ミラー側の行が変わったら、この行の補正は使わない
        if fix.get("reject"):
            c["validation_status"] = "rejected"
            c["validation_warnings"] = [*warnings, f"superseded:{fix['reject']}"]
            continue
        if len(kept) == len(warnings) or not reported or not c.get("moves"):
            continue
        note = fix.get("note") or explanation(c, reported)
        if note is None:
            continue
        if note:
            c["damage_note"] = note
        c["validation_warnings"] = kept
        if not kept and c.get("validation_status") == "needs_review":
            c["validation_status"] = "verified"
            restored += 1
    return restored
