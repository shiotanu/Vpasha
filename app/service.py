"""取り込み・移行・サムネイルなど、写真管理の中核ロジック。

約束（要件 10. データの安全性）:
- 元画像は削除しない（コピーのみ）。
- コピー後にサイズと SHA-256 を照合し、一致した場合のみ「保存済み」とする。
- 失敗したコピーは failed として記録し、再試行（再開）できる。
- 同じ内容（ハッシュ一致）は重複保存しない。
"""
from __future__ import annotations

import re
import struct
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .db import PhotoDB
from .storage import StorageBackend, StorageError, sha256_file

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
# 例: VRChat_2026-01-01_12-34-56.789_1920x1080.png
VRCHAT_NAME = re.compile(
    r"VRChat_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})", re.IGNORECASE)


def parse_taken_at(path: Path) -> str:
    m = VRCHAT_NAME.search(path.name)
    if m:
        y, mo, d, h, mi, s = (int(x) for x in m.groups())
        try:
            return datetime(y, mo, d, h, mi, s).isoformat(timespec="seconds")
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")


def image_size(path: Path) -> tuple[int | None, int | None]:
    """Pillow があれば使い、無ければ PNG ヘッダだけ読む（依存を必須にしない）。"""
    try:
        from PIL import Image  # type: ignore
        with Image.open(path) as im:
            return im.size
    except Exception:
        pass
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            return w, h
    except OSError:
        pass
    return None, None


@dataclass
class ImportResult:
    imported: int = 0
    duplicates: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"imported": self.imported, "duplicates": self.duplicates,
                "failed": self.failed, "errors": self.errors}


