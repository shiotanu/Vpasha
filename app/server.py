"""ローカル Web UI サーバー（標準ライブラリのみ、127.0.0.1 のみに bind）。

外部へ写真を送信しない。将来デスクトップアプリとして包む場合も
この UI と API をそのまま使える（DESIGN.md 参照）。
"""
from __future__ import annotations

import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .db import PhotoDB
from .detect import detect
from .service import PhotoService
from .storage import LocalStorage, StorageError
from .watcher import FolderWatcher

STATIC = Path(__file__).parent / "static" / "index.html"


class App:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = PhotoDB(self.data_dir / "library.db")
        self.service = PhotoService(self.db, self.data_dir / "thumbnails")
        self.watcher: FolderWatcher | None = None
        self._apply_watch_setting()

    # -- 設定 ------------------------------------------------------------
    def settings(self) -> dict:
        return {
            "source_dir": self.db.get_setting("source_dir", ""),
            "dest_dir": self.db.get_setting(
                "dest_dir", str(self.data_dir / "photos")),
            "quota_mb": int(self.db.get_setting("quota_mb", "0") or 0),
            "free_only": self.db.get_setting("free_only", "1") == "1",
            "watch_enabled": self.db.get_setting("watch_enabled", "0") == "1",
        }

    def storage(self) -> LocalStorage:
        s = self.settings()
        quota = s["quota_mb"] * 1024 * 1024 if s["quota_mb"] > 0 else None
        return LocalStorage(Path(s["dest_dir"]), quota_bytes=quota)

    def update_settings(self, data: dict) -> dict:
        for key in ("source_dir", "dest_dir"):
            if key in data:
                self.db.set_setting(key, str(data[key]).strip())
        if "quota_mb" in data:
            self.db.set_setting("quota_mb", str(max(0, int(data["quota_mb"]))))
        if "free_only" in data:
            self.db.set_setting("free_only", "1" if data["free_only"] else "0")
        if "watch_enabled" in data:
            self.db.set_setting("watch_enabled", "1" if data["watch_enabled"] else "0")
        self._apply_watch_setting()
        return self.settings()

    def _apply_watch_setting(self) -> None:
        s = self.settings()
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
        if s["watch_enabled"] and s["source_dir"]:
            storage = self.storage()
            free_only = s["free_only"]
            self.watcher = FolderWatcher(
                Path(s["source_dir"]),
                lambda p: self.service.import_file(p, storage, free_only=free_only))
            self.watcher.start()

    # -- 状態 ------------------------------------------------------------
    def status(self) -> dict:
        s = self.settings()
        cap = self.storage().capacity()
        return {
            **s,
            "photo_count": self.db.count_photos(),
            "total_size": self.db.total_size(),
            "capacity": {"total_bytes": cap.total_bytes, "used_bytes": cap.used_bytes,
                         "free_bytes": cap.free_bytes, "quota_bytes": cap.quota_bytes},
            "cache": self.service.cache_status(),
            "watching": bool(self.watcher and self.watcher.running),
            "copies": self.db.copy_counts(),
            "months": self.db.months(),
        }


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静かに
            pass

        def _json(self, obj, status=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path):
            data = path.read_bytes()
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            return json.loads(self.rfile.read(length) or b"{}")

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            try:
                if url.path == "/":
                    return self._file(STATIC)
                if url.path == "/api/status":
                    return self._json(app.status())
                if url.path == "/api/detect":
                    return self._json(detect())
                if url.path == "/api/photos":
                    return self._json(app.db.list_photos(
                        month=(q.get("month") or [None])[0],
                        query=(q.get("q") or [None])[0]))
                if url.path.startswith("/api/thumb/"):
                    pid = int(url.path.rsplit("/", 1)[1])
                    thumb = app.service.thumbnail_path(pid, app.storage())
                    if thumb and thumb.is_file():
                        return self._file(thumb)
                    return self._json({"error": "サムネイルを作成できません"}, 404)
                if url.path.startswith("/api/photo/"):
                    pid = int(url.path.rsplit("/", 1)[1])
                    photo = app.db.get_photo(pid)
                    if photo is None:
                        return self._json({"error": "写真がありません"}, 404)
                    copy = app.db.get_copy(pid, app.storage().storage_id)
                    if copy and copy["status"] == "done":
                        data = app.storage().read_bytes(copy["key"])
                        self.send_response(200)
                        self.send_header("Content-Type",
                                         mimetypes.guess_type(photo["filename"])[0]
                                         or "application/octet-stream")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        return self.wfile.write(data)
                    src = Path(photo["source_path"])
                    if src.is_file():
                        return self._file(src)
                    return self._json({"error": "写真ファイルが見つかりません"}, 404)
                return self._json({"error": "not found"}, 404)
            except Exception as e:  # UI に原因を返す
                return self._json({"error": str(e)}, 500)

        def do_POST(self):
            url = urlparse(self.path)
            try:
                if url.path == "/api/settings":
                    return self._json(app.update_settings(self._body_json()))
                if url.path == "/api/import":
                    s = app.settings()
                    if not s["source_dir"]:
                        return self._json(
                            {"error": "取り込み元フォルダを設定してください"}, 400)
                    result = app.service.import_dir(
                        Path(s["source_dir"]), app.storage(),
                        free_only=s["free_only"])
                    return self._json(result.as_dict())
                if url.path == "/api/retry":
                    s = app.settings()
                    result = app.service.retry_failed(
                        app.storage(), free_only=s["free_only"])
                    return self._json(result.as_dict())
                if url.path == "/api/cache/clear":
                    data = self._body_json()
                    if not data.get("confirmed"):
                        return self._json({"error": "確認が必要です"}, 400)
                    return self._json(
                        {"deleted": app.service.clear_cache(confirmed=True)})
                return self._json({"error": "not found"}, 404)
            except StorageError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                return self._json({"error": str(e)}, 500)

    return Handler


def serve(data_dir: Path, port: int = 8765) -> None:
    app = App(data_dir)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    print(f"ぶいぱしゃ: http://127.0.0.1:{port}/  （Ctrl+C で終了）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.watcher:
            app.watcher.stop()
