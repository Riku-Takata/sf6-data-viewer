"""Google Drive (`sf6-combo-miner`) → ローカルキャッシュ差分同期クライアント。

認証方式 (`SF6_DRIVE_AUTH_MODE`):
  - `service_account` (本番推奨):
      GCP Service Account JSON (`GOOGLE_APPLICATION_CREDENTIALS` または
      `SF6_DRIVE_SERVICE_ACCOUNT_JSON`) を用いて Drive API v3 へ直接アクセス。
      ユーザー自身の GCP プロジェクト枠（12,000 req/min）を占有でき、レート制限が起きない。
  - `gdrive_cli` (開発・検証用):
      `gdrive readonly ls` / `gdrive readonly download` を差分比較＋リトライ付きで実行。
  - `local` (オフライン・テスト用):
      Google Drive へ接続せず既存のローカルキャッシュディレクトリをそのまま利用する。

同期対象サブフォルダ:
  - `00_master/`       : Muse 管理の技マスター・補正定義 (34ファイル)
  - `03_db/latest/`    : Muse 管理のコンボDB・リンクグラフ (64ファイル + manifest.json)
  - `04_bot_assets/`   : 既存 Bot 補助資産 (CAPCOM公式・UFD・派生ルール・システム文書等)
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_DRIVE_FOLDER_ID = os.environ.get(
    "SF6_DRIVE_FOLDER_ID", "1Oa_nZZW3h16sVeRJ6FLkCs2zldMtWInH"
)
DEFAULT_CACHE_DIR = Path(
    os.environ.get("SF6_DRIVE_CACHE_DIR", "~/.cache/sf6_drive_mirror")
).expanduser()

_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
_DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_SYNC_STATE_FILE = ".sync_state.json"

# Drive ルートからの相対同期ターゲット
SYNC_SUBPATHS: tuple[tuple[str, ...], ...] = (
    ("00_master",),
    ("03_db", "latest"),
    ("04_bot_assets",),
)


@dataclass
class SyncResult:
    cache_dir: Path
    mode: str
    downloaded: int = 0
    skipped: int = 0
    deleted: int = 0
    errors: list[str] = field(default_factory=list)
    synced_at: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors


def _load_sync_state(cache_dir: Path) -> dict[str, dict[str, Any]]:
    state_path = cache_dir / _SYNC_STATE_FILE
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data.get("files", {}) if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_sync_state(cache_dir: Path, files_state: dict[str, dict[str, Any]]) -> None:
    state_path = cache_dir / _SYNC_STATE_FILE
    tmp_path = cache_dir / f"{_SYNC_STATE_FILE}.tmp"
    payload = {
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "files": files_state,
    }
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(state_path)


def _atomic_write_bytes(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _file_unchanged(
    dest: Path,
    prev_meta: dict[str, Any] | None,
    remote_meta: dict[str, Any],
) -> bool:
    if not dest.exists() or not prev_meta:
        return False
    if prev_meta.get("id") != remote_meta.get("id"):
        return False
    remote_md5 = remote_meta.get("md5Checksum")
    if remote_md5 and prev_meta.get("md5Checksum") == remote_md5:
        return True
    if (
        prev_meta.get("modifiedTime")
        and prev_meta.get("modifiedTime") == remote_meta.get("modifiedTime")
        and str(prev_meta.get("size", "")) == str(remote_meta.get("size", ""))
    ):
        return True
    return False


# ============================================================
# Service Account バックエンド (Drive API v3 + httpx)
# ============================================================

class _ServiceAccountDriveBackend:
    """GCP Service Account による Drive API v3 Read-Only クライアント。"""

    def __init__(self, key_path: str) -> None:
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account
        except ImportError as exc:
            raise RuntimeError(
                "service_account モードには `google-auth` が必要です: "
                "pip install google-auth"
            ) from exc

        self._creds = service_account.Credentials.from_service_account_file(
            key_path, scopes=[_DRIVE_READONLY_SCOPE]
        )
        self._request_cls = Request
        self._http = httpx.Client(timeout=30.0)

    def _headers(self) -> dict[str, str]:
        if not self._creds.valid:
            self._creds.refresh(self._request_cls())
        return {"Authorization": f"Bearer {self._creds.token}"}

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,size,md5Checksum)",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            resp = self._http.get(
                f"{_DRIVE_API_BASE}/files",
                params=params,
                headers=self._headers(),
            )
            resp.raise_for_status()
            body = resp.json()
            items.extend(body.get("files", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return items

    def download_file(self, file_id: str, dest: Path) -> None:
        resp = self._http.get(
            f"{_DRIVE_API_BASE}/files/{file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers=self._headers(),
        )
        resp.raise_for_status()
        _atomic_write_bytes(dest, resp.content)

    def close(self) -> None:
        self._http.close()


# ============================================================
# gdrive CLI バックエンド (開発・手動同期向け)
# ============================================================

class _GdriveCliBackend:
    """`gdrive readonly` CLI をリトライ付きで呼び出すバックエンド。"""

    def __init__(self, max_retries: int = 4, retry_base_sec: float = 5.0) -> None:
        self._max_retries = max_retries
        self._retry_base_sec = retry_base_sec

    def _run(self, args: list[str]) -> str:
        last_err = ""
        for attempt in range(self._max_retries + 1):
            proc = subprocess.run(
                ["gdrive", *args],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout
            last_err = (proc.stderr or proc.stdout or "").strip()
            if "RATE_LIMIT_EXCEEDED" in last_err or "rateLimitExceeded" in last_err:
                if attempt < self._max_retries:
                    wait = self._retry_base_sec * (2 ** attempt)
                    logger.warning(
                        "Drive API rate limit hit (attempt %d/%d), retrying in %.1fs",
                        attempt + 1,
                        self._max_retries,
                        wait,
                    )
                    time.sleep(wait)
                    continue
            raise RuntimeError(f"gdrive {' '.join(args)} failed: {last_err[:240]}")
        raise RuntimeError(f"gdrive failed after retries: {last_err[:240]}")

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        out = self._run(["readonly", "ls", folder_id, "--max", "500", "--json"])
        return json.loads(out) if out.strip() else []

    def download_file(self, file_id: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(dest.parent))
        os.close(fd)
        try:
            self._run(["readonly", "download", file_id, "--out", tmp_name])
            os.replace(tmp_name, dest)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def close(self) -> None:
        return None


# ============================================================
# 公開同期関数
# ============================================================

def _resolve_auth_mode(mode: str | None) -> str:
    if mode:
        return mode
    env_mode = os.environ.get("SF6_DRIVE_AUTH_MODE", "").strip().lower()
    if env_mode:
        return env_mode
    if os.environ.get("SF6_DRIVE_SERVICE_ACCOUNT_JSON") or os.environ.get(
        "GOOGLE_APPLICATION_CREDENTIALS"
    ):
        return "service_account"
    if shutil.which("gdrive"):
        return "gdrive_cli"
    return "local"


def _resolve_folder_path(
    backend: Any, root_folder_id: str, parts: tuple[str, ...]
) -> str | None:
    cur_id = root_folder_id
    for segment in parts:
        children = backend.list_children(cur_id)
        match = next(
            (
                c
                for c in children
                if c.get("name") == segment
                and c.get("mimeType") == "application/vnd.google-apps.folder"
            ),
            None,
        )
        if not match:
            return None
        cur_id = match["id"]
    return cur_id


def sync_from_drive(
    cache_dir: Path | str | None = None,
    *,
    folder_id: str | None = None,
    auth_mode: str | None = None,
    subpaths: tuple[tuple[str, ...], ...] = SYNC_SUBPATHS,
    prune_deleted: bool = False,
) -> SyncResult:
    """Google Drive の対象サブフォルダをローカルキャッシュへ差分同期する。"""
    target_dir = Path(cache_dir or DEFAULT_CACHE_DIR).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    mode = _resolve_auth_mode(auth_mode)
    result = SyncResult(
        cache_dir=target_dir,
        mode=mode,
        synced_at=dt.datetime.now(dt.timezone.utc).isoformat(),
    )
    if mode == "local":
        logger.info("Drive sync mode=local; using existing cache at %s", target_dir)
        return result

    root_id = folder_id or DEFAULT_DRIVE_FOLDER_ID
    if mode == "service_account":
        key_path = os.environ.get("SF6_DRIVE_SERVICE_ACCOUNT_JSON") or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        if not key_path:
            result.errors.append(
                "SF6_DRIVE_SERVICE_ACCOUNT_JSON / GOOGLE_APPLICATION_CREDENTIALS が未設定です"
            )
            return result
        backend: Any = _ServiceAccountDriveBackend(key_path)
    elif mode == "gdrive_cli":
        backend = _GdriveCliBackend()
    else:
        result.errors.append(f"未知の SF6_DRIVE_AUTH_MODE: {mode}")
        return result

    prev_state = _load_sync_state(target_dir)
    next_state = dict(prev_state)
    try:
        for parts in subpaths:
            rel_prefix = "/".join(parts)
            try:
                sub_id = _resolve_folder_path(backend, root_id, parts)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{rel_prefix}: フォルダ解決失敗 ({exc})")
                continue
            if not sub_id:
                logger.info("Drive subfolder %s not found (skipped)", rel_prefix)
                continue

            try:
                items = backend.list_children(sub_id)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{rel_prefix}: 一覧取得失敗 ({exc})")
                continue

            local_sub = target_dir.joinpath(*parts)
            local_sub.mkdir(parents=True, exist_ok=True)
            remote_names: set[str] = set()
            for item in items:
                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    continue
                name = item["name"]
                remote_names.add(name)
                rel_key = f"{rel_prefix}/{name}"
                dest = local_sub / name
                if _file_unchanged(dest, prev_state.get(rel_key), item):
                    result.skipped += 1
                    continue
                try:
                    backend.download_file(item["id"], dest)
                    next_state[rel_key] = {
                        "id": item["id"],
                        "modifiedTime": item.get("modifiedTime"),
                        "size": item.get("size"),
                        "md5Checksum": item.get("md5Checksum"),
                    }
                    result.downloaded += 1
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{rel_key}: ダウンロード失敗 ({exc})")

            if prune_deleted and not result.errors:
                for existing in local_sub.iterdir():
                    if existing.is_file() and existing.name not in remote_names:
                        existing.unlink()
                        next_state.pop(f"{rel_prefix}/{existing.name}", None)
                        result.deleted += 1

        _save_sync_state(target_dir, next_state)
    finally:
        backend.close()

    return result
