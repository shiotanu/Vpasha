"""永続データ保存先の解決・移行テスト。ダミーデータのみ使用。

実行: python -m unittest discover -s tests -v
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.paths import (MigrationError, migrate_data_dir, os_default_data_dir,
                       resolve_cache_dir, resolve_data_dir)


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "app"
        self.base.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()

    def resolve(self, **kw):
        kw.setdefault("env", {})
        kw.setdefault("base_dir", self.base)
        kw.setdefault("platform", "linux")
        kw.setdefault("home", self.home)
        return resolve_data_dir(**kw)

    def test_os_default_when_nothing_exists(self):
        r = self.resolve()
        self.assertEqual(r.source, "os-default")
        self.assertEqual(r.path, self.home / ".local" / "share" / "vpasha")

    def test_explicit_beats_env_and_portable(self):
        (self.base / "portable").touch()
        r = self.resolve(explicit=self.root / "chosen",
                         env={"VPASHA_DATA_DIR": str(self.root / "env")})
        self.assertEqual((r.path, r.source), (self.root / "chosen", "explicit"))

    def test_env_beats_portable(self):
        (self.base / "portable").touch()
        r = self.resolve(env={"VPASHA_DATA_DIR": str(self.root / "env")})
        self.assertEqual((r.path, r.source), (self.root / "env", "env"))

    def test_portable_marker_uses_data_next_to_app(self):
        (self.base / "portable").touch()
        r = self.resolve()
        self.assertEqual((r.path, r.source), (self.base / "data", "portable"))

    def test_existing_data_dir_is_portable(self):
        (self.base / "data").mkdir()
        r = self.resolve()
        self.assertEqual((r.path, r.source), (self.base / "data", "portable"))

    def test_existing_db_stays_in_legacy_place(self):
        # 既存データは勝手にOS標準へ移さず従来場所を使い続ける
        data = self.base / "data"
        data.mkdir()
        (data / "library.db").write_bytes(b"dummy")
        r = self.resolve()
        self.assertEqual((r.path, r.source), (data, "legacy"))

    def test_os_defaults_per_platform(self):
        win = os_default_data_dir(
            platform="win32",
            env={"LOCALAPPDATA": str(self.root / "Local")}, home=self.home)
        self.assertEqual(win, self.root / "Local" / "Vpasha")
        win_no_env = os_default_data_dir(platform="win32", env={},
                                         home=self.home)
        self.assertEqual(win_no_env,
                         self.home / "AppData" / "Local" / "Vpasha")
        mac = os_default_data_dir(platform="darwin", env={}, home=self.home)
        self.assertEqual(
            mac, self.home / "Library" / "Application Support" / "Vpasha")
        xdg = os_default_data_dir(
            platform="linux",
            env={"XDG_DATA_HOME": str(self.root / "xdg")}, home=self.home)
        self.assertEqual(xdg, self.root / "xdg" / "vpasha")
        # 相対パスの XDG_DATA_HOME は無効として既定値を使う
        rel = os_default_data_dir(platform="linux",
                                  env={"XDG_DATA_HOME": "relative"},
                                  home=self.home)
        self.assertEqual(rel, self.home / ".local" / "share" / "vpasha")

    def test_cache_dir_separable(self):
        data = self.root / "data"
        self.assertEqual(resolve_cache_dir(data, env={}),
                         data / "thumbnails")
        self.assertEqual(
            resolve_cache_dir(data, env={"VPASHA_CACHE_DIR": str(self.root / "c")}),
            self.root / "c")


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = self.root / "old" / "data"
        (self.src / "photos" / "2027-01").mkdir(parents=True)
        (self.src / "thumbnails").mkdir()
        (self.src / "thumbnails" / "1.jpg").write_bytes(b"thumb")
        (self.src / "photos" / "2027-01" / "a.png").write_bytes(b"photo-a")
        (self.src / "photos" / "b.png").write_bytes(b"photo-b")
        conn = sqlite3.connect(self.src / "library.db")
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY,"
                     " value TEXT NOT NULL)")
        conn.execute("INSERT INTO settings VALUES ('dest_dir', ?)",
                     (str(self.src / "photos"),))
        conn.commit()
        conn.close()
        self.dst = self.root / "new" / "Vpasha"

    def test_requires_confirmation(self):
        with self.assertRaises(MigrationError):
            migrate_data_dir(self.src, self.dst)
        self.assertFalse(self.dst.exists())

    def test_migration_copies_verifies_and_keeps_source(self):
        result = migrate_data_dir(self.src, self.dst, confirmed=True)
        self.assertEqual(result.copied, 3)  # DB + 写真2件（キャッシュ除外）
        self.assertTrue(result.dest_dir_updated)
        self.assertEqual(
            (self.dst / "photos" / "2027-01" / "a.png").read_bytes(),
            b"photo-a")
        self.assertFalse((self.dst / "thumbnails").exists())
        # 元データは消えていない（可逆）
        self.assertTrue((self.src / "library.db").is_file())
        self.assertTrue((self.src / "photos" / "b.png").is_file())
        # 移行先DBの dest_dir だけ追随し、元DBは変更されていない
        for db, expected in ((self.dst, str(self.dst / "photos")),
                             (self.src, str(self.src / "photos"))):
            conn = sqlite3.connect(db / "library.db")
            value = conn.execute(
                "SELECT value FROM settings WHERE key='dest_dir'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(value, expected)

    def test_rerun_is_idempotent(self):
        migrate_data_dir(self.src, self.dst, confirmed=True)
        again = migrate_data_dir(self.src, self.dst, confirmed=True)
        # dest_dir 書き換え済みのDBも含め、全て照合のみで済む
        self.assertEqual((again.copied, again.skipped), (0, 3))

    def test_conflict_never_overwrites(self):
        (self.dst / "photos").mkdir(parents=True)
        (self.dst / "photos" / "b.png").write_bytes(b"different")
        with self.assertRaises(MigrationError):
            migrate_data_dir(self.src, self.dst, confirmed=True)
        self.assertEqual((self.dst / "photos" / "b.png").read_bytes(),
                         b"different")

    def test_same_or_nested_destination_rejected(self):
        with self.assertRaises(MigrationError):
            migrate_data_dir(self.src, self.src, confirmed=True)
        with self.assertRaises(MigrationError):
            migrate_data_dir(self.src, self.src / "inner", confirmed=True)


if __name__ == "__main__":
    unittest.main()
