"""
ジャンカラ 料金表スクレイパー — Playwright版
=============================================
背景:
  jankara.ne.jp はNext.js/React製のSPAのため、requests でHTMLを取得しても
  h1・料金表などのコンテンツはJavaScriptで後から注入される。
  → Playwright（ヘッドレスChromium）でJS実行後のDOMを取得することで解決。

動作環境:
  - ローカル: Python 3.11+
  - GitHub Actions: ubuntu-latest + playwright install chromium --with-deps

倫理・保守方針:
  - 起動時に robots.txt を確認し Disallow なら即座に終了
  - ページ読み込み後に SLEEP_SEC 秒のウェイトを挿入
  - 抽出ロジックは extract_basic_info() / extract_price_table() に集約
  - パース失敗は None / "PARSE_ERROR" として記録（推測しない）
"""

import re
import json
import asyncio
import logging
import argparse
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, Page, TimeoutError as PWTimeout

# ──────────────────────────────────────────────────────────
# 設定
# ──────────────────────────────────────────────────────────
BASE_URL           = "https://jankara.ne.jp"
ROBOTS_URL         = f"{BASE_URL}/robots.txt"
SHOP_URL_TEMPLATE  = f"{BASE_URL}/shop/{{shop_id}}/"
RESULT_URL         = f"{BASE_URL}/shop/result/?a={{area_id}}"

UA_NAME  = "JankaraDataCollector/3.0 (research; non-commercial)"
# Playwright には一般的なブラウザUAを使用（robots.txtチェック用のみ専用UA）
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# リクエスト間ウェイト（秒）—— ページ描画完了後に追加で待機
# 2026-11 からサイトにレート制限（HTTP 429）が入り、4秒では足りなくなったため8秒にした。
# 1ページを開くと JS 等のサブリクエストが多数出るので、ページ間は余裕をもって空ける。
SLEEP_SEC   = 8.0

# レート制限（429/503）を受けたときの待ち時間（秒）。Retry-After があればそちらを優先する。
# 待っても解除されなければ実行全体を中止する（制限は回避せず、従う）。
RATE_LIMIT_BACKOFF_SEC = [60, 120, 240, 480]
RATE_LIMIT_MAX_WAIT_SEC = 900

# フル実行の安全装置: 取得できた店舗数・OK数が実行前の既存データのこの割合を下回ったら、
# 一部しか取れていないとみなして上書きしない（2026-11-17 に92店のデータで上書きした事故の再発防止）
MIN_FULL_CRAWL_RATIO = 0.9

# 料金表テーブルが描画されるまでの最大待機時間（ms）
PRICE_TABLE_TIMEOUT = 15_000   # 15秒

# エリアID一覧（公式 /shop/ ページより）
AREA_IDS = list(range(1, 29))  # a=1〜28

# 一覧を取り切れなかったエリア（collect_all_shop_urls が記録する）
INCOMPLETE_AREAS: list[int] = []

# 出力（GitHub Pages で公開する docs/ 配下へ書き出す）
OUTPUT_DIR  = Path("docs/data")
OUTPUT_FILE = OUTPUT_DIR / "shops_data.json"

MEMBER_COLS   = ["学生会員", "学生", "会員", "シニア", "一般"]
# 「日祝」(日曜・祝日) を追加。これが欠けていると、日祝行の先頭セルがプラン名と
# 誤判定され、料金が day_type に押し出される列ズレが発生する（096/174/187 で確認）。
DAY_TYPE_RE   = re.compile(r"^(平日|土日祝?|日祝|金土(日)?祝(祝前)?|金土祝前|祝前)$")
PREF_RE       = re.compile(
    r"(北海道|青森県|岩手県|宮城県|秋田県|山形県|福島県|"
    r"茨城県|栃木県|群馬県|埼玉県|千葉県|東京都|神奈川県|"
    r"新潟県|富山県|石川県|福井県|山梨県|長野県|岐阜県|"
    r"静岡県|愛知県|三重県|滋賀県|京都府|大阪府|兵庫県|"
    r"奈良県|和歌山県|鳥取県|島根県|岡山県|広島県|山口県|"
    r"徳島県|香川県|愛媛県|高知県|福岡県|佐賀県|長崎県|"
    r"熊本県|大分県|宮崎県|鹿児島県|沖縄県)"
)

