"""コンボ検索・リーサル判定・任意レシピ検算のための決定論 Intent パーサ。

小型 LLM (gemma4) による HP・ゲージ数値・ヒット種別・画面位置の取り違えを防ぐため、
日本語・英語・テンキー混在クエリから構造化パラメータを決定論で抽出する。
"""
from __future__ import annotations

import re
from typing import Any

from sf6_engine.store.memory_store import DEFAULT_CHAR_SLUG_MAP, _CHAR_ALIASES_JA

_LETHAL_RE = re.compile(
    r"リーサル|倒せる|倒し切|倒しき|殺し切|殺しき|削り切|削りき|落とせる|死ぬ|\blethal\b|\bkill\b",
    re.IGNORECASE,
)

_COMBO_SEARCH_RE = re.compile(
    r"(?:最大|おすすめ|基本|安定|ノーゲージ|省エネ|画面端|端|中央|起き攻め|運び|入れ替え|位置入れ替え|端脱出|パニカン|カウンター|ジャスパ|ジャストパリィ|始動|からの?)?コンボ"
    r"|コンボルート",
    re.IGNORECASE,
)

# これらはコンボ検索ではなく既存の lookup_move / sequence / setplay に譲る
_NON_COMBO_FRAME_RE = re.compile(
    r"(?:何\s*(?:F|フレ|フレーム)|有利|不利|割り込|連ガ|連続ガード|相打ち|発生|持続|硬直|確定反撃|確反)"
)

_HP_ABS_RE = re.compile(
    r"(?:残り?|相手(?:の)?)?(?:HP|体力|ライフ)\s*[:：=]?\s*([0-9][0-9,]{2,4})"
    r"|(?:残り?|あと)\s*([0-9][0-9,]{2,4})\s*(?:HP|体力|ダメージ|ダメ)?"
    r"|([0-9][0-9,]{2,4})\s*(?:HP|体力)?(?:を|で|から)?(?:倒せる|倒し切|倒しき|リーサル|落とせる|殺し切)",
    re.IGNORECASE,
)
_HP_PCT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:%|％)")
_HP_WARI_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*割")
_YELLOW_HP_RE = re.compile(r"黄色(?:ゲージ|体力)|体力\s*25\s*(?:%|％)\s*以下")

_DRIVE_RE = re.compile(
    r"(?:D|ドライブ)(?:ゲージ)?\s*[:：=]?\s*([0-6](?:\.[0-9]+)?)\s*本?",
    re.IGNORECASE,
)
_SA_RE = re.compile(
    r"(?:SA|スーパー(?:アーツ)?)(?:ゲージ)?\s*[:：=]?\s*([0-3])\s*本?",
    re.IGNORECASE,
)
_MEDAL_RE = re.compile(r"メダル\s*(?:Lv|レベル)?\s*[:：=]?\s*([1-5])", re.IGNORECASE)

