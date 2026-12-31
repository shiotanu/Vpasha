"""新規撮影写真の自動検知（ポーリング方式）。

OS 固有の監視 API に依存せず Ubuntu / Windows 両方で同じコードが動く。
書き込み途中のファイルを取り込まないよう、サイズが安定したものだけ通知する。
負荷は数秒に1回のフォルダ走査のみ（写真フォルダ規模では軽微）。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from .service import IMAGE_EXTS


class FolderWatcher:
    def __init__(self, folder: Path, on_new_file: Callable[[Path], None],
                 interval: float = 3.0):
        self.folder = Path(folder)
        self.on_new_file = on_new_file
        self.interval = interval
        self._seen: dict[str, tuple[int, float]] = {}
        self._pending: dict[str, tuple[int, float]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._primed = False

    def _snapshot(self) -> dict[str, tuple[int, float]]:
        snap = {}
        if self.folder.is_dir():
            for p in self.folder.rglob("*"):
                if p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    snap[str(p)] = (st.st_size, st.st_mtime)
        return snap

    def poll_once(self) -> list[Path]:
        """1回走査し、新規かつサイズ安定したファイルを通知して返す。

        初回は既存ファイルを「既知」として記録するだけ（勝手に取り込まない）。
        """
        snap = self._snapshot()
        if not self._primed:
            self._seen = snap
            self._primed = True
            return []
        ready: list[Path] = []
        for path_str, (size, mtime) in snap.items():
            if self._seen.get(path_str) == (size, mtime):
                continue
            # サイズだけでなく更新時刻も安定して初めて完成とみなす。
            # 通知後に内容が変わった（書き込み再開等）場合も再通知する。
            if self._pending.get(path_str) == (size, mtime) and size > 0:
                ready.append(Path(path_str))
                self._seen[path_str] = snap[path_str]
                self._pending.pop(path_str, None)
            else:
                self._pending[path_str] = (size, mtime)
        for path_str in list(self._pending):
            if path_str not in snap:
                self._pending.pop(path_str, None)
        for p in ready:
            self.on_new_file(p)
        return ready

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except Exception:
                    pass  # 監視は止めない。エラーは取り込み側で記録される
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=loop, daemon=True, name="photo-watcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())
