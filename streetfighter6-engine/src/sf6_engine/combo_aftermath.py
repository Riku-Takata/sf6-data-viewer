"""コンボを当てた後の状況 (有利フレームと前ステップ後の有利) を求める。

技表の有利フレームは、地上の相手に最速で当てたときの値である。浮いた相手への締めは
当たる高さと持続で前後するので、確定値 (`exact`) と目安を区別して返す。
"""
from __future__ import annotations

import re
from typing import Any

from sf6_engine.damage_engine import resolve_move_row

_BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_AIRBORNE_RE = re.compile(r"KD|Launch|Crumple|Tumble|Spin", re.IGNORECASE)
_KD_RE = re.compile(r"(H?KD)\s*([+-]\s*\d+)(?:~(\d+))?", re.IGNORECASE)
_STANDING_RE = re.compile(r"\s*([+-]?\d+)\s*(?:$|~)")
_DRIVE_RUSH = ("drive_rush_cancel", "raw_drive_rush")


def _advantage_text(row: dict[str, Any], *, first: bool, hit_state: str) -> str:
    frame = row.get("frame") or {}
    raw = frame.get("punish_adv") if first and hit_state == "punish_counter" else None
    return _BRACKETS_RE.sub("", str(raw or frame.get("hit_adv") or ""))


def combo_aftermath(
    moves: list[str],
    link_types: list[str],
    master_json: dict[str, Any],
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]],
    *,
    hit_state: str = "normal",
) -> dict[str, Any] | None:
    """締めを当てた後の状況。

    `state` は knockdown / hard_knockdown / standing。値は `kd_adv`〜`kd_adv_max` (ダウン) か
    `hit_adv` (立ち)。`after_fwd_dash_adv` は前ステップ 1 回の後に残る有利。
    """
    variants, primary = master_index
    rows = [resolve_move_row(m, variants, primary) for m in moves]
    if not rows or any(r is None for r in rows):
        return None
    last = moves[-1]
    single = len(moves) == 1
    facts = (master_json.get("corrections") or {}).get("aftermath") or {}
    airborne = any(
        _AIRBORNE_RE.search(_advantage_text(r, first=i == 0, hit_state=hit_state))
        for i, r in enumerate(rows[:-1])
    )
    text = _advantage_text(rows[-1], first=single, hit_state=hit_state)
    out: dict[str, Any] = {
        "finisher": last, "state": None, "exact": False, "note": None,
        "kd_adv": None, "kd_adv_max": None, "hit_adv": None,
        "fwd_dash_f": None, "after_fwd_dash_adv": None, "after_fwd_dash_adv_max": None,
    }

    kd = _KD_RE.search(text)
    if not kd:
        standing = _STANDING_RE.match(text)
        if not standing or airborne:
            return None  # 数値が無い、または立ちヒット用の値しか無い技で浮いた相手を締めた
        bonus = 4 if not single and link_types and link_types[-1] in _DRIVE_RUSH else 0
        if single and hit_state == "counter_hit":
            bonus = 2
        return {**out, "state": "standing", "exact": True, "hit_adv": int(standing.group(1)) + bonus}

    low = int(kd.group(2).replace(" ", ""))
    high = int(kd.group(3)) if kd.group(3) else low
    exact = not airborne or last in (facts.get("fixed_advantage") or [])
    note = None if exact else "浮いた相手への締めなので、当たる高さで前後する"
    if airborne and last in (facts.get("juggle_advantage") or {}):
        low, high = facts["juggle_advantage"][last]
    for tail in facts.get("tails") or []:
        if moves[-len(tail["moves"]):] == tail["moves"]:
            low, high = tail["advantage"]
            exact, note = bool(tail.get("exact")), tail.get("note")
            break

    out.update(
        state="hard_knockdown" if kd.group(1).upper() == "HKD" else "knockdown",
        exact=exact, note=note, kd_adv=low, kd_adv_max=high,
    )
    dash = (master_json.get("character_data") or {}).get("fwdDashSpd")
    if isinstance(dash, (int, float)):
        out.update(fwd_dash_f=int(dash), after_fwd_dash_adv=low - int(dash), after_fwd_dash_adv_max=high - int(dash))
    return out


def _signed(value: int) -> str:
    return f"{value:+d}" if value else "±0"


def _span(low: int, high: int) -> str:
    return f"{_signed(low)}F" if low == high else f"{_signed(low)}〜{_signed(high)}F"


def format_aftermath(after: dict[str, Any] | None) -> str:
    """例: `締め後: ダウン +32F → 前ステ後 +9F`。"""
    if not after:
        return "締め後: 有利フレーム不明"
    if after["state"] == "standing":
        return f"締め後: 立ちのまま {_signed(after['hit_adv'])}F"
    label = "強制ダウン" if after["state"] == "hard_knockdown" else "ダウン"
    approx = "" if after["exact"] else "目安 "
    text = f"締め後: {label} {approx}{_span(after['kd_adv'], after['kd_adv_max'])}"
    if after["after_fwd_dash_adv"] is not None:
        text += f" → 前ステ後 {_span(after['after_fwd_dash_adv'], after['after_fwd_dash_adv_max'])}"
    return text + (f"（{after['note']}）" if after["note"] else "")
