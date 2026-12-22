"""リンク DB に抜けている「確認済みのつながり」を、読み込み時に補う。

補正データ (`data/corrections/<slug>.json`) に `links` があるキャラだけが対象。
  1. 検証済みコンボに使われているのに、リンク DB で `verified` でない組
  2. 対戦映像で確認した組 (`links.video`)
  3. カウンターでもつながるのに「パニッシュカウンター限定」と記録された組の条件

条件はフレーム表とジャグル状態から決める。浮いた相手にしか使われていない組は `air_only` とし、
地上の相手へのつながりとしては扱わない。ミラーのファイルは変更しない。
"""
from __future__ import annotations

import re
from typing import Any

from sf6_engine.damage_engine import DRIVE_IMPACT, build_master_index
from sf6_engine.juggle_model import MoveJuggleProfile, step_juggle_state

_ORDER = {"normal": 0, "counter_hit": 1, "counter_or_better": 1, "punish_counter": 2}
_LEADING_INT = re.compile(r"\s*([+-]?\d+)")


def _frames(value: Any) -> int | None:
    m = _LEADING_INT.match(str(value or ""))
    return int(m.group(1)) if m else None


def _weakest_counter(row: dict[str, Any], to_row: dict[str, Any]) -> str | None:
    """地上の目押しが成立する最も緩い当たり方。フレームで判定できない・成立しないなら None。"""
    frame = row.get("frame") or {}
    advantage, startup = _frames(frame.get("hit_adv")), _frames((to_row.get("frame") or {}).get("startup"))
    if advantage is None or startup is None:
        return None
    punish = _frames(frame.get("punish_adv"))
    for state, adv in (
        ("normal", advantage),
        ("counter_hit", advantage + 2),
        ("punish_counter", advantage + 4 if punish is None else punish),
    ):
        if adv >= startup:
            return state
    return None


def _airborne_after_each_move(combo: dict[str, Any], primary: dict[str, dict[str, Any]]) -> list[bool]:
    airborne, count = False, 0
    out: list[bool] = []
    links = combo.get("links") or []
    for i, name in enumerate(combo["moves"]):
        row = primary[name]
        state = step_juggle_state(
            airborne, count, MoveJuggleProfile.from_master_row(row), len(row.get("hit_values") or [1]),
            row=row, hit_state=str(combo.get("starter_condition") or "normal") if i == 0 else "normal",
            next_link=links[i].get("link_type") if i < len(links) else None,
        )
        # 状態機械が弾いても、検証済みコンボなので浮いたまま続いているとみなす
        airborne, count = state if state is not None else (True, count)
        if name == DRIVE_IMPACT:
            airborne = True  # 膝崩れ・壁やられへの追撃は浮いた相手に当てる
        out.append(airborne)
    return out


def add_confirmed_links(
    links_bundle: dict[str, Any], combos_bundle: dict[str, Any], master_json: dict[str, Any]
) -> int:
    """確認済みのつながりを `verified` として加え、加えた数を返す。"""
    facts = (master_json.get("corrections") or {}).get("links")
    links = links_bundle.get("links")
    if not facts or links is None:
        return 0
    primary = build_master_index(master_json)[1]

    for link in links:
        if link.get("link_type") != "link" or (link.get("conditions") or {}).get("hit_type") != "punish_counter":
            continue
        a, b = primary.get(link.get("from")), primary.get(link.get("to"))
        if a and b and (a.get("category") or "").lower() == "ground_normal":
            if _weakest_counter(a, b) == "counter_hit":
                link["conditions"] = {**link["conditions"], "hit_type": "counter_hit"}

    known = {(x["from"], x["to"], x["link_type"]) for x in links if x.get("confidence") == "verified"}
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for combo in combos_bundle.get("combos") or []:
        moves, steps = combo.get("moves") or [], combo.get("links") or []
        if combo.get("validation_status") != "verified" or any(m not in primary for m in moves):
            continue
        airborne = _airborne_after_each_move(combo, primary)
        for i, step in enumerate(steps[: len(moves) - 1]):
            key = (moves[i], moves[i + 1], step.get("link_type", "link"))
            if key in known:
                continue
            counter = str(combo.get("starter_condition") or "normal") if i == 0 else "normal"
            if key[2] == "link" and not airborne[i]:
                counter = _weakest_counter(primary[key[0]], primary[key[1]]) or counter
            entry = found.setdefault(key, {"counter": counter, "air_only": True, "combos": []})
            if _ORDER.get(counter, 0) < _ORDER.get(entry["counter"], 0):
                entry["counter"] = counter
            entry["air_only"] = entry["air_only"] and airborne[i]
            entry["combos"].append(combo["combo_id"])

    added = [
        {
            "from": a, "to": b, "link_type": kind, "conditions": {"hit_type": e["counter"]},
            "confidence": "verified", "source": "検証済みコンボ", "seen_in_combos": len(e["combos"]),
            # インパクト自体は地上の相手に当たるので、そこからの組には付けない
            **({"air_only": True} if e["air_only"] and a != DRIVE_IMPACT else {}),
        }
        for (a, b, kind), e in found.items()
    ]
    for v in facts.get("video") or []:
        key = (v["from"], v["to"], v["type"])
        if key in known or key in found or v["from"] not in primary or v["to"] not in primary:
            continue
        added.append({
            "from": v["from"], "to": v["to"], "link_type": v["type"], "conditions": {"hit_type": v["counter"]},
            "confidence": "verified", "source": f"対戦映像 (100 試合中 {v['seen']} 回、目視 {v['eye']} 回)",
            **({"air_only": True} if v.get("air_only") else {}),
        })
    links.extend(added)
    return len(added)
