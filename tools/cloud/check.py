"""
クラウドでもPCでも動く、ネットワークを使わない点検。
  python tools/cloud/check.py          （リポジトリの一番上のフォルダで動かす）
1. scraper.py を読み込み、料金表のパーサを小さな見本の HTML で動かす
2. docs/app.js の構文を node で確かめる（node が無ければ飛ばす）
3. docs/data/shops_data.json の件数・都道府県別の店舗数・状態・取得日時・重複行を表示する
"""
import collections
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
ok = True

# 1. パーサの見本テスト（各プランの1行目が7セル、2行目以降が6セルになる形）
from bs4 import BeautifulSoup  # noqa: E402
import scraper  # noqa: E402

SAMPLE = """
<div id="price"><h3>料金表</h3><div><table>
<tr><th colspan="2">昼ドリンク飲み放題</th><th>学生会員</th><th>学生</th><th>会員</th><th>シニア</th><th>一般</th></tr>
<tr><td rowspan="2">昼フリータイム 10時～19時</td><td>平日</td><td>¥1,580</td><td>¥1,880</td><td>¥1,680</td><td>¥1,680</td><td>¥1,980</td></tr>
<tr><td>金土日祝祝前</td><td>¥1,780</td><td>-</td><td>¥1,880</td><td>¥1,880</td><td>¥2,180</td></tr>
</table></div></div>
"""
rows = scraper.extract_price_table(BeautifulSoup(SAMPLE, "lxml"))
want = [("平日", 1580, 1880, 1980), ("金土日祝祝前", 1780, None, 2180)]
got = [(r["day_type"], r["学生会員"], r["学生"], r["一般"]) for r in rows]
if got == want and all(r["plan"] == "昼フリータイム10時～19時" and r["period"] == "" for r in rows):
    print("1. パーサの見本テスト: OK")
else:
    ok = False
    print(f"1. パーサの見本テスト: NG 期待 {want} / 結果 {got}")

# 1a. 期間タブ（「1/3まで」「1/4以降」）の表に期間を付ける。全く同じ行は1行にする
TABS = """
<div id="price"><h3>料金表</h3><div class="shopinfo__full--white"><div id="PriceTabArea" class="PriceTab_wrap">
<div class="PriceTabs"><div class="PriceTab active"><span>1/3</span>まで の料金</div><div class="PriceTab"><span>1/4</span>以降 の料金</div></div>
<div id="tab1" class="PriceTab-content active"><div class="price_table_area"><table class="price_table">
<tr><th colspan="2">昼ドリンク飲み放題</th><th>学生会員</th><th>学生</th><th>会員</th><th>シニア</th><th>一般</th></tr>
<tr><td>30分</td><td>平日</td><td>¥400</td><td>¥450</td><td>¥420</td><td>¥420</td><td>¥500</td></tr>
<tr><td>30分</td><td>平日</td><td>¥400</td><td>¥450</td><td>¥420</td><td>¥420</td><td>¥500</td></tr>
</table></div></div>
<div id="tab2" class="PriceTab-content"><div class="price_table_area"><table class="price_table">
<tr><th colspan="2">昼ドリンク飲み放題</th><th>学生会員</th><th>学生</th><th>会員</th><th>シニア</th><th>一般</th></tr>
<tr><td>30分</td><td>平日</td><td>¥300</td><td>¥350</td><td>¥320</td><td>¥320</td><td>¥400</td></tr>
</table></div></div>
</div></div></div>
"""
rows = scraper.extract_price_table(BeautifulSoup(TABS, "lxml"))
got = [(r["period"], r["一般"]) for r in rows]
if got == [("1/3まで", 500), ("1/4以降", 400)]:
    print("1a. 期間タブの見本テスト: OK")
else:
    ok = False
    print(f"1a. 期間タブの見本テスト: NG {got}")

# 1b. エリア一覧の読み取り（新店舗欄の /shop/ リンクを数えず、件数表示を読む）
AREA = """
<header><a href="https://jankara.ne.jp/shop/">店舗検索</a></header>
<p><strong>3</strong>件見つかりました！</p>
<ul><li><h3><a href="/shop/231/">石山駅直結店</a></h3><a href="/shop/231/#price">料金を 確認する</a></li>
<li><h3><a href="/shop/171/">草津駅東口店</a></h3><a href="/shop/171/#price">料金を 確認する</a></li>
<li><h3><a href="https://jankara.ne.jp/shop/105/">スーパージャンカラ</a></h3></li></ul>
<div><h2>新店舗・リニューアル店舗</h2><dl><dd><a href="/shop/211/">大街道店</a></dd><dd><a href="/open/282/">星ヶ丘駅前店</a></dd></dl></div>
"""
EMPTY = """
<header><a href="https://jankara.ne.jp/shop/">店舗検索</a></header><ul></ul>
<img alt="ご希望の条件に該当する店舗が見つかりませんでした">
<div><h2>新店舗・リニューアル店舗</h2><dl><dd><a href="/shop/211/">大街道店</a></dd><dd><a href="/shop/109/">道頓堀店</a></dd></dl></div>
"""
a1 = scraper.parse_area_html(AREA)
a2 = scraper.parse_area_html(EMPTY)
if a1 == (["231", "171", "105"], 3, False) and a2 == ([], None, True):
    print("1b. エリア一覧の見本テスト: OK")
else:
    ok = False
    print(f"1b. エリア一覧の見本テスト: NG {a1} / {a2}")

# 2. UI の構文
node = shutil.which("node")
if node:
    r = subprocess.run([node, "--check", str(ROOT / "docs/app.js")], capture_output=True, text=True)
    print("2. docs/app.js の構文:", "OK" if r.returncode == 0 else "NG\n" + r.stderr)
    ok &= r.returncode == 0
else:
    print("2. docs/app.js の構文: node が無いので飛ばした")

# 3. データの要約
data = json.loads((ROOT / "docs/data/shops_data.json").read_text(encoding="utf-8"))
status = collections.Counter(s.get("status") for s in data)
prefs = collections.Counter(s.get("prefecture") for s in data)
times = sorted(s.get("scraped_at", "") for s in data)
dup_shops = 0
for s in data:
    keys = [(r.get("period", ""), r["solo"], r["section"], r["plan"], r["day_type"]) for r in s.get("price_table", [])]
    if len(keys) != len(set(keys)):
        dup_shops += 1
print(f"3. データ: {len(data)} 店 / 状態 {dict(status)} / 取得 {times[0][:16]} 〜 {times[-1][:16]} (UTC)")
print("   都道府県別:", ", ".join(f"{p}{n}" for p, n in prefs.most_common()))
periods = collections.Counter(r.get("period", "") for s in data for r in s.get("price_table", []))
print(f"   同じ期間・プラン・曜日の行が2回以上ある店: {dup_shops} 店 / 期間の見出し: {dict(periods)}")
sys.exit(0 if ok else 1)
