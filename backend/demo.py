"""
Anonymised catalogue for the dashboard's demo mode (people waiting for
approval, or anyone who picks "Explore the demo").

Built from the live catalogue so the screens look realistic, but nothing in it
names a real retailer, brand or model:
  - retailers become a / b / c (the dashboard shows Retailer A / B / C)
  - your brands become Alpha / Bravo / Charlie (+ Delta for Hotpoint), every
    other brand a code word by size (Echo, Foxtrot, ...; the long tail shares ten names)
  - model codes are replaced by invented ones (the same real model gets the
    same invented code at every retailer, so cross-shop matching still works)
  - prices and old prices are scaled by a fixed factor per model (0.85-1.15)
  - URLs, images, EAN/MPN/SKU and identifying spec fields are dropped
"""
import hashlib
import re
import time

OWN = {"WHIRLPOOL": "Alpha", "INDESIT": "Bravo", "BEKO": "Charlie", "HOTPOINT": "Delta"}
CODE_WORDS = ["Echo", "Foxtrot", "Golf", "Hotel", "India", "Juliett", "Kilo", "Lima", "Mike", "November",
              "Oscar", "Papa", "Quebec", "Romeo", "Sierra", "Tango", "Uniform", "Victor", "Whiskey", "Yankee",
              "Zulu", "Aurora", "Basalt", "Cedar", "Dune", "Ember", "Fjord", "Garnet", "Harbor", "Iris", "Jade",
              "Karst", "Lumen", "Mesa", "Nimbus", "Onyx", "Pine", "Quartz", "Raven", "Sable", "Tundra", "Umber",
              "Vale", "Willow", "Xenon", "Yarrow", "Zephyr", "Amber", "Birch", "Coral"]
TAIL = "Zephyr"


def _tail(b: str) -> str:
    """Brands beyond the list share the last ten names, spread evenly."""
    return CODE_WORDS[-10 + _h("t|" + b) % 10]
SITE = {"kotsovolos": "a", "plaisio": "b", "public": "c"}
DESC = {
    "fridge_freezer": "Ψυγειοκαταψύκτης", "top_mount": "Δίπορτο Ψυγείο", "side_by_side": "Ντουλάπα",
    "freezer": "Καταψύκτης", "mini_bar": "Mini Bar", "wine_cooler": "Συντηρητής Κρασιών",
    "built_in": "Εντοιχιζόμενο Ψυγείο", "washing_machine": "Πλυντήριο Ρούχων", "washer_dryer": "Πλυντήριο-Στεγνωτήριο",
    "dryer": "Στεγνωτήριο", "oven": "Φούρνος", "hob": "Εστία", "hood": "Απορροφητήρας", "microwave": "Φούρνος Μικροκυμάτων",
    "cooker": "Κουζίνα", "dw_bi_60": "Εντοιχιζόμενο Πλυντήριο Πιάτων 60cm", "dw_bi_45": "Εντοιχιζόμενο Πλυντήριο Πιάτων 45cm",
    "dw_free_60": "Πλυντήριο Πιάτων 60cm", "dw_free_45": "Πλυντήριο Πιάτων 45cm", "dw_compact": "Πλυντήριο Πιάτων Compact",
}
DROP_SPEC = re.compile(r"ean|gtin|sku|mpn|part|κωδικ|barcode|url|link|εικόνα|image|__energy_from|__rating|__reviews", re.I)
_cache = {"at": 0, "rows": None}


def _h(s: str) -> int:
    return int(hashlib.sha256(s.encode()).hexdigest()[:12], 16)


def _brand(name: str) -> str:
    w = re.findall(r"[A-Za-z][A-Za-z&-]+", name or "")
    return w[0].upper() if w else ""


def _code(name: str, brand: str) -> str:
    up = (name or "").upper()
    rest = up[up.find(brand) + len(brand):] if brand and brand in up else up
    toks = re.findall(r"[A-Z0-9/.-]*\d[A-Z0-9/.-]*", rest)
    return re.sub(r"[^A-Z0-9]", "", toks[0]) if toks else up[:24]


def _fake_code(brand: str, code: str) -> str:
    n = _h(brand + "|" + code)
    letters = "ABCDEFGHJKLMNPRSTUVWXZ"
    return letters[n % 22] + letters[(n // 22) % 22] + f"{(n // 484) % 9000 + 1000}" + letters[(n // 4356000) % 22]


def build(products: list) -> list:
    """products: the /api/products rows. Returns the anonymised list."""
    counts = {}
    for p in products:
        b = _brand(p.get("name"))
        if b and b not in OWN:
            counts[b] = counts.get(b, 0) + 1
    ranked = sorted(counts, key=lambda b: -counts[b])
    names = {b: (CODE_WORDS[i] if i < len(CODE_WORDS) else _tail(b)) for i, b in enumerate(ranked)}
    names.update(OWN)
    real_names = sorted(names, key=len, reverse=True)
    scrub = re.compile("|".join(re.escape(b) for b in real_names), re.I) if real_names else None

    out = []
    for i, p in enumerate(products):
        site = SITE.get(p.get("site"))
        if not site:
            continue
        b = _brand(p.get("name"))
        demo_brand = names.get(b) or _tail(b or "?")
        code = _code(p.get("name"), b)
        k = 0.85 + (_h("f|" + b + "|" + code) % 3001) / 10000.0          # 0.85 .. 1.15, fixed per model
        cat = p.get("category") or ""
        specs = {}
        for key, val in (p.get("specs") or {}).items():
            if DROP_SPEC.search(str(key)):
                continue
            if isinstance(val, str) and scrub:
                val = scrub.sub(lambda m: names.get(m.group(0).upper()) or TAIL, val)
            specs[key] = val
        price = p.get("price")
        old = p.get("old_price")
        out.append({
            "id": i + 1, "site": site, "category": cat,
            "name": f"{demo_brand} {_fake_code(b, code)} {DESC.get(cat, '')}".strip(),
            "url": f"#demo-{i + 1}", "image": None,
            "price": round(price * k, 2) if price else None,
            "old_price": round(old * k, 2) if old else None,
            "availability": p.get("availability"), "specs": specs,
            "scraped_at": p.get("scraped_at"), "active": True,
        })
    return out


def cached(products_fn, ttl=6 * 3600) -> list:
    if _cache["rows"] is None or time.time() - _cache["at"] > ttl:
        _cache["rows"], _cache["at"] = build(products_fn()), time.time()
    return _cache["rows"]
