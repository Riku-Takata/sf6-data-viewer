"""Google Drive ローカルミラー上の JSON 群をメモリ展開する Read-Only データストア。

役割:
  1. `00_master/` + `03_db/latest/` (Muse 管理のコンボ・リンク・技マスター・補正定義) の高速提供
  2. `04_bot_assets/` (CAPCOM公式フレーム・UFD・専用派生ルール・技名マッピング・システム文書) の高速提供
  3. 既存モジュール (`frame_data`, `punish_service`, `sequence_analysis`, `setplay_engine`,
     `ufd`, `rag_builder`, `handlers/lookup`, `mcp_server/server`) 向けの
     インメモリ PostgREST 互換 Read-Only クエリインターフェース (`table()` / `rpc()`)

これにより Supabase 接続を完全に廃止しつつ、既存のフレーム・連携ロジックと新規コンボ・
リーサルエンジンを同一の高速インメモリストア上で動かすことができる。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sf6_engine.store.drive_sync import DEFAULT_CACHE_DIR

logger = logging.getLogger(__name__)

# ミラーに重ねるキャラ別の補正データ (リポジトリ側で管理)
_CORRECTIONS_DIR = Path(__file__).resolve().parents[1] / "data" / "corrections"


class ReadOnlyStoreError(RuntimeError):
    """Read-Only 方針のストアに対する書き込み操作を拒否する例外。"""


# ============================================================
# 32キャラ標準スラッグ定義 (04_bot_assets 未配置時のフォールバック込み)
# ============================================================

DEFAULT_CHAR_SLUG_MAP: tuple[dict[str, str], ...] = (
    {"capcom_slug": "aki", "sc_chara": "A.K.I.", "miner_slug": "aki", "display_name_ja": "A.K.I."},
    {"capcom_slug": "gouki_akuma", "sc_chara": "Akuma", "miner_slug": "akuma", "display_name_ja": "豪鬼"},
    {"capcom_slug": "alex", "sc_chara": "Alex", "miner_slug": "alex", "display_name_ja": "アレックス"},
    {"capcom_slug": "arjun", "sc_chara": "Arjun", "miner_slug": "arjun", "display_name_ja": "アージュン"},
    {"capcom_slug": "blanka", "sc_chara": "Blanka", "miner_slug": "blanka", "display_name_ja": "ブランカ"},
    {"capcom_slug": "cammy", "sc_chara": "Cammy", "miner_slug": "cammy", "display_name_ja": "キャミィ"},
    {"capcom_slug": "chunli", "sc_chara": "Chun-Li", "miner_slug": "chunli", "display_name_ja": "春麗"},
    {"capcom_slug": "cviper", "sc_chara": "C.Viper", "miner_slug": "cviper", "display_name_ja": "C.ヴァイパー"},
    {"capcom_slug": "deejay", "sc_chara": "Dee_Jay", "miner_slug": "deejay", "display_name_ja": "ディージェイ"},
    {"capcom_slug": "dhalsim", "sc_chara": "Dhalsim", "miner_slug": "dhalsim", "display_name_ja": "ダルシム"},
    {"capcom_slug": "ed", "sc_chara": "Ed", "miner_slug": "ed", "display_name_ja": "エド"},
    {"capcom_slug": "ehonda", "sc_chara": "E.Honda", "miner_slug": "ehonda", "display_name_ja": "エドモンド本田"},
    {"capcom_slug": "elena", "sc_chara": "Elena", "miner_slug": "elena", "display_name_ja": "エレナ"},
    {"capcom_slug": "guile", "sc_chara": "Guile", "miner_slug": "guile", "display_name_ja": "ガイル"},
    {"capcom_slug": "ingrid", "sc_chara": "Ingrid", "miner_slug": "ingrid", "display_name_ja": "イングリッド"},
    {"capcom_slug": "jamie", "sc_chara": "Jamie", "miner_slug": "jamie", "display_name_ja": "ジェイミー"},
    {"capcom_slug": "jp", "sc_chara": "JP", "miner_slug": "jp", "display_name_ja": "JP"},
    {"capcom_slug": "juri", "sc_chara": "Juri", "miner_slug": "juri", "display_name_ja": "ジュリ"},
    {"capcom_slug": "ken", "sc_chara": "Ken", "miner_slug": "ken", "display_name_ja": "ケン"},
    {"capcom_slug": "kimberly", "sc_chara": "Kimberly", "miner_slug": "kimberly", "display_name_ja": "キンバリー"},
    {"capcom_slug": "lily", "sc_chara": "Lily", "miner_slug": "lily", "display_name_ja": "リリー"},
    {"capcom_slug": "luke", "sc_chara": "Luke", "miner_slug": "luke", "display_name_ja": "ルーク"},
    {"capcom_slug": "mai", "sc_chara": "Mai", "miner_slug": "mai", "display_name_ja": "舞"},
    {"capcom_slug": "manon", "sc_chara": "Manon", "miner_slug": "manon", "display_name_ja": "マノン"},
    {"capcom_slug": "marisa", "sc_chara": "Marisa", "miner_slug": "marisa", "display_name_ja": "マリーザ"},
    {"capcom_slug": "vega_mbison", "sc_chara": "M.Bison", "miner_slug": "mbison", "display_name_ja": "M.バイソン"},
    {"capcom_slug": "rashid", "sc_chara": "Rashid", "miner_slug": "rashid", "display_name_ja": "ラシード"},
    {"capcom_slug": "ryu", "sc_chara": "Ryu", "miner_slug": "ryu", "display_name_ja": "リュウ"},
    {"capcom_slug": "sagat", "sc_chara": "Sagat", "miner_slug": "sagat", "display_name_ja": "サガット"},
    {"capcom_slug": "terry", "sc_chara": "Terry", "miner_slug": "terry", "display_name_ja": "テリー"},
    {"capcom_slug": "yasmine", "sc_chara": "Yasmine", "miner_slug": "yasmine", "display_name_ja": "ヤスミン"},
    {"capcom_slug": "zangief", "sc_chara": "Zangief", "miner_slug": "zangief", "display_name_ja": "ザンギエフ"},
)

_CHAR_ALIASES_JA: dict[str, str] = {
    "チュンリー": "chunli",
    "アクマ": "gouki_akuma",
    "ザンギ": "zangief",
    "本田": "ehonda",
    "エホンダ": "ehonda",
    "キンバ": "kimberly",
    "ディジェ": "deejay",
    "バイパー": "cviper",
    "ベガ": "vega_mbison",
    "バイソン": "vega_mbison",
    "ヴァイパー": "cviper",
    "aki": "aki",
    "a.k.i.": "aki",
    "akuma": "gouki_akuma",
    "mbison": "vega_mbison",
    "m.bison": "vega_mbison",
    "bison": "vega_mbison",
    "ehonda": "ehonda",
    "e.honda": "ehonda",
    "deejay": "deejay",
    "dee_jay": "deejay",
    "dee jay": "deejay",
    "chunli": "chunli",
    "chun-li": "chunli",
    "cviper": "cviper",
    "c.viper": "cviper",
}

_NUM_RE = re.compile(r"([+-]?\d+)")
_FLOAT_RE = re.compile(r"(\d+(?:\.\d+)?)")


def _parse_int_field(val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    s = str(val).strip()
    if not s or "KD" in s.upper():
        return None
    m = _NUM_RE.search(s)
    return int(m.group(1)) if m else None


def _parse_float_field(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    m = _FLOAT_RE.search(str(val))
    return float(m.group(1)) if m else None


def _like_to_regex(pattern: str, case_insensitive: bool) -> re.Pattern[str]:
    escaped = []
    for ch in pattern:
        if ch == "%":
            escaped.append(".*")
        elif ch == "_":
            escaped.append(".")
        else:
            escaped.append(re.escape(ch))
    flags = re.DOTALL | (re.IGNORECASE if case_insensitive else 0)
    return re.compile("^" + "".join(escaped) + "$", flags)


def _parse_embedding(val: Any) -> list[float] | None:
    if val is None:
        return None
    if isinstance(val, list):
        return [float(x) for x in val]
    if isinstance(val, str) and val.startswith("["):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [float(x) for x in parsed]
        except Exception:  # noqa: BLE001
            return None
    return None


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    return dot / denom if denom > 0 else 0.0


# ============================================================
# PostgREST 互換 Read-Only クエリビルダー
# ============================================================

@dataclass
class QueryResponse:
    data: list[dict[str, Any]]
    count: int | None = None


class _NotProxy:
    def __init__(self, builder: "_InMemoryQueryBuilder") -> None:
        self._builder = builder

    def is_(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "is", value, negate=True)

    def eq(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "eq", value, negate=True)

    def in_(self, column: str, values: list[Any]) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "in", values, negate=True)

    def ilike(self, column: str, pattern: str) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "ilike", pattern, negate=True)

    def like(self, column: str, pattern: str) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "like", pattern, negate=True)

    def gt(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "gt", value, negate=True)

    def gte(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "gte", value, negate=True)

    def lt(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "lt", value, negate=True)

    def lte(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._builder._add_filter(column, "lte", value, negate=True)


class _InMemoryQueryBuilder:
    """Supabase PostgREST クエリの読み取りサブセットをメモリ上で評価する。"""

    def __init__(self, table_name: str, rows: list[dict[str, Any]]) -> None:
        self._table_name = table_name
        self._rows = rows
        self._columns: list[str] | None = None
        self._count_mode: str | None = None
        self._filters: list[tuple[str, str, Any, bool]] = []
        self._or_clauses: list[list[tuple[str, str, Any]]] = []
        self._orders: list[tuple[str, bool]] = []
        self._limit_val: int | None = None
        self._range_val: tuple[int, int] | None = None

    @property
    def not_(self) -> _NotProxy:
        return _NotProxy(self)

    def select(self, columns: str = "*", count: str | None = None) -> "_InMemoryQueryBuilder":
        self._count_mode = count
        if columns.strip() == "*":
            self._columns = None
        else:
            self._columns = [c.strip() for c in columns.split(",") if c.strip()]
        return self

    def _add_filter(
        self, column: str, op: str, value: Any, *, negate: bool = False
    ) -> "_InMemoryQueryBuilder":
        self._filters.append((column, op, value, negate))
        return self

    def eq(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "eq", value)

    def neq(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "eq", value, negate=True)

    def gt(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "gt", value)

    def gte(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "gte", value)

    def lt(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "lt", value)

    def lte(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "lte", value)

    def like(self, column: str, pattern: str) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "like", pattern)

    def ilike(self, column: str, pattern: str) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "ilike", pattern)

    def is_(self, column: str, value: Any) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "is", value)

    def in_(self, column: str, values: list[Any]) -> "_InMemoryQueryBuilder":
        return self._add_filter(column, "in", list(values))

    def or_(self, expr: str) -> "_InMemoryQueryBuilder":
        clauses: list[tuple[str, str, Any]] = []
        for part in expr.split(","):
            part = part.strip()
            if not part:
                continue
            pieces = part.split(".", 2)
            if len(pieces) == 3:
                col, op, val = pieces
                clauses.append((col.strip(), op.strip(), val))
        if clauses:
            self._or_clauses.append(clauses)
        return self

    def order(self, column: str, desc: bool = False) -> "_InMemoryQueryBuilder":
        self._orders.append((column, desc))
        return self

    def limit(self, n: int) -> "_InMemoryQueryBuilder":
        self._limit_val = n
        return self

    def range(self, start: int, end: int) -> "_InMemoryQueryBuilder":
        self._range_val = (start, end)
        return self

    # 書き込み系はすべて明示的に拒否 (Read-Only Bot 方針)
    def insert(self, *args: Any, **kwargs: Any) -> Any:
        raise ReadOnlyStoreError(f"Read-Only ストアのため {self._table_name}.insert は無効です。")

    def upsert(self, *args: Any, **kwargs: Any) -> Any:
        raise ReadOnlyStoreError(f"Read-Only ストアのため {self._table_name}.upsert は無効です。")

    def update(self, *args: Any, **kwargs: Any) -> Any:
        raise ReadOnlyStoreError(f"Read-Only ストアのため {self._table_name}.update は無効です。")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise ReadOnlyStoreError(f"Read-Only ストアのため {self._table_name}.delete は無効です。")

    @staticmethod
    def _match_condition(row: dict[str, Any], col: str, op: str, val: Any) -> bool:
        actual = row.get(col)
        if op == "is":
            if val is None or str(val).lower() == "null":
                return actual is None
            if str(val).lower() == "true":
                return actual is True
            if str(val).lower() == "false":
                return actual is False
            return actual == val
        if op == "eq":
            return actual == val
        if op == "in":
            return actual in val
        if op in ("gt", "gte", "lt", "lte"):
            if actual is None:
                return False
            try:
                if op == "gt":
                    return actual > val
                if op == "gte":
                    return actual >= val
                if op == "lt":
                    return actual < val
                return actual <= val
            except TypeError:
                return False
        if op == "like":
            if actual is None:
                return False
            return bool(_like_to_regex(str(val), case_insensitive=False).match(str(actual)))
        if op == "ilike":
            if actual is None:
                return False
            return bool(_like_to_regex(str(val), case_insensitive=True).match(str(actual)))
        return False

    def execute(self) -> QueryResponse:
        matched: list[dict[str, Any]] = []
        for row in self._rows:
            ok = True
            for col, op, val, negate in self._filters:
                cond = self._match_condition(row, col, op, val)
                if negate:
                    cond = not cond
                if not cond:
                    ok = False
                    break
            if not ok:
                continue
            for clauses in self._or_clauses:
                if not any(self._match_condition(row, c, o, v) for c, o, v in clauses):
                    ok = False
                    break
            if ok:
                matched.append(row)

        total_count = len(matched) if self._count_mode else None

        for col, desc in reversed(self._orders):
            matched.sort(
                key=lambda r: (r.get(col) is None, r.get(col) if r.get(col) is not None else ""),
                reverse=desc,
            )

        if self._range_val is not None:
            start, end = self._range_val
            matched = matched[start : end + 1]
        if self._limit_val is not None:
            matched = matched[: self._limit_val]

        if self._columns is None:
            out = [dict(r) for r in matched]
        else:
            cols = self._columns
            out = [{c: r.get(c) for c in cols} for r in matched]

        return QueryResponse(data=out, count=total_count)


class _InMemoryRpcCall:
    def __init__(self, store: "SF6DataStore", fn_name: str, params: dict[str, Any]) -> None:
        self._store = store
        self._fn_name = fn_name
        self._params = params

    def execute(self) -> QueryResponse:
        if self._fn_name in ("search_docs", "search_docs_titan"):
            emb_col = "embedding_titan" if self._fn_name == "search_docs_titan" else "embedding"
            query_emb = _parse_embedding(self._params.get("query_embedding")) or []
            threshold = float(self._params.get("match_threshold", 0.4))
            count = int(self._params.get("match_count", 5))
            hits = self._store.search_doc_chunks_by_vector(
                query_emb,
                embedding_column=emb_col,
                threshold=threshold,
                limit=count,
            )
            return QueryResponse(data=hits)
        raise RuntimeError(f"未対応のインメモリ RPC: {self._fn_name}")


# ============================================================
# メインデータストア
# ============================================================

class SF6DataStore:
    """Google Drive ミラー JSON をメモリに保持し、全モジュールへ提供する Read-Only ストア。"""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        self.cache_dir = Path(cache_dir or DEFAULT_CACHE_DIR).expanduser()
        self._lock = threading.RLock()
        self._tables: dict[str, list[dict[str, Any]]] = {}
        self._masters: dict[str, dict[str, Any]] = {}
        self._combos: dict[str, dict[str, Any]] = {}
        self._links: dict[str, dict[str, Any]] = {}
        self._scaling_system: dict[str, Any] = {}
        self._character_profiles: dict[str, dict[str, Any]] = {}
        self._doc_vectors: dict[str, list[tuple[dict[str, Any], list[float]]]] = {}
        self._char_index: dict[str, dict[str, str]] = {}
        self._loaded = False
        self.reload()

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to parse %s: %s", path, exc)
            return default

    def _synthesize_sc_rows_from_master(
        self, sc_chara: str, master: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """04_bot_assets に未収録のキャラ (arjun/yasmine 等) を 00_master から補完生成する。"""
        raw_rows: list[dict[str, Any]] = []
        norm_rows: list[dict[str, Any]] = []
        for idx, mv in enumerate(master.get("moves") or []):
            notation = mv.get("notation") or ""
            frame = mv.get("frame") or {}
            props = mv.get("properties") or {}
            meter = mv.get("meter") or {}
            dr = mv.get("drive_rush") or {}
            juggle = props.get("juggle") or {}
            hit_adv_raw = frame.get("hit_adv")
            hit_kd = bool(hit_adv_raw and "KD" in str(hit_adv_raw).upper())
            cancel_routes = mv.get("cancel_routes") or []
            cancel_str = " ".join(str(c) for c in cancel_routes) if isinstance(cancel_routes, list) else str(cancel_routes)
            damage_str = str(mv.get("damage")) if mv.get("damage") is not None else None
            row = {
                "id": 100000 + idx,
                "chara": sc_chara,
                "move_id": f"{master.get('character', sc_chara.lower())}_{notation.lower()}",
                "input": notation,
                "name": mv.get("name_en") or mv.get("name_ja") or notation,
                "move_type": mv.get("category") or "",
                "guard": props.get("guard"),
                "damage": damage_str,
                "startup": str(frame.get("startup")) if frame.get("startup") is not None else None,
                "active": str(frame.get("active")) if frame.get("active") is not None else None,
                "recovery": str(frame.get("recovery")) if frame.get("recovery") is not None else None,
                "total": str(frame.get("total")) if frame.get("total") is not None else None,
                "cancel": cancel_str,
                "hit_adv": str(hit_adv_raw) if hit_adv_raw is not None else None,
                "block_adv": str(frame.get("block_adv")) if frame.get("block_adv") is not None else None,
                "punish_adv": str(frame.get("punish_adv")) if frame.get("punish_adv") is not None else None,
                "perf_parry_adv": str(frame.get("perf_parry_adv")) if frame.get("perf_parry_adv") is not None else None,
                "dr_cancel_hit": dr.get("dr_cancel_on_hit"),
                "dr_cancel_blk": dr.get("dr_cancel_on_block"),
                "after_dr_hit": dr.get("after_dr_on_hit"),
                "after_dr_blk": dr.get("after_dr_on_block"),
                "hitstun": None,
                "blockstun": str(frame.get("blockstun")) if frame.get("blockstun") is not None else None,
                "hitstop": str(frame.get("hitstop")) if frame.get("hitstop") is not None else None,
                "drive_dmg_blk": str(meter.get("drive_damage_block")) if meter.get("drive_damage_block") is not None else None,
                "drive_dmg_hit": str(meter.get("drive_damage_hit")) if meter.get("drive_damage_hit") is not None else None,
                "drive_gain": str(meter.get("drive_gain")) if meter.get("drive_gain") is not None else None,
                "super_gain_hit": str(meter.get("super_gain_hit")) if meter.get("super_gain_hit") is not None else None,
                "super_gain_blk": str(meter.get("super_gain_block")) if meter.get("super_gain_block") is not None else None,
                "invuln": props.get("invuln"),
                "armor": props.get("armor"),
                "airborne": props.get("airborne"),
                "jug_start": juggle.get("start"),
                "jug_increase": juggle.get("increase"),
                "jug_limit": juggle.get("limit"),
                "atk_range": str(props.get("atk_range")) if props.get("atk_range") is not None else None,
                "notes": props.get("notes"),
            }
            raw_rows.append(row)
            norm_rows.append({
                "id": row["id"],
                "chara": sc_chara,
                "move_id": row["move_id"],
                "input": notation,
                "name": row["name"],
                "move_type": row["move_type"],
                "guard": row["guard"],
                "damage": damage_str,
                "startup": row["startup"],
                "active": row["active"],
                "recovery": row["recovery"],
                "total": row["total"],
                "hit_adv": row["hit_adv"],
                "block_adv": row["block_adv"],
                "punish_adv": row["punish_adv"],
                "perf_parry_adv": row["perf_parry_adv"],
                "atk_range": row["atk_range"],
                "invuln": row["invuln"],
                "armor": row["armor"],
                "notes": row["notes"],
                "startup_f": _parse_int_field(frame.get("startup")),
                "active_f": _parse_int_field(frame.get("active")),
                "recovery_f": _parse_int_field(frame.get("recovery")),
                "total_f": _parse_int_field(frame.get("total")),
                "block_adv_f": _parse_int_field(frame.get("block_adv")),
                "hit_adv_f": _parse_int_field(hit_adv_raw),
                "punish_adv_f": _parse_int_field(frame.get("punish_adv")),
                "perf_parry_adv_f": _parse_int_field(frame.get("perf_parry_adv")),
                "atk_range_n": _parse_float_field(props.get("atk_range_main") or props.get("atk_range")),
                "hit_is_knockdown": hit_kd,
                "is_normal": row["move_type"] in ("ground_normal", "air_normal"),
                "startup_raw": row["startup"],
                "active_raw": row["active"],
                "recovery_raw": row["recovery"],
                "hit_adv_raw": row["hit_adv"],
                "block_adv_raw": row["block_adv"],
                "damage_raw": damage_str,
            })
        return raw_rows, norm_rows

    def reload(self) -> dict[str, int]:
        """キャッシュディレクトリから全データを再読み込みし、原子的に差し替える。"""
        master_dir = self.cache_dir / "00_master"
        db_dir = self.cache_dir / "03_db" / "latest"
        assets_dir = self.cache_dir / "04_bot_assets"

        new_masters: dict[str, dict[str, Any]] = {}
        if master_dir.exists():
            for p in sorted(master_dir.glob("*_moves.json")):
                slug = p.name.removesuffix("_moves.json").lower()
                data = self._read_json(p, None)
                if isinstance(data, dict):
                    corrections = self._read_json(_CORRECTIONS_DIR / f"{slug}.json", None)
                    if isinstance(corrections, dict):
                        data["corrections"] = corrections
                    new_masters[slug] = data

        scaling = self._read_json(master_dir / "scaling_system.json", {})
        if isinstance(scaling, dict) and "perfect_parry_scaling" not in scaling:
            # v1.7 仕様補完: Drive 上の scaling_system.json が未同期でも安全に動作させる
            scaling["perfect_parry_scaling"] = {
                "rate_multiplier": 0.5,
                "source": "SuperCombo Game_Data Perfect Parry (v1.7 fallback)",
            }

        raw_profiles = self._read_json(master_dir / "character_profiles.json", {})
        new_profiles: dict[str, dict[str, Any]] = {}
        if isinstance(raw_profiles, dict):
            chars_block = raw_profiles.get("characters")
            if isinstance(chars_block, dict):
                new_profiles = {k.lower(): dict(v) for k, v in chars_block.items() if isinstance(v, dict)}

        new_combos: dict[str, dict[str, Any]] = {}
        new_links: dict[str, dict[str, Any]] = {}
        if db_dir.exists():
            for p in sorted(db_dir.glob("*_combos.json")):
                slug = p.name.removesuffix("_combos.json").lower()
                data = self._read_json(p, None)
                if isinstance(data, dict):
                    new_combos[slug] = data
            for p in sorted(db_dir.glob("*_links.json")):
                slug = p.name.removesuffix("_links.json").lower()
                data = self._read_json(p, None)
                if isinstance(data, dict):
                    new_links[slug] = data

        # combo_service がこのモジュールを読み込むため、循環 import を避けてここで読む
        from sf6_engine.combo_recheck import recheck_damage_flags
        from sf6_engine.link_corrections import add_confirmed_links
        from sf6_engine.spacing_model import annotate_link_spacing

        restored = sum(
            recheck_damage_flags(bundle.get("combos") or [], new_masters[slug], scaling)
            for slug, bundle in new_combos.items()
            if slug in new_masters
        )
        links_added = sum(
            add_confirmed_links(bundle, new_combos.get(slug) or {}, new_masters[slug])
            for slug, bundle in new_links.items()
            if slug in new_masters
        )
        for slug, bundle in new_links.items():
            if slug in new_masters:
                annotate_link_spacing(bundle, new_masters[slug])

        # 04_bot_assets のロード
        slug_map = self._read_json(assets_dir / "char_slug_map.json", None)
        if not isinstance(slug_map, list) or not slug_map:
            slug_map = [dict(r) for r in DEFAULT_CHAR_SLUG_MAP]
        else:
            # 既存JSONに miner_slug が欠けている行を補完
            capcom_to_miner = {r["capcom_slug"]: r["miner_slug"] for r in DEFAULT_CHAR_SLUG_MAP}
            seen_capcom = set()
            for r in slug_map:
                cslug = r["capcom_slug"]
                seen_capcom.add(cslug)
                r.setdefault("miner_slug", capcom_to_miner.get(cslug, cslug))
            for default_row in DEFAULT_CHAR_SLUG_MAP:
                if default_row["capcom_slug"] not in seen_capcom:
                    slug_map.append(dict(default_row))

        sc_moves = list(self._read_json(assets_dir / "sc_moves.json", []))
        sc_move_normalized = list(self._read_json(assets_dir / "sc_move_normalized.json", []))
        existing_sc_charas = {r.get("chara") for r in sc_moves if r.get("chara")}

        # 00_master にあって sc_moves.json に無いキャラ (arjun/yasmine等) を自動補完
        miner_to_sc = {r["miner_slug"]: r["sc_chara"] for r in slug_map}
        for mslug, master_data in new_masters.items():
            sc_chara = miner_to_sc.get(mslug) or master_data.get("character_en") or mslug.title()
            if sc_chara not in existing_sc_charas:
                syn_raw, syn_norm = self._synthesize_sc_rows_from_master(sc_chara, master_data)
                sc_moves.extend(syn_raw)
                sc_move_normalized.extend(syn_norm)
                existing_sc_charas.add(sc_chara)

        doc_chunks = list(self._read_json(assets_dir / "doc_chunks.json", []))
        new_tables: dict[str, list[dict[str, Any]]] = {
            "characters": list(self._read_json(assets_dir / "characters.json", [])),
            "char_slug_map": slug_map,
            "patches": list(self._read_json(assets_dir / "patches.json", [])),
            "scrape_runs": [],
            "move_latest": list(self._read_json(assets_dir / "move_latest.json", [])),
            "move_normalized": list(self._read_json(assets_dir / "move_normalized.json", [])),
            "sc_moves": sc_moves,
            "sc_move_normalized": sc_move_normalized,
            "ufd_moves": list(self._read_json(assets_dir / "ufd_moves.json", [])),
            "special_move_map": list(self._read_json(assets_dir / "special_move_map.json", [])),
            "source_transition_rules": list(self._read_json(assets_dir / "source_transition_rules.json", [])),
            "sequence_observations": list(self._read_json(assets_dir / "sequence_observations.json", [])),
            "doc_chunks": doc_chunks,
            "unified_moves": list(self._read_json(assets_dir / "unified_moves.json", [])),
            "move_aliases": [],
        }

        # ベクトル検索インデックス構築
        new_doc_vectors: dict[str, list[tuple[dict[str, Any], list[float]]]] = {
            "embedding": [],
            "embedding_titan": [],
        }
        for chunk in doc_chunks:
            for col in ("embedding", "embedding_titan"):
                vec = _parse_embedding(chunk.get(col))
                if vec:
                    new_doc_vectors[col].append((chunk, vec))

        # キャラ検索インデックス構築
        new_char_index: dict[str, dict[str, str]] = {}
        for row in slug_map:
            for key in (
                row.get("capcom_slug", ""),
                row.get("sc_chara", ""),
                row.get("miner_slug", ""),
                row.get("display_name_ja", ""),
            ):
                if key:
                    norm = unicodedata.normalize("NFKC", key).strip().lower()
                    new_char_index[norm] = row
        for alias, cslug in _CHAR_ALIASES_JA.items():
            target = new_char_index.get(cslug.lower())
            if target:
                new_char_index[unicodedata.normalize("NFKC", alias).strip().lower()] = target

        with self._lock:
            self._masters = new_masters
            self._combos = new_combos
            self._links = new_links
            self._scaling_system = scaling
            self._character_profiles = new_profiles
            self._tables = new_tables
            self._doc_vectors = new_doc_vectors
            self._char_index = new_char_index
            self._loaded = True

        summary = {
            "masters": len(new_masters),
            "combo_files": len(new_combos),
            "link_files": len(new_links),
            "total_combos": sum(len(d.get("combos") or []) for d in new_combos.values()),
            "damage_flags_cleared": restored,
            "links_added": links_added,
            "capcom_moves": len(new_tables["move_latest"]),
            "sc_moves": len(sc_moves),
            "doc_chunks": len(doc_chunks),
        }
        logger.info("SF6DataStore loaded from %s: %s", self.cache_dir, summary)
        return summary

    # ------------------------------------------------------------
    # PostgREST 互換 API
    # ------------------------------------------------------------

    def table(self, name: str) -> _InMemoryQueryBuilder:
        with self._lock:
            rows = self._tables.get(name, [])
        return _InMemoryQueryBuilder(name, rows)

    def rpc(self, fn_name: str, params: dict[str, Any] | None = None) -> _InMemoryRpcCall:
        return _InMemoryRpcCall(self, fn_name, params or {})

    # ------------------------------------------------------------
    # ドメイン専用 API (コンボ / リーサル / キャラ解決 / 文書検索)
    # ------------------------------------------------------------

    def resolve_character(self, name: str | None) -> dict[str, str] | None:
        if not name:
            return None
        key = unicodedata.normalize("NFKC", name).strip().lower()
        with self._lock:
            return self._char_index.get(key)

    def list_characters(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(r) for r in self._tables.get("char_slug_map", [])]

    def get_master(self, character: str) -> dict[str, Any] | None:
        resolved = self.resolve_character(character)
        mslug = resolved["miner_slug"] if resolved else character.strip().lower()
        with self._lock:
            return self._masters.get(mslug)

    def get_combos_bundle(self, character: str) -> dict[str, Any] | None:
        resolved = self.resolve_character(character)
        mslug = resolved["miner_slug"] if resolved else character.strip().lower()
        with self._lock:
            return self._combos.get(mslug)

    def get_links_bundle(self, character: str) -> dict[str, Any] | None:
        resolved = self.resolve_character(character)
        mslug = resolved["miner_slug"] if resolved else character.strip().lower()
        with self._lock:
            return self._links.get(mslug)

    def get_scaling_system(self) -> dict[str, Any]:
        with self._lock:
            return self._scaling_system

    def get_character_profile(self, character: str) -> dict[str, Any] | None:
        """`00_master/character_profiles.json` から体格・当たり判定プロファイルを取得する。"""
        resolved = self.resolve_character(character)
        mslug = resolved["miner_slug"] if resolved else character.strip().lower()
        with self._lock:
            prof = self._character_profiles.get(mslug)
            return dict(prof) if prof else None

    def all_miner_slugs(self) -> list[str]:
        with self._lock:
            return sorted(self._masters.keys())

    def search_doc_chunks_by_vector(
        self,
        query_embedding: list[float],
        *,
        embedding_column: str = "embedding_titan",
        threshold: float = 0.4,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if not query_embedding:
            return []
        with self._lock:
            pairs = list(self._doc_vectors.get(embedding_column, []))
        scored: list[tuple[float, dict[str, Any]]] = []
        for chunk, vec in pairs:
            sim = _cosine_similarity(query_embedding, vec)
            if sim >= threshold:
                scored.append((sim, chunk))
        scored.sort(key=lambda item: item[0], reverse=True)
        out: list[dict[str, Any]] = []
        for sim, chunk in scored[:limit]:
            out.append({
                "id": chunk.get("id"),
                "page": chunk.get("page"),
                "heading_h2": chunk.get("heading_h2"),
                "heading_h3": chunk.get("heading_h3"),
                "content": chunk.get("content"),
                "keywords": chunk.get("keywords"),
                "similarity": sim,
            })
        return out


# ============================================================
# プロセス内シングルトン管理
# ============================================================

_store_lock = threading.Lock()
_store_instance: SF6DataStore | None = None


def get_store(cache_dir: Path | str | None = None) -> SF6DataStore:
    global _store_instance
    if _store_instance is not None:
        return _store_instance
    with _store_lock:
        if _store_instance is None:
            _store_instance = SF6DataStore(cache_dir=cache_dir)
        return _store_instance


def reload_store() -> dict[str, int]:
    """ディスクキャッシュからインメモリストアを再読込する。"""
    return get_store().reload()


def reset_store_for_tests(store: SF6DataStore | None = None) -> None:
    """テスト差し替え用。"""
    global _store_instance
    with _store_lock:
        _store_instance = store
