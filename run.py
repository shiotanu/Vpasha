#!/usr/bin/env python3
"""起動エントリ。使い方: python run.py [--port 8765] [--data-dir ./data]"""
import argparse
from pathlib import Path

from app.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ぶいぱしゃ")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--data-dir", default=str(Path(__file__).parent / "data"))
    args = ap.parse_args()
    serve(Path(args.data_dir), args.port)
