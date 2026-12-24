#!/bin/bash
# クラウド環境（Claude Code のクラウドセッション）で jankara_scrap_app を触る準備。
# 環境の設定の「セットアップスクリプト」に同じ中身を入れてもよい。何度動かしても同じ結果になる。
# リポジトリの親フォルダでも、リポジトリの中でも動く。
set -e
REQ=requirements_scraper.txt
[ -f "$REQ" ] || REQ=jankara_scrap_app/requirements_scraper.txt
pip install -q -r "$REQ"
# Chromium（playwright install chromium）はクラウド環境ではダウンロードが止められていて入らない（2026-12-24 確認）。
# スクレイパーの実行は GitHub Actions か PC で行う（CLAUDE.md の「クラウドで作業するとき」）。