_NO_METER_RE = re.compile(r"ノーゲージ|ゲージ(?:なし|無し|0|ゼロ)")
_NO_SA_RE = re.compile(r"SA(?:なし|無し|0|ゼロ)", re.IGNORECASE)
_NO_DRIVE_RE = re.compile(r"(?:D|ドライブ)(?:ゲージ)?(?:なし|無し|0|ゼロ)", re.IGNORECASE)
_CA_RE = re.compile(r"(?<![A-Za-z])CA(?![A-Za-z])|クリティカルアーツ|体力\s*25\s*(?:%|％)\s*以下", re.IGNORECASE)
_NO_BO_RE = re.compile(r"(?:BO|バーンアウト)(?:なし|無し|せず|しない|禁止|NG)", re.IGNORECASE)
_PP_RE = re.compile(r"ジャストパリィ|ジャスパ|perfect\s*parry|(?<![A-Za-z])PP後", re.IGNORECASE)
_PC_RE = re.compile(r"パニカン|パニッシュ(?:カウンター)?|(?<![A-Za-z])PC(?![A-Za-z])", re.IGNORECASE)
_CH_RE = re.compile(r"(?<!パニッシュ)カウンター|(?<![A-Za-z])CH(?![A-Za-z])", re.IGNORECASE)
_BACK_CORNER_RE = re.compile(r"(?:画面)?端背負い|壁背負い|\bback[_ ]to[_ ]corner\b", re.IGNORECASE)
_WALL_SPLAT_RE = re.compile(r"壁やられ|ウォールスプラット|\bwall[_ ]?splat\b", re.IGNORECASE)
_NEAR_CORNER_RE = re.compile(r"(?:画面)?端付近|\bnear[_ ]corner\b", re.IGNORECASE)
_STUN_RE = re.compile(r"ピヨリ|スタン(?:時|中)?|\bstun\b", re.IGNORECASE)
_CORNER_RE = re.compile(r"画面端|(?<!の)端(?:限定|で|コン|なら|時)?|\bcorner\b", re.IGNORECASE)
_MIDSCREEN_RE = re.compile(r"画面中央|中央|\bmidscreen\b", re.IGNORECASE)
_CAND_RE = re.compile(r"候補込み|candidate", re.IGNORECASE)
_OKI_PURPOSE_RE = re.compile(r"起き攻め|セットプレイ|ダウン|oki", re.IGNORECASE)
_CARRY_PURPOSE_RE = re.compile(r"運び|運べる|コーナーキャリー|wall\s*carry|corner\s*carry", re.IGNORECASE)
_SIDE_SWITCH_PURPOSE_RE = re.compile(r"位置入(?:れ)?替|入れ替え|端脱出|背負い脱出|side[- ]?switch", re.IGNORECASE)
_MAX_DAMAGE_PURPOSE_RE = re.compile(r"最大(?:コンボ|ダメージ|火力|リターン)?|一番減る|いちばん減る|高火力", re.IGNORECASE)

# 相手キャラ体格・身長・姿勢の明示表現
_OPP_BIG_BODY_RE = re.compile(r"デカキャラ|大柄|当たり判定(?:が)?大き|\bbig\s*bod", re.IGNORECASE)
_OPP_STD_BODY_RE = re.compile(r"通常(?:体格|体型|キャラ)|普通(?:の)?(?:体格|体型|キャラ)", re.IGNORECASE)
_OPP_SMALL_BODY_RE = re.compile(r"小柄|当たり判定(?:が)?小さ|\bsmall\s*bod", re.IGNORECASE)
_OPP_TALL_RE = re.compile(r"高身長|身長(?:が)?高|背(?:が)?高", re.IGNORECASE)
_OPP_SHORT_RE = re.compile(r"低身長|身長(?:が)?低|背(?:が)?低", re.IGNORECASE)
_OPP_CROUCH_RE = re.compile(r"(?:相手(?:が|の)?)?しゃがみ(?:ヒット|相手|状態|限定|ガード)?|屈状態", re.IGNORECASE)
_OPP_STAND_RE = re.compile(r"(?:相手(?:が|の)?)?立ち(?:ヒット|相手|状態|限定)|立限定", re.IGNORECASE)
_OPP_AIR_RE = re.compile(r"(?:相手(?:が|の)?)?空中(?:ヒット|相手|状態)", re.IGNORECASE)

# 始動技の明示パターン (例: 2MK始動, 中足から, 5LPでパニカン)
_STARTER_TOKEN_RE = re.compile(
    r"((?:j\.)?(?:[1-9][LMH][PK]|[1-9]{2,6}\[?(?:[LMH]?[PK]{1,3})\]?|[1-9][弱小中強大][PK]|HPHK|DI"
    r"|(?:立ち|立|しゃがみ|屈|ジャンプ|J)?(?:弱|中|強|小|大)[PK]"
    r"|小足|中足|大足|足払い|小パン|中パン|大パン|小キック|中キック|大キック|インパクト))"
    r"\s*(?:始動|から|ヒット|パニカン|カウンター|で|当て|スタート)?",
    re.IGNORECASE,
)

