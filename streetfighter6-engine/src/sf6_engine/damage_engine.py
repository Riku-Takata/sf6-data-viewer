"""SF6 コンボダメージ計算エンジン (v1.11: sf6-combo-miner v1.8 の始動補正を修正)。

典拠:
  - SuperCombo Wiki `Street Fighter 6/Game_Data#Damage_Scaling`
  - `00_master/scaling_system.json`
  - `01_artifacts/engine_v1_8_2026-12-05.md` / `lethal_checker_v1.md`

v1.9 (2026-12-22) の変更:
  - 始動補正 x% は次の 1 ヒットで消えず、100 → (100-x) → 以後 10% ずつ下がり続ける。
    途中のドライブラッシュでも消えない。
  - `Combo (N hits)` / `Combo (x% extra)` は「コンボに組み込んだとき」の補正なので始動技には掛けない。
  - ジャンプ弱始動には弱始動の補正を掛けない。
  根拠: `damage_calc` とは別に記録された報告値 `damage_reported` と、対戦映像の実測ダメージ。

v1.10 (2026-12-22) の変更:
  - 命中したドライブインパクト始動にも始動補正 20% を掛ける。
  - ガードさせたインパクト (壁やられ) は 0 ダメージで、次の技を始動として全体を 0.8 倍する (`di_blocked`)。

v1.11 (2026-12-22) の変更:
  - 前後の技で決まる当たり方を、キャラ別の補正データ (`data/corrections`) から反映する。現在はサガットのみ。

DB の `damage_calc` / `damage_calc_v1_8` は旧規則の値なので、始動補正を持つコンボでは一致しない。
"""
from __future__ import annotations

import math
import re
from typing import Any

ENGINE_VERSION = "v1.11"

DRIVE_IMPACT = "HPHK"
# ガードさせたインパクトの壁やられから始まるコンボ全体に掛かる倍率 (Game_Data: 20% Multiplier (Block))
_BLOCKED_DI_MULTIPLIER = 0.8
# マスターに手動で入った誤った較正値の目印 (リュウ 6HP の Combo (2 hits))。
# インパクトの始動補正とパニカン +20% を見落として 3175 に合わせた値で、正しい規則では 1 段で一致する
_REJECTED_EXTRA_HITS_NOTE = "measured exception; not in Game_Data Ryu list"

_DEFAULT_GENERAL_RATES = [100, 100, 80, 70, 60, 50, 40, 30, 20, 10]
_DEFAULT_LIGHT_RATES = [100, 80, 70, 60, 50, 40, 30, 20, 10, 10]

# light_normal_or_2mk_starter_pct 列を使う始動技表記 (SuperCombo Game_Data 準拠)
# ジャンプ弱は全キャラの技データに始動補正が無く、実戦映像でも 100/100/80 なので含めない
_LIGHT_STARTERS = frozenset({
    "5LP", "2LP", "5LK", "2LK",
    "2MK", "4LP", "6LP", "4LK", "6LK", "3LP", "3LK",
})

_MULT_PART_RE = re.compile(r"^(\d+)\s*[xX×]\s*(\d+)$")
_OD_TWO_K_RE = re.compile(r"(?:LKMK|LKHK|MKHK)$")
_OD_TWO_P_RE = re.compile(r"(?:LPMP|LPHP|MPHP)$")


def parse_hit_list(damage_val: Any) -> list[int] | None:
    """ダメージ文字列/整数から各ヒットの基礎ダメージ配列を解析する。"""
    if damage_val is None:
        return None
    if isinstance(damage_val, int) and not isinstance(damage_val, bool):
        return [damage_val] if damage_val > 0 else []
    s = str(damage_val).strip()
    if not s or s == "-":
        return None
    # 括弧内合計・代替値 [800]・recoverable 注記を除去
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"\brecoverable\b", "", s, flags=re.IGNORECASE).strip()
    if not s or "~" in s or "/" in s:
        return None
    hits: list[int] = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        m = _MULT_PART_RE.match(part)
        if m:
            val, cnt = int(m.group(1)), int(m.group(2))
            hits.extend([val] * cnt)
        elif part.isdigit():
            hits.append(int(part))
        else:
            return None
    return hits


