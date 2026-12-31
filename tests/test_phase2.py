"""Phase 2 と Phase 1 再検証のテスト。ダミーデータのみ使用。

実行: python -m unittest discover -s tests -v
"""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from app.db import PhotoDB
from app.server import App, make_handler
from app.service import PhotoService
from app.storage import LocalStorage, sha256_file
from app.watcher import FolderWatcher
from make_dummy import make_dummy_photos, png_bytes


class Phase2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        self.src = root / "src"
        self.photos = make_dummy_photos(self.src, 6)
        self.db = PhotoDB(root / "library.db")
        self.addCleanup(self.db.conn.close)
        self.service = PhotoService(self.db, root / "thumbs")
        self.local = LocalStorage(root / "dest")
        self.service.import_dir(self.src, self.local)
        self.ids = [p["id"] for p in self.db.list_photos()]

    # -- Phase 2: 仮想アルバム・タグ ------------------------------------
    def test_album_tag_do_not_copy_files(self):
        before = sorted(p.name for p in (self.root / "dest").rglob("*.png"))
        album = self.db.create_album("お気に入り集")
        tag = self.db.create_tag("星空")
        self.assertEqual(
            self.db.set_album_photos(album["id"], self.ids[:3], add=True), 3)
        self.assertEqual(
            self.db.set_tag_photos(tag["id"], self.ids[:2], add=True), 2)
        # 同じ写真を複数アルバムへ入れても実体は増えない
        album2 = self.db.create_album("イベント")
        self.db.set_album_photos(album2["id"], self.ids[:3], add=True)
        after = sorted(p.name for p in (self.root / "dest").rglob("*.png"))
        self.assertEqual(before, after)
        self.assertEqual(len(self.db.list_photos(album_id=album["id"])), 3)
        self.assertEqual(len(self.db.list_photos(tag_id=tag["id"])), 2)
        listed = {p["id"]: p for p in self.db.list_photos()}
        self.assertIn("星空", listed[self.ids[0]]["tags"])
        self.assertIn("お気に入り集", listed[self.ids[0]]["albums"])

    def test_classification_is_reversible_and_delete_keeps_photos(self):
        album = self.db.create_album("一時")
        self.db.set_album_photos(album["id"], self.ids[:2], add=True)
        self.assertEqual(
            self.db.set_album_photos(album["id"], self.ids[:1], add=False), 1)
        self.assertEqual(len(self.db.list_photos(album_id=album["id"])), 1)
        self.assertTrue(self.db.delete_album(album["id"]))
        self.assertEqual(self.db.count_photos(), 6)  # 写真は消えない
        self.assertTrue(all(p.is_file() for p in self.photos))

    def test_duplicate_name_and_rename(self):
        a = self.db.create_album("旅行")
        b = self.db.create_album("旅行")
        self.assertEqual(a["id"], b["id"])
        self.assertFalse(b["created"])
        self.db.create_album("日常")
        with self.assertRaises(ValueError):
            self.db.rename_album(a["id"], "日常")
        self.db.rename_album(a["id"], "旅")
        self.assertEqual(self.db.list_albums()[0]["name"], "旅")
        with self.assertRaises(ValueError):
            self.db.create_tag("   ")

    def test_favorite_memo_and_search(self):
        pid = self.ids[0]
        self.assertTrue(self.db.set_favorite(pid, True))
        self.assertTrue(self.db.set_memo(pid, "星空がきれいだった日"))
        self.assertEqual([p["id"] for p in
                          self.db.list_photos(favorite_only=True)], [pid])
        self.assertEqual([p["id"] for p in
                          self.db.list_photos(query="星空")], [pid])
        tag = self.db.create_tag("ワールドA")
        self.db.set_tag_photos(tag["id"], [self.ids[1]], add=True)
        self.assertEqual([p["id"] for p in
                          self.db.list_photos(query="ワールド")], [self.ids[1]])
        # LIKE のワイルドカードは文字として扱う
        self.assertEqual(self.db.list_photos(query="%"), [])
        self.db.set_favorite(pid, False)
        self.assertEqual(self.db.list_photos(favorite_only=True), [])

    def test_existing_db_migration(self):
        # Phase 1 時点のDB（favorite/memo列・アルバム表なし）を開ける
        import sqlite3
        path = self.root / "old.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY, "
                     "sha256 TEXT NOT NULL UNIQUE, filename TEXT NOT NULL, "
                     "taken_at TEXT NOT NULL, size INTEGER NOT NULL, "
                     "width INTEGER, height INTEGER, source_path TEXT NOT NULL, "
                     "imported_at TEXT NOT NULL)")
        conn.commit()
        conn.close()
        db = PhotoDB(path)
        self.addCleanup(db.conn.close)
        self.assertEqual(db.list_albums(), [])
        self.assertEqual(db.list_photos(), [])

    # -- Phase 1 再検証 --------------------------------------------------
    def test_concurrent_import_same_file(self):
        src = self.root / "one"
        photo = make_dummy_photos(src, 1)[0]
        photo.write_bytes(png_bytes(33, 33, (5, 5, 5)))
        results, errors = [], []

        def imp():
            try:
                results.append(self.service.import_file(photo, self.local))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=imp) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(results.count("imported"), 1)
        self.assertEqual(results.count("duplicate"), 7)

    def test_corrupt_stored_copy_not_duplicate_not_overwritten(self):
        pid = self.ids[0]
        key = self.db.get_copy(pid, "local")["key"]
        dest = self.root / "dest" / key
        data = dest.read_bytes()
        dest.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
        src = next(p for p in self.photos
                   if sha256_file(p) == self.db.get_photo(pid)["sha256"])
        self.assertEqual(self.service.import_file(src, self.local), "failed")
        # 壊れたコピーは上書きされず、元画像も無事
        self.assertEqual(dest.read_bytes()[0], data[0] ^ 0xFF)
        self.assertTrue(src.is_file())

    def test_restart_recovery_missing_copy_and_no_copy_record(self):
        # done記録なのに実体が無い → 再試行で復旧
        pid = self.ids[0]
        key = self.db.get_copy(pid, "local")["key"]
        (self.root / "dest" / key).unlink()
        # 登録直後の中断相当: コピー記録自体が無い写真
        extra_dir = self.root / "extra"
        extra = make_dummy_photos(extra_dir, 1)[0]
        extra.write_bytes(png_bytes(21, 21, (7, 7, 7)))
        self.db.add_photo(sha256=sha256_file(extra), filename=extra.name,
                          taken_at="2026-01-15T12:00:00",
                          size=extra.stat().st_size, width=21, height=21,
                          source_path=extra)
        result = self.service.retry_failed(self.local)
        self.assertEqual(result.imported, 2)
        self.assertTrue((self.root / "dest" / key).is_file())

    def test_watcher_same_size_rewrite_not_stable(self):
        folder = self.root / "watch"
        folder.mkdir()
        found = []
        watcher = FolderWatcher(folder, found.append, interval=0.1)
        watcher.poll_once()
        f = folder / "VRChat_2026-04-01_10-00-00.000_64x36.png"
        f.write_bytes(png_bytes(64, 36, (9, 9, 9)))
        watcher.poll_once()  # 安定待ち
        f.write_bytes(png_bytes(64, 36, (8, 8, 8)))  # 同サイズで書き換え中
        import os
        st = f.stat()
        os.utime(f, (st.st_atime, st.st_mtime + 5))
        self.assertEqual(watcher.poll_once(), [])  # まだ完成扱いしない
        self.assertEqual(watcher.poll_once(), [f])
        self.assertEqual(found, [f])


class ApiSecurityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = App(Path(self.tmp.name) / "data")
        self.addCleanup(self.app.db.conn.close)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(self.app))
        self.addCleanup(self.server.server_close)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_cross_site_post_rejected(self):
        # 他サイトからのCSRF相当: Origin が外部
        status, _ = self.request(
            "POST", "/api/settings",
            body=json.dumps({"dest_dir": "/tmp/evil"}),
            headers={"Content-Type": "application/json",
                     "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        # DNSリバインディング相当: Host が外部ドメイン
        status, _ = self.request(
            "POST", "/api/settings",
            body=json.dumps({"dest_dir": "/tmp/evil"}),
            headers={"Content-Type": "application/json",
                     "Host": "evil.example"})
        self.assertEqual(status, 403)
        # フォーム送信相当: JSONでないPOST
        status, _ = self.request(
            "POST", "/api/cache/clear", body="confirmed=true",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)

    def test_album_api_and_no_source_path_leak(self):
        status, data = self.request(
            "POST", "/api/albums", body=json.dumps({"name": "テスト"}),
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        album_id = json.loads(data)["id"]
        status, data = self.request("GET", "/api/albums")
        self.assertEqual(json.loads(data)[0]["id"], album_id)
        status, data = self.request("GET", "/api/photos")
        self.assertNotIn(b"source_path", data)
        # パストラバーサル相当のIDは数値でないためエラーになる
        status, _ = self.request("GET", "/api/photo/..%2F..%2Fetc%2Fpasswd")
        self.assertIn(status, (400, 404, 500))
        self.assertNotIn(b"root:", _)


if __name__ == "__main__":
    unittest.main()