_ROUTE_ARROW_RE = re.compile(r"\s*(?:→|＞|>)\s*")
_EVAL_KEYWORDS_RE = re.compile(r"ダメージ|何ダメ|火力|減る|繋がる|つながる|検算|計算|評価|コンボ")

# Layer A: 確定反撃セットアップ計画 (Punish Setup Planner) 検出パターン
_PUNISH_WINDOW_RE = re.compile(
    r"(?:ガード(?:時|後)?\s*|硬直(?:差)?\s*)?(?:[-−ー]\s*([4-9]|[1-9]\d)|[+＋]\s*([4-9]|[1-9]\d))\s*(?:F|フレ|フレーム)",
    re.IGNORECASE,
)
_PUNISH_PLAN_CUE_RE = re.compile(
    r"(?:最大|一番減る|いちばん減る|高火力)(?:の)?(?:確反|確定反撃|コンボ|反撃|リターン|パニカン)"
    r"|(?:確反|確定反撃)(?:コンボ|ルート|プラン|セットアップ|比較|の最大)"
    r"|セットアップ(?:計画|比較|プラン)",
    re.IGNORECASE,
)
_GUARD_CONTEXT_RE = re.compile(r"ガード|確反|確定反撃|無敵技|パニッシュ|硬直", re.IGNORECASE)
_BLOCKED_MOVE_AFTER_NO_RE = re.compile(
    r"^の\s*([^\s、。？?]{1,24}?)\s*(?:を|に)?(?:ガード|防|止)",
)


def _build_char_name_lookup() -> list[tuple[str, str]]:
    """(表示名/別名, sc_chara) を長い順で返す。"""
    mapping: dict[str, str] = {}
    capcom_to_sc = {r["capcom_slug"]: r["sc_chara"] for r in DEFAULT_CHAR_SLUG_MAP}
    for row in DEFAULT_CHAR_SLUG_MAP:
        sc = row["sc_chara"]
        mapping[row["display_name_ja"]] = sc
        mapping[sc] = sc
        mapping[row["miner_slug"]] = sc
        mapping[row["capcom_slug"]] = sc
    for alias, cslug in _CHAR_ALIASES_JA.items():
        if cslug in capcom_to_sc:
            mapping[alias] = capcom_to_sc[cslug]
    # 日本語表記の揺れ補完
    mapping.setdefault("エドモンド本田", "E.Honda")
    mapping.setdefault("C.ヴァイパー", "C.Viper")
    mapping.setdefault("M.バイソン", "M.Bison")
    return sorted(mapping.items(), key=lambda x: -len(x[0]))


_CHAR_LOOKUP = _build_char_name_lookup()


def _find_char_mentions(query: str) -> list[tuple[int, int, str, str]]:
    """クエリ内のキャラ言及を (start, end, matched_text, sc_chara) で返す。"""
    found: list[tuple[int, int, str, str]] = []
    for label, sc in _CHAR_LOOKUP:
        escaped = re.escape(label)
        pat = (
            rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"
            if re.fullmatch(r"[A-Za-z0-9._-]+", label)
            else escaped
        )
        for m in re.finditer(pat, query, re.IGNORECASE):
            found.append((m.start(), m.end(), m.group(0), sc))
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    accepted: list[tuple[int, int, str, str]] = []
    for item in found:
        if any(item[0] < o[1] and item[1] > o[0] for o in accepted):
            continue
        accepted.append(item)
    return sorted(accepted)


