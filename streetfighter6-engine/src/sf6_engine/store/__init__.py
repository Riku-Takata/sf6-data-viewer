"""Google Drive ベースの Read-Only データストア基盤。

Supabase に依存せず、Google Drive (`sf6-combo-miner`) を唯一の永続データ正本とし、
ローカルキャッシュへ差分同期した JSON をメモリ上へ展開して高速に提供する。
"""
from __future__ import annotations

from sf6_engine.store.drive_sync import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DRIVE_FOLDER_ID,
    SyncResult,
    sync_from_drive,
)
from sf6_engine.store.memory_store import (
    ReadOnlyStoreError,
    SF6DataStore,
    get_store,
    reload_store,
    reset_store_for_tests,
)

__all__ = [
    "DEFAULT_CACHE_DIR",
    "DEFAULT_DRIVE_FOLDER_ID",
    "ReadOnlyStoreError",
    "SF6DataStore",
    "SyncResult",
    "get_store",
    "reload_store",
    "reset_store_for_tests",
    "sync_from_drive",
]