class PhotoService:
    def __init__(self, db: PhotoDB, thumb_dir: Path):
        self.db = db
        self._import_lock = threading.Lock()
        self.thumb_dir = Path(thumb_dir)
        self.thumb_dir.mkdir(parents=True, exist_ok=True)

    # -- 取り込み --------------------------------------------------------
    def import_file(self, src: Path, storage: StorageBackend,
                    *, free_only: bool = True,
                    display_name: str | None = None) -> str:
        """1枚取り込む。戻り値: imported / duplicate / failed

        同時取り込み（監視+手動など）で競合しないよう直列化する。
        """
        with self._import_lock:
            return self._import_file_locked(src, storage, free_only=free_only,
                                            display_name=display_name)

    def _import_file_locked(self, src: Path, storage: StorageBackend,
                            *, free_only: bool = True,
                            display_name: str | None = None) -> str:
        src = Path(src)
        digest = sha256_file(src)
        size = src.stat().st_size
        photo = self.db.get_photo_by_hash(digest)
        if photo is None:
            w, h = image_size(src)
            pid = self.db.add_photo(
                sha256=digest, filename=src.name, taken_at=parse_taken_at(src),
                size=size, width=w, height=h, source_path=src)
        else:
            pid = photo["id"]
            existing = self.db.get_copy(pid, storage.storage_id)
            if existing and existing["status"] == "done":
                stored = storage.stat(existing["key"])
                if stored is not None and stored.sha256 == digest \
                        and stored.size == size:
                    return "duplicate"
                if stored is not None:
                    # 保存済みコピーが壊れている。上書きせず、失敗として記録する
                    # （元画像は保持され、利用者が対処を選べる）。
                    self.db.set_copy(pid, storage.storage_id, existing["key"],
                                     "failed",
                                     "保存済みコピーの整合性不一致（上書きしていません）")
                    self.db.log("copy_corrupt", f"{src.name}: {existing['key']}")
                    return "failed"
                # コピーが消えている場合は下で再コピーする（再起動時の整合性回復）

        taken = self.db.get_photo(pid)["taken_at"]
        key = f"{taken[:4]}/{taken[5:7]}/{digest[:12]}_{display_name or src.name}"
        try:
            storage.check_can_store(size, free_only=free_only)
            stored = storage.put_file(src, key)
            if stored.size != size or stored.sha256 != digest:
                # 壊れたコピーは自分の作ったものなので片付けてよい（元画像は無事）
                try:
                    storage.delete(key, confirmed=True)
                except StorageError:
                    pass
                raise StorageError(
                    f"整合性不一致（サイズ {stored.size}/{size}, ハッシュ不一致）")
        except StorageError as e:
            self.db.set_copy(pid, storage.storage_id, key, "failed", str(e))
            self.db.log("import_failed", f"{src.name}: {e}")
            return "failed"
        self.db.set_copy(pid, storage.storage_id, key, "done")
        self.db.log("imported", f"{src.name} -> {storage.storage_id}:{key}")
        return "imported"

    def import_dir(self, source_dir: Path, storage: StorageBackend,
                   *, free_only: bool = True) -> ImportResult:
        result = ImportResult()
        source_dir = Path(source_dir)
        if not source_dir.is_dir():
            result.failed += 1
            result.errors.append(f"取り込み元フォルダがありません: {source_dir}")
            return result
        for path in sorted(source_dir.rglob("*")):
            if not (path.is_file() and path.suffix.lower() in IMAGE_EXTS):
                continue
            outcome = self.import_file(path, storage, free_only=free_only)
            if outcome == "imported":
                result.imported += 1
            elif outcome == "duplicate":
                result.duplicates += 1
            else:
                result.failed += 1
                result.errors.append(f"取り込み失敗: {path.name}")
        return result

    def retry_failed(self, storage: StorageBackend,
                     *, free_only: bool = True) -> ImportResult:
        """中断・失敗した保存の再開。元画像が残っているものだけ再試行する。"""
        result = ImportResult()
        # 再起動時の整合性: done 記録なのに実体が無いものは failed に戻して再試行対象へ。
        # 実体があるが壊れているものは上書きせず、エラーとして報告だけする。
        for row in self.db.done_copies(storage.storage_id):
            stored = storage.stat(row["copy_key"])
            if stored is None:
                self.db.set_copy(row["id"], storage.storage_id, row["copy_key"],
                                 "failed", "保存済みコピーが見つかりません")
            elif stored.sha256 != row["sha256"] or stored.size != row["size"]:
                result.failed += 1
                result.errors.append(
                    f"保存済みコピーの整合性不一致（上書きしていません）: {row['filename']}")
        targets = self.db.failed_copies(storage.storage_id)
        # 登録直後の中断などでコピー記録自体が無い写真も再開対象にする
        seen_ids = {r["id"] for r in targets}
        for row in self.db.photos_without_copy(storage.storage_id):
            if row["id"] not in seen_ids:
                targets.append(row)
        for row in targets:
            src = Path(row["source_path"])
            if not src.is_file():
                result.failed += 1
                result.errors.append(f"元画像が見つかりません: {row['filename']}")
                continue
            outcome = self.import_file(src, storage, free_only=free_only)
            if outcome == "imported":
                result.imported += 1
            elif outcome == "duplicate":
                result.duplicates += 1
            else:
                result.failed += 1
                result.errors.append(f"再試行失敗: {row['filename']}")
        return result

    def copy_to_storage(self, photo_id: int, src_storage: StorageBackend,
                        dst_storage: StorageBackend,
                        *, free_only: bool = True) -> str:
        """保存先間の安全な移行（コピー）。失敗しても元の保存先はそのまま残る。"""
        photo = self.db.get_photo(photo_id)
        if photo is None:
            return "failed"
        src_copy = self.db.get_copy(photo_id, src_storage.storage_id)
        if not src_copy or src_copy["status"] != "done":
            return "failed"
        data = None
        try:
            data = src_storage.read_bytes(src_copy["key"])
        except StorageError as e:
            self.db.set_copy(photo_id, dst_storage.storage_id, src_copy["key"],
                             "failed", f"移行元読み取り失敗: {e}")
            return "failed"
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(photo["filename"]).suffix) as tf:
            tf.write(data)
            tmp = Path(tf.name)
        try:
            # import_file はハッシュで同一写真と判定し、移行先へコピー+照合する
            return self.import_file(tmp, dst_storage, free_only=free_only,
                                    display_name=photo["filename"])
        finally:
            tmp.unlink(missing_ok=True)

    # -- サムネイル --------------------------------------------------------
    def thumbnail_path(self, photo_id: int, storage: StorageBackend | None) -> Path | None:
        photo = self.db.get_photo(photo_id)
        if photo is None:
            return None
        thumb = self.thumb_dir / f"{photo['sha256'][:16]}.jpg"
        if thumb.is_file():
            return thumb
        src = Path(photo["source_path"])
        tmp_src = None
        if not src.is_file():
            # 元画像が無くても保存済みコピーから作れる
            copy = self.db.get_copy(photo_id, storage.storage_id) if storage else None
            if not copy or copy["status"] != "done":
                return None
            try:
                data = storage.read_bytes(copy["key"])
            except StorageError:
                return None
            with tempfile.NamedTemporaryFile(delete=False, suffix=".img") as tf:
                tf.write(data)
                tmp_src = Path(tf.name)
            src = tmp_src
        try:
            try:
                from PIL import Image  # type: ignore
                with Image.open(src) as im:
                    im = im.convert("RGB")
                    im.thumbnail((480, 480))
                    im.save(thumb, "JPEG", quality=82)
                return thumb
            except Exception:
                # Pillow が無い環境では原寸をそのまま返す（KNOWN_ISSUES に明記）
                return src if tmp_src is None else None
        finally:
            if tmp_src is not None:
                tmp_src.unlink(missing_ok=True)

    def cache_status(self) -> dict:
        files = [p for p in self.thumb_dir.rglob("*") if p.is_file()]
        return {"files": len(files),
                "bytes": sum(p.stat().st_size for p in files)}

    def clear_cache(self, *, confirmed: bool = False) -> int:
        if not confirmed:
            raise StorageError("キャッシュ削除には明示的な確認が必要です")
        n = 0
        for p in self.thumb_dir.rglob("*"):
            if p.is_file():
                p.unlink()
                n += 1
        return n