def _extract_starter(query: str, char_spans: list[tuple[int, int, str, str]]) -> str | None:
    """クエリ中から始動技トークンを抽出する (キャラ名と重なる箇所は除外)。"""
    # まず「〜始動」「〜から」を最優先
    for m in _STARTER_TOKEN_RE.finditer(query):
        tok = m.group(1)
        if not tok:
            continue
        if any(m.start(1) < cs[1] and m.end(1) > cs[0] for cs in char_spans):
            continue
        # 単独の SA1/SA2/SA3 や D3 は除外 (パターン上は基本一致しないが念のため)
        if re.fullmatch(r"(?:SA|D)\d", tok, re.IGNORECASE):
            continue
        full = m.group(0)
        if any(k in full for k in ("始動", "から", "ヒット", "パニカン", "カウンター", "当て")):
            return tok

    # 明示的な始動語が無い場合、先頭の通常技/コマンド表記を拾う
    for m in _STARTER_TOKEN_RE.finditer(query):
        tok = m.group(1)
        if not tok:
            continue
        if any(m.start(1) < cs[1] and m.end(1) > cs[0] for cs in char_spans):
            continue
        return tok
    return None


def extract_combo_lethal_params(query: str) -> dict[str, Any]:
    """HP・ゲージ・ヒット種別・位置・CA・BO・メダルLv等のパラメータを決定論抽出する。"""
    params: dict[str, Any] = {}

    # 1. HP (絶対値 / % / 割 / 黄色ゲージ)
    m_hp = _HP_ABS_RE.search(query)
    if m_hp:
        raw_num = next((g for g in m_hp.groups() if g), None)
        if raw_num:
            val = int(raw_num.replace(",", ""))
            if 100 <= val <= 15000:
                params["target_hp"] = val

    if "target_hp" not in params:
        m_pct = _HP_PCT_RE.search(query)
        m_wari = _HP_WARI_RE.search(query)
        if m_pct:
            pct = float(m_pct.group(1))
            # 「体力25%以下」はCA条件でもあるため、文脈に相手/残りがあればhp_percentにも採用
            if 0 < pct <= 100 and not re.search(r"自分.{0,8}25\s*[%％]", query):
                params["hp_percent"] = pct
        elif m_wari:
            wari = float(m_wari.group(1))
            if 0 < wari <= 10:
                params["hp_percent"] = wari * 10.0
        elif _YELLOW_HP_RE.search(query) and re.search(r"相手|残り", query):
            params["hp_percent"] = 25.0

    # 2. リソース (Drive / SA / CA / Burnout)
    if _NO_METER_RE.search(query):
        params["drive_bars"] = 0.0
        params["super_bars"] = 0
        params["purpose"] = "no_meter"
    else:
        m_d = _DRIVE_RE.search(query)
        if m_d:
            params["drive_bars"] = float(m_d.group(1))
        elif _NO_DRIVE_RE.search(query):
            params["drive_bars"] = 0.0

        m_sa = _SA_RE.search(query)
        if m_sa:
            params["super_bars"] = int(m_sa.group(1))
        elif _NO_SA_RE.search(query):
            params["super_bars"] = 0

    if _CA_RE.search(query):
        params["prefer_ca"] = True
        params.setdefault("super_bars", 3)

    if _NO_BO_RE.search(query):
        params["allow_burnout"] = False

    # 3. ヒット種別 / ジャストパリィ / 位置 / メダルLv
    if _PP_RE.search(query):
        params["after_perfect_parry"] = True
        params["hit_state"] = "punish_counter" if _PC_RE.search(query) else "normal"
    elif _PC_RE.search(query):
        params["hit_state"] = "punish_counter"
    elif _CH_RE.search(query):
        params["hit_state"] = "counter_hit"

    if _BACK_CORNER_RE.search(query):
        params["position"] = "back_to_corner"
    elif _WALL_SPLAT_RE.search(query):
        params["position"] = "wall_splat"
    elif _NEAR_CORNER_RE.search(query):
        params["position"] = "near_corner"
    elif _STUN_RE.search(query):
        params["position"] = "stun"
    elif _CORNER_RE.search(query):
        params["position"] = "corner"
    elif _MIDSCREEN_RE.search(query):
        params["position"] = "midscreen"

    # 4. 相手体格・身長・姿勢
    if _OPP_BIG_BODY_RE.search(query):
        params["opponent_body_size"] = "big_body"
    elif _OPP_SMALL_BODY_RE.search(query):
        params["opponent_body_size"] = "small"
    elif _OPP_STD_BODY_RE.search(query):
        params["opponent_body_size"] = "standard"

    if _OPP_TALL_RE.search(query):
        params["opponent_height"] = "tall"
    elif _OPP_SHORT_RE.search(query):
        params["opponent_height"] = "short"

    # 通常技名「しゃがみ中P」「立ち強P」との誤マッチを防ぐため、ボタン文字が直後に無い場合のみ姿勢採用
    if _OPP_CROUCH_RE.search(query) and not re.search(r"しゃがみ(?:弱|中|強|小|大)[PK]", query, re.IGNORECASE):
        params["opponent_stance"] = "crouching"
    elif _OPP_STAND_RE.search(query) and not re.search(r"立ち(?:弱|中|強|小|大)[PK]", query, re.IGNORECASE):
        params["opponent_stance"] = "standing"
    elif _OPP_AIR_RE.search(query) and not re.search(r"空中(?:弱|中|強|小|大)[PK]", query, re.IGNORECASE):
        params["opponent_stance"] = "airborne"

    m_med = _MEDAL_RE.search(query)
    if m_med:
        params["medal_level"] = int(m_med.group(1))

    if _CAND_RE.search(query):
        params["include_candidates"] = True

    if _SIDE_SWITCH_PURPOSE_RE.search(query) and params.get("purpose") != "no_meter":
        params["purpose"] = "side_switch"
    elif _CARRY_PURPOSE_RE.search(query) and params.get("purpose") != "no_meter":
        params["purpose"] = "carry"
    elif _OKI_PURPOSE_RE.search(query) and params.get("purpose") != "no_meter":
        params["purpose"] = "oki"
    elif _MAX_DAMAGE_PURPOSE_RE.search(query) and params.get("purpose") != "no_meter":
        params["purpose"] = "max_damage"
        params.setdefault("allow_burnout", True)

    return params