# [Fix 2] 数字のみのプラン名を検出する正規表現（カンマ区切り数値も対象）
NUMERIC_ONLY_RE = re.compile(r"^[\d\s,，]+$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────
# robots.txt チェック（同期）
# ──────────────────────────────────────────────────────────
_robots_checked = False   # 起動時に1回だけチェック
_robots_allowed = True

def check_robots_once() -> bool:
    """
    robots.txt を起動時に1回だけ取得・確認する。
    Disallow であれば False を返しプログラム全体を停止させる。
    取得失敗（ネットワーク断等）は警告のうえ続行。
    """
    global _robots_checked, _robots_allowed
    if _robots_checked:
        return _robots_allowed
    _robots_checked = True

    # RobotFileParser.read() は Accept ヘッダを付けずに取得する。サイトは Accept の無い
    # リクエストに 403 を返すようになり（2026-11-08〜）、Python は 403 を「全面禁止」と
    # 解釈するため、許可されているのに Disallow と誤判定して止まっていた。
    # 自前で取得し、正直な UA と標準的な Accept ヘッダを付けてから中身を解析する。
    rp = RobotFileParser()
    rp.set_url(ROBOTS_URL)
    req = urllib.request.Request(
        ROBOTS_URL, headers={"User-Agent": UA_NAME, "Accept": "text/plain,*/*"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            body = res.read().decode("utf-8", errors="replace")
        rp.parse(body.splitlines())
        _robots_allowed = rp.can_fetch(UA_NAME, f"{BASE_URL}/shop/")
        if not _robots_allowed:
            log.error(
                f"❌ robots.txt により /shop/ へのアクセスは Disallow されています。"
                f"処理を中断します。"
            )
    except urllib.error.HTTPError as e:
        # 中身を読めない＝方針を確認できないので安全側で止める。
        # 「Disallow」とは原因が違うため、ステータスコードを明記して区別する。
        log.error(
            f"❌ robots.txt を取得できませんでした（HTTP {e.code}）。"
            f"クロール方針を確認できないため処理を中断します。"
        )
        _robots_allowed = False
    except Exception as e:
        log.warning(f"robots.txt 取得失敗（ネットワーク等）: {e} → 続行します")
        _robots_allowed = True

    return _robots_allowed


# ──────────────────────────────────────────────────────────
# レート制限に従ってページを開く
# ──────────────────────────────────────────────────────────
class RateLimitExceeded(Exception):
    """サイトのレート制限（429/503）が、待っても解除されなかった。実行全体を中止する。"""


async def goto_polite(page: Page, url: str):
    """
    page.goto のラッパー。サイトがレート制限（HTTP 429 / 503）を返したら、Retry-After
    （無ければ RATE_LIMIT_BACKOFF_SEC の順）だけ待って再試行する。
    制限は「速度を落としてほしい」というサイトの意思表示なので回避はせず、
    待っても解除されなければ RateLimitExceeded で止める。
    """
    for attempt, backoff in enumerate([*RATE_LIMIT_BACKOFF_SEC, None], 1):
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        status = resp.status if resp else None
        if status not in (429, 503):
            return resp
        if backoff is None:
            raise RateLimitExceeded(f"{url} が HTTP {status} のまま解除されません（{attempt}回試行）")
        retry_after = (resp.headers.get("retry-after") or "").strip()
        wait = min(int(retry_after), RATE_LIMIT_MAX_WAIT_SEC) if retry_after.isdigit() else backoff
        log.warning(
            f"  HTTP {status}（レート制限）: {wait} 秒待って再試行します"
            f"（{attempt}/{len(RATE_LIMIT_BACKOFF_SEC)}）"
        )
        await asyncio.sleep(wait)


# ──────────────────────────────────────────────────────────
# エリア一覧ページの読み取り（ネットワークを使わない部分。tools/cloud/check.py で見本テストする）
# ──────────────────────────────────────────────────────────
SHOP_LINK_RE   = re.compile(r"/shop/(\d{3,})/")
COUNT_RE       = re.compile(r"(\d+)\s*件見つかりました")
NOT_FOUND_TEXT = "見つかりませんでした"
NEWS_HEADING   = "新店舗・リニューアル店舗"


def parse_area_html(html: str) -> tuple[list[str], int | None, bool]:
    """
    エリア一覧の HTML から (一覧の店舗ID, 画面の件数表示「N件見つかりました」, 「見つかりませんでした」表示の有無) を返す。
    ページ共通の「新店舗・リニューアル店舗」欄（/shop/211/ など。どのエリアにも出る）は取り除いてから数える。
    （「料金を確認する」リンク /shop/ID/#price だけを数える方式は、2026-12-25 のフル実行で大阪などの
      大きいエリアの一部の店を拾えなかったため、店名の見出しなど /shop/ID/ のリンク全体を数える。）
    """
    soup = BeautifulSoup(html, "lxml")
    for h in soup.find_all(["h2", "h3"]):
        if NEWS_HEADING in h.get_text():
            (h.parent or h).decompose()
    ids: list[str] = []
    for a_tag in soup.find_all("a", href=True):
        m = SHOP_LINK_RE.search(a_tag["href"])
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    m = COUNT_RE.search(soup.get_text(" ", strip=True))
    shown = int(m.group(1)) if m else None
    not_found = any(NOT_FOUND_TEXT in (img.get("alt") or "") for img in soup.find_all("img")) \
        or NOT_FOUND_TEXT in soup.get_text()
    return ids, shown, not_found


# ──────────────────────────────────────────────────────────
# 全店舗URL収集（Playwright版: 一覧ページもCSRのため）
# ──────────────────────────────────────────────────────────
async def collect_all_shop_urls(page: Page) -> list[dict]:
    """
    エリア別一覧ページ（/shop/result/?a=N）から全店舗のURLとIDを収集する。
    一覧ページもNext.js/CSR構成のため Playwright で JS 描画後に DOM を取得する。

    待機戦略（scrape_shop_pw と統一。取りこぼし防止が目的）:
      1. domcontentloaded で確実に遷移する。networkidle は解析タグ等で常時通信が走り
         idle に到達せずタイムアウトし、その except でエリアが丸ごとスキップされて
         そのエリアの全店舗が欠落する原因になるため、goto の待機条件には使わない。
      2. networkidle は短時間ベストエフォート、店舗リンク出現待ちを本命の完了判定にする。
      3. リンク0件のエリアは一時的な描画遅延の可能性があるため数回リトライする。
         リトライしても0件なら該当なし or 恒常的失敗とみなす（推測しない）。
    """
    LIST_TIMEOUT      = 12_000   # 一覧の描画待ちの最大（ms）
    LIST_SLEEP_SEC    = 6.0      # エリア間ウェイト（秒）。レート制限対策で 2.5→6 秒
    LIST_MAX_ATTEMPTS = 4        # 0件・件数不一致のエリアの試行回数（取りこぼし防止）
    RETRY_SLEEP_SEC   = [10, 30, 60]   # リトライ間ウェイト（秒）。一覧のデータ取得が制限で空になることがあるため長めに
    # 一覧の件数表示（「N件見つかりました」）か「見つかりませんでした」が出るまで待つ。
    # ページ共通の「新店舗・リニューアル店舗」欄（/shop/211/ など）のリンクでは待ちが終わらないようにする
    # （2026-12-20 に滋賀・兵庫の神戸市以外・大分が空のまま0件扱いになった原因）。
    RESULT_READY_SEL  = "text=/件見つかりました|見つかりませんでした/"

    async def fetch_area(url: str) -> tuple[list[str], int | None, bool]:
        """1エリアのページを描画し、(一覧の店舗ID, 画面の件数表示, 「見つかりませんでした」表示の有無) を返す。"""
        await goto_polite(page, url)   # 429 は待って再試行
        try:
            await page.wait_for_load_state("networkidle", timeout=8_000)
        except PWTimeout:
            pass
        try:
            await page.wait_for_selector(RESULT_READY_SEL, timeout=LIST_TIMEOUT)
        except PWTimeout:
            pass
        await asyncio.sleep(1.0)
        return parse_area_html(await page.content())

    shops: dict[str, dict] = {}
    global INCOMPLETE_AREAS
    INCOMPLETE_AREAS = []

    for area_id in AREA_IDS:
        url = RESULT_URL.format(area_id=area_id)
        log.info(f"エリア a={area_id} 取得中: {url}")

        ids: list[str] = []
        shown: int | None = None
        not_found = False
        for attempt in range(1, LIST_MAX_ATTEMPTS + 1):
            try:
                ids, shown, not_found = await fetch_area(url)
            except RateLimitExceeded:
                raise
            except Exception as e:
                log.warning(f"  a={area_id} 取得失敗 (試行 {attempt}/{LIST_MAX_ATTEMPTS}): {e}")
                ids, shown, not_found = [], None, False
            # 件数表示と一覧の数が合えば完了
            if ids and shown == len(ids):
                break
            if attempt < LIST_MAX_ATTEMPTS:
                wait = RETRY_SLEEP_SEC[min(attempt - 1, len(RETRY_SLEEP_SEC) - 1)]
                log.warning(
                    f"  a={area_id}: 一覧 {len(ids)} 件 / 件数表示 {shown}"
                    f"{'（「見つかりませんでした」表示）' if not_found else ''}"
                    f" → {wait} 秒待ってリトライ ({attempt}/{LIST_MAX_ATTEMPTS})"
                )
                await asyncio.sleep(wait)

        count_before = len(shops)
        for sid in ids:
            if sid not in shops:
                shops[sid] = {"shop_id": sid, "url": f"{BASE_URL}/shop/{sid}/"}
        if ids and shown == len(ids):
            log.info(f"  → {len(ids)} 件（件数表示と一致） / 新規 {len(shops) - count_before} 件 / 累計 {len(shops)} 店舗")
        else:
            # 一覧が空・不一致のエリアは記録する。既存データにある店舗は main_async で店舗ページを直接取りに行く
            INCOMPLETE_AREAS.append(area_id)
            log.warning(
                f"  a={area_id}: 一覧を取り切れませんでした（一覧 {len(ids)} 件 / 件数表示 {shown}）。"
                f"既存データの店舗は店舗ページを直接確認します"
            )

        await asyncio.sleep(LIST_SLEEP_SEC)

    result = sorted(shops.values(), key=lambda x: x["shop_id"])
    log.info(f"✅ 全 {len(result)} 店舗のURLを収集しました")
    return result


# ──────────────────────────────────────────────────────────
# 基本情報の抽出
# ──────────────────────────────────────────────────────────
def extract_basic_info(soup: BeautifulSoup, url: str) -> dict:
    info = {"url": url, "name": None, "prefecture": None, "address": None, "phone": None}

    # [Fix 1] 店舗名: クラス名 shopinfo__heading で特定し、空のh1を取得しないようにする。
    # クラス名で見つからない場合のみ汎用h1にフォールバック。
    h1 = soup.find("h1", class_="shopinfo__heading")
    if not h1:
        h1 = soup.find("h1")
    if h1:
        name = h1.get_text(strip=True)
        if name:
            info["name"] = name

    # 住所・都道府県・電話: 〒 を含む要素
    for elem in soup.find_all(string=re.compile(r"〒")):
        text = elem.parent.get_text(" ", strip=True) if elem.parent else str(elem)
        info["address"] = text
        m = PREF_RE.search(text)
        if m:
            info["prefecture"] = m.group(1)
        break

    # 電話番号
    for elem in soup.find_all(string=re.compile(r"0\d{1,4}[-ー]\d{2,4}[-ー]\d{4}")):
        m = re.search(r"0\d{1,4}[-ー]\d{2,4}[-ー]\d{4}", str(elem))
        if m:
            info["phone"] = m.group(0)
            break

    return info


# ──────────────────────────────────────────────────────────
# 料金表の抽出（保守ポイント: サイト変更時はここを修正）
# ──────────────────────────────────────────────────────────
def extract_price_table(soup: BeautifulSoup) -> list[dict]:
    results: list[dict] = []

    # ── 料金表の見出しを探す ───────────────────────────────
    price_heading = None
    
    # 1. id="price" の div を探す（これが一番確実）
    price_section = soup.find("div", id="price")
    
    if price_section:
        # id="price" があれば、その中の h3 などを起点にする
        price_heading = price_section.find(["h2", "h3", "h4", "h5", "div"])
    else:
        # 念のため、imgのalt属性に「料金表」が含まれる見出しも探す（変更不可）
        for tag in soup.find_all(["h2", "h3", "h4", "h5"]):
            img = tag.find("img")
            if img and "料金表" in img.get("alt", ""):   # ← 変更不可
                price_heading = tag
                break
            elif "料金表" in tag.get_text():
                price_heading = tag
                break

    if not price_heading:
        log.warning("料金表セクションが見つかりませんでした")
        return results

    # ── 見出し以降〜次の大見出しまでのテーブルを収集 ──────
    tables: list = []
    for sibling in price_heading.find_next_siblings():
        if sibling.name in ["h2", "h3", "h4"] and any(
            kw in sibling.get_text()
            for kw in ["飲み放題コース", "フードメニュー", "機種", "求人"]
        ):
            break
        if sibling.name == "table":
            tables.append(sibling)
        else:
            tables.extend(sibling.find_all("table"))

    # フォールバック: スーパージャンカラ系（105/106/251/253 等）は div#price 直下が
    # 全体を包む div.container 1つで、起点の兄弟要素が存在せず表を1つも拾えない。
    # 兄弟走査で0件のときだけ div#price 配下の表を全件対象にする（通常店の挙動は不変）。
    # なおスーパージャンカラ系の <table> は1名料金だけで、通常料金は div の格子で
    # 描画されている（後段の _extract_sjk_price_grid で読む）。
    if not tables and price_section:
        tables = price_section.find_all("table")

    # ── 各テーブルを解析 ────────────────────────────────────
    for table in tables:
        rows = table.find_all("tr")
        if not rows:
            continue

        # 1名利用時の料金表（「1名様は追加料金が発生する時間帯がございます」の下）は
        # .hitokara_cnt 内にある。通常料金と混ぜないよう行に印を付ける。
        solo = table.find_parent(class_="hitokara_cnt") is not None
        period = _period_of(table)

        # ヘッダー行
        headers = [c.get_text(strip=True) for c in rows[0].find_all(["th", "td"])]
        if not headers:
            continue

        section_name = headers[0]

        # 会員カラムの位置を「右端からのオフセット」で持つ。
        # 見出し行の先頭セルは colspan=2（プラン名＋曜日の上）、各プランの1行目は
        # プラン名(rowspan)＋曜日＋料金の7セル、2行目以降は曜日＋料金の6セルになる。
        # 見出しの位置（左から）で読むと1行目だけ1列ずれるため、料金は常に行末に
        # 並ぶことを利用して右端基準で読む。
        col_idx: dict[str, int | None] = {
            col: (len(headers) - headers.index(col) if col in headers else None)
            for col in MEMBER_COLS
        }
        # 会員カラムが1列も見つからない → 料金外テーブルをスキップ
        if not any(v is not None for v in col_idx.values()):
            continue

        current_plan: str | None = None

        for row in rows[1:]:
            cells = row.find_all(["th", "td"])
            texts = [c.get_text(strip=True) for c in cells]
            if len(texts) < 2 or not any(texts):
                continue

            col0 = texts[0]
            col1 = texts[1] if len(texts) > 1 else ""

            # ── プラン名 / 日タイプ 判定 ─────────────────
            # DAY_TYPE_RE に完全一致 → 日タイプ行（プラン名は前行を引き継ぐ）
            # それ以外 → 最初のセルがプラン名
            if col0 and not DAY_TYPE_RE.fullmatch(col0):
                # [Fix 2] 数字のみのセルはプラン名として扱わずスキップ
                # （colspan区切り行・注意書き行の誤解析を防ぐ）
                if NUMERIC_ONLY_RE.fullmatch(col0):
                    log.debug(f"数字のみのプラン名をスキップ: '{col0}'")
                    continue
                current_plan = col0
                plan_name    = col0
                day_type     = col1
            else:
                plan_name = current_plan or "不明"
                day_type  = col0 if DAY_TYPE_RE.fullmatch(col0) else col1

            if not plan_name or not day_type:
                continue

            # ── 価格抽出 ─────────────────────────────────
            prices: dict[str, int | None] = {}
            for col_name, offset in col_idx.items():
                if offset is None or offset > len(texts):
                    prices[col_name] = None
                    continue
                raw = re.sub(r"[¥￥,\s]", "", texts[-offset])
                m   = re.fullmatch(r"\d+", raw)
                prices[col_name] = int(m.group()) if m else None

            results.append({
                "section":  section_name,
                # 空白の有無が店・表で揺れるため除いて揃える（1名料金の表と照合するため）
                "plan":     re.sub(r"\s+", "", plan_name),
                "day_type": day_type,
                **prices,
                "solo":     solo,
                "period":   period,
            })

    if price_section:
        results.extend(_extract_sjk_price_grid(price_section))

    return _dedupe_rows(results)


_TAB_LABEL_CLASS = re.compile(r"PriceTab$")          # 期間タブの見出し（PriceTab / HitokaraPriceTab）
_TAB_CONTENT_CLASS = re.compile(r"PriceTab-content$")  # 期間タブの中身（PriceTab-content / HitokaraPriceTab-content）


def _period_of(el) -> str:
    """
    料金表が属する期間タブの見出し（例: 「1/3まで」「1/4以降」）を返す。タブが無ければ ""。
    店舗ページは期間ごとにタブ（div.PriceTab_wrap > div.PriceTabs > div.PriceTab と
    div.PriceTab-content。1名料金は Hitokara〜 の同じ形）で表を切り替えており、
    HTML には全タブの表が入っている（2026-12-25 に 062/105/279 の HTML で確認）。
    期間を記録しないと同じプランの行が期間の数だけ重なる。
    """
    content = el.find_parent(lambda t: any(_TAB_CONTENT_CLASS.search(c) for c in t.get("class", [])))
    if not content or not content.parent:
        return ""
    wrap = content.parent
    contents = [c for c in wrap.find_all(recursive=False)
                if any(_TAB_CONTENT_CLASS.search(x) for x in c.get("class", []))]
    labels = [t for t in wrap.find_all(True)
              if any(_TAB_LABEL_CLASS.search(x) for x in t.get("class", []))
              and not t.find_parent(lambda p: p in contents)]
    try:
        idx = contents.index(content)
    except ValueError:
        return ""
    if idx >= len(labels):
        return f"期間{idx + 1}"
    text = re.sub(r"\s+", "", labels[idx].get_text(" ", strip=True))
    return re.sub(r"の(1名様)?料金$", "", text) or f"期間{idx + 1}"


def _dedupe_rows(rows: list[dict]) -> list[dict]:
    """全く同じ行（期間・1名・区分・プラン・曜日・料金がすべて同じ）を1行にする。"""
    seen, out = set(), []
    for r in rows:
        key = tuple(sorted(r.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _sjk_section_name(body) -> str:
    """
    スーパージャンカラ系の格子の区分名（例: 昼ドリンク飲み放題）を返す。
    格子は時間帯ごとのブロック（div.sjkprice）にまとまっており、ブロック先頭のプラン見出しが
    「昼」「夜」「深夜」「朝フリータイム」のように時間帯で始まる。通常店の表の見出しや
    1名料金の表の見出しと揃うよう、ブロック単位で「時間帯＋ドリンク飲み放題」にする。
    """
    block = body.find_parent("div", class_="sjkprice")
    head = block.select_one(".sjkprice__header--title") if block else None
    if not head:
        return ""
    first = head.find("span")
    m = re.match(r"(深夜|夕方|朝|昼|夜)", first.get_text(strip=True) if first else "")
    drink = head.select_one(".drink-suggest")
    return (m.group(1) if m else "") + (drink.get_text(strip=True) if drink else "")


def _extract_sjk_price_grid(price_section) -> list[dict]:
    """
    スーパージャンカラ系の通常料金（<table> ではなく div の格子）を読む。

    1プラン = div.sjkprice__body で、子は次の3つ:
      - .sjkprice__wrapper--header : 会員区分の見出し（店により5列 or「会員・一般」の2列）
      - .sjkprice__wrapper--course : 先頭がプラン名(.sjkprice__cell--course)、続いて曜日セル
      - .sjkprice__wrapper--price  : 料金セル。曜日ごとに見出しの列数ぶん並ぶ（行優先）
    区分名（例: 昼ドリンク飲み放題）は時間帯ブロック単位で付ける（_sjk_section_name）。
    """
    results: list[dict] = []
    for body in price_section.select(".sjkprice__body"):
        if body.find_parent(class_="hitokara_cnt"):
            continue  # 1名料金側は <table> で読むので、ここでは通常料金だけ

        headers = [c.get_text(strip=True) for c in body.select(".sjkprice__wrapper--header .sjkprice__cell")]
        course_wrap = body.select_one(".sjkprice__wrapper--course")
        price_cells = body.select(".sjkprice__wrapper--price .sjkprice__cell--price")
        if not headers or not course_wrap:
            continue
        course_cell = course_wrap.select_one(".sjkprice__cell--course")
        if not course_cell:
            continue
        # 表側（<table>）と同じく空白を除き、1名料金の表と照合できるようにする
        plan_name = re.sub(r"\s+", "", course_cell.get_text(strip=True))
        days = [c.get_text(strip=True) for c in course_wrap.find_all("div", recursive=False)
                if c is not course_cell]
        if not days or len(price_cells) != len(headers) * len(days):
            log.warning(f"料金格子の形が想定外のためスキップ: {plan_name}")
            continue

        section_name = _sjk_section_name(body)
        period = _period_of(body)
        for di, day in enumerate(days):
            row_cells = price_cells[di * len(headers):(di + 1) * len(headers)]
            by_col = {h: c.get_text(strip=True) for h, c in zip(headers, row_cells)}
            prices: dict[str, int | None] = {}
            for col in MEMBER_COLS:
                raw = re.sub(r"[¥￥,\s]", "", by_col.get(col, ""))
                prices[col] = int(raw) if re.fullmatch(r"\d+", raw) else None
            results.append({
                "section":  section_name,
                "plan":     plan_name,
                "day_type": day,
                **prices,
                "solo":     False,
                "period":   period,
            })
    return results

# ──────────────────────────────────────────────────────────
# Playwright で1店舗をスクレイプ（非同期）
# ──────────────────────────────────────────────────────────
async def scrape_shop_pw(page: Page, shop_id: str, save_html_dir: Path | None = None) -> dict:
    url = SHOP_URL_TEMPLATE.format(shop_id=shop_id)
    base = {
        "shop_id":    shop_id,
        "url":        url,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        # ページ遷移 —— まず domcontentloaded で確実に遷移する。
        # （networkidle を goto の待機条件にすると、解析タグ等で常時通信が走る
        #  ページでは永久に idle にならずタイムアウトする。263/269 がこれに該当。）
        await goto_polite(page, url)   # 429 は待って再試行（解除されなければ実行中止）

        # JS完了の目安として networkidle をベストエフォートで待つ（失敗しても続行）
        try:
            await page.wait_for_load_state("networkidle", timeout=8_000)
        except PWTimeout:
            pass

        # 料金表テーブルが現れるまで待機（最大 PRICE_TABLE_TIMEOUT ms）—— これが本命の完了判定
        try:
            await page.wait_for_selector("table", timeout=PRICE_TABLE_TIMEOUT)
        except PWTimeout:
            log.warning(f"[{shop_id}] table が時間内に描画されませんでした")

        # JS描画が完全に落ち着くまで追加で少し待つ
        await asyncio.sleep(1.5)

        html  = await page.content()
        if save_html_dir:
            save_html_dir.mkdir(parents=True, exist_ok=True)
            (save_html_dir / f"shop_{shop_id}.html").write_text(html, encoding="utf-8")
        soup  = BeautifulSoup(html, "lxml")
        basic = extract_basic_info(soup, url)
        prices = extract_price_table(soup)

        status = "OK" if prices else "PARSE_ERROR"
        log.info(
            f"[{shop_id}] {basic.get('name','?')} ({basic.get('prefecture','?')}) "
            f"→ {status} / {len(prices)} 行"
        )
        return {**base, "status": status, **basic, "price_table": prices}

    except RateLimitExceeded:
        raise
    except Exception as e:
        log.error(f"[{shop_id}] スクレイプ失敗: {e}")
        return {**base, "status": "FETCH_ERROR", "price_table": []}


# ──────────────────────────────────────────────────────────
# メイン（非同期）
# ──────────────────────────────────────────────────────────
async def main_async(shop_list_hint: list[dict] | None, merge: bool = False,
                     save_html_dir: Path | None = None):
    """
    shop_list_hint:
      - None          → Playwright でエリア一覧を巡回して全店舗URLを収集してから取得
      - list[dict]    → 収集済みリスト（--shop-ids 指定時）をそのまま使用
    merge:
      - False → 取得結果で data/shops_data.json を全置換（全件スクレイプ時）
      - True  → 取得結果を既存JSONに shop_id でマージ（特定店舗の再取得時。
                既存データを消さずに該当店舗だけ更新する）
    """
    OUTPUT_DIR.mkdir(exist_ok=True)
    baseline = _dataset_counts()   # 実行前の既存データ（フル実行の安全装置の基準）
    all_data: list[dict] = []
    dropped_unlisted: list[str] = []
    ok_count = error_count = 0

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",           # GitHub Actions / Docker 環境で必要
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ],
        )
        ctx = await browser.new_context(
            user_agent=BROWSER_UA,
            locale="ja-JP",
            extra_http_headers={"Accept-Language": "ja-JP,ja;q=0.9"},
        )
        page = await ctx.new_page()

        # 画像・フォント・メディアをブロック（高速化・帯域節約）
        await page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )

        # ── フェーズ1: 全店舗URLの収集（--shop-ids 未指定時のみ） ──────
        if shop_list_hint is None:
            log.info("=== フェーズ1: 全店舗URL収集（Playwright） ===")
            shop_list = await collect_all_shop_urls(page)
            if not shop_list:
                log.error("店舗URLを1件も収集できませんでした。処理を中断します。")
                await browser.close()
                return []
            # 一覧に出なかったが既存データにある店舗も、店舗ページを直接確認する。
            # 一覧が一時的に空になったエリアの店舗が丸ごと消えるのを防ぐ（2026-12-20 に19店が消えた）。
            # 店舗ページが正常に読めればそのまま残し、読めなければ閉店などとみなして外す。
            listed = {x["shop_id"] for x in shop_list}
            extra = [sid for sid in _existing_ok_ids() if sid not in listed]
            if extra:
                log.warning(
                    f"一覧に出なかった既存店舗 {len(extra)} 件の店舗ページを直接確認します: {' '.join(extra)}"
                    f"（一覧を取り切れなかったエリア: {INCOMPLETE_AREAS or 'なし'}）"
                )
                shop_list = shop_list + [
                    {"shop_id": sid, "url": SHOP_URL_TEMPLATE.format(shop_id=sid), "unlisted": True}
                    for sid in extra
                ]
        else:
            shop_list = shop_list_hint
            log.info(f"=== フェーズ1: スキップ（{len(shop_list)} 店舗を直接指定） ===")

        log.info(f"=== フェーズ2: 料金表取得（{len(shop_list)} 店舗） ===")

        for i, shop in enumerate(shop_list, 1):
            sid = shop["shop_id"]
            log.info(f"[{i}/{len(shop_list)}] 店舗ID: {sid}")

            record = await scrape_shop_pw(page, sid, save_html_dir=save_html_dir)
            if shop.get("unlisted") and record["status"] != "OK":
                # 一覧にも無く、店舗ページも読めない → 閉店などとみなして新しいデータから外す
                log.warning(f"[{sid}] 一覧に無く店舗ページも読めないため、データから外します（{record['status']}）")
                dropped_unlisted.append(sid)
                error_count += 1
                if i < len(shop_list):
                    await asyncio.sleep(SLEEP_SEC)
                continue
            all_data.append(record)

            if record["status"] == "OK":
                ok_count += 1
            else:
                error_count += 1

            # 途中保存（10件ごと）。フル実行でも途中は「既存へのマージ」で保存し、
            # 中断しても既存データが途中までの分で置き換わらないようにする。
            if i % 10 == 0:
                _save(all_data, merge=True)
                log.info(f"  中間保存: {i} 件完了")

            # 次のリクエストまで待機
            if i < len(shop_list):
                await asyncio.sleep(SLEEP_SEC)

        await browser.close()

    # フル実行の安全装置: 一部しか取れなかった結果で全体を置き換えない
    if not merge:
        problem = _degraded_crawl_reason(all_data, baseline)
        if problem:
            _save(all_data, merge=True)   # 取れた分だけ既存へマージ（上書きはしない）
            log.error(f"❌ {problem}。既存データの置き換えを中止しました（取得できた分のみ既存データへマージ）。")
            raise SystemExit(1)

    if INCOMPLETE_AREAS:
        log.warning(f"一覧を取り切れなかったエリア: {INCOMPLETE_AREAS}（その地域の新店は次回以降に入ります）")
    if dropped_unlisted:
        log.warning(f"一覧に無く店舗ページも読めなかったため外した店舗: {dropped_unlisted}")
    saved_total = _save(all_data, merge=merge)
    log.info(
        f"\n{'='*55}\n"
        f"✅ 完了: 取得 {len(all_data)} 店舗"
        f"{f'（既存にマージ → 全 {saved_total} 店舗）' if merge else ''}\n"
        f"   OK: {ok_count} / エラー: {error_count}\n"
        f"   保存先: {OUTPUT_FILE}\n"
        f"{'='*55}"
    )
    return all_data


def _existing_ok_ids() -> list[str]:
    """既存データで status=OK の店舗ID（ファイルが無ければ空）。"""
    if not OUTPUT_FILE.exists():
        return []
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            existing = json.load(f)
    except Exception:
        return []
    return sorted(str(s.get("shop_id")) for s in existing if s.get("status") == "OK" and s.get("shop_id"))


def _dataset_counts() -> tuple[int, int]:
    """既存データの（店舗数, OK 店舗数）。ファイルが無ければ (0, 0)。"""
    if not OUTPUT_FILE.exists():
        return 0, 0
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            existing = json.load(f)
    except Exception:
        return 0, 0
    return len(existing), sum(1 for s in existing if s.get("status") == "OK")


def _degraded_crawl_reason(data: list[dict], baseline: tuple[int, int]) -> str | None:
    """フル実行の結果が実行前より大きく欠けていれば、その理由を返す（問題なければ None）。"""
    prev_total, prev_ok = baseline
    new_total = len(data)
    new_ok = sum(1 for s in data if s.get("status") == "OK")
    if prev_total and new_total < prev_total * MIN_FULL_CRAWL_RATIO:
        return f"取得できた店舗数が実行前の {prev_total} 店から {new_total} 店に減っています"
    if prev_ok and new_ok < prev_ok * MIN_FULL_CRAWL_RATIO:
        return f"OK の店舗数が実行前の {prev_ok} 店から {new_ok} 店に減っています"
    return None


def _save(data: list[dict], merge: bool = False) -> int:
    """
    data を docs/data/shops_data.json に保存する。
    merge=True かつ既存ファイルがある場合は shop_id 単位でマージし、
    今回取得分だけを上書き更新する（他店舗は温存）。
    ただし取得に失敗した店舗（OK 以外）で、既存の OK データを消すことはしない。
    戻り値は保存後の総店舗数。
    """
    OUTPUT_DIR.mkdir(exist_ok=True)

    if merge and OUTPUT_FILE.exists():
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception as e:
            log.warning(f"既存JSONの読み込みに失敗（マージをスキップし全置換）: {e}")
            existing = []
        by_id: dict[str, dict] = {s.get("shop_id"): s for s in existing}
        for rec in data:
            old = by_id.get(rec.get("shop_id"))
            if old and old.get("status") == "OK" and rec.get("status") != "OK":
                continue   # 一時的な失敗で良いデータを壊さない（前回の OK を残す）
            by_id[rec.get("shop_id")] = rec   # 今回取得分で上書き／追加
        out = sorted(by_id.values(), key=lambda x: str(x.get("shop_id")))
    else:
        # 全置換でも、今回取れなかった店舗（OK 以外）が前回 OK なら前回のデータを残す
        old_ok: dict[str, dict] = {}
        if OUTPUT_FILE.exists():
            try:
                with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                    old_ok = {s.get("shop_id"): s for s in json.load(f) if s.get("status") == "OK"}
            except Exception:
                old_ok = {}
        out = [
            old_ok[rec.get("shop_id")] if rec.get("status") != "OK" and rec.get("shop_id") in old_ok else rec
            for rec in data
        ]

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return len(out)


# ──────────────────────────────────────────────────────────
# エントリーポイント
# ──────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="ジャンカラ料金表スクレイパー（Playwright版）")
    parser.add_argument(
        "--shop-ids", nargs="*",
        help="特定の店舗IDのみ処理（例: --shop-ids 062 176）。"
             "この場合、結果は既存JSONに shop_id でマージされる（他店舗は温存）。"
    )
    parser.add_argument(
        "--no-merge", action="store_true",
        help="--shop-ids 指定時でもマージせず全置換する（通常は使わない。"
             "既存データを消すため注意）。"
    )
    parser.add_argument(
        "--save-html", metavar="DIR",
        help="取得した店舗ページの HTML を DIR に保存する（パーサ修正の調査用。リポジトリには入れない）。"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="店舗URL収集のみ。料金取得はスキップ。"
    )
    args = parser.parse_args()

    # robots.txt チェック（プログラム起動時に1回）
    if not check_robots_once():
        raise SystemExit(1)

    # 対象店舗リストを決定
    # --shop-ids 指定時のみ事前にリストを組み立て、それ以外は main_async 内で収集
    if args.shop_ids:
        # 店舗IDは URL とデータにそのまま入るため、一覧収集と同じ「3桁以上の数字」に限る
        invalid = [sid for sid in args.shop_ids if not re.fullmatch(r"\d{3,}", sid)]
        if invalid:
            parser.error(f"--shop-ids は3桁以上の数字で指定してください（不正な値: {invalid}）")
        shop_list_hint: list[dict] | None = [
            {"shop_id": sid, "url": SHOP_URL_TEMPLATE.format(shop_id=sid)}
            for sid in args.shop_ids
        ]
        log.info(f"指定店舗のみ処理: {args.shop_ids}")
    else:
        shop_list_hint = None   # main_async 内で Playwright を使って収集

    if args.dry_run:
        # dry-run 時は URL 収集だけ行って表示（料金取得なし）
        async def _dry():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True, args=["--no-sandbox","--disable-dev-shm-usage","--disable-gpu"])
                ctx  = await browser.new_context(user_agent=BROWSER_UA, locale="ja-JP")
                page = await ctx.new_page()
                result = await collect_all_shop_urls(page)
                await browser.close()
                return result
        collected = asyncio.run(_dry())
        log.info(f"[Dry Run] {len(collected)} 店舗を収集。料金取得はスキップ。")
        print(json.dumps(collected, ensure_ascii=False, indent=2))
        return

    # --shop-ids 指定時は既存JSONへマージ（全件スクレイプ時は全置換）
    merge = bool(args.shop_ids) and not args.no_merge
    try:
        asyncio.run(main_async(shop_list_hint, merge=merge,
                               save_html_dir=Path(args.save_html) if args.save_html else None))
    except RateLimitExceeded as e:
        # 途中まで取れた分は10件ごとの中間保存で既存データへマージ済み。全体の置き換えはしない
        log.error(f"❌ サイトのレート制限が解除されないため中止しました: {e}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()