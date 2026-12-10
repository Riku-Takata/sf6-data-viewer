#!/usr/bin/env python3
"""現行 Supabase の読み取り系テーブルを Google Drive 配置用 JSON (04_bot_assets/) へ一括エクスポートする。

Supabase 完全廃止 (Google Drive 一本化) のためのワンショット移行ツール。
出力されたディレクトリを Google Drive の `sf6-combo-miner/04_bot_assets/` へアップロードすることで、
Bot は以後 Supabase に一切接続せず Google Drive ミラーのみで動作できるようになる。

実行例:
  PYTHONPATH=src ./.venv312/bin/python scripts/export_supabase_to_drive_assets.py \
      --out ~/.cache/sf6_drive_mirror/04_bot_assets
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client
from supabase.client import ClientOptions

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _get_legacy_supabase_client():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_ANON_KEY must be set in .env")
    return create_client(url, key, options=ClientOptions(postgrest_client_timeout=30))

# 32キャラ対応の miner_slug / sc_chara / capcom_slug マッピング補完
_EXTRA_CHAR_SLUG_ROWS = [
    {
        "capcom_slug": "arjun",
        "sc_chara": "Arjun",
        "miner_slug": "arjun",
        "display_name_ja": "アージュン",
    },
    {
        "capcom_slug": "yasmine",
        "sc_chara": "Yasmine",
        "miner_slug": "yasmine",
        "display_name_ja": "ヤスミン",
    },
]

_CAPCOM_TO_MINER_SLUG = {
    "gouki_akuma": "akuma",
    "vega_mbison": "mbison",
}


def fetch_all(sb, table: str, select: str = "*", page_size: int = 1000) -> list[dict]:
    """PostgREST の 1000 行上限を避けつつ全行を取得する。"""
    rows: list[dict] = []
    offset = 0
    while True:
        res = (
            sb.table(table)
            .select(select)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        batch = res.data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


def export_all(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    sb = _get_legacy_supabase_client()

    # 1. characters & char_slug_map (32キャラ拡張)
    characters = fetch_all(sb, "characters")
    raw_slug_map = fetch_all(sb, "char_slug_map")
    slug_map: list[dict] = []
    seen_capcom: set[str] = set()
    for row in raw_slug_map:
        cslug = row["capcom_slug"]
        seen_capcom.add(cslug)
        slug_map.append({
            "capcom_slug": cslug,
            "sc_chara": row["sc_chara"],
            "miner_slug": _CAPCOM_TO_MINER_SLUG.get(cslug, cslug),
            "display_name_ja": row["display_name_ja"],
        })
    for extra in _EXTRA_CHAR_SLUG_ROWS:
        if extra["capcom_slug"] not in seen_capcom:
            # characters テーブルに日本語表示名があれば優先
            ch = next((c for c in characters if c.get("slug") == extra["capcom_slug"]), None)
            row = dict(extra)
            if ch and ch.get("display_name_ja") and ch.get("display_name_ja") != ch.get("slug"):
                row["display_name_ja"] = ch["display_name_ja"]
            slug_map.append(row)

    # 2. その他テーブル (sc_moves は肥大する raw_json を除外)
    sc_cols = (
        "id,chara,move_id,input,name,move_type,guard,damage,startup,active,"
        "recovery,total,cancel,hit_adv,block_adv,punish_adv,perf_parry_adv,"
        "dr_cancel_hit,dr_cancel_blk,after_dr_hit,after_dr_blk,hitstun,"
        "blockstun,hitstop,drive_dmg_blk,drive_dmg_hit,drive_gain,"
        "super_gain_hit,super_gain_blk,invuln,armor,airborne,jug_start,"
        "jug_increase,jug_limit,proj_speed,atk_range,notes,imported_at"
    )
    exports: dict[str, list[dict]] = {
        "characters.json": characters,
        "char_slug_map.json": slug_map,
        "patches.json": fetch_all(sb, "patches"),
        "move_latest.json": fetch_all(sb, "move_latest"),
        "move_normalized.json": fetch_all(sb, "move_normalized"),
        "sc_moves.json": fetch_all(sb, "sc_moves", select=sc_cols),
        "sc_move_normalized.json": fetch_all(sb, "sc_move_normalized"),
        "ufd_moves.json": fetch_all(sb, "ufd_moves"),
        "special_move_map.json": fetch_all(sb, "special_move_map"),
        "source_transition_rules.json": fetch_all(sb, "source_transition_rules"),
        "sequence_observations.json": fetch_all(sb, "sequence_observations"),
        "doc_chunks.json": fetch_all(sb, "doc_chunks"),
        "unified_moves.json": fetch_all(sb, "unified_moves"),
    }

    manifest: dict = {
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": "supabase_export",
        "files": {},
    }
    for filename, rows in exports.items():
        path = out_dir / filename
        with path.open("w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))
        manifest["files"][filename] = {
            "rows": len(rows),
            "bytes": path.stat().st_size,
        }
        print(f"Exported {filename:30s}: {len(rows):5d} rows ({path.stat().st_size / 1024:7.1f} KB)")

    manifest_path = out_dir / "manifest.json"
    with manifest_path.open("w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"Wrote {manifest_path}")
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description="Export Supabase read tables to Drive asset JSONs")
    ap.add_argument(
        "--out",
        default="~/.cache/sf6_drive_mirror/04_bot_assets",
        help="Output directory for exported JSON files",
    )
    args = ap.parse_args()
    export_all(Path(args.out).expanduser())
    return 0


if __name__ == "__main__":
    sys.exit(main())
