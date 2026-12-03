#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
praktiker_plp.py  -  Pricedge: Praktiker.gr white goods (Λευκές Συσκευές).

Praktiker's robots.txt allows category and product pages (it disallows only
/ajax.aspx, search, /products/sku/, /eng/ and the heating category), and its
terms forbid copying/republishing content, which Pricedge doesn't do. Each
listing page carries the products as data the page itself embeds (SvelteKit):
id, Praktiker code, name, brand, categories, price, sale price, stock message,
photo. One request per listing page, a pause between pages, nothing else.

Run alone to inspect:   py -X utf8 praktiker_plp.py
"""

import re
import sys
import time
import unicodedata

import requests

BASE = "https://www.praktiker.gr"
LISTING = BASE + "/c/leykes-syskeyes-976"          # all white goods, paged (?page=N)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Pricedge/1.0; price monitoring)",
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "el-GR,el;q=0.9",
}
PAUSE = 4.0          # seconds between listing pages
MAX_PAGES = 40       # ~72 products a page; white goods are ~1,100 products

# leaf category / product name -> Pricedge category (most specific first)
_CAT_RULES = [
    ("washer_dryer",    r"ΠΛΥΝΤΗΡΙ[ΟΑ][- ]+ΣΤΕΓΝΩΤΗΡΙ"),
    ("dryer",           r"ΣΤΕΓΝΩΤΗΡΙ"),
    ("washing_machine", r"ΠΛΥΝΤΗΡΙ[ΟΑ] ΡΟΥΧΩΝ"),
    ("dw_bi_45",        r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΠΙΑΤΩΝ.*45|ΠΙΑΤΩΝ.*ΕΝΤΟΙΧΙΖΟΜΕΝ.*45"),
    ("dw_bi_60",        r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΠΙΑΤΩΝ|ΠΙΑΤΩΝ.*ΕΝΤΟΙΧΙΖΟΜΕΝ"),
    ("dw_free_45",      r"ΠΙΑΤΩΝ.*45"),
    ("dw_free_60",      r"ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ"),
    ("built_in",        r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΨΥΓΕΙ|ΨΥΓΕΙ.*ΕΝΤΟΙΧΙΖΟΜΕΝ"),
    ("wine_cooler",     r"ΚΡΑΣΙ|ΟΙΝΟΘΗΚ"),
    ("mini_bar",        r"MINI ?BAR|ΜΙΝΙ ?ΜΠΑΡ|ΜΙΝΙ ΨΥΓΕΙ"),
    ("side_by_side",    r"SIDE BY SIDE|ΝΤΟΥΛΑΠ|FRENCH DOOR|ΠΟΛΥΠΟΡΤ"),
    ("top_mount",       r"ΔΙΠΟΡΤ"),
    ("fridge_freezer",  r"ΨΥΓΕΙΟΚΑΤΑΨΥΚΤ"),
    ("freezer",         r"ΚΑΤΑΨΥΚΤ"),
    ("top_mount",       r"^ΨΥΓΕΙ|ΜΟΝΟΠΟΡΤ"),
    ("microwave",       r"ΜΙΚΡΟΚΥΜΑΤ"),
    ("hood",            r"ΑΠΟΡΡΟΦΗΤΗΡ"),
    ("hob",             r"ΕΣΤΙΕΣ|ΕΣΤΙΑ\b|ΚΕΡΑΜΙΚ.*ΕΣΤΙ|ΕΠΑΓΩΓΙΚ"),
    ("cooker",          r"ΚΟΥΖΙΝ(?!ΑΚΙ)"),
    ("oven",            r"ΦΟΥΡΝ"),
]
_DEPT = {"washing_machine": "laundry", "washer_dryer": "laundry", "dryer": "laundry",
         "dw_free_60": "dishwashing", "dw_free_45": "dishwashing", "dw_bi_60": "dishwashing",
         "dw_bi_45": "dishwashing", "oven": "cooking", "hob": "cooking", "hood": "cooking",
         "microwave": "cooking", "cooker": "cooking"}

_STR = r'"((?:[^"\\]|\\.)*)"'


def fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", str(text or "").upper())
                   if unicodedata.category(c) != "Mn")


def category_of(*texts):
    for t in texts:
        f = fold(t)
        for cat, rx in _CAT_RULES:
            if re.search(rx, f):
                return cat
    return None


def _unesc(s):
    return s.replace('\\"', '"').replace("\\\\", "\\").replace("\\u002F", "/")


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_page(html):
    """The products the listing page embeds, as dicts (raw Praktiker fields)."""
    i = html.rfind("products:[{id:")
    if i < 0:
        return []
    body = html[i:]
    chunks = re.split(r"(?=\{id:\d+,sku:\")", body)[1:]
    out = []
    for c in chunks:
        m = re.match(r'\{id:(\d+),sku:' + _STR + r',name:' + _STR, c)
        if not m:
            continue
        pid, sku, name = m.group(1), _unesc(m.group(2)), _unesc(m.group(3))
        leaf = ""
        for lm in re.finditer(r'\{id:"\d+",name:' + _STR + r',url:' + _STR + r',[^{}]*?leaf:true\}', c):
            leaf = _unesc(lm.group(1))
        key = re.search(r'url_key:' + _STR, c)
        thumb = re.search(r'thumbnail:\{url:' + _STR, c)
        price = re.search(r',price:([\d.]+)', c)
        special = re.search(r',special_price:([\d.]+)', c)
        avail = re.search(r'availability:\{status:' + _STR + r',is_salable:(true|false),online_message:' + _STR, c)
        brand = re.search(r'brand:' + _STR, c)
        low30 = re.search(r'lowest_price_last30_days:([\d.]+)', c)
        killer = "is_killer_price:true" in c[:4000]
        out.append({
            "id": pid, "sku": sku, "name": name, "leaf": leaf,
            "url": BASE + "/" + _unesc(key.group(1)).lstrip("/") if key else "",
            "image": _unesc(thumb.group(1)) if thumb else "",
            "price": _num(price.group(1)) if price else None,
            "special": _num(special.group(1)) if special else None,
            "status": avail.group(1) if avail else "",
            "salable": (avail.group(2) == "true") if avail else None,
            "online_message": _unesc(avail.group(3)) if avail else "",
            "brand": _unesc(brand.group(1)) if brand else "",
            "low30": _num(low30.group(1)) if low30 else None,
            "killer": killer,
        })
    return out


def _stock(p):
    msg = fold(p.get("online_message"))
    if p.get("salable") is False or "ΜΗ ΔΙΑΘΕΣΙΜ" in msg or "ΕΞΑΝΤΛΗΘ" in msg:
        return "OutOfStock"
    if "ΠΑΡΑΓΓΕΛΙ" in msg:
        return "OnOrder"
    if "ΚΑΤΑΣΤΗΜ" in msg and "ΜΟΝΟ" in msg:
        return "StoreOnly"
    if "ΔΙΑΘΕΣΙΜ" in msg or "ΑΜΕΣ" in msg:
        return "InStock"
    return ""


def to_result(p):
    """A Praktiker product -> the backend's result row (same shape as the other shops)."""
    if fold(p.get("leaf")).startswith("ΣΕΤ") or fold(p.get("name")).startswith("ΣΕΤ "):
        return None                      # oven + hob bundles don't compare with single appliances
    cat = category_of(p.get("name"), p.get("leaf"))
    if not cat or not p.get("url"):
        return None
    reg, sale = p.get("price"), p.get("special")
    price = sale if (sale and reg and sale < reg) else (reg or sale)
    if not price:
        return None
    res = {
        "url": p["url"], "site": "praktiker", "name": p["name"], "category": cat,
        "price": price, "success": True, "sku": p["sku"],
        "specs": {"__dept": _DEPT.get(cat, "cooling")},
    }
    if sale and reg and sale < reg:
        res["old_price"] = reg
    st = _stock(p)
    if st:
        res["availability"] = st
    if p.get("image"):
        res["image"] = p["image"]
    if p.get("killer"):
        res["killer_price"] = True
    if p.get("low30"):
        res["lowest_30d"] = p["low30"]
    return res


