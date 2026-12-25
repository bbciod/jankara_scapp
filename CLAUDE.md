# jankara_scrap_app（ジャンカラ料金比較）

全国のジャンカラの料金表を `scraper.py`（Playwright）で取り、`docs/data/shops_data.json` に保存し、`docs/`（素の HTML/CSS/JS）で比較する。
週次の取得は GitHub Actions（`.github/workflows/scrape.yml`、毎週月曜 2:37 JST）が行い、JSON を main に自動コミットする。公開は GitHub Pages（main / docs）。詳しくは README。

- 本人のリポジトリなので、ブランチを分けずに main へ直接 commit・push してよい（2026-12-23 本人の指示）。
- 秘密情報・APIキーは無い（必要としない）。コミットしない。
- デプロイ（Pages）や Actions のスケジュール・公開設定は、本人が言うまで変えない。
- `docs/data/shops_data.json` の手直しは本人が言うまで入れない（ふだんは Actions の取得結果だけが書き換える）。

## クラウドで作業するとき（2026-12-24 に確かめた）

最初に `bash tools/cloud/setup.sh`（依存の pip インストール）、作業の前後に `python tools/cloud/check.py`（ネットワークを使わない点検：パーサの見本テスト・app.js の構文・データの要約）。

| 作業 | クラウドで | 理由・代わり |
| --- | --- | --- |
| コードを読む・直す（scraper.py、docs/ の UI、workflow）・commit・push | 行う | |
| パーサの見本テスト・app.js の構文・データの集計（check.py） | 行う | |
| データ（JSON）の照合・集計 | 行う | |
| スクレイパーの実行（`python scraper.py`、`--shop-ids`、`--dry-run`） | クラウドの中では動かない。Actions の手動実行で行う | クラウドの通信設定で jankara.ne.jp に繋がらない（HTTP 403）。Chromium のダウンロードも止められている。`gh api -X POST repos/bbciod/jankara_scrap_app/actions/workflows/scrape.yml/dispatches -f ref=main -f "inputs[shop_ids]=..."`（dry_run・save_html も指定できる）で動かし、ログを読む。PC でもよい |
| UI をブラウザで開いて見る | 行わない | ブラウザが無い。PC で `python -m http.server 8502 --directory docs`、または公開中の Pages で見る |
| 公式サイトの店舗一覧・料金を見て照合する | 行う（Web の取得ツールやクラウドのブラウザで数ページずつ） | 大量に開かない（サイトはレート制限をかけている） |
| Actions のログを読む | 行う（`gh api repos/bbciod/jankara_scapp/actions/runs/<id>/logs`） | |

- 2026-12-24 時点で GitHub 上の名前は bbciod/jankara_scapp（旧名 jankara_scrap_app からは転送される）。クラウドから main への push は通った。

## 直した問題と残っている注意（2026-12-25）

- エリア一覧の取りこぼし：新店舗欄を取り除いて /shop/ID/ のリンクを数え、「N件見つかりました」と数が合うまで最大4回試す。フル実行で一覧に出なかった既存店舗は店舗ページを直接確認する。2026-12-25 の dry_run で28エリアすべて件数表示と一致し214店を収集した。サイトは制限中に一覧を「0件」「見つかりませんでした」と表示することがある（2026-12-20 に滋賀・兵庫の神戸市以外・大分の19店が消えた原因）。
- 大分（a=22）の一覧は 2026-12-25 に普通のブラウザで「該当なし」と出たが、同じ日の dry_run では2件出た。
- 期間タブ：店舗ページは「1/3まで」「1/4以降」などのタブで料金表を切り替え、HTML に全タブの表が入っている。行に `period` を付け、UI は今日の期間だけで比較する。全く同じ行は1行にする。
- 2026-12-25 の全店取得では214店すべてで「1/3まで」（年末年始料金）と「1/4以降」（通常料金）の中身が違った。公式の 062 で 1/4以降のタブを開き、朝フリータイムの料金がデータと一致するのを確かめた。
- HTML の構造を調べるときは、Actions の手動実行で save_html にチェックを入れる。ログの「Outline page HTML (debug)」に料金表まわりの構造が出る（クラウドからは Artifacts の保存先に繋がらないため）。