def deterministic_lethal_intent(query: str) -> dict[str, Any] | None:
    """リーサル質問を決定論で `lethal_check` intent へ構造化する。

    自キャラ未指定（「体力5500くらいでリーサルを探したい」等）であっても
    聞き返しフローへ渡せるよう `lethal_check` として構造化する。
    """
    if not _LETHAL_RE.search(query):
        return None
    mentions = _find_char_mentions(query)
    params = extract_combo_lethal_params(query)
    if not mentions and "target_hp" not in params and "hp_percent" not in params:
        return None

    attacker_sc: str | None = mentions[0][3] if mentions else None
    opponent_sc: str | None = None
    if len(mentions) == 1:
        start, end, _, sc = mentions[0]
        prefix = query[max(0, start - 3) : start]
        suffix = query[end : min(len(query), end + 8)]
        if "対" in prefix or "相手" in prefix or re.search(r"相手|の(?:体力|HP|残り)", suffix):
            opponent_sc = sc
            attacker_sc = None
    elif len(mentions) >= 2:
        opponent_sc = mentions[1][3]
        for start, end, _, sc in mentions:
            prefix = query[max(0, start - 3) : start]
            suffix = query[end : min(len(query), end + 8)]
            if "対" in prefix or "相手" in prefix or re.search(r"相手|の(?:体力|HP|残り)", suffix):
                opponent_sc = sc
                other = next((m[3] for m in mentions if m[3] != sc), None)
                if other:
                    attacker_sc = other
                break

    starter = _extract_starter(query, mentions)
    intent: dict[str, Any] = {
        "intent_type": "lethal_check",
        "raw_query": query,
        **params,
    }
    if attacker_sc:
        intent["chara"] = attacker_sc
    if opponent_sc and opponent_sc != attacker_sc:
        intent["opponent_chara"] = opponent_sc
    if starter:
        intent["starter"] = starter
    return intent


