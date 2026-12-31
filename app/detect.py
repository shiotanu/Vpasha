"""VRChat 写真保存先の自動検出。

公式 VRChat Wiki「Camera」: Windows の既定保存先は
C:/Users/(Owner)/Pictures/VRChat で、年月ごとに整理される。
OneDrive の「ピクチャ」リダイレクト時は OneDrive 配下になることがあるため
候補に含める（読み取りのみ。実環境での確認は Codex 側作業、HANDOFF.md 参照）。
"""
from __future__ import annotations

import os
import platform
from pathlib import Path


def candidate_dirs(home: Path | None = None, environ: dict | None = None,
                   system: str | None = None) -> list[Path]:
    home = Path(home) if home else Path.home()
    env = environ if environ is not None else os.environ
    system = system or platform.system()
    cands: list[Path] = []
    if system == "Windows":
        userprofile = Path(env.get("USERPROFILE", str(home)))
        cands += [
            userprofile / "Pictures" / "VRChat",
            userprofile / "OneDrive" / "Pictures" / "VRChat",
            userprofile / "OneDrive" / "画像" / "VRChat",
            home / "Pictures" / "VRChat",
        ]
    else:
        # Ubuntu 等での開発・検証用（実利用は Windows）
        cands += [home / "Pictures" / "VRChat", home / "ピクチャ" / "VRChat"]
    seen, out = set(), []
    for c in cands:
        if str(c) not in seen:
            seen.add(str(c))
            out.append(c)
    return out


def detect(home: Path | None = None, environ: dict | None = None,
           system: str | None = None) -> list[dict]:
    """候補ごとに存在有無と写真枚数（概算）を返す。存在しない候補も明示する。"""
    result = []
    for c in candidate_dirs(home, environ, system):
        exists = c.is_dir()
        count = 0
        if exists:
            count = sum(1 for p in c.rglob("*")
                        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg"))
        result.append({"path": str(c), "exists": exists, "photo_count": count})
    return result