def _notation_aliases(raw_not: str) -> list[str]:
    """`4MK or 6MK`, `214LP (HOLD OK)`, `W.236LKMK` 等のマスター表記から別名を導出する。"""
    out = [raw_not]
    parts = [p.strip() for p in re.split(r"\s+or\s+", raw_not) if p.strip()]
    for p in parts:
        if p not in out:
            out.append(p)
        stripped = re.sub(r"\s*\([^)]*\)", "", p).strip()
        stripped = re.sub(r"\s*~", "~", stripped)
        if stripped and stripped not in out:
            out.append(stripped)
        for cand in (p, stripped):
            if not cand:
                continue
            if _OD_TWO_K_RE.search(cand):
                kk = _OD_TWO_K_RE.sub("KK", cand)
                if kk not in out:
                    out.append(kk)
            if _OD_TWO_P_RE.search(cand):
                pp = _OD_TWO_P_RE.sub("PP", cand)
                if pp not in out:
                    out.append(pp)
    return out


def build_master_index(
    master_json: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """`00_master/{char}_moves.json` から (全バリアント辞書, 代表行辞書) を構築する。"""
    variants: dict[str, list[dict[str, Any]]] = {}
    primary: dict[str, dict[str, Any]] = {}

    moves = master_json.get("moves") or []
    # 1. 完全一致表記を先に登録 (出現先頭をデフォルト代表行とする)
    for row in moves:
        notation = row.get("notation")
        if not notation:
            continue
        variants.setdefault(notation, []).append(row)
        if notation not in primary:
            primary[notation] = row

    # 2. `or` 分割・括弧除去・OD 2ボタン簡約エイリアスを補完登録
    for row in moves:
        notation = row.get("notation")
        if not notation:
            continue
        for alias in _notation_aliases(notation)[1:]:
            if alias not in primary:
                primary[alias] = row
            bucket = variants.setdefault(alias, [])
            if row not in bucket:
                bucket.append(row)

    return variants, primary


def resolve_move_row(
    notation: str,
    variants: dict[str, list[dict[str, Any]]],
    primary: dict[str, dict[str, Any]],
    *,
    override: dict[str, Any] | None = None,
    prefer_ca: bool = False,
) -> dict[str, Any] | None:
    """技表記 + variant_label/index + D.接頭辞 + CA指定から対象マスター行を解決する。"""
    cand_rows = variants.get(notation)
    denjin_requested = False
    base_notation = notation
    if not cand_rows and notation.startswith("D."):
        denjin_requested = True
        base_notation = notation[2:]
        cand_rows = variants.get(base_notation)

    if not cand_rows:
        return primary.get(notation) or primary.get(base_notation)

    if prefer_ca:
        ca_row = next((r for r in cand_rows if r.get("variant_label") == "critical_art"), None)
        if ca_row is not None:
            return ca_row

    if override:
        ov_idx = override.get("variant_index")
        ov_label_present = "variant_label" in override
        ov_label = override.get("variant_label")
        if ov_idx is not None and ov_label_present:
            exact = next(
                (
                    r
                    for r in cand_rows
                    if r.get("variant_index") == ov_idx and r.get("variant_label") == ov_label
                ),
                None,
            )
            if exact is not None:
                return exact
        if ov_label_present:
            by_label = next((r for r in cand_rows if r.get("variant_label") == ov_label), None)
            if by_label is not None:
                return by_label
        if ov_idx is not None:
            by_idx = next((r for r in cand_rows if r.get("variant_index") == ov_idx), None)
            if by_idx is not None:
                return by_idx

    if denjin_requested:
        d_row = next((r for r in cand_rows if r.get("variant_label") == "denjin"), None)
        if d_row is not None:
            return d_row

    return cand_rows[0]


def _apply_hits_connected(hits: list[int], hc: Any) -> list[int]:
    if isinstance(hc, list):
        return [hits[int(i) - 1] for i in hc if 1 <= int(i) <= len(hits)]
    n = int(hc)
    return hits[:n] if n > 0 else []


def _get_hit_values(row: dict[str, Any], override: dict[str, Any] | None = None) -> list[int] | None:
    if override and override.get("hit_values") is not None:
        hits = list(override["hit_values"])
    else:
        hv = row.get("hit_values")
        if hv is not None and (
            row.get("hit_values_for_damage") == row.get("damage")
            or row.get("hit_values_for_damage") is None
        ):
            hits = list(hv)
        else:
            parsed = parse_hit_list(row.get("damage"))
            if parsed is None:
                return None
            hits = parsed

    if override and override.get("hits_connected") is not None:
        hits = _apply_hits_connected(hits, override["hits_connected"])
    return hits


# 方向コマンドを伴う OD 必殺技の 2 ボタン記法 (例: 236KK, 214PP, 236MPHP, [4]6PP)
_OD_MOTION_SPECIAL_RE = re.compile(
    r"(?:[1-9]|\[[1-9]\])[^\s~]*(?:PP|KK|LPMP|LPHP|MPHP|LKMK|LKHK|MKHK)(?:$|\])"
)
# 派生側のみに OD 2 ボタンが付く技 (例: 214LP~6PP, 236K~KK)
_OD_FOLLOWUP_SUFFIX_RE = re.compile(r"~[^\s]*(?:PP|KK)(?:$|\])")

# 2ボタン表記だが OD ではなく無料 (D0) の構え・ステップ・移動技
_FREE_NON_OD_SPECIALS: frozenset[str] = frozenset({
    "KK",       # Ken Quick Dash (奮迅脚)
    "5/6KK",    # Ed Kill Rush (キルステップ)
    "2PP",      # A.K.I. Sinister Slide / Alex Prowler Stance / Blanka Coward Crouch
    "PP",       # Zangief Double Lariat
    "4KKK",     # Akuma Ashura Senku / Blanka Wild Hunt
    "6KKK",     # Akuma Ashura Senku / Blanka Wild Hunt
    "6KK",      # Rashid Side Flip
})


def drive_cost_of(row: dict[str, Any] | None) -> float:
    """マスター行からドライブゲージ消費量 (D本数) を取得する。

    - ケン `KK`（奮迅脚）・エド `5/6KK`・A.K.I. `2PP`・ラシード `6KK` 等の無料移動/構え技は
      マスター側で誤って `2.0` が入っていても 0.0 とする。
    - `236KK~6HK` のような OD 必殺技の通常派生は二重課金せず 0.0 とする。
    - マスター側で `drive_cost=0/None` のまま欠損している OD 必殺技
      （例: サガット `236MPHP` / ルーク `214PP` / ケン `236KK`）を安全に 2.0 として補完する。
    """
    if row is None:
        return 0.0
    notation = str(row.get("notation") or "").strip()
    cat = (row.get("category") or "").lower()
    if cat == "special" and notation in _FREE_NON_OD_SPECIALS:
        return 0.0
    raw = row.get("drive_cost")
    if raw is not None and float(raw) > 0:
        return float(raw)
    if cat == "special":
        if "~" in notation:
            # 派生技は末尾自体が ~PP / ~KK の OD 追加消費派生でない限り 0.0
            return 2.0 if _OD_FOLLOWUP_SUFFIX_RE.search(notation) else 0.0
        name_en = str(row.get("name_en") or "")
        name_ja = str(row.get("name_ja") or "")
        if re.search(r"\bOD\b", name_en) or name_ja.startswith("OD ") or _OD_MOTION_SPECIAL_RE.match(notation):
            return 2.0
    return 0.0


def sa_cost_of(row: dict[str, Any] | None) -> int:
    """マスター行から SA ゲージ消費本数 (0〜3) を取得する。"""
    if row is None:
        return 0
    if row.get("sa_cost") is not None:
        return int(row["sa_cost"])
    pct = (row.get("scaling") or {}).get("minimum_scaling_pct")
    if (row.get("category") or "").lower() == "super":
        if pct in (30, 40, 50):
            return int(pct) // 10 - 2
        # Jamie SA2 (The Devil's Song) / Juri SA2 (Feng Shui Engine) のように
        # ダメージ 0 かつ sa_cost=None のインストール系 SA は meter.super_gain_hit から補完
        sg = str((row.get("meter") or {}).get("super_gain_hit") or "").strip()
        if sg in ("-10000", "-20000", "-30000"):
            return abs(int(sg)) // 10000
    return 0


def _table_rate(rates: list[int], idx: int) -> int:
    if idx < 0:
        return rates[0]
    if idx < len(rates):
        return rates[idx]
    return rates[-1]


def combo_extra_hits_of(row: dict[str, Any] | None) -> int:
    """コンボに組み込んだときに進む補正段数 (通常 1)。"""
    m_sc = (row or {}).get("scaling") or {}
    if _REJECTED_EXTRA_HITS_NOTE in str(m_sc.get("dmg_scaling_raw") or ""):
        return 1
    extra = m_sc.get("combo_extra_hits")
    return int(extra) if extra is not None else 1


def _context_override(
    rules: list[dict[str, Any]], moves: list[str], in_links: list[str], pos: int
) -> dict[str, Any]:
    """前後の技で決まる当たり方 (キャラ別補正データの `hit_context`)。"""
    for rule in rules:
        if rule["move"] != moves[pos]:
            continue
        if "prev" in rule and (pos == 0 or moves[pos - 1] not in rule["prev"]):
            continue
        if "next" in rule and (pos + 1 >= len(moves) or moves[pos + 1] not in rule["next"]):
            continue
        if rule.get("not_after_drive_rush") and in_links[pos] in ("drive_rush_cancel", "raw_drive_rush"):
            continue
        return {k: rule[k] for k in ("hit_values", "hits_connected") if k in rule}
    return {}


def _starter_scaled_rate(general_pct: int, starter_pct: int, idx: int) -> int:
    """始動補正 x% の技から始めたコンボの補正率 (idx は 0 始まりの補正段数)。

    x=20 は弱始動テーブル (100/80/70/60/...) と同じ並びになる。
    """
    return min(general_pct, max(10, 100 - starter_pct - 10 * (max(idx, 1) - 1)))


def calculate_combo_damage(
    moves: list[str],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
    link_types: list[str] | None = None,
    *,
    move_overrides: dict[str, Any] | None = None,
    hit_state: str = "normal",
    after_perfect_parry: bool = False,
    prefer_ca: bool = False,
    medal_level: int | None = None,
    raw_dr_starter: bool = False,
    di_blocked: bool = False,
    master_index: tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]] | None = None,
    _rate_multiplier: float = 1.0,
) -> dict[str, Any] | None:
    """コンボの総ダメージおよび各技の補正・ダメージ内訳を現行規則で算出する。"""
    if not moves:
        return None

    variants, primary = master_index if master_index is not None else build_master_index(master_json)

    # link_types を各ステップの「直前リンク種別」に正規化 (index 0 は "starter")
    if not link_types:
        in_links = ["starter"] + ["link"] * (len(moves) - 1)
    elif len(link_types) == len(moves):
        in_links = ["starter"] + list(link_types[1:])
    elif len(link_types) == len(moves) - 1:
        in_links = ["starter"] + list(link_types)
    else:
        in_links = ["starter"] + list(link_types[: len(moves) - 1])
        while len(in_links) < len(moves):
            in_links.append("link")

    if di_blocked and moves[0] == DRIVE_IMPACT and len(moves) > 1:
        return _blocked_di_damage(
            moves, master_json, scaling_system, in_links, move_overrides,
            after_perfect_parry=after_perfect_parry, prefer_ca=prefer_ca,
            medal_level=medal_level, master_index=(variants, primary),
        )

    table_rows = scaling_system.get("hit_count_scaling") or []
    general_rates = [int(r["general_pct"]) for r in table_rows] or _DEFAULT_GENERAL_RATES
    light_rates = [
        int(r["light_normal_or_2mk_starter_pct"]) for r in table_rows
    ] or _DEFAULT_LIGHT_RATES
    pp_mult = float(
        (scaling_system.get("perfect_parry_scaling") or {}).get("rate_multiplier", 0.5)
    )
    sa3_sp_penalty = int(scaling_system.get("sa3_special_cancel_penalty_pct", 10))
    sa_mins = scaling_system.get("super_art_minimum_pct") or {"SA1": 30, "SA2": 40, "SA3_CA": 50}

    ov_map: dict[int, dict[str, Any]] = {}
    if move_overrides:
        for k, v in move_overrides.items():
            try:
                ov_map[int(k)] = dict(v)
            except (TypeError, ValueError):
                continue

    scale_idx = 0
    dr_active = False
    use_light_table = False
    starter_pct: int | None = None  # コンボ全体に効く始動補正
    pending_starter_pct: int | None = None  # 0 ヒット始動 (構え・設置) の直後 1 ヒットだけに掛ける分
    extra_penalty_pct = 0

    hit_context = (master_json.get("corrections") or {}).get("hit_context") or []

    per_move: list[dict[str, Any]] = []
    prev_row: dict[str, Any] | None = None
    total = 0

    for pos, notation in enumerate(moves):
        ov = dict(ov_map.get(pos, {}))
        row = resolve_move_row(
            notation,
            variants,
            primary,
            override=ov if ov else None,
            prefer_ca=prefer_ca,
        )
        if row is None:
            return None

        # マノンのメダル Lv 指定がある場合、hit_values_by_medal_level を優先適用
        if medal_level is not None and row.get("hit_values_by_medal_level"):
            tbl = row["hit_values_by_medal_level"]
            if str(medal_level) in tbl:
                ov["hit_values"] = tbl[str(medal_level)]

        if hit_context and "hit_values" not in ov and "hits_connected" not in ov:
            ov.update(_context_override(hit_context, moves, in_links, pos))

        hits = _get_hit_values(row, ov if ov else None)
        if hits is None:
            return None

        link_in = in_links[pos]
        if pos > 0 and link_in in ("drive_rush_cancel", "raw_drive_rush"):
            dr_active = True
            pending_starter_pct = None

        m_sc = row.get("scaling") or {}

        # 0 ヒット技 (構え・移行・設置等): ダメージ 0・カウンタ進行なし
        if len(hits) == 0:
            if pos == 0:
                sp = m_sc.get("starter_scaling_pct")
                if sp is not None:
                    pending_starter_pct = int(sp)
            else:
                pending_starter_pct = None
            per_move.append({
                "notation": notation,
                "name_en": row.get("name_en"),
                "name_ja": row.get("name_ja"),
                "link_in": link_in,
                "hits": [],
                "effective_rate_pct": None,
                "scaled_damage": 0,
                "scale_idx_before": scale_idx,
                "scale_idx_after": scale_idx,
            })
            prev_row = row
            continue

        rates = light_rates if use_light_table else general_rates
        base_pct = _table_rate(rates, scale_idx)
        if pos > 0 and starter_pct is not None:
            base_pct = _starter_scaled_rate(_table_rate(general_rates, scale_idx), starter_pct, scale_idx)

        eff_pct = float(base_pct)
        if dr_active:
            eff_pct = float(math.floor(eff_pct * 0.85))
        if pos > 0 and extra_penalty_pct > 0:
            eff_pct = max(0.0, eff_pct - extra_penalty_pct)
        if pos > 0 and pending_starter_pct is not None:
            eff_pct = eff_pct * (100 - pending_starter_pct) / 100.0
            pending_starter_pct = None
        if after_perfect_parry:
            eff_pct = eff_pct * pp_mult
        eff_pct = eff_pct * _rate_multiplier

        is_super = (row.get("category") or "").lower() == "super"
        sa_lv = sa_cost_of(row) if is_super else 0
        prev_is_special = bool(prev_row and (prev_row.get("category") or "").lower() == "special")

        imm = m_sc.get("immediate_scaling_pct")
        raw_sc = str(m_sc.get("dmg_scaling_raw") or "")
        if pos > 0 and imm is not None:
            if "(Sp)" not in raw_sc or prev_is_special:
                eff_pct = eff_pct * (100 - int(imm)) / 100.0
        if pos > 0 and is_super and sa_lv == 3 and prev_is_special:
            eff_pct = eff_pct * (100 - sa3_sp_penalty) / 100.0

        min_pct = m_sc.get("minimum_scaling_pct")
        if min_pct is None and is_super and sa_lv in (1, 2, 3):
            min_pct = sa_mins.get("SA3_CA" if sa_lv == 3 else f"SA{sa_lv}")
        if min_pct is not None:
            floor_min = float(min_pct) * (pp_mult if after_perfect_parry else 1.0) * _rate_multiplier
            if eff_pct < floor_min:
                eff_pct = floor_min

        move_scaled = sum(int(math.floor(h * eff_pct / 100.0 + 1e-9)) for h in hits)
        total += move_scaled

        idx_before = scale_idx
        if pos == 0:
            sp = m_sc.get("starter_scaling_pct")
            use_light_table = notation in _LIGHT_STARTERS
            if sp is not None:
                starter_pct = int(sp)
            if raw_dr_starter:
                dr_active = True

        # 追加補正は「コンボに組み込んだとき」だけ。始動技には掛からない
        inc = combo_extra_hits_of(row) if pos > 0 else 1
        scale_idx += inc

        if pos > 0 and m_sc.get("combo_extra_pct") is not None:
            extra_penalty_pct += int(m_sc["combo_extra_pct"])

        per_move.append({
            "notation": notation,
            "name_en": row.get("name_en"),
            "name_ja": row.get("name_ja"),
            "link_in": link_in,
            "hits": hits,
            "effective_rate_pct": round(eff_pct, 4),
            "scaled_damage": move_scaled,
            "scale_idx_before": idx_before,
            "scale_idx_after": scale_idx,
        })
        prev_row = row

    counter_bonus = 0
    if hit_state in ("counter_hit", "punish_counter") and per_move:
        counter_bonus = round(per_move[0]["scaled_damage"] * 0.2)

    return {
        "total": total + counter_bonus,
        "base_total": total,
        "counter_bonus": counter_bonus,
        "hit_state": hit_state,
        "after_perfect_parry": after_perfect_parry,
        "prefer_ca": prefer_ca,
        "per_move": per_move,
    }