def merge_lethal_followup(
    pending_intent: dict[str, Any], followup_text: str
) -> tuple[dict[str, Any], bool]:
    """聞き返しへのユーザー返信から追加スロットを抽出し、保留中の lethal intent へ統合する。

    Returns:
        (統合済み intent, 1つ以上のリーサル関連スロットを抽出できたか)
    """
    text = followup_text.strip()
    if not text:
        return dict(pending_intent), False

    merged = dict(pending_intent)
    updated = False

    params = extract_combo_lethal_params(text)
    if params:
        merged.update(params)
        updated = True

    mentions = _find_char_mentions(text)
    if mentions:
        if len(mentions) == 1:
            start, end, _, sc = mentions[0]
            prefix = text[max(0, start - 3) : start]
            suffix = text[end : min(len(text), end + 6)]
            is_opp = bool("対" in prefix or "相手" in prefix or "相手" in suffix)
            if is_opp or merged.get("chara"):
                merged["opponent_chara"] = sc
            else:
                merged["chara"] = sc
        else:
            attacker_sc = mentions[0][3]
            opponent_sc = mentions[1][3]
            for start, end, _, sc in mentions:
                prefix = text[max(0, start - 3) : start]
                suffix = text[end : min(len(text), end + 6)]
                if "対" in prefix or "相手" in prefix or "相手" in suffix:
                    opponent_sc = sc
                    other = next((m[3] for m in mentions if m[3] != sc), None)
                    if other:
                        attacker_sc = other
                    break
            if not merged.get("chara"):
                merged["chara"] = attacker_sc
            merged["opponent_chara"] = opponent_sc
        updated = True

    starter = _extract_starter(text, mentions)
    if starter:
        merged["starter"] = starter
        updated = True

    if updated:
        merged["raw_query"] = f"{pending_intent.get('raw_query', '')} | 補足: {text}"
    return merged, updated


def deterministic_evaluate_combo_intent(query: str) -> dict[str, Any] | None:
    """3手以上の矢印レシピ (`A > B > C`) を決定論で `evaluate_combo` へ構造化する。"""
    if len(_ROUTE_ARROW_RE.findall(query)) < 2:
        return None
    if not _EVAL_KEYWORDS_RE.search(query) and not _LETHAL_RE.search(query):
        return None
    mentions = _find_char_mentions(query)
    if not mentions:
        return None

    # 最初のキャラ名以降からレシピ部分を切り出す
    first_end = mentions[0][1]
    tail = query[first_end:]
    tail = re.sub(r"^[の、,\s:：]+", "", tail)
    # 末尾の質問句を除去
    tail = re.split(r"(?:って|は|の(?:ダメージ|火力|計算)|で(?:何ダメ|いくつ|倒せる)|が繋がる|繋がる|[？?。])", tail)[0]
    parts = [p.strip() for p in _ROUTE_ARROW_RE.split(tail) if p.strip()]
    if len(parts) < 3:
        return None

    params = extract_combo_lethal_params(query)
    return {
        "intent_type": "evaluate_combo",
        "chara": mentions[0][3],
        "combo_moves": parts,
        "raw_query": query,
        **{
            k: v
            for k, v in params.items()
            if k in ("hit_state", "after_perfect_parry", "prefer_ca", "medal_level")
        },
    }


