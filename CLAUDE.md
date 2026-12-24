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
| スクレイパーの実行（`python scraper.py`、`--shop-ids`、`--dry-run`） | 行わない（動かない） | クラウドの通信設定で jankara.ne.jp に繋がらない（HTTP 403）。Chromium のダウンロードも止められている。取得は GitHub Actions の手動実行（Actions タブ → 週次 料金データ自動更新 → Run workflow、店舗ID指定可）か PC で行う |
| UI をブラウザで開いて見る | 行わない | ブラウザが無い。PC で `python -m http.server 8502 --directory docs`、または公開中の Pages で見る |
| 公式サイトの店舗一覧・料金を見て照合する | 行う（Web の取得ツールやクラウドのブラウザで数ページずつ） | 大量に開かない（サイトはレート制限をかけている） |
| Actions のログを読む | 行う（`gh api repos/bbciod/jankara_scrap_app/actions/runs/<id>/logs`） | |

- push はクラウドから拒否されることがある（Claude の GitHub アプリがこのリポジトリに入っていないと、読めても書けない。2026-12-24 時点で拒否）。その場合は本人に入れてもらう。

## 既知の問題（2026-12-24 に確かめた事実）

- 12/20 の週次実行で、滋賀（a=7）・兵庫の神戸市以外（a=14）・大分（a=22）の一覧が0件になり、195店しか取れていない（公式は214店）。0.9 の安全装置は 212→195 を止めない。
- エリア一覧の待ち（`a[href*='/shop/']`）は、ページ共通の「新店舗・リニューアル店舗」欄のリンク（/shop/211/ など）やメニューの /shop/ でも満たされるため、一覧が空でも0件とみなされず再試行されない。
- 店舗ページに「1/3まで」「1/4以降」の同じ表が並ぶようになり、12/20 のデータは全店で同じプラン・曜日の行が2回入っている。UI は重ねて数える（件数が倍になる）。
