"""Phase 1 自動テスト。ダミーデータとモックのみ使用（実写真・実アカウント不使用）。

実行: python -m unittest discover -s tests -v
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from app.db import PhotoDB
from app.detect import candidate_dirs, detect
from app.service import PhotoService, parse_taken_at
from app.storage import LocalStorage, MockStorage, StorageError
from app.watcher import FolderWatcher
from make_dummy import make_dummy_photos, png_bytes


class Phase1Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.src = root / "src"
        self.photos = make_dummy_photos(self.src, 6)
        self.db = PhotoDB(root / "library.db")
        # Windows では一時フォルダの削除前に DB を閉じる（登録の逆順に実行）。
        self.addCleanup(self.db.conn.close)
        self.service = PhotoService(self.db, root / "thumbs")
        self.local = LocalStorage(root / "dest")

    # 正常取り込み・日時整理・元画像保持
    def test_import_and_original_kept(self):
        r = self.service.import_dir(self.src, self.local)
        self.assertEqual((r.imported, r.failed), (6, 0))
        self.assertTrue(all(p.is_file() for p in self.photos))  # 元画像保持
        months = {m["month"] for m in self.db.months()}
        self.assertEqual(months, {"2026-01", "2026-02", "2026-03"})
        keys = [c for c in self.db.copy_counts() if c["status"] == "done"]
        self.assertEqual(keys[0]["n"], 6)
        # 年/月 フォルダに整理されている
        self.assertTrue(any((Path(self.tmp.name) / "dest").rglob("2026/01/*.png")))

    def test_taken_at_from_vrchat_name(self):
        p = self.photos[0]
        self.assertEqual(parse_taken_at(p), "2026-01-15T12:00:00")

    # 重複
    def test_duplicate_not_saved_twice(self):
        self.service.import_dir(self.src, self.local)
        r = self.service.import_dir(self.src, self.local)
        self.assertEqual((r.imported, r.duplicates), (0, 6))
        self.assertEqual(self.db.count_photos(), 6)

    # 容量不足 / 無料枠上限
    def test_quota_blocks_and_keeps_original(self):
        small = MockStorage(capacity_bytes=10)  # どの写真も入らない
        r = self.service.import_dir(self.src, small)
        self.assertEqual(r.imported, 0)
        self.assertEqual(r.failed, 6)
        self.assertTrue(all(p.is_file() for p in self.photos))

    def test_unknown_capacity_free_only_stops(self):
        unknown = MockStorage(capacity_bytes=None)
        outcome = self.service.import_file(self.photos[0], unknown, free_only=True)
        self.assertEqual(outcome, "failed")
        outcome = self.service.import_file(self.photos[0], unknown, free_only=False)
        self.assertEqual(outcome, "imported")

    # 通信切断・認証エラー相当
    def test_offline_and_auth_failures_recorded(self):
        for mode in ("offline", "auth"):
            mock = MockStorage(capacity_bytes=10**9, fail_mode=mode)
            r = self.service.import_dir(self.src, mock)
            self.assertEqual(r.failed, 6, mode)
            self.assertEqual(len(self.db.failed_copies("mock")), 6)

    # 中断と再開
    def test_interrupt_then_retry(self):
        mock = MockStorage(capacity_bytes=10**9, fail_mode="interrupt")
        r = self.service.import_file(self.photos[0], mock)
        self.assertEqual(r, "failed")
        mock.fail_mode = None
        r2 = self.service.retry_failed(mock)
        self.assertEqual(r2.imported, 1)
        self.assertEqual(self.db.failed_copies("mock"), [])

    # 破損・ハッシュ不一致
    def test_corrupt_copy_rejected(self):
        mock = MockStorage(capacity_bytes=10**9, fail_mode="corrupt")
        outcome = self.service.import_file(self.photos[0], mock)
        self.assertEqual(outcome, "failed")
        self.assertEqual(mock.objects, {})  # 壊れたコピーは片付け済み
        self.assertTrue(self.photos[0].is_file())

    # 保存先変更・移行（成功と失敗）
    def test_migrate_between_storages(self):
        self.service.import_dir(self.src, self.local)
        mock = MockStorage(capacity_bytes=10**9)
        pid = self.db.list_photos()[0]["id"]
        self.assertEqual(
            self.service.copy_to_storage(pid, self.local, mock), "imported")
        self.assertEqual(len(mock.objects), 1)
        # 移行失敗しても移行元は残る
        bad = MockStorage(storage_id="bad", capacity_bytes=10**9, fail_mode="offline")
        self.assertEqual(
            self.service.copy_to_storage(pid, self.local, bad), "failed")
        self.assertTrue(self.local.exists(
            self.db.get_copy(pid, "local")["key"]))

    # 上書き防止・削除は明示確認必須
    def test_no_overwrite_and_delete_needs_confirm(self):
        self.service.import_file(self.photos[0], self.local)
        key = self.db.get_copy(1, "local")["key"]
        other = Path(self.tmp.name) / "other.png"
        other.write_bytes(png_bytes(10, 10, (1, 2, 3)))
        with self.assertRaises(StorageError):
            self.local.put_file(other, key)
        with self.assertRaises(StorageError):
            self.local.delete(key)  # confirmed なし
        self.assertTrue(self.local.exists(key))

    # サムネイル・キャッシュ
    def test_thumbnail_and_cache_clear(self):
        self.service.import_dir(self.src, self.local)
        pid = self.db.list_photos()[0]["id"]
        thumb = self.service.thumbnail_path(pid, self.local)
        self.assertIsNotNone(thumb)
        self.assertTrue(Path(thumb).is_file())
        with self.assertRaises(StorageError):
            self.service.clear_cache()  # 確認なしは不可
        if importlib.util.find_spec("PIL") is None:
            self.assertEqual(thumb, Path(self.db.get_photo(pid)["source_path"]))
            self.assertEqual(self.service.cache_status()["files"], 0)
            # 原寸表示でもキャッシュ削除の動作を検証する。
            (self.service.thumb_dir / "dummy.jpg").write_bytes(b"cache")
        else:
            self.assertEqual(thumb.parent, self.service.thumb_dir)
        self.assertEqual(self.service.clear_cache(confirmed=True), 1)
        self.assertEqual(self.service.cache_status()["files"], 0)
        self.assertTrue(all(p.is_file() for p in self.photos))

    # 自動検出ロジック
    def test_detect_candidates(self):
        home = Path(self.tmp.name)
        (home / "Pictures" / "VRChat").mkdir(parents=True)
        make_dummy_photos(home / "Pictures" / "VRChat", 2)
        result = detect(home=home, environ={}, system="Linux")
        self.assertTrue(result[0]["exists"])
        self.assertEqual(result[0]["photo_count"], 2)
        win = candidate_dirs(home=home, environ={"USERPROFILE": "C:\\Users\\dummy"},
                             system="Windows")
        self.assertTrue(any("Pictures" in str(p) and "VRChat" in str(p) for p in win))

    # 新規写真の自動検知（監視）
    def test_watcher_detects_new_file(self):
        folder = Path(self.tmp.name) / "watch"
        folder.mkdir()
        found = []
        watcher = FolderWatcher(folder, found.append, interval=0.1)
        self.assertEqual(watcher.poll_once(), [])  # 初回は既存を記録のみ
        new = folder / "VRChat_2026-04-01_10-00-00.000_640x360.png"
        new.write_bytes(png_bytes(64, 36, (9, 9, 9)))
        watcher.poll_once()          # サイズ安定待ち
        ready = watcher.poll_once()  # 安定したら通知
        self.assertEqual(ready, [new])
        self.assertEqual(found, [new])

    # 容量表示
    def test_capacity_reported(self):
        cap = self.local.capacity()
        self.assertIsNotNone(cap.total_bytes)
        self.assertIsNotNone(cap.free_bytes)


if __name__ == "__main__":
    unittest.main()
