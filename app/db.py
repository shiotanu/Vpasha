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
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # -- photos ---------------------------------------------------------
    def get_photo_by_hash(self, sha256: str):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM photos WHERE sha256=?", (sha256,)).fetchone()

    def add_photo(self, *, sha256, filename, taken_at, size, width, height,
                  source_path) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO photos(sha256,filename,taken_at,size,width,height,"
                "source_path,imported_at) VALUES(?,?,?,?,?,?,?,?)",
                (sha256, filename, taken_at, size, width, height,
                 str(source_path), now_iso()))
            self.conn.commit()
            return int(cur.lastrowid)

    def list_photos(self, *, month: str | None = None, query: str | None = None,
                    limit: int = 500, offset: int = 0) -> list[dict]:
        sql = ("SELECT p.*, c.storage_id, c.key AS copy_key, c.status AS copy_status "
               "FROM photos p LEFT JOIN copies c ON c.photo_id=p.id AND c.status='done' ")
        where, args = [], []
        if month:
            where.append("substr(p.taken_at,1,7)=?")
            args.append(month)
        if query:
            where.append("p.filename LIKE ?")
            args.append(f"%{query}%")
        if where:
            sql += "WHERE " + " AND ".join(where) + " "
        sql += "GROUP BY p.id ORDER BY p.taken_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self._lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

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
