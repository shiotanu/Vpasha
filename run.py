#!/usr/bin/env python3
"""起動エントリ。

使い方:
  python run.py [--port 8765] [--data-dir ./data]
  python run.py --migrate-data-to <移行先> --confirm-migrate

--data-dir 省略時の保存先は app/paths.py の解決順序で決まる
（環境変数 VPASHA_DATA_DIR ＞ ポータブル判定 ＞ OS標準）。
既存データは勝手に移さない。移行は --confirm-migrate 付きの
明示実行でのみ行い、元データは消さない。
"""
import argparse
import sys
from pathlib import Path

from app.paths import (MigrationError, migrate_data_dir, resolve_cache_dir,
                       resolve_data_dir)
from app.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="ぶいぱしゃ")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--data-dir", default=None,
                    help="永続データ保存先（省略時は自動解決）")
    ap.add_argument("--migrate-data-to", default=None, metavar="DIR",
                    help="永続データを DIR へ移行して終了する（アプリ停止中に実行）")
    ap.add_argument("--confirm-migrate", action="store_true",
                    help="移行の確認（--migrate-data-to と併用必須）")
    args = ap.parse_args()

    resolved = resolve_data_dir(args.data_dir)
    if args.migrate_data_to:
        try:
            result = migrate_data_dir(
                resolved.path, Path(args.migrate_data_to).expanduser(),
                confirmed=args.confirm_migrate)
        except MigrationError as e:
            print(f"移行しませんでした: {e}", file=sys.stderr)
            if not args.confirm_migrate:
                print("移行する場合は --confirm-migrate を付けてください"
                      "（元データは消えません）", file=sys.stderr)
            sys.exit(1)
        print(f"移行完了: {resolved.path} -> {args.migrate_data_to}")
        print(f"コピー {result.copied} 件 / 照合のみ {result.skipped} 件 / "
              f"{result.total_bytes} bytes（元データは残しています）")
        sys.exit(0)

    print(f"データ保存先: {resolved.path}（{resolved.source}）")
    serve(resolved.path, args.port,
          cache_dir=resolve_cache_dir(resolved.path))