def deterministic_combo_search_intent(query: str) -> dict[str, Any] | None:
    """コンボ検索・最大コンボ質問を決定論で `combo_search` へ構造化する。"""
    if not _COMBO_SEARCH_RE.search(query):
        return None
    if _LETHAL_RE.search(query):
        return None
    if _NON_COMBO_FRAME_RE.search(query):
        return None
    mentions = _find_char_mentions(query)
    if not mentions:
        return None

    params = extract_combo_lethal_params(query)
    starter = _extract_starter(query, mentions)
    intent: dict[str, Any] = {
        "intent_type": "combo_search",
        "chara": mentions[0][3],
        "raw_query": query,
        **params,
    }
    if starter:
        intent["starter"] = starter
    return intent


def deterministic_punish_plan_intent(query: str) -> dict[str, Any] | None:
    """ガード硬直差または相手技ガードからの最大確反・セットアップ計画を決定論抽出する。

    単純な単発反撃可否質問（例: 「サガットの2HKガードして反撃できる?」）には反応せず、
    明示的なフレーム窓（例: `-36F`）または「最大/コンボ/プラン/セットアップ」語を伴う場合のみ発火する。
    """
    if not _GUARD_CONTEXT_RE.search(query):
        return None

    m_win = _PUNISH_WINDOW_RE.search(query)
    has_plan_cue = bool(_PUNISH_PLAN_CUE_RE.search(query))
    has_combo_or_lethal = bool(_COMBO_SEARCH_RE.search(query) or _LETHAL_RE.search(query))

    # 明示フレーム窓あり かつ (計画語 or コンボ/リーサル語 or 確反語)
    # もしくは 明示フレーム窓なし かつ 計画語あり (相手キャラ+技名必須)
    if not (has_plan_cue or (m_win and (has_combo_or_lethal or "確反" in query or "反撃" in query))):
        return None

    mentions = _find_char_mentions(query)
    if not mentions:
        return None

    punish_window_f: int | None = None
    if m_win:
        raw_w = m_win.group(1) or m_win.group(2)
        if raw_w:
            punish_window_f = int(raw_w)

    punisher_sc: str | None = None
    blocked_sc: str | None = None
    blocked_move: str | None = None

    if len(mentions) == 1:
        # 1キャラのみ: 明示フレーム窓があればそのキャラを反撃側として扱う
        if punish_window_f is None:
            return None
        punisher_sc = mentions[0][3]
    else:
        # 2キャラ以上: 「{A}の{技}をガード」を攻撃側、「{B}で/が」を反撃側として判別
        for start, end, _, sc in mentions:
            tail = query[end:]
            m_bm = _BLOCKED_MOVE_AFTER_NO_RE.match(tail)
            if m_bm:
                blocked_sc = sc
                blocked_move = m_bm.group(1).strip()
                break
        if blocked_sc:
            other = next((m[3] for m in mentions if m[3] != blocked_sc), None)
            punisher_sc = other or mentions[0][3]
        else:
            # 「エドでリュウの…」などの助詞手がかり
            for start, end, _, sc in mentions:
                tail = query[end : min(len(query), end + 4)]
                if tail.startswith("で") or tail.startswith("側"):
                    punisher_sc = sc
                    break
            if not punisher_sc:
                punisher_sc = mentions[0][3]
            other = next((m[3] for m in mentions if m[3] != punisher_sc), None)
            blocked_sc = other

    # フレーム窓も相手技名も取れない場合は捏造せず既存ルートへ委譲
    if punish_window_f is None and not (blocked_sc and blocked_move):
        return None
    if not punisher_sc:
        return None

    params = extract_combo_lethal_params(query)
    intent: dict[str, Any] = {
        "intent_type": "punish_plan",
        "chara": punisher_sc,
        "raw_query": query,
        **params,
    }
    if punish_window_f is not None:
        intent["punish_window_f"] = punish_window_f
    if blocked_sc:
        intent["blocked_chara"] = blocked_sc
        intent.setdefault("opponent_chara", blocked_sc)
    if blocked_move:
        intent["blocked_move"] = blocked_move
    return intent
