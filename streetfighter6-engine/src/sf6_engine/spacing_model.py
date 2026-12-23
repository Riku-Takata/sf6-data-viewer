"""地上の通常技どうしが「間合いの上で届くか」を、計測したノックバックから見積もる。

補正データ (`data/corrections/<slug>.json`) に `spacing` があるキャラだけが対象。
間合い D は、自分の立ち位置から相手の押し合い判定の端まで (公表リーチと同じ測り方)。
    当てた後の D = max(D - 前進, 密着) + ノックバック   … 次の技のリーチ以下なら届くとみなす
- ラッシュの後は密着とみなす。必殺技・ダウン・未計測の技の後は、相手が浮いていることもあるので判定しない。
- 弱どうしの連打は離れきる前に次が当たるので、ノックバックに仮の係数を掛ける。
- 実機で確かめた組は計算より優先する。計測・確認は立ち状態の豪鬼だけ。
"""
from __future__ import annotations

from typing import Any

_LINKS = ("link", "chain")
_RUSH = ("drive_rush_cancel", "raw_drive_rush")


class SpacingModel:
    def __init__(self, facts: dict[str, Any]) -> None:
        self.touching = float(facts["touching"])
        self.tolerance = float(facts["tolerance"])
        self.light_factor = float(facts["light_chain_factor"])
        self.moves: dict[str, dict[str, float]] = facts["moves"]
        self.lights = set(facts["lights"])
        self.tested = {(t["from"], t["to"]): t["result"] for t in facts.get("tested") or []}

    @classmethod
    def from_master(cls, master_json: dict[str, Any]) -> SpacingModel | None:
        facts = (master_json.get("corrections") or {}).get("spacing")
        return cls(facts) if facts else None

    def covers(self, a: str, b: str, link_type: str) -> bool:
        return link_type in _LINKS and "push" in self.moves.get(a, {}) and b in self.moves

    def _after(self, a: str, b: str, distance: float) -> float:
        m = self.moves[a]
        factor = self.light_factor if a in self.lights and b in self.lights else 1.0
        return max(distance - m["forward"], self.touching) + m["push"] * factor

    def _walk(
        self, moves: list[str], link_types: list[str], distance: float, tolerance: float
    ) -> tuple[int, float] | None:
        """届かない最初の (段, 不足量)。最後まで届く、または判定できない所まで届くなら None。"""
        for i, kind in enumerate(link_types):
            a, b = moves[i], moves[i + 1]
            if kind in _RUSH and "push" in self.moves.get(a, {}):
                distance = self.touching
                continue
            if not self.covers(a, b, kind):
                return None
            touching_hit = distance - self.moves[a]["forward"] <= self.touching + 1e-9
            distance = self._after(a, b, distance)
            short = distance - self.moves[b]["reach"]
            tested = self.tested.get((a, b))
            if tested == "whiff":
                return i, short
            if tested == "connects" and touching_hit:
                continue
            if short > tolerance + 1e-9:
                return i, short
        return None

    def max_first_hit_distance(self, moves: list[str], link_types: list[str]) -> float | None:
        """続きが届く、1 発目の最大の間合い (許容なし)。判定できない・密着でも届かないなら None。"""
        if not link_types or not self.covers(moves[0], moves[1], link_types[0]):
            return None
        low, high = round(self.touching * 100), round(self.moves[moves[0]]["reach"] * 100)
        for cm in range(high, low - 1, -1):
            if self._walk(moves, link_types, cm / 100, 0.0) is None:
                return cm / 100
        return None

    def assess(self, moves: list[str], link_types: list[str]) -> dict[str, Any] | None:
        """ルートの間合い判定。対象の並びを含まなければ None。"""
        if not any(self.covers(moves[i], moves[i + 1], k) for i, k in enumerate(link_types)):
            return None
        failed = self._walk(moves, link_types, self.touching, self.tolerance)
        if failed is None:
            limit = self.max_first_hit_distance(moves, link_types)
            return {
                "caution": None,
                "first_hit_max_distance": limit,
                "first_move_reach": self.moves[moves[0]]["reach"] if limit is not None else None,
            }
        i, short = failed
        tested = self.tested.get((moves[i], moves[i + 1])) == "whiff"
        basis = "実機で空振りを確認" if tested else f"計算で {short:.2f} 不足、実機未確認"
        return {
            "caution": f"{moves[i]}→{moves[i + 1]} は密着始動でも届かない見込み（{basis}。立ち相手）",
            "first_hit_max_distance": None,
            "first_move_reach": None,
        }


def annotate_link_spacing(links_bundle: dict[str, Any], master_json: dict[str, Any]) -> int:
    """リンクに間合いの目安を付け、実機で空振りした組を地上の相手には使わないようにする。"""
    model = SpacingModel.from_master(master_json)
    if model is None:
        return 0
    count = 0
    for link in links_bundle.get("links") or []:
        pair = (link.get("from", ""), link.get("to", ""))
        kind = link.get("link_type", "link")
        if link.get("air_only") and "spacing" not in link or not model.covers(*pair, kind):
            continue
        link["spacing"] = {**(model.assess(list(pair), [kind]) or {}), "tested": model.tested.get(pair)}
        if model.tested.get(pair) == "whiff":
            link["air_only"] = True
        count += 1
    return count


def spacing_caution(route: dict[str, Any]) -> str | None:
    return (route.get("spacing") or {}).get("caution")


def spacing_hint(route: dict[str, Any]) -> str | None:
    """表示用の 1 行。最大リーチから当てても届くなら何も言わない。"""
    info = route.get("spacing") or {}
    if info.get("caution"):
        return f"⚠️ 距離注意: {info['caution']}"
    limit, reach = info.get("first_hit_max_distance"), info.get("first_move_reach")
    if limit is None or reach is None or limit >= reach - 0.005:
        return None
    return f"距離の目安: 1発目を間合い {limit:.2f} 以内で当てる（技のリーチは {reach:.2f}、立ち相手・計算値）"
