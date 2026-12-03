# -*- coding: utf-8 -*-
"""
gallery.py  -  Pricedge: a product's photo gallery, read from a product page
the daily run has already loaded (spec pass, stock check). No extra requests.

Shops list a product's photos for search engines in the page's schema.org
Product data ("image": [...]); that list is the gallery. The og:image tag is
the fallback. Logos, icons and energy labels are left out.
"""

import json
import re

MAX_IMAGES = 8
_SKIP = re.compile(r"logo|icon|favicon|sprite|badge|energy[_-]?label|energylabel|placeholder|banner", re.I)
_IMG = re.compile(r"^https?://\S+$")


def _ld_blocks(html):
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html or "", re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                if "@graph" in d:
                    stack.extend(d["@graph"] if isinstance(d["@graph"], list) else [d["@graph"]])
                t = d.get("@type")
                if t == "Product" or (isinstance(t, list) and "Product" in t):
                    yield d


def _urls(v):
    out = []
    for x in (v if isinstance(v, list) else [v]):
        if isinstance(x, dict):
            x = x.get("contentUrl") or x.get("url") or ""
        if isinstance(x, str) and x.strip():
            out.append(x.strip())
    return out


def _bigger(u):
    """The largest size a shop's photo link offers (same photo, no extra page)."""
    # Apothema: .../productImages/resized/NAME_500x360.jpg -> .../productImages/NAME.jpg
    u = re.sub(r"(apothema\.gr/files/productImages/(?:s/)?)resized/(.+?)_\d+x\d+(\.\w+)$", r"\1\2\3", u)
    # Public: ...-800x800.jpg is the largest it serves; smaller thumbs -> 800
    u = re.sub(r"(webstorage\.gr/mmimages/.+?-)\d+x\d+(\.\w+)$", r"\g<1>800x800\2", u)
    return u


def _key(u):
    """Same photo in another size -> same key, so it isn't listed twice."""
    k = u.split("?")[0].lower()
    k = re.sub(r"[_-]\d{2,4}x\d{2,4}(?=\.\w+$)", "", k)
    return k


def page_images(html, page_url=""):
    """Up to MAX_IMAGES photo links of the product on this page, main photo first."""
    found = []
    for d in _ld_blocks(html):
        found += _urls(d.get("image"))
        if found:
            break
    if not found:
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]*content=["\']([^"\']+)', html or "", re.I) \
            or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*property=["\']og:image', html or "", re.I)
        if m:
            found.append(m.group(1))
    out, keys = [], set()
    for u in found:
        u = u.replace("&amp;", "&").replace(" ", "%20")
        if u.startswith("//"):
            u = "https:" + u
        if not _IMG.match(u) or _SKIP.search(u):
            continue
        u = _bigger(u)
        k = _key(u)
        if k in keys:
            continue
        keys.add(k)
        out.append(u[:400])
        if len(out) >= MAX_IMAGES:
            break
    return out


if __name__ == "__main__":
    import sys
    for path in sys.argv[1:]:
        print(path)
        for u in page_images(open(path, encoding="utf-8", errors="replace").read()):
            print("  ", u)
