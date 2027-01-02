"""永続データ保存先の解決と移行（DESIGN.md「永続データ保存先」参照）。

保存先は DB より前に決める必要がある（設定自体が DB 内にあるため）。
解決順序（利用者の明示指定を最優先し、勝手に移さない）:
  1. --data-dir 明示指定
  2. 環境変数 VPASHA_DATA_DIR
  3. ポータブル判定: 実行場所に portable マーカー、または既存 data/ がある
     （既存 data/library.db がある場合は従来場所を使い続ける）
  4. OS標準: Windows %LOCALAPPDATA%\\Vpasha /
     macOS ~/Library/Application Support/Vpasha /
     Linux $XDG_DATA_HOME/vpasha（既定 ~/.local/share/vpasha）

永続データ（library.db・photos/）と再生成可能なキャッシュ
（thumbnails/）は区別する。キャッシュは VPASHA_CACHE_DIR で分離でき、
移行時にはコピーしない（必要になれば再生成される）。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .storage import sha256_file

PORTABLE_MARKER = "portable"
DB_NAME = "library.db"
PHOTOS_DIR = "photos"
CACHE_DIR = "thumbnails"


@dataclass(frozen=True)
class ResolvedDataDir:
    path: Path
    source: str  # explicit / env / portable / legacy / os-default


def app_base_dir() -> Path:
    """実行場所。exe化（frozen）時は exe の隣、それ以外はリポジトリ直下。

    単一exeの一時展開先（__file__ 側）を基準にしないための判定。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def os_default_data_dir(platform: str | None = None,
                        env: dict | None = None,
                        home: Path | None = None) -> Path:
    platform = platform or sys.platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    if platform.startswith("win"):
        local = env.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else home / "AppData" / "Local"
        return base / "Vpasha"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Vpasha"
    xdg = env.get("XDG_DATA_HOME", "").strip()
    # XDG 仕様: 相対パスは無効として既定値を使う
    base = Path(xdg) if xdg and Path(xdg).is_absolute() \
        else home / ".local" / "share"
    return base / "vpasha"


def resolve_data_dir(explicit: str | Path | None = None,
                     env: dict | None = None,
                     base_dir: Path | None = None,
                     platform: str | None = None,
                     home: Path | None = None) -> ResolvedDataDir:
    env = os.environ if env is None else env
    if explicit:
        return ResolvedDataDir(Path(explicit).expanduser(), "explicit")
    from_env = env.get("VPASHA_DATA_DIR", "").strip()
    if from_env:
        return ResolvedDataDir(Path(from_env).expanduser(), "env")
    base = app_base_dir() if base_dir is None else Path(base_dir)
    legacy = base / "data"
    if (legacy / DB_NAME).is_file():
        # 既存データは勝手に移さず従来場所を使い続ける（移行は確認後）
        return ResolvedDataDir(legacy, "legacy")
    if (base / PORTABLE_MARKER).is_file() or legacy.is_dir():
        return ResolvedDataDir(legacy, "portable")
    return ResolvedDataDir(
        os_default_data_dir(platform=platform, env=env, home=home),
        "os-default")


def resolve_cache_dir(data_dir: Path, env: dict | None = None) -> Path:
    """サムネイル等の再生成可能キャッシュ。既定は従来どおり data 配下。"""
    env = os.environ if env is None else env
    from_env = env.get("VPASHA_CACHE_DIR", "").strip()
    if from_env:
        return Path(from_env).expanduser()
    return Path(data_dir) / CACHE_DIR


class MigrationError(Exception):
    pass


@dataclass
class MigrationResult:
    copied: int = 0
    skipped: int = 0  # 既に同じ内容があり照合のみで済んだもの
    total_bytes: int = 0
    dest_dir_updated: bool = False

    def as_dict(self) -> dict:
        return {"copied": self.copied, "skipped": self.skipped,
                "total_bytes": self.total_bytes,
                "dest_dir_updated": self.dest_dir_updated}


