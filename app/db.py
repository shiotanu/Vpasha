"""写真管理データベース（SQLite、標準ライブラリのみ）。

写真のメタ情報は保存場所に依存しない。実体の所在は copies テーブルで
「どの保存先の、どのキーに、どの状態で」あるかを管理する。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    taken_at TEXT NOT NULL,
    size INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    source_path TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS copies (
    photo_id INTEGER NOT NULL REFERENCES photos(id),
    storage_id TEXT NOT NULL,
    key TEXT NOT NULL,
    status TEXT NOT NULL,          -- done / failed
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (photo_id, storage_id)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_at DESC);
-- Phase 2: 仮想アルバム・タグ（実体コピーは増やさない。分類はリンクのみで可逆）
CREATE TABLE IF NOT EXISTS albums (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS album_photos (
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL,
    PRIMARY KEY (album_id, photo_id)
);
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photo_tags (
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL,
    PRIMARY KEY (tag_id, photo_id)
);
CREATE INDEX IF NOT EXISTS idx_album_photos_photo ON album_photos(photo_id);
CREATE INDEX IF NOT EXISTS idx_photo_tags_photo ON photo_tags(photo_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PhotoDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            # Phase 2 マイグレーション（既存DBにも後から列を足す）
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(photos)")}
            if "favorite" not in cols:
                self.conn.execute(
                    "ALTER TABLE photos ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")
            if "memo" not in cols:
                self.conn.execute(
                    "ALTER TABLE photos ADD COLUMN memo TEXT NOT NULL DEFAULT ''")
            self.conn.commit()

    # -- photos ---------------------------------------------------------
    def get_photo_by_hash(self, sha256: str):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM photos WHERE sha256=?", (sha256,)).fetchone()

    def add_photo(self, *, sha256, filename, taken_at, size, width, height,
                  source_path) -> int:
        with self._lock:
            try:
                cur = self.conn.execute(
                    "INSERT INTO photos(sha256,filename,taken_at,size,width,height,"
                    "source_path,imported_at) VALUES(?,?,?,?,?,?,?,?)",
                    (sha256, filename, taken_at, size, width, height,
                     str(source_path), now_iso()))
                self.conn.commit()
                return int(cur.lastrowid)
            except sqlite3.IntegrityError:
                # 同時取り込みで先に登録された場合は既存行を使う（競合で落とさない）
                self.conn.rollback()
                row = self.conn.execute(
                    "SELECT id FROM photos WHERE sha256=?", (sha256,)).fetchone()
                if row is None:
                    raise
                return int(row[0])

    def list_photos(self, *, month: str | None = None, query: str | None = None,
                    album_id: int | None = None, tag_id: int | None = None,
                    favorite_only: bool = False,
                    limit: int = 500, offset: int = 0) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        sql = ("SELECT p.*, c.storage_id, c.key AS copy_key, c.status AS copy_status, "
               "(SELECT GROUP_CONCAT(a.name, char(31)) FROM album_photos ap "
               " JOIN albums a ON a.id=ap.album_id WHERE ap.photo_id=p.id) AS album_names, "
               "(SELECT GROUP_CONCAT(t.name, char(31)) FROM photo_tags pt "
               " JOIN tags t ON t.id=pt.tag_id WHERE pt.photo_id=p.id) AS tag_names "
               "FROM photos p LEFT JOIN copies c ON c.photo_id=p.id AND c.status='done' ")
        where, args = [], []
        if month:
            where.append("substr(p.taken_at,1,7)=?")
            args.append(month)
        if query:
            esc = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(p.filename LIKE ? ESCAPE '\\' OR p.memo LIKE ? ESCAPE '\\' "
                         "OR EXISTS(SELECT 1 FROM photo_tags pt JOIN tags t ON t.id=pt.tag_id "
                         "WHERE pt.photo_id=p.id AND t.name LIKE ? ESCAPE '\\') "
                         "OR EXISTS(SELECT 1 FROM album_photos ap JOIN albums a ON a.id=ap.album_id "
                         "WHERE ap.photo_id=p.id AND a.name LIKE ? ESCAPE '\\'))")
            args += [f"%{esc}%"] * 4
        if album_id is not None:
            where.append("EXISTS(SELECT 1 FROM album_photos ap "
                         "WHERE ap.photo_id=p.id AND ap.album_id=?)")
            args.append(album_id)
        if tag_id is not None:
            where.append("EXISTS(SELECT 1 FROM photo_tags pt "
                         "WHERE pt.photo_id=p.id AND pt.tag_id=?)")
            args.append(tag_id)
        if favorite_only:
            where.append("p.favorite=1")
        if where:
            sql += "WHERE " + " AND ".join(where) + " "
        sql += "GROUP BY p.id ORDER BY p.taken_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["albums"] = d.pop("album_names").split("\x1f") if d.get("album_names") else []
            d["tags"] = d.pop("tag_names").split("\x1f") if d.get("tag_names") else []
            d["favorite"] = bool(d.get("favorite"))
            out.append(d)
        return out

    def get_photo(self, photo_id: int):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()

    def count_photos(self) -> int:
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]

    def total_size(self) -> int:
        with self._lock:
            return self.conn.execute(
                "SELECT COALESCE(SUM(size),0) FROM photos").fetchone()[0]

    def months(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT substr(taken_at,1,7) AS month, COUNT(*) AS n FROM photos "
                "GROUP BY month ORDER BY month DESC").fetchall()
        return [dict(r) for r in rows]

    # -- copies ---------------------------------------------------------
    def get_copy(self, photo_id: int, storage_id: str):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM copies WHERE photo_id=? AND storage_id=?",
                (photo_id, storage_id)).fetchone()

    def set_copy(self, photo_id: int, storage_id: str, key: str,
                 status: str, error: str | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO copies(photo_id,storage_id,key,status,error,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(photo_id,storage_id) DO UPDATE SET "
                "key=excluded.key,status=excluded.status,error=excluded.error,"
                "updated_at=excluded.updated_at",
                (photo_id, storage_id, key, status, error, now_iso()))
            self.conn.commit()

    def failed_copies(self, storage_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT p.*, c.key AS copy_key, c.error FROM copies c "
                "JOIN photos p ON p.id=c.photo_id "
                "WHERE c.storage_id=? AND c.status='failed'", (storage_id,)).fetchall()
        return [dict(r) for r in rows]

    def copy_counts(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT storage_id, status, COUNT(*) AS n FROM copies "
                "GROUP BY storage_id, status").fetchall()
        return [dict(r) for r in rows]

    # -- Phase 2: お気に入り・メモ・仮想アルバム・タグ -------------------
    @staticmethod
    def _clean_name(name: str) -> str:
        name = " ".join(str(name).split())
        if not name or len(name) > 100:
            raise ValueError("名前は1〜100文字で入力してください")
        return name

    def set_favorite(self, photo_id: int, favorite: bool) -> bool:
        with self._lock:
            cur = self.conn.execute("UPDATE photos SET favorite=? WHERE id=?",
                                    (1 if favorite else 0, photo_id))
            self.conn.commit()
            return cur.rowcount > 0

    def set_memo(self, photo_id: int, memo: str) -> bool:
        memo = str(memo)
        if len(memo) > 2000:
            raise ValueError("メモは2000文字以内で入力してください")
        with self._lock:
            cur = self.conn.execute("UPDATE photos SET memo=? WHERE id=?",
                                    (memo, photo_id))
            self.conn.commit()
            return cur.rowcount > 0

    def _list_named(self, table: str, link: str, fk: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                f"SELECT x.id, x.name, x.created_at, COUNT(l.photo_id) AS photo_count "
                f"FROM {table} x LEFT JOIN {link} l ON l.{fk}=x.id "
                f"GROUP BY x.id ORDER BY x.name COLLATE NOCASE").fetchall()
        return [dict(r) for r in rows]

    def _create_named(self, table: str, name: str) -> dict:
        name = self._clean_name(name)
        with self._lock:
            try:
                cur = self.conn.execute(
                    f"INSERT INTO {table}(name,created_at) VALUES(?,?)",
                    (name, now_iso()))
                self.conn.commit()
                return {"id": int(cur.lastrowid), "name": name, "created": True}
            except sqlite3.IntegrityError:
                self.conn.rollback()
                row = self.conn.execute(
                    f"SELECT id,name FROM {table} WHERE name=? COLLATE NOCASE",
                    (name,)).fetchone()
                return {"id": int(row[0]), "name": row[1], "created": False}

    def _rename_named(self, table: str, item_id: int, name: str) -> dict:
        name = self._clean_name(name)
        with self._lock:
            try:
                cur = self.conn.execute(
                    f"UPDATE {table} SET name=? WHERE id=?", (name, item_id))
                self.conn.commit()
            except sqlite3.IntegrityError:
                self.conn.rollback()
                raise ValueError("同じ名前が既にあります")
            if cur.rowcount == 0:
                raise ValueError("対象が見つかりません")
        return {"id": item_id, "name": name}

    def _delete_named(self, table: str, item_id: int) -> bool:
        # アルバム/タグ自体と分類リンクだけを消す。写真の実体には触らない。
        with self._lock:
            cur = self.conn.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
            self.conn.commit()
            return cur.rowcount > 0

    def _link_photos(self, link: str, fk: str, item_id: int,
                     photo_ids: list[int], *, add: bool) -> int:
        ids = []
        for pid in photo_ids[:1000]:
            pid = int(pid)
            if pid > 0 and pid not in ids:
                ids.append(pid)
        changed = 0
        with self._lock:
            for pid in ids:
                if self.conn.execute("SELECT 1 FROM photos WHERE id=?",
                                     (pid,)).fetchone() is None:
                    continue
                if add:
                    cur = self.conn.execute(
                        f"INSERT OR IGNORE INTO {link}({fk},photo_id,added_at) "
                        "VALUES(?,?,?)", (item_id, pid, now_iso()))
                else:
                    cur = self.conn.execute(
                        f"DELETE FROM {link} WHERE {fk}=? AND photo_id=?",
                        (item_id, pid))
                changed += cur.rowcount
            self.conn.commit()
        return changed

    def list_albums(self) -> list[dict]:
        return self._list_named("albums", "album_photos", "album_id")

    def create_album(self, name: str) -> dict:
        return self._create_named("albums", name)

    def rename_album(self, album_id: int, name: str) -> dict:
        return self._rename_named("albums", album_id, name)

    def delete_album(self, album_id: int) -> bool:
        return self._delete_named("albums", album_id)

    def set_album_photos(self, album_id: int, photo_ids: list[int],
                         *, add: bool) -> int:
        return self._link_photos("album_photos", "album_id", album_id,
                                 photo_ids, add=add)

    def list_tags(self) -> list[dict]:
        return self._list_named("tags", "photo_tags", "tag_id")

    def create_tag(self, name: str) -> dict:
        return self._create_named("tags", name)

    def rename_tag(self, tag_id: int, name: str) -> dict:
        return self._rename_named("tags", tag_id, name)

    def delete_tag(self, tag_id: int) -> bool:
        return self._delete_named("tags", tag_id)

    def set_tag_photos(self, tag_id: int, photo_ids: list[int],
                       *, add: bool) -> int:
        return self._link_photos("photo_tags", "tag_id", tag_id,
                                 photo_ids, add=add)

    def photos_without_copy(self, storage_id: str) -> list[dict]:
        """コピー記録が無い写真（登録直後の中断など）。再開対象にする。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT p.* FROM photos p WHERE NOT EXISTS("
                "SELECT 1 FROM copies c WHERE c.photo_id=p.id AND c.storage_id=?)",
                (storage_id,)).fetchall()
        return [dict(r) for r in rows]

    def done_copies(self, storage_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT p.*, c.key AS copy_key FROM copies c "
                "JOIN photos p ON p.id=c.photo_id "
                "WHERE c.storage_id=? AND c.status='done'", (storage_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- settings / events ----------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            self.conn.commit()

    def log(self, kind: str, detail: str) -> None:
        with self._lock:
            self.conn.execute("INSERT INTO events(at,kind,detail) VALUES(?,?,?)",
                              (now_iso(), kind, detail))
            self.conn.commit()

    def recent_events(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
