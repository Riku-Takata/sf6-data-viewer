"""保存済みの「ダメージ不一致」警告を、現行エンジンで再判定する。

`damage_mismatch` は旧エンジン (v1.8) の計算値と報告値を比べて付いた印で、補正規則を直した後も残る。
報告ダメージと現行の計算が一致した行からこの警告を外し、ほかに警告が無ければ `verified` に戻す。
読み込んだデータだけを書き換え、ミラーのファイルは変更しない。
"""
from __future__ import annotations

from typing import Any

from sf6_engine.combo_service import _combo_damage_for_query
from sf6_engine.damage_engine import build_master_index

_FLAG = "damage_mismatch"
_TOLERANCE = 1  # 端数処理の差
_HIT_STATES = {"counter_hit": "counter_hit", "counter_or_better": "counter_hit", "punish_counter": "punish_counter"}


def recheck_damage_flags(
    combos: list[dict[str, Any]],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
) -> int:
    """一致した行の警告を外す。`verified` に戻した行数を返す。"""
    master_index = None
    restored = 0
    for c in combos:
        warnings = c.get("validation_warnings") or []
        kept = [w for w in warnings if str(w).split(":", 1)[0] != _FLAG]
        reported = c.get("damage_reported")
        if len(kept) == len(warnings) or not reported or not c.get("moves"):
            continue
        master_index = master_index or build_master_index(master_json)
        damage, _ = _combo_damage_for_query(
            c, master_json, scaling_system, master_index,
            hit_state=_HIT_STATES.get(str(c.get("starter_condition")), "normal"),
            prefer_ca=False, medal_level=None,
        )
        if damage is None or abs(damage - reported) > _TOLERANCE:
            continue
        c["validation_warnings"] = kept
        if not kept and c.get("validation_status") == "needs_review":
            c["validation_status"] = "verified"
            restored += 1
    return restored
