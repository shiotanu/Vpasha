# DESIGN

## 設計思想
利用者の意思に最大可能範囲で寄り添う（README 参照）。全ツール共通原則。

## 技術選定
環境確認（2026-12-31、Ubuntu）: Python 3.12 / Node 24 あり、Rust(cargo)・.NET なし。
Tauri は Rust 導入が重く、Electron は配布物が大きく依存も多いため Phase 1 では不採用。

**採用: Python 3.11+ 標準ライブラリのみ + ローカル Web UI（127.0.0.1）**
- Ubuntu で開発・テストでき、Windows 11 でも同一コードが動く
- 必須依存ゼロで配布・保守が容易。SQLite も標準搭載
- UI はスマホ写真アプリ風の単一HTML（ダーク/ライト対応）
- 将来 PyInstaller 等で exe 化、または Tauri/Electron の殻を被せても
  中核ロジック（app/）はそのまま使える
- 任意依存: Pillow（サムネイル・画像サイズ）。無くても動作する

### 依存ライセンス確認（2026-12-31 時点、配布時に再確認）
- Python: PSF License（商用配布可）
- SQLite: パブリックドメイン
- Pillow（任意）: HPND ライセンス（商用配布可。バンドル時はライセンス文同梱）
- 本プロジェクト自体のライセンス: **未決定、公開前に要決定**

## アーキテクチャ（写真管理とストレージ管理の分離）
```
app/service.py   取り込み・照合・移行・サムネイル（保存場所に依存しない）
app/db.py        SQLite: photos / copies / settings / events
app/storage.py   共通インターフェース StorageBackend
                   ├ LocalStorage（任意フォルダ）
                   └ MockStorage（検証用、失敗注入可）
                   └ （Phase 3）OneDrive / Google Drive / SFTP / WebDAV / S3 等
app/detect.py    VRChat 写真フォルダ自動検出
app/watcher.py   新規写真の自動検知（ポーリング、OS非依存）
app/paths.py     永続データ保存先の解決・移行（DBより前に決める）
app/server.py    ローカル Web UI / API（127.0.0.1 のみ）
app/static/      日本語UI
```
- 写真メタ情報は保存場所と独立。実体の所在は copies（保存先ID・キー・状態）で管理
- 保存先追加は StorageBackend 実装を足すだけ。複数保存先・振り分けの土台あり
- アルバム/タグ（Phase 2）は仮想分類とし、コピーを増やさない設計にする

## データ安全性
元画像不削除／コピー後サイズ+SHA-256照合／上書き禁止（競合はエラー）／
一時ファイル経由の原子的配置／失敗は failed 記録し再試行可能／
削除は明示確認必須／認証情報平文保存禁止／外部送信なし。
単一保存先しかない場合の消失リスクは UI・資料で明示し、複数保存は Phase 3 で拡充。

## 永続データ保存先（2027-01-02 設計・実装、app/paths.py）
設定自体が DB 内にあるため、保存先は DB を開く前に解決する。
実行場所の data/ を既定にすると、単一exe配布では一時展開先や
書き込み不可フォルダになりデータを失うおそれがあるため、解決順序は
利用者の明示指定を最優先に次のとおりとする。起動時に選択結果と
理由（source）を表示し、挙動を透明にする。

1. `--data-dir` 明示指定
2. 環境変数 `VPASHA_DATA_DIR`
3. ポータブル判定: 実行場所に `portable` マーカーがある、または
   既存 `data/` がある場合は実行場所の `data/`
   （既存 `data/library.db` がある場合は従来場所を使い続け、
   勝手に移さない）
4. OS標準: Windows `%LOCALAPPDATA%\Vpasha` /
   macOS `~/Library/Application Support/Vpasha` /
   Linux `$XDG_DATA_HOME/vpasha`（既定 `~/.local/share/vpasha`）

exe化（frozen）時の実行場所は exe の隣を基準とし、一時展開先を
基準にしない。永続データ（library.db・photos/）と再生成可能な
キャッシュ（thumbnails/）は区別し、キャッシュは環境変数
`VPASHA_CACHE_DIR` で分離できる（既定は従来どおり data 配下）。

移行は利用者の明示確認後のみ行う
（`python run.py --migrate-data-to <移行先> --confirm-migrate`、
アプリ停止中に実行）。library.db と photos/ をコピーし、ファイルごとに
サイズ+SHA-256を照合する。上書きはせず、異なる内容が移行先にあれば
止めて利用者の判断を待つ。元データは消さないため可逆で、再実行しても
照合のみで済む。キャッシュは再生成可能なためコピーしない。
設定 dest_dir が旧 photos/ を指していた場合のみ、移行先DB側の設定を
新しい photos/ に追随させる（元のDBは変更しない）。
配布形態・ライセンスは所有者判断待ちで、ここでは決めていない。

## 完全無料運用
無料枠限定モード標準オン。保存前に残容量・設定上限をチェックし、
不明なら「安全と推測せず」停止して元画像を保持。有料プランへの自動移行なし。
課金防止を確実にできないサービスはこのモードで利用不可とする（Phase 3 で判定）。

## OneDrive 連携の実現可能性（公式ドキュメント調査、2026-12-31）
実アカウント・実データには未アクセス。Phase 3 で実装予定。
- 無料枠: Microsoft アカウントのクラウド容量 5 GB（OneDrive/Outlook添付等と共有）
  出典: Microsoft サポート「Microsoft storage quotas / FAQs」
- API: Microsoft Graph。委任権限 Files.ReadWrite（個人アカウント可）
- 小容量アップロード: PUT /me/drive/items/{parent}:/{name}:/content（最大250MB）
- 大容量・再開可能: createUploadSession で分割アップロード、切断時は再開可能
  出典: Microsoft Learn「driveItem: createUploadSession」「Upload small files」
- 容量取得: drive の quota（total/used/remaining）で無料枠チェックに使える見込み
  ※実装時に公式ドキュメントで再確認すること
- 認証: OAuth 2.0（認可コード+PKCE想定）。トークンは OS の資格情報ストア等に
  保存し平文保存しない。アプリ登録（Azure）が必要で、これは所有者の作業
- 結論: 公式APIで無料枠内運用は実現可能。ただし容量超過で一部サービスが
  止まるため、事前容量チェックと「満杯なら通知・別保存先へ・元画像保持」が必須
- VRChat 写真の既定保存先: Pictures/VRChat（年月整理）。出典: 公式 VRChat Wiki「Camera」