def _blocked_di_damage(
    moves: list[str],
    master_json: dict[str, Any],
    scaling_system: dict[str, Any],
    in_links: list[str],
    move_overrides: dict[str, Any] | None,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """ガードさせたインパクトの壁やられから始まるコンボ。次の技が始動になる。"""
    shifted = {str(int(k) - 1): v for k, v in (move_overrides or {}).items() if int(k) > 0}
    res = calculate_combo_damage(
        moves[1:], master_json, scaling_system, in_links[2:] or None,
        move_overrides=shifted, _rate_multiplier=_BLOCKED_DI_MULTIPLIER, **kwargs,
    )
    if res is None:
        return None
    row = kwargs["master_index"][1].get(DRIVE_IMPACT) or {}
    res["per_move"][0]["link_in"] = in_links[1]
    res["per_move"].insert(0, {
        "notation": DRIVE_IMPACT, "name_en": row.get("name_en"), "name_ja": row.get("name_ja"),
        "link_in": "starter", "hits": [], "effective_rate_pct": None, "scaled_damage": 0,
        "scale_idx_before": 0, "scale_idx_after": 0,
    })
    return res


def extract_stored_damage(combo: dict[str, Any]) -> int | None:
    """旧規則 (v1.8 以前) で計算された DB の保存ダメージ (`damage_calc` / `damage_calc_v*`) を取り出す。"""
    if "damage_calc" in combo and combo["damage_calc"] is not None:
        return int(combo["damage_calc"])
    best_ver: tuple[int, ...] = ()
    best_val: int | None = None
    for k, v in combo.items():
        if v is None:
            continue
        m = re.fullmatch(r"damage_calc_v(\d+(?:_\d+)*)", k)
        if m:
            ver = tuple(int(x) for x in m.group(1).split("_"))
            if ver > best_ver:
                best_ver = ver
                best_val = int(v)
    return best_val