def _copy_verified(src: Path, dest: Path) -> bool:
    """コピー後サイズ+SHA-256照合。上書きしない。コピーしたら True。

    既に同じ内容のファイルがあれば照合のみで済ませる（再実行可能）。
    異なる内容があれば MigrationError（利用者が判断する）。
    """
    src_hash = sha256_file(src)
    if dest.exists():
        if dest.is_file() and sha256_file(dest) == src_hash:
            return False
        raise MigrationError(
            f"移行先に異なる内容のファイルがあります（上書きしません）: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        if Path(tmp).stat().st_size != src.stat().st_size \
                or sha256_file(Path(tmp)) != src_hash:
            raise MigrationError(f"コピー後の照合に失敗しました: {src}")
        try:
            os.link(tmp, dest)  # 「無ければ作る」を原子的に
        except FileExistsError:
            if sha256_file(dest) == src_hash:
                return False
            raise MigrationError(
                f"移行先に異なる内容のファイルがあります（上書きしません）: {dest}")
        Path(tmp).unlink(missing_ok=True)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def _setting(db_path: Path, key: str) -> str | None:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def migrate_data_dir(src_dir: Path, dst_dir: Path, *,
                     confirmed: bool = False) -> MigrationResult:
    """永続データ（library.db と photos/）を利用者確認後に移行する。

    - confirmed=True が必須（勝手に移さない）
    - コピー＋サイズ・SHA-256照合。元データは消さない（可逆）
    - キャッシュ（thumbnails/）は再生成可能なためコピーしない
    - 設定 dest_dir が旧 <src>/photos を指していたら、移行先DB側だけ
      <dst>/photos に書き換える（元のDBは変更しない）
    アプリ停止中に実行すること（DBを開いたまま移さない）。
    """
    if not confirmed:
        raise MigrationError("移行には利用者の確認が必要です")
    src, dst = Path(src_dir), Path(dst_dir)
    if src.resolve() == dst.resolve():
        raise MigrationError("移行元と移行先が同じです")
    if not (src / DB_NAME).is_file():
        raise MigrationError(f"移行元に {DB_NAME} がありません: {src}")
    if src.resolve() in dst.resolve().parents:
        raise MigrationError("移行先を移行元の中にはできません")

    result = MigrationResult()
    dst_db = dst / DB_NAME
    if dst_db.is_file() and sha256_file(dst_db) != sha256_file(src / DB_NAME):
        # dest_dir 書き換え済みの移行先DBなら再実行として照合のみで済ませる。
        # それ以外の異なるDBがある場合は上書きせず利用者の判断を待つ。
        if _setting(dst_db, "dest_dir") == str(dst / PHOTOS_DIR) \
                and _setting(src / DB_NAME, "dest_dir") == str(src / PHOTOS_DIR):
            result.skipped += 1
            result.total_bytes += (src / DB_NAME).stat().st_size
            result.dest_dir_updated = True
        else:
            raise MigrationError(
                f"移行先に異なる内容のファイルがあります（上書きしません）: {dst_db}")
    else:
        if _copy_verified(src / DB_NAME, dst_db):
            result.copied += 1
        else:
            result.skipped += 1
        result.total_bytes += (src / DB_NAME).stat().st_size

    targets: list[tuple[Path, Path]] = []
    photos = src / PHOTOS_DIR
    if photos.is_dir():
        for p in sorted(photos.rglob("*")):
            if p.is_file() and not p.is_symlink():
                targets.append((p, dst / PHOTOS_DIR / p.relative_to(photos)))

    for s, d in targets:
        if _copy_verified(s, d):
            result.copied += 1
        else:
            result.skipped += 1
        result.total_bytes += s.stat().st_size

    # dest_dir が旧 photos を指す場合だけ、移行先DBの設定を追随させる
    conn = sqlite3.connect(dst / DB_NAME)
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='dest_dir'").fetchone()
        if row and Path(row[0]) == src / PHOTOS_DIR:
            conn.execute("UPDATE settings SET value=? WHERE key='dest_dir'",
                         (str(dst / PHOTOS_DIR),))
            conn.commit()
            result.dest_dir_updated = True
    finally:
        conn.close()
    return result
