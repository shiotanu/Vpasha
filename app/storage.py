"""共通ストレージインターフェースと Phase 1 実装（ローカル / モック）。

写真管理（app.service / app.db）はこのインターフェースだけに依存する。
クラウド連携（OneDrive 等）は Phase 3 で同じインターフェースの実装として追加する。

安全性の約束:
- put は上書きしない。既存キーに別内容があれば StorageConflict を送出する。
- delete は confirmed=True が明示された場合のみ実行する。
- 認証情報はここでは扱わない（将来実装でも平文保存しない。HANDOFF.md 参照）。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


class StorageError(Exception):
    """保存先側の失敗（通信切断・容量不足など）。元画像は保持される。"""


class StorageAuthError(StorageError):
    """認証エラー相当。"""


class StorageQuotaError(StorageError):
    """容量不足 / 無料枠上限。"""


class StorageConflict(StorageError):
    """既存キーと内容が異なる（上書き防止）。"""


@dataclass
class StoredObject:
    key: str
    size: int
    sha256: str


@dataclass
class Capacity:
    total_bytes: int | None      # 不明な場合は None（推測で安全と判断しない）
    used_bytes: int | None
    free_bytes: int | None
    quota_bytes: int | None = None   # 無料枠など、利用者が設定した上限

    @property
    def effective_free(self) -> int | None:
        vals = [v for v in (self.free_bytes,) if v is not None]
        if self.quota_bytes is not None and self.used_bytes is not None:
            vals.append(max(0, self.quota_bytes - self.used_bytes))
        return min(vals) if vals else None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class StorageBackend(ABC):
    """すべての保存先が実装する共通インターフェース。"""

    storage_id: str = "abstract"
    display_name: str = "抽象ストレージ"

    @abstractmethod
    def put_file(self, src: Path, key: str) -> StoredObject:
        """src を key へコピーする。上書き禁止。保存後のサイズとハッシュを返す。"""

    @abstractmethod
    def exists(self, key: str) -> bool: ...

    @abstractmethod
    def stat(self, key: str) -> StoredObject | None: ...

    @abstractmethod
    def read_bytes(self, key: str) -> bytes: ...

    @abstractmethod
    def capacity(self) -> Capacity: ...

    @abstractmethod
    def delete(self, key: str, *, confirmed: bool = False) -> None:
        """confirmed=True の明示確認がある場合のみ削除する。"""

    def check_can_store(self, size: int, *, free_only: bool = True) -> None:
        """容量・無料枠チェック。不足なら StorageQuotaError。

        容量が不明（None）で free_only の場合は「安全と推測しない」ため停止する。
        ローカル保存先は実容量が分かるので通常ここで止まらない。
        """
        cap = self.capacity()
        free = cap.effective_free
        if free is None:
            if free_only:
                raise StorageQuotaError(
                    "保存先の残容量が不明なため、無料枠限定モードでは保存を停止しました")
            return
        if size > free:
            raise StorageQuotaError(
                f"保存先の残容量不足（必要 {size} bytes / 残り {free} bytes）")


class LocalStorage(StorageBackend):
    """任意フォルダへの保存。内蔵・外付けドライブ、NAS の共有フォルダ等。"""

    def __init__(self, root: Path, storage_id: str = "local",
                 display_name: str = "ローカルフォルダ",
                 quota_bytes: int | None = None):
        self.root = Path(root)
        self.storage_id = storage_id
        self.display_name = display_name
        self.quota_bytes = quota_bytes

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise StorageError(f"不正なキーです: {key}")
        return p

    def put_file(self, src: Path, key: str) -> StoredObject:
        dest = self._path(key)
        src_hash = sha256_file(src)
        if dest.exists():
            if sha256_file(dest) == src_hash:
                return StoredObject(key, dest.stat().st_size, src_hash)
            raise StorageConflict(f"既存ファイルと内容が異なります（上書きしません）: {key}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        # 一時ファイルへ書いてから rename（中断時に壊れた完成品を残さない）
        fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            # os.replace は競合相手の完成品を上書きし得るため使わない。
            # ハードリンクで「無ければ作る」を原子的に行う（同一フォルダ内）。
            try:
                os.link(tmp, dest)
            except FileExistsError:
                if sha256_file(dest) == src_hash:
                    return StoredObject(key, dest.stat().st_size, src_hash)
                raise StorageConflict(
                    f"既存ファイルと内容が異なります（上書きしません）: {key}")
            Path(tmp).unlink(missing_ok=True)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return StoredObject(key, dest.stat().st_size, sha256_file(dest))

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def stat(self, key: str) -> StoredObject | None:
        p = self._path(key)
        if not p.is_file():
            return None
        return StoredObject(key, p.stat().st_size, sha256_file(p))

    def read_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def capacity(self) -> Capacity:
        self.root.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.root)
        used_by_library = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
        # quota が設定されている場合は「このライブラリの使用量」を used とみなす
        used = used_by_library if self.quota_bytes is not None else usage.used
        return Capacity(total_bytes=usage.total, used_bytes=used,
                        free_bytes=usage.free, quota_bytes=self.quota_bytes)

    def delete(self, key: str, *, confirmed: bool = False) -> None:
        if not confirmed:
            raise StorageError("削除には明示的な確認が必要です")
        self._path(key).unlink(missing_ok=True)


class MockStorage(StorageBackend):
    """テスト・検証用モック。失敗モードを注入できる。実サービスには接続しない。

    fail_mode: None / "offline"（通信切断）/ "auth"（認証エラー）/
               "corrupt"（保存内容が壊れる）/ "interrupt"（途中失敗、次回成功）
    """

    def __init__(self, storage_id: str = "mock", capacity_bytes: int | None = None,
                 fail_mode: str | None = None):
        self.storage_id = storage_id
        self.display_name = "モックストレージ（検証用）"
        self.capacity_bytes = capacity_bytes
        self.fail_mode = fail_mode
        self.objects: dict[str, bytes] = {}
        self._interrupted_once = False

    def _guard(self) -> None:
        if self.fail_mode == "offline":
            raise StorageError("通信が切断されました（モック）")
        if self.fail_mode == "auth":
            raise StorageAuthError("認証に失敗しました（モック）")
        if self.fail_mode == "interrupt" and not self._interrupted_once:
            self._interrupted_once = True
            raise StorageError("保存処理が中断されました（モック）")

    def put_file(self, src: Path, key: str) -> StoredObject:
        self._guard()
        data = Path(src).read_bytes()
        if key in self.objects:
            if sha256_bytes(self.objects[key]) == sha256_bytes(data):
                return StoredObject(key, len(data), sha256_bytes(data))
            raise StorageConflict(f"既存オブジェクトと内容が異なります: {key}")
        if self.fail_mode == "corrupt" and data:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        self.objects[key] = data
        return StoredObject(key, len(data), sha256_bytes(data))

    def exists(self, key: str) -> bool:
        return key in self.objects

    def stat(self, key: str) -> StoredObject | None:
        if key not in self.objects:
            return None
        data = self.objects[key]
        return StoredObject(key, len(data), sha256_bytes(data))

    def read_bytes(self, key: str) -> bytes:
        self._guard()
        return self.objects[key]

    def capacity(self) -> Capacity:
        used = sum(len(v) for v in self.objects.values())
        if self.capacity_bytes is None:
            return Capacity(total_bytes=None, used_bytes=used, free_bytes=None)
        return Capacity(total_bytes=self.capacity_bytes, used_bytes=used,
                        free_bytes=max(0, self.capacity_bytes - used),
                        quota_bytes=self.capacity_bytes)

    def delete(self, key: str, *, confirmed: bool = False) -> None:
        if not confirmed:
            raise StorageError("削除には明示的な確認が必要です")
        self.objects.pop(key, None)
