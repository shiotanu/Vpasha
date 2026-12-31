# HANDOFF（Codex CLI / Windows 側作業）

前提: 中核ロジックは OS 非依存（Python標準ライブラリのみ）。Windows固有作業は以下。

## まずやること
1. Windows 11 で `python run.py` が起動し UI が開くか確認
   （Python 3.11+。任意で `pip install Pillow`）
2. `python -m unittest discover -s tests -v` が Windows でも全通過するか確認
3. 実VRChat写真フォルダ（既定: Pictures\VRChat、OneDriveリダイレクト有無）を
   所有者承認のうえで確認し、自動検出候補が合っているか検証
   ※実写真の取り込み・移動・削除は所有者の明示承認なしに行わない
4. OneDrive のオンライン専用ファイルが混ざる場合の挙動確認（読み取りで
   ダウンロードが発生する点に注意。勝手に全件ダウンロードしない）

## その後
- exe 化（PyInstaller 等）またはポータブル版の作成。データフォルダの置き場所を
  利用者が選べるようにする。ビルド成果物は .gitignore 済み
- スタートアップ常駐・トレイ常駐が必要かは所有者と相談（勝手に常駐化しない）
- Phase 3 OneDrive 連携: Azure アプリ登録（所有者作業）、OAuth+PKCE、
  トークンは Windows 資格情報マネージャー等に保存（平文禁止）、
  Graph API の quota 確認と createUploadSession 実装（DESIGN.md の調査参照）
- アイコン・インストーラーは Phase 5

## 守ること
- 元画像を削除しない／上書きしない／許可なく外部送信しない
- 実写真・認証情報・DBを Git に入れない（.gitignore 確認）
- 公開リポジトリ作成・push は所有者承認後。ライセンスは公開前に要決定
