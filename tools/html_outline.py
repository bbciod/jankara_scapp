"""
保存した店舗ページの HTML（scraper.py --save-html）から、料金表まわりの構造をログに出す調査用の道具。
  python tools/html_outline.py debug_html/shop_062.html ...
- 期間・1名料金の見出し（「1/3まで の料金」など）の要素と、その祖先のタグ・クラス
- div#price の中の各表の祖先のタグ・クラス（#price まで）と、表の見出し行
"""
import re
import sys

from bs4 import BeautifulSoup

LABEL_RE = re.compile(r"(まで|以降|～|〜).{0,6}の(1名様)?料金")


def chain(el, stop=None, depth=8):
    out = []
    for _ in range(depth):
        if el is None or el is stop or el.name in (None, "[document]"):
            break
        idx = len([s for s in el.find_previous_siblings(el.name)])
        out.append(f"{el.name}{'#' + el['id'] if el.get('id') else ''}"
                   f"{'.' + '.'.join(el.get('class', [])) if el.get('class') else ''}[{idx}]")
        el = el.parent
    return " < ".join(out)


for path in sys.argv[1:]:
    soup = BeautifulSoup(open(path, encoding="utf-8").read(), "lxml")
    price = soup.find("div", id="price")
    print(f"===== {path} (div#price: {'あり' if price else 'なし'})")
    for s in soup.find_all(string=LABEL_RE):
        print("LABEL", repr(s.strip()[:30]), "|", chain(s.parent, depth=6))
    for t in (price.find_all("table") if price else []):
        head = " ".join(c.get_text(" ", strip=True) for c in t.find("tr").find_all(["th", "td"]))[:40] if t.find("tr") else ""
        rows = len(t.find_all("tr"))
        print("TABLE", repr(head), f"rows={rows}", "|", chain(t, stop=price, depth=10))
