"""
データアクセス基盤 (Google Drive Read-Only インメモリストア).

Supabase 依存を完全に廃止し、Google Drive (`sf6-combo-miner`) のローカルミラーを
メモリへ展開した `SF6DataStore` を返す。

- get_client()       : Read-Only の `SF6DataStore` (PostgREST 互換クエリ API 実装済み)
- get_write_client() : Read-Only 方針のため `ReadOnlyStoreError` を送出
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from sf6_engine.store.memory_store import (
    ReadOnlyStoreError,
    SF6DataStore,
    get_store,
    reload_store,
)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(_PROJECT_ROOT / ".env")


def get_client() -> SF6DataStore:
    """読み取り用データストア (Google Drive ローカルミラー)。"""
    return get_store()


def get_write_client() -> Any:
    """書き込み用クライアント。完全 Read-Only 方針のため常に拒否する。"""
    raise ReadOnlyStoreError(
        "本Botは完全Read-Only (Google Drive正本) で稼働しているため、永続書き込みは無効です。"
    )


def create_write_client() -> Any:
    """書き込み用クライアント生成。完全 Read-Only 方針のため常に拒否する。"""
    return get_write_client()


def test_connection() -> dict[str, Any]:
    """ローカルミラーストアの読み込み確認。CLI から `python -m sf6_engine.db` で呼ぶ想定。"""
    store = get_client()
    chars = store.list_characters()
    return {
        "connected": True,
        "backend": "google_drive_mirror",
        "cache_dir": str(store.cache_dir),
        "characters_count": len(chars),
        "masters_count": len(store.all_miner_slugs()),
        "sample_character": chars[0] if chars else None,
    }


__all__ = [
    "ReadOnlyStoreError",
    "SF6DataStore",
    "create_write_client",
    "get_client",
    "get_write_client",
    "reload_store",
    "test_connection",
]


if __name__ == "__main__":
    import json

    print(json.dumps(test_connection(), indent=2, ensure_ascii=False))
