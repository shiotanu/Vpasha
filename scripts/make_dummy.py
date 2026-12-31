#!/usr/bin/env python3
"""ダミー写真（単色PNG）を生成する。実写真は使わない。

使い方: python scripts/make_dummy.py [出力先フォルダ] [枚数]
"""
import struct
import sys
import zlib
from pathlib import Path


def png_bytes(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def make_dummy_photos(out: Path, count: int = 6) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    colors = [(74, 108, 247), (247, 140, 74), (74, 247, 160),
              (200, 74, 247), (247, 214, 74), (74, 200, 247)]
    paths = []
    for i in range(count):
        month = 1 + (i % 3)
        name = f"VRChat_2026-{month:02d}-15_12-0{i}-00.000_640x360.png"
        p = out / f"2026-{month:02d}" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png_bytes(640, 360, colors[i % len(colors)]))
        paths.append(p)
    return paths


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("dummy_photos")
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    made = make_dummy_photos(out, n)
    print(f"ダミー写真 {len(made)} 枚を {out} に作成しました")