def collect(log=print, pause=PAUSE, max_pages=MAX_PAGES, session=None):
    """Every white-goods product on Praktiker, page by page. Stops at the first
    empty page, on any error status, or after max_pages."""
    s = session or requests.Session()
    seen, rows = set(), []
    for page in range(1, max_pages + 1):
        url = LISTING if page == 1 else f"{LISTING}?page={page}"
        r = s.get(url, headers=HEADERS, timeout=40)
        if r.status_code != 200:
            log(f"   ! praktiker page {page}: HTTP {r.status_code} - stopping")
            break
        prods = [p for p in parse_page(r.content.decode("utf-8", "replace")) if p["id"] not in seen]
        if not prods:
            break
        for p in prods:
            seen.add(p["id"])
            rows.append(p)
        log(f"   praktiker page {page}: {len(prods)} products")
        time.sleep(pause)
    return rows


if __name__ == "__main__":
    rows = collect()
    res = [to_result(p) for p in rows]
    ok = [r for r in res if r]
    from collections import Counter
    print(f"{len(rows)} products, {len(ok)} mapped to a Pricedge category")
    print(Counter(r["category"] for r in ok).most_common())
    print("unmapped leaf categories:", Counter(p["leaf"] for p, r in zip(rows, res) if not r).most_common(15))
    sys.exit(0)
