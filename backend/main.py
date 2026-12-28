from fastapi import FastAPI, Depends, BackgroundTasks, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import StreamingResponse, FileResponse, JSONResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timedelta
import json
import os
import threading

from database import (init_db, get_db, engine, SessionLocal, Product, PriceHistory, Alert, Srp, ProductMatch, MatchOverride,
                      MatchSuggestion, MarketStat, Review)
# The scraper module stays on the local PC by design — retailer sites flag
# datacenter IPs, so all scraping runs from a residential connection via
# local_runner.py. The backend must still boot without it: fall back to a
# local detect_site and disable the cloud-scrape endpoints.
try:
    from scrapers import scrape_url, scrape_batch, detect_site
    CLOUD_SCRAPE_AVAILABLE = True
except ImportError:
    CLOUD_SCRAPE_AVAILABLE = False

    def detect_site(url):
        u = (url or "").lower()
        if "kotsovolos" in u: return "kotsovolos"
        if "plaisio" in u: return "plaisio"
        if "public.gr" in u: return "public"
        if "apothema.gr" in u: return "apothema"
        if "praktiker.gr" in u: return "praktiker"
        return None

    def scrape_batch(urls):
        print("⚠ scrape_batch called but scrapers.py is not deployed (local-runner architecture)")
        return []

    def scrape_url(url):
        return {}
from alerts import SITE_NAMES, check_and_alert, recipient, send_email
import auth
import respcache
from exports import (
    export_price_history_csv,
    export_alerts_csv,
    export_competitors_csv,
    export_full_excel,
)

# ── App setup ────────────────────────────────────────────────────────────
app = FastAPI(title="PricEdge API", version="2.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag"],     # the dashboard compares it to skip redrawing unchanged data
    max_age=86400,               # browsers ask permission per address once a day, not every 10 minutes
)
# Compress JSON responses: /api/products is ~6 MB raw, ~0.7 MB gzipped.
# Cuts Railway egress (billed per GB) and speeds up the dashboard on phones.
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

init_db()
respcache.install(engine)

if os.path.exists("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Dashboard API key ────────────────────────────────────────────────────
# Set API_KEY on Railway to lock every /api/* route (reads, writes, exports)
# behind an X-API-Key header. /api/ingest/* keeps its own X-Ingest-Token
# check. If API_KEY is unset the API stays open (rollout-safe) and a warning
# is printed at startup — set it as soon as the frontend has the key.
DASHBOARD_API_KEY = os.getenv("API_KEY", "")
if not DASHBOARD_API_KEY:
    print("⚠ API_KEY is not set — the dashboard API is open to anyone with the URL. "
          "Set the API_KEY environment variable to enable authentication.", flush=True)


# Open without a key: signing in / requesting access, and the PC runner (own token).
_OPEN_PREFIXES = ("/api/ingest/", "/api/auth/")


@app.middleware("http")
async def _require_api_key(request: Request, call_next):
    """Every /api/* call needs the owner's access key OR the sign-in of a person
    an admin approved whose licence hasn't ended (see auth.py). /api/admin/*
    also checks the admin role itself."""
    path = request.url.path
    if (
        DASHBOARD_API_KEY
        and request.method != "OPTIONS"                      # CORS preflight must pass
        and path.startswith("/api/")
        and not path.startswith(_OPEN_PREFIXES)
    ):
        supplied = request.headers.get("X-API-Key") or request.query_params.get("api_key")
        ok = supplied == DASHBOARD_API_KEY
        if not ok:
            su = auth.session_user(auth.bearer(request))
            ok = bool(su and su[1])
            if su and not ok:
                return JSONResponse({"detail": "Access not active"}, status_code=403,
                                    headers={"Access-Control-Allow-Origin": "*",
                                             "Access-Control-Expose-Headers": "*"})
        if not ok:
            # This short-circuit bypasses CORSMiddleware (which sits INSIDE
            # this middleware in the stack), so the CORS header must be added
            # by hand: without it, browsers hide the 401 from cross-origin
            # JavaScript and the dashboard can't show its API-key prompt —
            # it reads as a network failure and falls back to demo data.
            return JSONResponse({"detail": "Invalid or missing X-API-Key"},
                                status_code=401,
                                headers={"Access-Control-Allow-Origin": "*",
                                         "Access-Control-Expose-Headers": "*"})
    return await call_next(request)


app.include_router(auth.router)


# ── Pydantic schemas ─────────────────────────────────────────────────────
class ProductCreate(BaseModel):
    url: str
    name: Optional[str] = None
    category: Optional[str] = "general"
    alert_threshold: Optional[float] = None
    threshold: Optional[float] = None        # the name the dashboard's "Alert me below" box sends
    alert_email: Optional[str] = None


class ScrapeRequest(BaseModel):
    urls: list[str]


class IngestPayload(BaseModel):
    results: list[dict]


class SrpRow(BaseModel):
    model_config = {"protected_namespaces": ()}   # allow the model_code field name
    model_code: str
    srp: float
    map_price: Optional[float] = None
    brand: Optional[str] = None


class SrpImportPayload(BaseModel):
    rows: list[SrpRow]
    replace: bool = False           # true = wipe the table before importing


# ── DB session for background jobs ───────────────────────────────────────
def _fresh_db():
    gen = get_db()
    return gen, next(gen)


def _close_db(gen):
    try:
        next(gen)
    except StopIteration:
        pass


# ── Helpers ──────────────────────────────────────────────────────────────
def save_scrape_result(result: dict, db: Session):
    product = db.query(Product).filter(Product.url == result["url"]).first()
    if not product:
        return

    record = PriceHistory(
        product_id=product.id,
        price=result.get("price"),
        old_price=result.get("old_price"),
        availability=result.get("availability"),
        raw_data=json.dumps(result, ensure_ascii=False),
    )
    db.add(record)

    if result.get("name") and result["name"] != "N/A":
        product.name = result["name"]

    db.commit()

    if result.get("price"):
        check_and_alert(product, result["price"], db, Alert)


def run_scrape_job(urls: list[str]):
    """Runs in the background with its OWN database session."""
    gen, db = _fresh_db()
    try:
        results = scrape_batch(urls)
        saved = 0
        for r in results:
            if r.get("success"):
                save_scrape_result(r, db)
                saved += 1
        print(f"✔ Scrape job done: {saved}/{len(results)} saved")
    finally:
        _close_db(gen)


def _latest_history(db: Session, product_id: int):
    return (
        db.query(PriceHistory)
        .filter(PriceHistory.product_id == product_id)
        .order_by(PriceHistory.scraped_at.desc())
        .first()
    )


# ── Scheduler ────────────────────────────────────────────────────────────
_scheduler = None


_stale_notified: dict = {}   # site -> ISO date the last stale email went out

# Shops whose prices arrive when the owner clicks "Send to Pricedge" (twice a
# month), not from the daily run: they get a Monday-morning reminder instead.
_MANUAL_SITES = ("public", "apothema")
_MANUAL_STALE_DAYS = 20


def _athens_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Athens"))
    except Exception:
        return datetime.utcnow()


def _check_staleness():
    """Dead-man's switch for the local-runner architecture: all scraping runs
    on a residential PC (datacenter IPs get flagged), so if that PC misses its
    runs, nothing else would tell anyone. On each scheduler tick, compare each
    site's newest scrape against STALE_ALERT_HOURS and email at most once per
    site per day when data has gone stale."""
    hours = float(os.getenv("STALE_ALERT_HOURS", "36"))
    gen, db = _fresh_db()
    try:
        rows = (db.query(Product.site, func.max(PriceHistory.scraped_at))
                .join(PriceHistory, PriceHistory.product_id == Product.id)
                .filter(Product.active == True)
                .group_by(Product.site).all())
    finally:
        _close_db(gen)
    now = datetime.utcnow()
    age = {s: (now - mx).total_seconds() / 3600 for s, mx in rows if mx}

    def lines(sites):
        return "\n".join(f"- {SITE_NAMES.get(s, s)}: last updated {age[s] / 24:.0f} days ago" if age[s] >= 48
                         else f"- {SITE_NAMES.get(s, s)}: last updated {age[s]:.0f} hours ago" for s in sites)

    daily = sorted(s for s in age if s not in _MANUAL_SITES and age[s] > hours)
    if daily:
        print(f"⚠ STALE DATA: {', '.join(daily)}", flush=True)
        today = now.date().isoformat()
        if any(_stale_notified.get(s) != today for s in daily) and send_email(
                recipient(),
                f"Pricedge: no new prices from {', '.join(SITE_NAMES.get(s, s) for s in daily)}",
                "The daily price collection seems to have been missed.\n\n" + lines(daily) + "\n\n"
                "Check that the PC is on and connected to the internet. In Windows Task Scheduler, "
                "right-click \"Pricedge daily scrape\" and choose Run to collect prices now.\n\n"
                "Details are in scraper\\logs\\daily.log on that PC."):
            _stale_notified.update({s: today for s in daily})
    else:
        print(f"⏰ freshness check: daily shops updated within {hours:.0f}h", flush=True)

    here = _athens_now()
    manual = sorted(s for s in age if s in _MANUAL_SITES and age[s] > _MANUAL_STALE_DAYS * 24)
    if manual and here.weekday() == 0 and here.hour < 12:      # Monday's 09:00 check only
        send_email(
            recipient(),
            f"Pricedge: time to refresh {' and '.join(SITE_NAMES.get(s, s) for s in manual)}",
            "These shops are updated by you, with the \"Send to Pricedge\" bookmark:\n\n" + lines(manual) + "\n\n"
            "Open each category in your browser, scroll to the bottom and click the bookmark.")


def scheduled_scrape():
    mode = os.getenv("SCRAPE_MODE", "local").lower()
    if mode != "cloud" or not CLOUD_SCRAPE_AVAILABLE:
        if mode == "cloud" and not CLOUD_SCRAPE_AVAILABLE:
            print("⏰ SCRAPE_MODE=cloud but scrapers.py is not deployed — "
                  "falling back to freshness watchdog only.")
        _check_staleness()
        return
    gen, db = _fresh_db()
    try:
        urls = [p.url for p in db.query(Product).filter(Product.active == True).all()]
    finally:
        _close_db(gen)
    if urls:
        print(f"⏰ Scheduled price sweep: {len(urls)} products")
        run_scrape_job(urls)
    else:
        print("⏰ Scheduled sweep skipped — no active products")


def _warm_cache():
    """Keep the dashboard's answers ready (see respcache.warm). Same names and
    windows as the dashboard asks for."""
    try:
        respcache.warm(SessionLocal, [
            ("products", _CATALOGUE, list_products),
            ("history:90", ("products", "price_history"), lambda d: history_daily(d, 90)),
            ("launches:90", ("products", "price_history"), lambda d: list_launches(d, 90)),
            ("delisted:180", ("products", "price_history"), lambda d: list_delisted(d, 180)),
            ("promo:30", ("products", "price_history"), lambda d: promo_stats(d, 30)),
            ("matches:", ("product_matches", "match_suggestions"), list_matches),
            ("reviews", ("reviews",), all_reviews),
        ], before=_refresh_matches)
    except Exception as e:
        print(f"⚠ Cache warm-up skipped: {e}", flush=True)


@app.on_event("startup")
def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        tz = None
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("Europe/Athens")
        except Exception:
            pass
        _scheduler = BackgroundScheduler(timezone=tz) if tz else BackgroundScheduler()
        _scheduler.add_job(
            scheduled_scrape,
            CronTrigger(hour="9,17", minute=0),
            id="twice_daily_sweep",
            replace_existing=True,
        )
        _scheduler.add_job(_warm_cache, "interval", minutes=1, id="warm_cache",
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(_scheduler.timezone))
        _scheduler.start()
        print("⏰ Scheduler running — price sweeps daily at 09:00 & 17:00 (Athens)")
    except Exception as e:
        print(f"⚠ Scheduler not started: {e} — add 'apscheduler' to requirements.txt")


# ── Routes ───────────────────────────────────────────────────────────────
@app.get("/")
def root():
    if os.path.exists("static/index.html"):
        return FileResponse("static/index.html")
    return {"message": "PricEdge API running", "docs": "/docs"}


# Private dashboard: ask crawlers to stay out.
@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


# ── Not found ────────────────────────────────────────────────────────────
# Browsers get a styled page; API clients keep the usual JSON. The status stays 404
# (no redirect), so scanners and monitoring still see the page doesn't exist.
_NOT_FOUND_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>Page not found · Pricedge</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:wght@600;700&family=Hanken+Grotesk:wght@400;600&family=JetBrains+Mono:wght@600&display=swap" rel="stylesheet">
<style>
:root{--bg:#07090b;--ink:#f2f2f2;--soft:#9aa3a6;--line:rgba(255,255,255,.08);--grid:rgba(255,255,255,.025);--accent:#6FD3D3}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f7;--ink:#14181a;--soft:#5b6467;--line:rgba(0,0,0,.08);--grid:rgba(0,0,0,.035);--accent:#1f8f8f}}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--ink)}
body{display:grid;place-items:center;padding:24px 16px;font:400 16px/1.6 'Hanken Grotesk',system-ui,sans-serif;
  background-image:linear-gradient(var(--grid) 1px,transparent 1px),linear-gradient(90deg,var(--grid) 1px,transparent 1px);background-size:44px 44px}
main{max-width:520px;width:100%;border:1px solid var(--line);border-radius:16px;padding:40px 32px;background:var(--bg)}
.tag{font:600 11px 'JetBrains Mono',monospace;letter-spacing:.16em;text-transform:uppercase;color:var(--accent)}
h1{font:700 clamp(28px,6vw,38px)/1.15 'Bricolage Grotesque',system-ui,sans-serif;margin:14px 0 12px;letter-spacing:-.01em}
p{margin:0 0 28px;color:var(--soft)}
a.btn{display:inline-block;padding:11px 20px;border-radius:10px;background:var(--accent);color:#07090b;font-weight:600;text-decoration:none}
a.btn:focus-visible{outline:2px solid var(--ink);outline-offset:3px}
@media (hover:hover){a.btn:hover{filter:brightness(1.08)}}
</style></head>
<body><main>
<div class="tag">404 · Page not found</div>
<h1>This page isn&rsquo;t here.</h1>
<p>The address you followed does not exist on Pricedge. It may have been mistyped, or it may never have existed. Nothing is stored at this location.</p>
<a class="btn" href="/">Go to the dashboard</a>
</main></body></html>"""


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404 and "text/html" in request.headers.get("accept", ""):
        return HTMLResponse(_NOT_FOUND_HTML, status_code=404)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))


# ── Products ─────────────────────────────────────────────────────────────
_CATALOGUE = ("products", "price_history", "product_matches")


@app.get("/api/products")
def get_products(request: Request, db: Session = Depends(get_db)):
    return respcache.serve(request, db, "products", _CATALOGUE, list_products)


def list_products(db: Session):
    products = db.query(Product).filter(Product.active == True).all()
    # Latest history row per product in ONE query (instead of one query per
    # product): find max(scraped_at) per product_id, then join back for rows.
    latest_at = (
        db.query(PriceHistory.product_id, func.max(PriceHistory.scraped_at).label("mx"))
        .group_by(PriceHistory.product_id)
        .subquery()
    )
    latest_rows = (
        db.query(PriceHistory)
        .join(latest_at, (PriceHistory.product_id == latest_at.c.product_id)
                         & (PriceHistory.scraped_at == latest_at.c.mx))
        .all()
    )
    latest_by_pid = {}
    for h in latest_rows:                      # ties on scraped_at: keep first
        latest_by_pid.setdefault(h.product_id, h)
    # A BestPrice-filled reading (Public while it's blocked) carries a price but
    # no specs/image: take those from the product's last own scrape instead.
    spec_row = {}
    # A browser capture ("Send to Pricedge") carries price, stock and the tile's
    # few key specs: the full specs and photo also come from the last own scrape.
    bp_pids = [pid for pid, h in latest_by_pid.items() if h.raw_data
               and (BESTPRICE_TAG in h.raw_data or CAPTURE_TAG in h.raw_data)]
    if bp_pids:
        own = (db.query(PriceHistory.product_id, func.max(PriceHistory.id).label("mid"))
               .filter(PriceHistory.product_id.in_(bp_pids), PriceHistory.raw_data != None,
                       ~PriceHistory.raw_data.like(f"%{BESTPRICE_TAG}%"),
                       ~PriceHistory.raw_data.like(f"%{CAPTURE_TAG}%"))
               .group_by(PriceHistory.product_id).subquery())
        for pid, raw in (db.query(PriceHistory.product_id, PriceHistory.raw_data)
                         .join(own, PriceHistory.id == own.c.mid).all()):
            spec_row[pid] = raw
    # A second catalogue sweep on the same day adds a reading with no stock
    # status after the stock check: carry the last status from the past 2 days.
    avail_carry = {}
    no_avail = [pid for pid, h in latest_by_pid.items() if not h.availability]
    if no_avail:
        since = datetime.utcnow() - timedelta(days=2)
        av_at = (db.query(PriceHistory.product_id, func.max(PriceHistory.scraped_at).label("mx"))
                 .filter(PriceHistory.product_id.in_(no_avail), PriceHistory.availability != None,
                         PriceHistory.availability != "", PriceHistory.scraped_at >= since)
                 .group_by(PriceHistory.product_id).subquery())
        for pid, av in (db.query(PriceHistory.product_id, PriceHistory.availability)
                        .join(av_at, (PriceHistory.product_id == av_at.c.product_id)
                                     & (PriceHistory.scraped_at == av_at.c.mx)).all()):
            avail_carry.setdefault(pid, av)
    out = []
    for p in products:
        latest = latest_by_pid.get(p.id)
        specs, image = {}, None
        raw_json = spec_row.get(p.id) or (latest.raw_data if latest else None)
        if raw_json:
            try:
                raw = json.loads(raw_json)
                specs = raw.get("specs", {}) or {}
                image = raw.get("image") or None   # scraped but previously never served
            except Exception:
                specs = {}
        if latest and latest.raw_data and CAPTURE_TAG in latest.raw_data:
            try:    # a capture's tile specs and photo only fill what the full scrape lacks
                cap = json.loads(latest.raw_data)
                specs = {**(cap.get("specs") or {}), **specs}
                image = image or cap.get("image") or None
            except Exception:
                pass
        if p.pdp_specs:                       # product-page specs fill what the listing lacks
            try:
                pdp = json.loads(p.pdp_specs) or {}
                specs = {**pdp, **specs}
            except Exception:
                pass
        out.append({
            "id": p.id, "name": p.name, "url": p.url, "site": p.site,
            "sku": getattr(p, "retailer_sku", None),
            "ean": getattr(p, "ean", None), "mpn": getattr(p, "mpn", None),
            "category": p.category, "alert_threshold": p.alert_threshold,
            "alert_email": p.alert_email, "active": p.active,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "price": latest.price if latest else None,
            "old_price": latest.old_price if latest else None,
            "availability": (latest.availability or avail_carry.get(p.id)) if latest else None,
            "specs": specs,
            "image": image,
            "scraped_at": latest.scraped_at.isoformat() if latest and latest.scraped_at else None,
        })
    _fill_energy_from_matches(out, db)
    _attach_photo_counts(out, db)
    return out


# ---- Photo galleries: one per model, shared by every shop that sells it ----
# A product page lists the product's photos (schema.org "image"); the runner
# keeps them as __images ("a|b|c") when it reads that page for specs or stock,
# and a "Send to Pricedge" capture of a product page sends them too. They are
# stored once and never fetched again. The catalogue carries only the count
# (photos); the links come from /api/gallery/{id}, which picks the fullest
# gallery among the same model's listings at all shops.
_GALLERY_GROUP_STATUS = ("confirmed", "codeonly")


def _model_groups(db):
    """product id -> ids of the same model at all shops (itself included)."""
    by_key = {}
    for gk, pid in (db.query(ProductMatch.group_key, ProductMatch.product_id)
                    .filter(ProductMatch.status.in_(_GALLERY_GROUP_STATUS)).all()):
        by_key.setdefault(gk, []).append(pid)
    out = {}
    for ids in by_key.values():
        for pid in ids:
            out[pid] = ids
    return out


def _images_of(specs):
    return [u for u in str((specs or {}).get("__images") or "").split("|") if u.startswith("http")]


def _clean_images(imgs):
    out = []
    for u in imgs or []:
        u = str(u or "").strip()
        if u.startswith("//"):
            u = "https:" + u
        # Apothema serves the full-size photo next to the resized one
        u = re.sub(r"(apothema\.gr/files/productImages/(?:s/)?)resized/(.+?)_\d+x\d+(\.\w+)$", r"\1\2\3", u)
        u = u.replace(" ", "%20")
        if u.startswith("http") and "|" not in u and len(u) < 400 and u not in out:
            out.append(u)
    return out[:8]


def _store_images(product, imgs):
    """Keep a product's gallery the first time one arrives; never overwrite it."""
    imgs = _clean_images(imgs)
    if not imgs:
        return False
    try:
        old = json.loads(product.pdp_specs) if product.pdp_specs else {}
    except Exception:
        old = {}
    if len(_images_of(old)) >= len(imgs):
        return False
    old["__images"] = "|".join(imgs)
    old["__gv"] = "1"
    product.pdp_specs = json.dumps(old, ensure_ascii=False)
    return True


def _attach_photo_counts(rows, db):
    groups = _model_groups(db)
    own = {}
    for r in rows:
        sp = r.get("specs") or {}
        own[r["id"]] = len(_images_of(sp))
        sp.pop("__images", None)
    for r in rows:
        n = max([own.get(i, 0) for i in groups.get(r["id"], [r["id"]])] or [0])
        if n:
            r["photos"] = n


@app.get("/api/gallery/{product_id}")
def product_gallery(product_id: int, db: Session = Depends(get_db)):
    """The fullest photo gallery among this model's listings at all shops."""
    ids = _model_groups(db).get(product_id, [product_id])
    best, src = [], None
    for p in db.query(Product).filter(Product.id.in_(ids)).all():
        try:
            imgs = _images_of(json.loads(p.pdp_specs) if p.pdp_specs else {})
        except Exception:
            imgs = []
        if len(imgs) > len(best):
            best, src = imgs, p.site
    return {"id": product_id, "images": best, "source": src}


# ---- Energy class from the same model at another retailer ----
# Plaisio's listing pages don't print the energy class for fridges, so those rows
# arrive without one. A product matched to the same model elsewhere (match group
# confirmed by EAN/MPN/override, or by model code) takes the class its siblings
# agree on. Groups flagged as conflicts, or whose siblings disagree, are left alone.
_ENERGY_KEYS = ("Ενεργειακή κλάση", "Ενεργειακή Κλάση", "Ενεργειακή κλάση:", "Energy Class")
_NO_ENERGY_LABEL = {"hob", "microwave"}       # no EU energy label: "not stated" is correct
_GR_LAT = {"Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z"}


def _energy_class(specs):
    for k in _ENERGY_KEYS:
        v = (specs or {}).get(k)
        if v:
            m = _re.search(r"([A-GΑΒΕΖ])(\+{0,3})", str(v))
            if m:
                return _GR_LAT.get(m.group(1), m.group(1)) + m.group(2)
    return None


def _fill_energy_from_matches(out, db):
    try:
        rows = (db.query(ProductMatch.group_key, ProductMatch.product_id)
                .filter(ProductMatch.status.in_(["confirmed", "codeonly"])).all())
    except Exception:
        return
    by_id = {p["id"]: p for p in out}
    groups = {}
    for gk, pid in rows:
        if pid in by_id:
            groups.setdefault(gk, []).append(by_id[pid])
    for members in groups.values():
        have = {}
        for p in members:
            e = _energy_class(p["specs"])
            if e:
                have.setdefault(e, p["site"])
        if len(have) != 1:
            continue
        (cls, src), = have.items()
        for p in members:
            if p["category"] in _NO_ENERGY_LABEL or _energy_class(p["specs"]):
                continue
            p["specs"] = {**(p["specs"] or {}), "Ενεργειακή κλάση": cls, "__energy_from": src}


@app.get("/api/products/delisted")
def get_delisted(request: Request, days: int = 180, db: Session = Depends(get_db)):
    days = max(1, min(days, 730))
    return respcache.serve(request, db, f"delisted:{days}", ("products", "price_history"),
                           lambda d: list_delisted(d, days))


def list_delisted(db: Session, days: int = 180):
    """Products that dropped out of the retailers' listings (retired by the
    post-sweep cleanup) within the last `days`, with when they were last seen.
    Same-SKU duplicate rows (a URL change, not a delisting) are excluded: a
    retired row whose (site, retailer_sku) still has an active twin is skipped.
    The dashboard reads short absences as 'unlisted' and long ones (45+ days)
    as 'likely discontinued' — unlike 'out of stock', which only ever comes
    from a product that is still listed."""
    since = datetime.utcnow() - timedelta(days=max(1, min(days, 730)))
    active_keys = {(s, k) for s, k in db.query(Product.site, Product.retailer_sku)
                   .filter(Product.active == True, Product.retailer_sku != None).all() if k}
    latest_at = (db.query(PriceHistory.product_id, func.max(PriceHistory.scraped_at).label("mx"))
                 .group_by(PriceHistory.product_id).subquery())
    rows = (db.query(Product, PriceHistory)
            .join(latest_at, latest_at.c.product_id == Product.id)
            .join(PriceHistory, (PriceHistory.product_id == Product.id)
                  & (PriceHistory.scraped_at == latest_at.c.mx))
            .filter(Product.active == False, latest_at.c.mx >= since).all())
    out, seen = [], set()
    for p, h in rows:
        if p.id in seen or (p.site, p.retailer_sku) in active_keys:
            continue
        seen.add(p.id)
        dept = None
        try:
            dept = (json.loads(h.raw_data or "{}").get("specs") or {}).get("__dept")
        except Exception:
            pass
        out.append({"id": p.id, "name": p.name, "url": p.url, "site": p.site,
                    "category": p.category, "sku": p.retailer_sku,
                    "last_price": h.price, "last_availability": h.availability,
                    "last_seen": h.scraped_at.isoformat() if h.scraped_at else None,
                    "specs": {"__dept": dept} if dept else {}})
    return out


@app.get("/api/products/launches")
def get_launches(request: Request, days: int = 30, db: Session = Depends(get_db)):
    days = max(1, min(days, 365))
    return respcache.serve(request, db, f"launches:{days}", ("products", "price_history"),
                           lambda d: list_launches(d, days))


def list_launches(db: Session, days: int = 30):
    """Listings that appeared in the last `days`, split into real launches and
    relistings by the retailer's own SKU number.

    Each retailer numbers products from one ever-increasing counter (shared
    across all categories), so a new listing whose SKU is above every SKU we
    had seen at that retailer before that day is new to the retailer: a
    launch. One with an older number is an existing product back in range.
    A SKU is dated by its earliest row (a URL change makes a new row, not a
    new product). Rows first seen on the day a (site, category) started being
    tracked are the onboarding baseline and never count as either."""
    from collections import defaultdict
    days = max(1, min(days, 365))
    first = {}                   # (site, sku) -> (first datetime, sku int)
    cat_start = {}               # (site, category) -> first tracked date
    for site, sku, cat, fs, ca in db.query(Product.site, Product.retailer_sku, Product.category,
                                           Product.first_seen, Product.created_at).all():
        when = fs or ca
        if not when:
            continue
        k = (site, cat)
        if k not in cat_start or when.date() < cat_start[k]:
            cat_start[k] = when.date()
        if sku and str(sku).isdigit():
            key = (site, str(sku))
            if key not in first or when < first[key][0]:
                first[key] = (when, int(sku))
    # frontier before each day: highest SKU first seen on an earlier day, per site
    by_site = defaultdict(list)
    for (site, _), (when, n) in first.items():
        by_site[site].append((when.date(), n))
    frontier = {}                # site -> sorted [(day, max SKU seen before that day)]
    for site, v in by_site.items():
        v.sort()
        steps, best, i = [], None, 0
        while i < len(v):
            day = v[i][0]
            steps.append((day, best))
            while i < len(v) and v[i][0] == day:
                best = v[i][1] if best is None else max(best, v[i][1])
                i += 1
        frontier[site] = dict(steps)

    since = datetime.utcnow() - timedelta(days=days)
    cands = (db.query(Product).filter(Product.active == True, Product.retailer_sku != None).all())
    picked = []
    for p in cands:
        key = (p.site, str(p.retailer_sku))
        if key not in first:
            continue
        when, n = first[key]
        if when < since or when.date() <= cat_start.get((p.site, p.category), when.date()):
            continue
        before = frontier.get(p.site, {}).get(when.date())
        if before is None:
            continue
        picked.append((p, when, n, "launch" if n > before else "relisted", before))
    if not picked:
        return []
    ids = [p.id for p, *_ in picked]
    latest_at = (db.query(PriceHistory.product_id, func.max(PriceHistory.scraped_at).label("mx"))
                 .filter(PriceHistory.product_id.in_(ids))
                 .group_by(PriceHistory.product_id).subquery())
    latest = {h.product_id: h for h in db.query(PriceHistory).join(
        latest_at, (PriceHistory.product_id == latest_at.c.product_id)
        & (PriceHistory.scraped_at == latest_at.c.mx)).all()}
    out = []
    for p, when, n, kind, before in sorted(picked, key=lambda x: x[1], reverse=True):
        h = latest.get(p.id)
        specs = {}
        try:
            specs = (json.loads(h.raw_data or "{}").get("specs") or {}) if h else {}
        except Exception:
            pass
        out.append({"id": p.id, "name": p.name, "url": p.url, "site": p.site,
                    "category": p.category, "sku": p.retailer_sku, "kind": kind,
                    "first_seen": when.isoformat(), "frontier": before,
                    "price": h.price if h else None, "old_price": h.old_price if h else None,
                    "availability": h.availability if h else None,
                    "specs": {"__dept": specs.get("__dept")} if specs.get("__dept") else {}})
    return out


@app.post("/api/products")
def add_product(payload: ProductCreate, db: Session = Depends(get_db)):
    site = detect_site(payload.url)
    if not site:
        raise HTTPException(400, "Unsupported site. Supported: kotsovolos.gr, public.gr, plaisio.gr")

    limit = payload.alert_threshold if payload.alert_threshold is not None else payload.threshold
    existing = db.query(Product).filter(Product.url == payload.url).first()
    if existing:
        if limit is not None:
            # nearly every product is already collected daily: set its alert price
            existing.alert_threshold = limit
            if existing.active:
                db.commit()
                return {"id": existing.id, "name": existing.name, "site": site, "alert_threshold": limit}
        if existing.active:
            raise HTTPException(400, "Product URL already tracked")
        existing.active = True
        db.commit()
        return {"id": existing.id, "name": existing.name, "site": site, "reactivated": True}

    product = Product(
        url=payload.url,
        name=payload.name or payload.url,
        site=site,
        category=payload.category,
        alert_threshold=limit,
        alert_email=payload.alert_email,
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return {"id": product.id, "name": product.name, "site": site}


@app.delete("/api/products/{product_id}")
def remove_product(product_id: int, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(404, "Product not found")
    product.active = False
    db.commit()
    return {"deleted": product_id}


# ── Local-runner ingest (Option B) ───────────────────────────────────────
@app.post("/api/ingest/results")
def ingest_results(payload: IngestPayload, request: Request, db: Session = Depends(get_db)):
    """Receive scrape results pushed from the local runner on your PC.

    Auth: the X-Ingest-Token header must match the INGEST_TOKEN Railway
    variable. Unknown product URLs are auto-registered as new products, so
    the runner can also push newly discovered SKUs from category crawls.
    """
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")

    saved = created = skipped = moved = 0
    for r in payload.results:
        url = r.get("url")
        if not url or not r.get("success"):
            skipped += 1
            continue
        product = db.query(Product).filter(Product.url == url).first()
        if not product and r.get("sku"):
            # same retailer SKU under a new URL (the retailer changed its URL
            # scheme): move the existing product to the new URL so its price
            # history, stock streaks and match verdicts carry on
            site = detect_site(url) or r.get("site", "unknown")
            product = (db.query(Product)
                       .filter(Product.site == site, Product.retailer_sku == str(r["sku"]))
                       .order_by(Product.active.desc(), Product.id.desc()).first())
            if product:
                product.url = url
                if r.get("name"):
                    product.name = r["name"]
                db.commit()             # sessions don't autoflush: save_scrape_result looks it up by URL
                moved += 1
        if not product:
            site = detect_site(url) or r.get("site", "unknown")
            product = Product(
                url=url,
                name=r.get("name") or url,
                site=site,
                category=r.get("category", "general"),
                retailer_sku=str(r["sku"]) if r.get("sku") else None,
                ean=str(r["ean"]) if r.get("ean") else None,
                mpn=str(r["mpn"]) if r.get("mpn") else None,
                is_new=True,
                first_seen=datetime.utcnow(),
            )
            db.add(product)
            db.commit()
            db.refresh(product)
            created += 1
            # if this SKU already exists at this site under an older URL,
            # retire that stale row now so the URL change never leaves a dupe
            if product.retailer_sku:
                db.query(Product).filter(
                    Product.site == product.site,
                    Product.retailer_sku == product.retailer_sku,
                    Product.id != product.id,
                    Product.active == True,
                ).update({Product.active: False}, synchronize_session=False)
                db.commit()
        else:
            if not product.active:
                product.active = True   # relisted after retirement — bring it back
            if r.get("sku") and not product.retailer_sku:
                # backfill the retailer's own SKU id on already-known products —
                # it's the stable per-site identity that model-code matching lacks
                product.retailer_sku = str(r["sku"])
            if r.get("ean") and not product.ean:
                product.ean = str(r["ean"])
            if r.get("mpn") and not product.mpn:
                product.mpn = str(r["mpn"])
        save_scrape_result(r, db)
        saved += 1

    print(f"📥 Ingest: {saved} saved, {created} new products, {moved} moved to a new URL, {skipped} skipped")
    global _MATCHES_DIRTY
    _MATCHES_DIRTY = True
    return {"saved": saved, "new_products": created, "moved": moved, "skipped": skipped}


import re  # used by the capture endpoint below


class CapturePayload(BaseModel):
    page: str = ""
    title: str = ""      # page title, and the breadcrumb (Apothema: names the category)
    crumb: str = ""
    items: list[dict]


# Public's stock wording -> the same statuses scraper/stock.py uses
_CAPTURE_STOCK = [
    ("Display",    r"ΕΚΘΕΣΙΑΚ"),
    ("LastPieces", r"ΤΕΛΕΥΤΑΙΑ ΤΕΜΑΧ"),
    ("StoreOnly",  r"ΜΟΝΟ ΑΠΟ ΚΑΤΑΣΤΗΜΑ|INSTOREONLY"),
    ("Partner",    r"PUBLIC PARTNER"),
    ("OnOrder",    r"ΠΑΡΑΓΓΕΛΙ|PREORDER|BACKORDER|ΜΗ ΕΤΟΙΜΟΠΑΡΑΔΟΤ"),
    ("OutOfStock", r"ΕΞΑΝΤΛΗΘ|ΜΗ ΔΙΑΘΕΣΙΜ|OUTOFSTOCK|SOLDOUT"),
    ("InStock",    r"ΑΜΕΣΑ ΔΙΑΘΕΣΙΜ|ΔΙΑΘΕΣΙΜΟ ΓΙΑ ΑΠΟΣΤΟΛΗ|^ΔΙΑΘΕΣΙΜΟ$|ΕΤΟΙΜΟΠΑΡΑΔΟΤ|INSTOCK"),
]


# Public tile labels -> the spec names the dashboard reads
_CAPTURE_LABELS = {
    "Χωρητικότητα πλύσης kg": "Χωρητικότητα Πλύσης (kg)",
    "Χωρητικότητα στεγνώματος kg": "Χωρητικότητα Στεγνώματος (kg)",
    "Στροφές": "Στροφές (rpm)",
    "Αριθμός προγραμμάτων": "Προγράμματα",
    "Προγράμματα": "Λίστα προγραμμάτων",
    "Επίπεδα θορύβου": "Θόρυβος (dB)",
}
# a product-page row that says the feature is absent must not count as present
_CAPTURE_NEG = re.compile(r"^(δε|δεν|μη)\s+διαθ|^(όχι|οχι|no|none|-|–)$", re.I)


def _capture_stock(text: str) -> str:
    import unicodedata
    t = "".join(c for c in unicodedata.normalize("NFD", str(text or "").upper())
                if unicodedata.category(c) != "Mn").strip()
    for key, rx in _CAPTURE_STOCK:
        if re.search(rx, t):
            return key
    return ""


def _fold(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(text or "").upper())
                   if unicodedata.category(c) != "Mn")


# product name / breadcrumb words -> our categories (most specific first)
_CAT_RULES = [
    ("washer_dryer",   r"ΠΛΥΝΤΗΡΙ[ΟΑ][- ]+ΣΤΕΓΝΩΤΗΡΙ"),
    ("dryer",          r"ΣΤΕΓΝΩΤΗΡΙ"),
    ("washing_machine", r"ΠΛΥΝΤΗΡΙ[ΟΑ] ΡΟΥΧΩΝ"),
    ("dw_bi_45",       r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ.*45|ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ.*ΕΝΤΟΙΧΙΖΟΜΕΝ.*45"),
    ("dw_bi_60",       r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ|ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ.*ΕΝΤΟΙΧΙΖΟΜΕΝ"),
    ("dw_free_45",     r"ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ.*45"),
    ("dw_free_60",     r"ΠΛΥΝΤΗΡΙ[ΟΑ] ΠΙΑΤΩΝ"),
    ("built_in",       r"ΕΝΤΟΙΧΙΖΟΜΕΝ.*ΨΥΓΕΙ|ΨΥΓΕΙ.*ΕΝΤΟΙΧΙΖΟΜΕΝ"),
    ("wine_cooler",    r"ΚΡΑΣΙ|ΟΙΝΟΘΗΚ"),
    ("mini_bar",       r"MINI ?BAR|ΜΙΝΙ ?ΜΠΑΡ"),
    ("side_by_side",   r"SIDE BY SIDE|ΝΤΟΥΛΑΠ|FRENCH DOOR|ΠΟΛΥΠΟΡΤ"),
    ("top_mount",      r"ΔΙΠΟΡΤ"),
    ("fridge_freezer", r"ΨΥΓΕΙΟΚΑΤΑΨΥΚΤ"),
    ("freezer",        r"ΚΑΤΑΨΥΚΤ"),
    ("microwave",      r"ΜΙΚΡΟΚΥΜΑΤ"),
    ("hood",           r"ΑΠΟΡΡΟΦΗΤΗΡ"),
    ("hob",            r"ΕΣΤΙΕΣ|ΕΣΤΙΑ |ΕΣΤΙΑ$|ΚΕΡΑΜΙΚΕΣ ΕΣΤΙ|ΕΠΑΓΩΓΙΚ"),
    ("cooker",         r"ΚΟΥΖΙΝ"),
    ("oven",           r"ΦΟΥΡΝ"),
]


def _guess_category(*texts: str):
    """First text that names a known category wins (the product name before the page's breadcrumb)."""
    for t in texts:
        f = _fold(t)
        for cat, rx in _CAT_RULES:
            if re.search(rx, f):
                return cat
    return None


def _capture_url(site: str, url: str):
    """The canonical product address for a captured item, or None when it isn't one."""
    url = str(url or "").split("?")[0].split("#")[0]
    if site == "public":
        return url if url.startswith("https://www.public.gr/product/") else None
    if site == "apothema":
        return url if re.match(r"^https://www\.apothema\.gr/[\w-]+-\d+p$", url) else None
    return None


def _apothema_specs(tile: dict, cat: str) -> dict:
    """Apothema tile summary -> the spec names the dashboard reads."""
    out = {}
    kg = {"washing_machine": "Χωρητικότητα Πλύσης (kg)", "washer_dryer": "Χωρητικότητα Πλύσης (kg)",
          "dryer": "Χωρητικότητα Στεγνώματος (kg)"}.get(cat)
    dims = {}
    for k, v in tile.items():
        kf = _fold(k)
        num = re.sub(r"[^\d,\.]", "", v).replace(",", ".")
        if "ΕΝΕΡΓΕΙΑΚΗ ΚΛΑΣΗ" in kf:
            out["Ενεργειακή κλάση"] = v.strip()
        elif "ΧΩΡΗΤΙΚΟΤΗΤΑ" in kf and kg:
            out[kg] = num
        elif kf.startswith("ΥΨΟΣ"):
            dims["h"] = num
        elif kf.startswith("ΠΛΑΤΟΣ"):
            dims["w"] = num
        elif kf.startswith("ΒΑΘΟΣ"):
            dims["d"] = num
        else:
            out[k] = v
    if len(dims) == 3:
        out["Διαστάσεις"] = f"{dims['w']} x {dims['d']} x {dims['h']} cm"
    if dims.get("w"):
        out["Πλάτος (cm)"] = dims["w"]
    return out


@app.post("/api/capture/{site}")
def capture_site(site: str, payload: CapturePayload, db: Session = Depends(get_db)):
    """Prices the owner captured from shop pages already open in their own browser
    (the "Send to Pricedge" bookmark on pricedge.com/capture.html): Public and
    Apothema, which refuse automated reading. No request is made to the shop
    from here. Behind X-API-Key like every /api/ route. Known products get a
    price reading; a new product is added when its category is known (Public:
    from another product under the same address path; Apothema: from the
    product name or the page's breadcrumb)."""
    if site not in ("public", "apothema"):
        raise HTTPException(404, "Unknown shop")
    return _capture(site, payload, db)


def _capture(site: str, payload: CapturePayload, db: Session):
    """Prices the owner captured from Public pages already open in their own
    browser (the "Send to Pricedge" bookmark on pricedge.com/capture.html).
    No request is made to Public from here. Behind X-API-Key like every /api/
    route. Known products get a price reading; a new product is added only when
    another Public product under the same category path tells us its category."""
    items = payload.items[:600]
    pub = db.query(Product).filter(Product.site == site).all()
    by_url = {p.url: p for p in pub}
    by_sku = {}
    for p in sorted(pub, key=lambda x: (x.active or False, x.id)):
        if p.retailer_sku:
            by_sku[str(p.retailer_sku)] = p
    cat_of_path = {}
    for p in pub:
        if p.url and p.category:
            cat_of_path.setdefault(p.url.rsplit("/", 2)[0], p.category)
    saved = created = moved = unknown = skipped = 0
    for it in items:
        url = _capture_url(site, it.get("url"))
        try:
            price = float(it.get("price"))
        except (TypeError, ValueError):
            price = 0
        if not url or not (0 < price < 100000):
            skipped += 1
            continue
        sku = re.sub(r"\D", "", str(it.get("sku") or "")) or re.sub(r"\D", "", url.rsplit("/", 1)[-1])
        name = str(it.get("name") or "")[:300]
        prod = by_url.get(url) or by_sku.get(sku)
        if prod and prod.url != url:
            prod.url = url
            moved += 1
        if not prod:
            cat = (cat_of_path.get(url.rsplit("/", 2)[0]) if site == "public"
                   else _guess_category(name, payload.crumb, payload.title))
            if not cat:
                unknown += 1
                continue
            prod = Product(url=url, name=name or url, site=site, category=cat,
                           retailer_sku=sku or None, is_new=True, first_seen=datetime.utcnow())
            db.add(prod)
            created += 1
        prod.active = True
        if sku and not prod.retailer_sku:
            prod.retailer_sku = sku
        if it.get("ean") and not prod.ean:
            prod.ean = re.sub(r"\D", "", str(it["ean"]))[:20] or None
        if it.get("mpn") and not prod.mpn:
            prod.mpn = str(it["mpn"]).strip()[:40] or None
        pdp = it.get("pdp") or {}
        if not isinstance(pdp, dict):
            pdp = {}
        if isinstance(it.get("images"), list):
            _store_images(prod, it["images"])     # a product page's gallery
        if pdp or it.get("desc"):
            # a product page the owner opened: its full spec table and feature text are
            # kept as the product's page specs, so later price-only captures don't lose them
            clean = {}
            for k, v in list(pdp.items())[:120]:
                k, v = str(k).strip().rstrip(":")[:80], str(v).strip()[:300]
                if k and v and not _CAPTURE_NEG.search(v):
                    clean[_CAPTURE_LABELS.get(k, k)] = v
            extra = clean.get("Ειδικά χαρακτηριστικά", "")
            if extra:
                clean["__features"] = "|".join(x.strip() for x in re.split(r"[,;]", extra) if x.strip())[:3000]
            desc = re.sub(r"\s+", " ", str(it.get("desc") or "")).strip()[:1200]
            if desc:
                clean["__desc"] = desc
            clean["__pv"] = "2"
            try:
                old = json.loads(prod.pdp_specs) if prod.pdp_specs else {}
            except Exception:
                old = {}
            # drop rows the page now says are absent (they were dropped from clean)
            old = {k: v for k, v in old.items() if k.startswith("__") or k in clean or k not in pdp}
            prod.pdp_specs = json.dumps({**old, **clean}, ensure_ascii=False)
            prod.pdp_specs_at = datetime.utcnow()
        db.commit()
        by_url[url] = prod
        try:
            rrp = float(it.get("rrp")) if it.get("rrp") else None
        except (TypeError, ValueError):
            rrp = None
        try:
            was = float(it.get("was")) if it.get("was") else None
        except (TypeError, ValueError):
            was = None
        tile = {}
        for k, v in (it.get("specs") or {}).items():
            k, v = str(k).strip().rstrip(":")[:60], str(v).strip()[:120]
            if k and v:
                tile[_CAPTURE_LABELS.get(k, k)] = v
        if site == "apothema":
            tile = _apothema_specs(tile, prod.category)
        img = str(it.get("image") or "")
        save_scrape_result({
            "url": url, "name": name or prod.name, "price": price,
            "old_price": was if (was and was > price) else None,
            "specs": tile, "image": img if img.startswith("https://") else None,
            "availability": _capture_stock(it.get("avail")), "site": site,
            "source": "browser-capture", "sku": sku, "rrp": rrp,
            "avail_text": str(it.get("avail") or "")[:80],
            "ribbons": [str(r)[:80] for r in (it.get("ribbons") or [])][:6],
            "page": payload.page[:300], "success": True,
        }, db)
        saved += 1
    global _MATCHES_DIRTY
    _MATCHES_DIRTY = True
    print(f"📥 Capture ({site}, browser): {saved} saved, {created} new, {moved} moved, "
          f"{unknown} unknown category, {skipped} skipped")
    return {"saved": saved, "new_products": created, "moved": moved,
            "unknown_category": unknown, "skipped": skipped}


class RepricePayload(BaseModel):
    items: list[dict]       # [{id | url, price, old_price?}]


@app.post("/api/ingest/reprice")
def ingest_reprice(payload: RepricePayload, request: Request, db: Session = Depends(get_db)):
    """Correct a product's price from a PDP re-scrape (e.g. Public's hidden
    'Άπαιχτη Τιμή' price the category API doesn't carry). Updates today's
    latest price-history row IN PLACE so it doesn't create a spurious same-day
    price move; inserts a fresh row only if the latest reading is older."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    today = datetime.utcnow().date()
    updated = 0
    for it in payload.items:
        price = _f(it.get("price"))
        if price is None:
            continue
        product = None
        if it.get("id"):
            product = db.query(Product).filter(Product.id == int(it["id"])).first()
        elif it.get("url"):
            product = db.query(Product).filter(Product.url == it["url"]).first()
        if not product:
            continue
        old_price = _f(it.get("old_price"))
        latest = _latest_history(db, product.id)
        if latest and latest.scraped_at and latest.scraped_at.date() == today:
            latest.price = price
            if old_price is not None:
                latest.old_price = old_price
        else:
            db.add(PriceHistory(product_id=product.id, price=price, old_price=old_price))
        updated += 1
    db.commit()
    print(f"💶 Reprice: {updated} corrected from PDP")
    return {"repriced": updated}


@app.post("/api/ingest/stock")
def ingest_stock(payload: RepricePayload, request: Request, db: Session = Depends(get_db)):
    """Record a product-page stock check (runner --check-stock). Sets the
    availability on today's latest price-history row IN PLACE, so a stock
    check never adds a price reading; skipped if the product has no reading
    today (the next catalogue sweep carries it). Items: {url, availability}."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    today = datetime.utcnow().date()
    updated = skipped = 0
    photos = 0
    for it in payload.items:
        status = (it.get("availability") or "").strip()
        product = db.query(Product).filter(Product.url == it.get("url")).first() if it.get("url") else None
        if product and it.get("images") and _store_images(product, it.get("images")):
            photos += 1          # the stock check's page listed the gallery: kept once
        if not status or not product:
            skipped += 1
            continue
        latest = _latest_history(db, product.id)
        if latest and latest.scraped_at and latest.scraped_at.date() == today:
            latest.availability = status
            updated += 1
        else:
            skipped += 1
    db.commit()
    print(f"📦 Stock: {updated} availability updates ({skipped} skipped, {photos} new galleries)")
    return {"stock_updated": updated, "skipped": skipped, "galleries": photos}


# ── BestPrice market readings ───────────────────────────────────────────
BESTPRICE_TAG = '"source": "bestprice"'
CAPTURE_TAG = '"source": "browser-capture"'   # Public prices read from the owner's own browser'
_BP_AVAIL = {"in_stock": "InStock", "out_of_stock": "OutOfStock", "preorder": "OnOrder",
             "backorder": "OnOrder", "on_order": "OnOrder", "limited": "LastPieces"}


class MarketPayload(BaseModel):
    items: list[dict]   # [{brand, code, bp_id, title, offer_count, offers: [[shop, price, availability]]}]


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else round((xs[n // 2 - 1] + xs[n // 2]) / 2, 2)


@app.post("/api/ingest/market")
def ingest_market(payload: MarketPayload, request: Request, db: Session = Depends(get_db)):
    """Store one BestPrice reading per model per day (lowest, median, shop
    count, every offer read). When BestPrice lists a Public offer and the
    product has no Public reading today, the Public listing gets that price
    too - tagged source=bestprice - so Public stays current while its own
    site can't be scraped."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    today = datetime.utcnow().date()
    day = today.isoformat()
    public_by_code = {}
    for pid, name in db.query(Product.id, Product.name).filter(Product.site == "public",
                                                              Product.active == True).all():
        b, c = extract_model(name)
        if c:
            public_by_code.setdefault((b, c), []).append(pid)
    stored = public_filled = 0
    for it in payload.items:
        code = _norm_code(it.get("code"))
        offers = [o for o in (it.get("offers") or []) if len(o) >= 2 and isinstance(o[1], (int, float)) and o[1] > 0]
        if not code or not offers:
            continue
        offers.sort(key=lambda o: o[1])
        prices = [o[1] for o in offers]
        pub = next((o for o in offers if str(o[0]).strip().lower() == "public"), None)
        pub_avail = _BP_AVAIL.get(str(pub[2] if len(pub) > 2 else "").lower(), "") if pub else None
        row = db.query(MarketStat).filter(MarketStat.code == code, MarketStat.day == day).first()
        if not row:
            row = MarketStat(code=code, day=day)
            db.add(row)
        row.brand = (it.get("brand") or "").upper().replace(" ", "") or None
        row.bp_id, row.title = it.get("bp_id"), it.get("title")
        row.min_price, row.median_price = prices[0], _median(prices)
        row.offers_seen, row.offer_count = len(offers), it.get("offer_count") or len(offers)
        row.public_price = pub[1] if pub else None
        row.public_avail = pub_avail
        row.offers = json.dumps(offers, ensure_ascii=False)
        row.checked_at = datetime.utcnow()
        stored += 1
        if pub:
            pids = [pid for (b, c), ids in public_by_code.items()
                    if b == (row.brand or "") and (c == code or (min(len(c), len(code)) >= 6 and (c in code or code in c)))
                    for pid in ids]
            for pid in pids:
                latest = _latest_history(db, pid)
                if latest and latest.scraped_at and latest.scraped_at.date() == today:
                    continue      # Public's own reading today wins
                db.add(PriceHistory(product_id=pid, price=pub[1], availability=pub_avail or None,
                                    raw_data=json.dumps({"source": "bestprice", "bp_id": it.get("bp_id")})))
                public_filled += 1
    db.commit()
    print(f"🛒 Market: {stored} BestPrice readings, {public_filled} Public prices filled in")
    return {"stored": stored, "public_filled": public_filled}


@app.get("/api/market")
def get_market(request: Request, days: int = 30, db: Session = Depends(get_db)):
    days = max(1, min(days, 180))
    return respcache.serve(request, db, f"market:{days}", ("market_stats",),
                           lambda d: market_readings(d, days))


def market_readings(db: Session, days: int = 30):
    """Latest BestPrice reading per model, plus its daily lowest / median /
    Public price for the last `days` days: {code: {...latest, series: [[day, min, median, public]]}}."""
    since = (datetime.utcnow().date() - timedelta(days=max(1, min(days, 180)))).isoformat()
    out = {}
    for r in (db.query(MarketStat).filter(MarketStat.day >= since)
              .order_by(MarketStat.code, MarketStat.day).all()):
        e = out.setdefault(r.code, {"series": []})
        e["series"].append([r.day, r.min_price, r.median_price, r.public_price])
        e.update(brand=r.brand, bp_id=r.bp_id, title=r.title, day=r.day,
                 min=r.min_price, median=r.median_price, offers_seen=r.offers_seen,
                 offer_count=r.offer_count, public=r.public_price, public_avail=r.public_avail,
                 offers=json.loads(r.offers or "[]"))
    return out


class ReviewsPayload(BaseModel):
    items: list[dict]       # [{key, site, url, product_name, stars, title, text, date, verified}]


@app.post("/api/ingest/reviews")
def ingest_reviews(payload: ReviewsPayload, request: Request, db: Session = Depends(get_db)):
    """Customer reviews read off retailer product pages (scraper/reviews.py).
    Keyed by a hash of url + date + title + text: re-reading a page adds only
    the reviews not stored yet."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    keys = [str(it.get("key") or "") for it in payload.items]
    have = {k for (k,) in db.query(Review.key).filter(Review.key.in_([k for k in keys if k])).all()}
    added = 0
    for it in payload.items:
        k = str(it.get("key") or "")
        if not k or k in have or not it.get("url"):
            continue
        have.add(k)
        stars = it.get("stars")
        db.add(Review(key=k, site=it.get("site") or "", url=it["url"], product_name=it.get("product_name"),
                      stars=int(stars) if isinstance(stars, (int, float)) else None,
                      title=(it.get("title") or "")[:300], text=(it.get("text") or "")[:4000],
                      review_date=it.get("date"), verified=bool(it.get("verified"))))
        added += 1
    db.commit()
    return {"received": len(payload.items), "added": added}


@app.get("/api/reviews")
def get_reviews(request: Request, db: Session = Depends(get_db)):
    return respcache.serve(request, db, "reviews", ("reviews",), all_reviews)


def all_reviews(db: Session):
    """Every stored review, compact: {"p": {url: product_name}, "rows": [[url, stars, date, title, text, site]]}.
    The dashboard ties each url to its product (brand, department, type) and
    tags the text by purchase pillar itself."""
    names, rows = {}, []
    for r in db.query(Review).order_by(Review.url, Review.review_date.desc()).all():
        names.setdefault(r.url, r.product_name)
        rows.append([r.url, r.stars, r.review_date, r.title or "", r.text or "", r.site])
    return {"p": names, "rows": rows}


@app.get("/api/ingest/missing-ids")
def ingest_missing_ids(request: Request, site: Optional[str] = None,
                       limit: int = 300, db: Session = Depends(get_db)):
    """Products still lacking an EAN — the runner's --enrich-ids pass fetches
    their PDPs (JSON-LD Product markup) and pushes ids back via /api/ingest/ids."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    q = (db.query(Product.id, Product.url, Product.site)
         .filter(Product.active == True, (Product.ean == None) | (Product.ean == "")))
    if site:
        q = q.filter(Product.site == site)
    return [{"id": pid, "url": url, "site": s} for pid, url, s in q.limit(max(1, min(limit, 2000))).all()]


@app.get("/api/ingest/missing-specs")
def ingest_missing_specs(request: Request, site: Optional[str] = None,
                         limit: int = 150, db: Session = Depends(get_db)):
    """Products whose product page (PDP) should be read for specs the listing
    doesn't carry — the runner's spec pass visits them and pushes the spec
    table back via /api/ingest/specs. Most needed first: no energy class at
    all, then a class only borrowed from another retailer, then thin specs,
    then pages with no technologies yet (their feature bullets carry them).
    A page read in the last 60 days is not asked for again."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    fresh = datetime.utcnow() - timedelta(days=60)
    recent = {pid for pid, at in db.query(Product.id, Product.pdp_specs_at)
              .filter(Product.pdp_specs_at != None).all() if at and at >= fresh}
    ranked = []
    groups = _model_groups(db)
    gallery_asked = set()      # one page per model is enough for its photos
    for p in list_products(db):
        if not p.get("url") or (site and p["site"] != site):
            continue
        specs = p.get("specs") or {}
        # no gallery for this model at any shop yet, and this page wasn't read for
        # photos: one read of one of its pages (Kotsovolos / Plaisio) fills it
        gkey = min(groups.get(p["id"], [p["id"]]))
        wants_photos = (not p.get("photos") and not specs.get("__gv")
                        and p["site"] in ("kotsovolos", "plaisio") and gkey not in gallery_asked)
        # read recently: skip, unless it was read before feature bullets were kept
        # and still has no technologies (then read it once more), or its model has no photos
        if p["id"] in recent and (specs.get("__pv") or specs.get("__tech") or specs.get("__features")):
            if wants_photos:
                gallery_asked.add(gkey)
                ranked.append((4, 0, p))
            continue
        n = sum(1 for k in specs if not str(k).startswith("__"))
        labelled = p["category"] not in _NO_ENERGY_LABEL
        if labelled and not _energy_class(specs):
            rank = 0
        elif labelled and specs.get("__energy_from"):
            rank = 1
        elif n < 5:
            rank = 2
        elif not specs.get("__tech") and not specs.get("__features"):
            rank = 3          # no technologies yet: the page's feature bullets carry them
        elif wants_photos:
            rank = 4          # specs complete, but no photo gallery for this model yet
        else:
            continue
        if wants_photos:
            gallery_asked.add(gkey)
        ranked.append((rank, n, p))
    # within "no technologies", Plaisio first (its pages read fastest), then Kotsovolos
    site_order = {"plaisio": 0, "kotsovolos": 1, "public": 2}
    ranked.sort(key=lambda t: (t[0], site_order.get(t[2]["site"], 3) if t[0] >= 3 else 0, t[1]))
    return [{"id": p["id"], "url": p["url"], "site": p["site"], "category": p["category"], "need": r}
            for r, _, p in ranked[:max(1, min(limit, 2000))]]


class SpecsPayload(BaseModel):
    items: list[dict]       # [{id, specs: {label: value}}]


@app.post("/api/ingest/specs")
def ingest_specs(payload: SpecsPayload, request: Request, db: Session = Depends(get_db)):
    """Spec tables read from product pages. Stored on the product (not as a
    price reading), merged under the listing specs by /api/products. An empty
    table still records the visit, so that page isn't re-read for 60 days."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    updated = 0
    now = datetime.utcnow()
    for it in payload.items:
        try:
            product = db.query(Product).filter(Product.id == int(it.get("id"))).first()
        except Exception:
            product = None
        if not product:
            continue
        # the page's feature bullets and description carry the technologies: keep them
        # (longer limits); other "__" keys are internal to the runner and stay out
        keep = {"__features": 3000, "__desc": 1200, "__images": 3300, "__gv": 4}
        specs = {str(k)[:80]: str(v)[:keep.get(str(k), 200)] for k, v in (it.get("specs") or {}).items()
                 if k and v and (not str(k).startswith("__") or str(k) in keep)}
        specs["__pv"] = "2"   # read with features kept (pages read before this are asked for again once)
        if specs:
            old = {}
            try:
                old = json.loads(product.pdp_specs) if product.pdp_specs else {}
            except Exception:
                pass
            product.pdp_specs = json.dumps({**old, **specs}, ensure_ascii=False)
            updated += 1
        product.pdp_specs_at = now
    db.commit()
    return {"updated": updated, "received": len(payload.items)}


class IdsPayload(BaseModel):
    items: list[dict]       # [{id | url, ean?, mpn?}]


@app.post("/api/ingest/ids")
def ingest_ids(payload: IdsPayload, request: Request, db: Session = Depends(get_db)):
    """Identity-only updates from the enrichment pass: sets ean/mpn without
    writing a price-history row."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    updated = 0
    for it in payload.items:
        product = None
        if it.get("id"):
            product = db.query(Product).filter(Product.id == int(it["id"])).first()
        elif it.get("url"):
            product = db.query(Product).filter(Product.url == it["url"]).first()
        if not product:
            continue
        changed = False
        if it.get("ean"):
            product.ean = _re.sub(r"\D", "", str(it["ean"])) or product.ean
            changed = True
        if it.get("mpn"):
            product.mpn = str(it["mpn"]).strip() or product.mpn
            changed = True
        if changed:
            updated += 1
    db.commit()
    if updated:
        global _MATCHES_DIRTY
        _MATCHES_DIRTY = True
    print(f"🆔 Ids enriched: {updated}")
    return {"updated": updated}


@app.post("/api/ingest/retire")
def ingest_retire(request: Request, db: Session = Depends(get_db)):
    """Deactivate products the retailers have delisted. The runner calls this
    only after a FULL sweep (all sites, all categories), so anything whose
    newest price reading is older than RETIRE_HOURS wasn't found by that sweep
    — it's gone from the shelf. Retired products keep their history and come
    back automatically if a later scrape sees them again (ingest reactivates)."""
    token = os.getenv("INGEST_TOKEN", "")
    if not token or request.headers.get("X-Ingest-Token") != token:
        raise HTTPException(401, "Invalid or missing X-Ingest-Token")
    hours = float(os.getenv("RETIRE_HOURS", "48"))
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    latest = (
        db.query(PriceHistory.product_id, func.max(PriceHistory.scraped_at).label("mx"))
        .group_by(PriceHistory.product_id)
        .subquery()
    )
    last_seen = dict(db.query(latest.c.product_id, latest.c.mx).all())
    # A retailer with no reading at all in the last 12 hours wasn't scraped by
    # this sweep (blocked, down, or skipped) - its products aren't delisted, so
    # leave them alone rather than retiring a whole catalogue.
    # Readings that came from BestPrice (/api/ingest/market) don't count: they
    # mean the model is on the market, not that its retailer was swept.
    site_of = dict(db.query(Product.id, Product.site).all())
    fresh_since = datetime.utcnow() - timedelta(hours=12)
    swept = {site_of.get(pid) for (pid,) in
             db.query(PriceHistory.product_id).filter(
                 PriceHistory.scraped_at >= fresh_since,
                 (PriceHistory.raw_data == None) | ~PriceHistory.raw_data.like(f"%{BESTPRICE_TAG}%"))
             .distinct().all()}
    stale_ids = [pid for pid, mx in last_seen.items() if mx and mx < cutoff and site_of.get(pid) in swept]
    retired = 0
    if stale_ids:
        retired = (db.query(Product)
                   .filter(Product.active == True, Product.id.in_(stale_ids))
                   .update({Product.active: False}, synchronize_session=False))
        db.commit()

    # Same-site duplicates: two active rows sharing (site, retailer_sku) are the
    # same physical listing under two URLs (a retailer changed the URL, so a new
    # product row registered). Keep the freshest, deactivate the rest — this is
    # what age-based retire can't catch when both rows keep getting scraped.
    from collections import defaultdict
    bykey = defaultdict(list)
    for pid, site, sku in (db.query(Product.id, Product.site, Product.retailer_sku)
                           .filter(Product.active == True,
                                   Product.retailer_sku != None,
                                   Product.retailer_sku != "").all()):
        bykey[(site, sku)].append(pid)
    dupe_ids = []
    for ids in bykey.values():
        if len(ids) < 2:
            continue
        ids.sort(key=lambda i: (last_seen.get(i) or datetime.min, i), reverse=True)
        dupe_ids.extend(ids[1:])          # keep ids[0] (freshest), drop the rest
    deduped = 0
    if dupe_ids:
        deduped = (db.query(Product)
                   .filter(Product.active == True, Product.id.in_(dupe_ids))
                   .update({Product.active: False}, synchronize_session=False))
        db.commit()

    print(f"🧹 Retire: {retired} stale + {deduped} same-SKU duplicate(s) deactivated")
    if retired or deduped:
        global _MATCHES_DIRTY
        _MATCHES_DIRTY = True
    return {"retired": retired, "deduped": deduped, "cutoff_hours": hours}


# ── Cloud scraper endpoints (kept for testing / future proxy mode) ──────
@app.post("/api/scrape")
def scrape_products(payload: ScrapeRequest, background_tasks: BackgroundTasks):
    if not CLOUD_SCRAPE_AVAILABLE:
        raise HTTPException(503, "Cloud scraping is disabled — scraping runs on the local PC (local_runner.py)")
    background_tasks.add_task(run_scrape_job, payload.urls)
    return {"status": "started", "urls": len(payload.urls)}


@app.post("/api/scrape/all")
def scrape_all(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if not CLOUD_SCRAPE_AVAILABLE:
        raise HTTPException(503, "Cloud scraping is disabled — scraping runs on the local PC (local_runner.py)")
    products = db.query(Product).filter(Product.active == True).all()
    urls = [p.url for p in products]
    background_tasks.add_task(run_scrape_job, urls)
    return {"status": "started", "products": len(urls)}


# ── SRP / MAP pricing policy ─────────────────────────────────────────────
def _norm_code(c: str) -> str:
    import re
    return re.sub(r"[^A-Z0-9]", "", str(c or "").upper())


@app.get("/api/srp")
def list_srp(db: Session = Depends(get_db)):
    return [
        {
            "model_code": r.model_code, "brand": r.brand,
            "srp": r.srp, "map_price": r.map_price,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in db.query(Srp).all()
    ]


@app.post("/api/srp/import")
def import_srp(payload: SrpImportPayload, db: Session = Depends(get_db)):
    """Upsert SRP/MAP rows (keyed by normalized model code). The dashboard
    parses the brand team's CSV client-side, previews the match against the
    live catalogue, then posts the confirmed rows here."""
    if payload.replace:
        db.query(Srp).delete()
    upserted = skipped = 0
    for row in payload.rows:
        code = _norm_code(row.model_code)
        if not code or row.srp is None or row.srp <= 0:
            skipped += 1
            continue
        rec = db.query(Srp).filter(Srp.model_code == code).first()
        if rec:
            rec.srp = row.srp
            rec.map_price = row.map_price
            rec.brand = row.brand or rec.brand
            rec.updated_at = datetime.utcnow()
        else:
            db.add(Srp(model_code=code, brand=row.brand,
                       srp=row.srp, map_price=row.map_price))
        upserted += 1
    db.commit()
    return {"upserted": upserted, "skipped": skipped, "total": db.query(Srp).count()}


@app.delete("/api/srp/{code}")
def delete_srp(code: str, db: Session = Depends(get_db)):
    rec = db.query(Srp).filter(Srp.model_code == _norm_code(code)).first()
    if not rec:
        raise HTTPException(404, "SRP entry not found")
    db.delete(rec)
    db.commit()
    return {"deleted": rec.model_code}


# ── Data freshness / scrape status ──────────────────────────────────────
@app.get("/api/status")
def data_status(db: Session = Depends(get_db)):
    """Per-retailer freshness: when each site's data was last scraped and how
    many active products it has. The dashboard uses this for its staleness
    badge; a monitoring cron can alert when last_scraped falls behind."""
    rows = (
        db.query(Product.site,
                 func.max(PriceHistory.scraped_at),
                 func.count(func.distinct(Product.id)))
        .join(PriceHistory, PriceHistory.product_id == Product.id)
        .filter(Product.active == True)
        .group_by(Product.site)
        .all()
    )
    # identity coverage: how many active products carry EAN / MPN / retailer
    # SKU per site — the health metric for the matching layer
    idrows = (
        db.query(Product.site,
                 func.count(Product.id),
                 func.count(Product.ean),
                 func.count(Product.mpn),
                 func.count(Product.retailer_sku))
        .filter(Product.active == True)
        .group_by(Product.site)
        .all()
    )
    identity = {
        s: {"products": n, "ean": e, "mpn": m, "sku": k,
            "ean_pct": round(e / n * 100, 1) if n else 0}
        for s, n, e, m, k in idrows
    }
    return {
        "sites": {
            site: {
                "last_scraped": mx.isoformat() if mx else None,
                "products": n,
            }
            for site, mx, n in rows
        },
        "identity": identity,
        "server_time": datetime.utcnow().isoformat(),
    }


# ── Server-side product matching ─────────────────────────────────────────
# Python port of the dashboard's model-code extractor, so the server can
# match by normalized code when EAN/MPN are absent. Keep in sync with the
# frontend extractModel() — same brand list, stop words, tokenizer rules.
import re as _re

_M_BRANDS = ["WHIRLPOOL","SAMSUNG","LG","BOSCH","SIEMENS","PITSOS","DELONGHI","DE LONGHI","AEG",
    "BEKO","HISENSE","TOSHIBA","SHARP","CANDY","LIEBHERR","MIELE","INVENTOR","MORRIS","UNITED",
    "CROWN","MIDEA","HAIER","TCL","DAVOLINE","ELECTROLUX","INDESIT","HOTPOINT","GORENJE","TEKA",
    "FINLUX","PHILCO","FRANKE","NEFF","SMEG","BERTAZZONI","KENDRIX","OMNYS","PROFI COOK","PROFICOOK",
    "LA SOMMELIERE","JURO PRO","JURO-PRO","ESKIMO","ROBIN","CARAD","TELEFUNKEN","NASCO","KARAMCO",
    # cooking + dishwashing brands (kept in sync with the dashboard's BRANDS)
    "ELICA","FABER","LA GERMANIA","PYRAMIS","CECOTEC","KÜPPERSBUSCH","KUPPERSBUSCH","HOOVER","BRANDT",
    "ZANUSSI","SINGER","ROHNSON","IZZY","ESTIA",
    # smaller cooling / laundry brands seen in the listings (Nov 2026)
    "LA SOMMELIÈRE","TESLA","INDELB","XIAOMI","MIJIA","SANGIORGIO","FRIGELUX","MATSUI","MONDIN",
    "KITCHENAID","KENWOOD","HITACHI","GRUNDIG","PRIMO","FIRST AUSTRIA","LES PETITS CHAMPS",
    "OPERA ITALIANA","EASYWASH","SOGO", "AIRFORCE", "LOFRA", "LIFE", "LEXICAL", "HEINNER", "GLEM GAS", "GLEMGAS", "NEOX", "TURBOTRONIC", "SENCOR", "BERLINGER", "TELEMAX", "ARTEL", "HENDI", "MAYTAG", "AMICA", "KOENIG", "TAURUS", "PANASONIC", "SAGE", "AIWA", "HOMEVERO", "KORTING", "SANDSTROM", "VIDAXL", "IQ"]
_M_LOOKALIKE = str.maketrans("ΑΒΕΖΗΙΚΜΝΟΡΤΥΧ", "ABEZHIKMNOPTYX")
_M_STOP = {"LT","L","CM","ML","KG","DB","W","KWH","NO","FROST","TOTAL","LOW","FULL","EASY","STATIC",
    "INOX","WHITE","BLACK","SILVER","INVERTER","CLASS","ENERGY","GALA","ED","EU","PEAK","BIOFRESH",
    "GRANDCRU","SELECTION","VINIDOR","COLLECTION","FRESH","PRO","PLUS","SMART"}
_M_UNITS = {"LT","L","CM","ML","KG","DB","W","KWH"}
_M_GREEK = _re.compile("[\u0370-\u03ff\u1f00-\u1fff]")


def _brand_in(up, brands):
    """The brand named in an (upper-case) product name: a known brand as a whole
    word, the one nearest the start, so "MORRIS MRS31252LG" is Morris and not
    LG from the code. Returns (brand, position)."""
    up = up.replace("WHIRPOOL", "WHIRLPOOL")   # a shop's misspelling
    best, at = "", -1
    for b in brands:
        m = _re.search(r"(?<![A-Z0-9])" + _re.escape(b) + r"(?![A-Z0-9])", up)
        if m and (at < 0 or m.start() < at or (m.start() == at and len(b) > len(best))):
            best, at = b, m.start()
    return best, at


def extract_model(name: str):
    """(brand, normalized code) from a scraped product name."""
    if not name:
        return "", ""
    up = str(name).upper().translate(_M_LOOKALIKE).replace("WHIRPOOL", "WHIRLPOOL")
    brand, at = _brand_in(up, _M_BRANDS)
    rest = up[at + len(brand):] if brand else up
    tokens = [t for t in _re.sub(r"[^\w ]+", " ", rest, flags=_re.UNICODE)
              .replace("_", " ").split() if t]
    code_tokens = []
    for i, t in enumerate(tokens):
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if _M_GREEK.search(t):
            break
        if t in _M_STOP:
            break
        if _re.fullmatch(r"\d{2,4}", t) and (nxt is None or nxt in _M_UNITS or (nxt and _M_GREEK.search(nxt))):
            break
        if (_re.search(r"\d", t)
                or (len(t) <= 5 and t.isalpha() and nxt and _re.search(r"\d", nxt))
                or (len(t) <= 4 and t.isalpha() and code_tokens)):
            code_tokens.append(t)
        else:
            if code_tokens:
                break
        if len(code_tokens) >= 6:
            break
    code = _re.sub(r"[^A-Z0-9]", "", "".join(code_tokens))
    return brand.replace(" ", ""), code


_MATCHES_DIRTY = True   # set by ingest/retire/review; GET /api/matches rebuilds lazily


def _rebuild_matches(db: Session):
    """Recompute match groups: overrides('same') → EAN → MPN → code → fuzzy,
    via union-find with two cannot-link rules checked on every merge:
      * a human 'different' verdict between any two members, and
      * two different listings from the same retailer — one model is listed
        once per retailer, so a second SKU from the same site means the merge
        would join different models (same-SKU URL twins count as one listing).
    Fuzzy links are only a short suffix on the same brand's code (colour
    variants: WHK2543X → WHK2543X53) and only when unambiguous, so families of
    codes sharing a stem can't chain into one giant group."""
    from collections import defaultdict
    prods = (db.query(Product.id, Product.name, Product.site, Product.ean, Product.mpn,
                      Product.retailer_sku)
             .filter(Product.active == True).all())
    id_set = {p.id for p in prods}
    parent = {p.id: p.id for p in prods}
    # per component: member ids, forbidden partners, and listing identity per site
    members_of = {p.id: {p.id} for p in prods}
    forbid = defaultdict(set)
    listing = {p.id: f"{p.site}:{p.retailer_sku}" if p.retailer_sku else f"{p.site}:#{p.id}" for p in prods}
    sites_of = {p.id: {p.site: {listing[p.id]}} for p in prods}
    for o in db.query(MatchOverride).filter(MatchOverride.verdict == "different").all():
        if o.product_a in id_set and o.product_b in id_set:
            forbid[o.product_a].add(o.product_b)
            forbid[o.product_b].add(o.product_a)
    comp_forbid = {p.id: set(forbid[p.id]) for p in prods}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    edges = []

    def union(a, b, method):
        ra, rb = find(a), find(b)
        if ra == rb:
            edges.append((a, b, method))
            return True
        if members_of[ra] & comp_forbid[rb] or members_of[rb] & comp_forbid[ra]:
            return False                      # a human said these differ
        if method != "override":
            for site, keys in sites_of[rb].items():
                if site in sites_of[ra] and sites_of[ra][site] != keys:
                    return False              # second, different listing at one retailer
        if len(members_of[ra]) < len(members_of[rb]):
            ra, rb = rb, ra
        parent[rb] = ra
        members_of[ra] |= members_of.pop(rb)
        comp_forbid[ra] |= comp_forbid.pop(rb)
        for site, keys in sites_of.pop(rb).items():
            sites_of[ra].setdefault(site, set()).update(keys)
        edges.append((a, b, method))
        return True

    def link_by_key(key_of, method, minlen):
        buckets = defaultdict(list)
        for p in prods:
            k = key_of(p)
            if k and len(k) >= minlen:
                buckets[k].append(p.id)
        for ids in buckets.values():
            for other in ids[1:]:
                union(ids[0], other, method)

    # human 'same' verdicts merge first and mark the group human-verified
    for o in db.query(MatchOverride).filter(MatchOverride.verdict == "same").all():
        if o.product_a in id_set and o.product_b in id_set:
            union(o.product_a, o.product_b, "override")
    link_by_key(lambda p: _re.sub(r"\D", "", p.ean or ""), "ean", 8)
    link_by_key(lambda p: _re.sub(r"[^A-Z0-9]", "", (p.mpn or "").upper()), "mpn", 4)
    codes = {p.id: extract_model(p.name or "") for p in prods}
    link_by_key(lambda p: codes[p.id][1] if len(codes[p.id][1]) >= 4 else "", "code", 4)
    # fuzzy: same brand, the longer code = the shorter + a ≤4-char suffix
    # (colour/variant), and the shorter code must have exactly one such
    # extension — a stem shared by several models links nothing
    keymap = defaultdict(list)
    for p in prods:
        b, c = codes[p.id]
        if b and len(c) >= 6:
            keymap[(b, c)].append(p.id)
    by_brand = defaultdict(list)
    for (b, c) in keymap:
        by_brand[b].append(c)
    for b, cs in by_brand.items():
        for short_c in cs:
            ext = [c for c in cs if c != short_c and c.startswith(short_c) and len(c) - len(short_c) <= 4]
            if len(ext) == 1:
                union(keymap[(b, short_c)][0], keymap[(b, ext[0])][0], "fuzzy")
    members = defaultdict(list)
    for p in prods:
        members[find(p.id)].append(p.id)
    gmeth = defaultdict(set)
    for a, b, m in edges:
        if find(a) == find(b):
            gmeth[find(a)].add(m)
    db.query(ProductMatch).delete()
    now = datetime.utcnow()
    for root, ids in members.items():
        if len(ids) < 2:
            continue
        ms = gmeth[root]
        human = "override" in ms
        brands = {codes[i][0] for i in ids if codes[i][0]}
        if human:
            status, method = "confirmed", "override"
        elif len(brands) > 1:
            status = "conflict"
            method = "fuzzy" if "fuzzy" in ms else "code" if "code" in ms else "mpn" if "mpn" in ms else "ean"
        elif "fuzzy" in ms:
            status, method = "conflict", "fuzzy"
        elif not (ms & {"ean", "mpn"}):
            status, method = "codeonly", "code"
        else:
            status, method = "confirmed", ("ean" if "ean" in ms else "mpn")
        for pid in ids:
            db.add(ProductMatch(group_key=f"g{root}", product_id=pid,
                                method=method, status=status, human=human, computed_at=now))
    db.commit()


class MatchReviewPayload(BaseModel):
    model_config = {"protected_namespaces": ()}
    product_ids: list[int]
    verdict: str            # "same" | "different"
    # partial confirm: product_ids are one model, each of `rest` is NOT that model
    rest: list[int] = []


@app.get("/api/matches")
def get_matches(request: Request, status: Optional[str] = None, db: Session = Depends(get_db)):
    _refresh_matches(db)
    name = "matches:" + (status if status in ("confirmed", "codeonly", "conflict") else "x" if status else "")
    return respcache.serve(request, db, name, ("product_matches", "match_suggestions"),
                           lambda d: list_matches(d, status))


_MATCH_LOCK = threading.Lock()


def _refresh_matches(db: Session):
    """Rebuild the match groups if an ingest or a review made them out of date."""
    global _MATCHES_DIRTY
    if not (_MATCHES_DIRTY or db.query(ProductMatch.id).first() is None):
        return
    with _MATCH_LOCK:                   # a visitor and the warm-up never rebuild at once
        if _MATCHES_DIRTY or db.query(ProductMatch.id).first() is None:
            _MATCHES_DIRTY = False      # first: a write during the rebuild marks it again
            try:
                _rebuild_matches(db)
            except Exception:
                _MATCHES_DIRTY = True
                raise


def list_matches(db: Session, status: Optional[str] = None):
    from collections import defaultdict
    rows = db.query(ProductMatch).all()
    groups = {}
    for r in rows:
        g = groups.setdefault(r.group_key, {"key": r.group_key, "method": r.method,
                                            "status": r.status, "human": bool(r.human),
                                            "product_ids": []})
        g["product_ids"].append(r.product_id)
    counts = defaultdict(int)
    for g in groups.values():
        counts[g["status"]] += 1
    # attach LLM suggestions by the group's sorted product-id signature
    sugg = {s.sig: s for s in db.query(MatchSuggestion).all()}
    for g in groups.values():
        s = sugg.get(",".join(str(i) for i in sorted(g["product_ids"])))
        if s:
            g["suggestion"] = {"verdict": s.verdict, "reason": s.reason}
    out = [g for g in groups.values() if not status or g["status"] == status]
    out.sort(key=lambda g: -len(g["product_ids"]))
    return {"computed_at": rows[0].computed_at.isoformat() if rows else None,
            "counts": dict(counts), "groups": out}


# ── LLM match adjudication (advisory; humans confirm) ────────────────────
_ADJ_PROMPT = (
    "You adjudicate product matches for a Greek major-appliance price-comparison tool. "
    "Each group below holds listings from different Greek retailers (Kotsovolos, Public, Plaisio) "
    "that our matcher grouped as POSSIBLY the same commercial model. For each group decide whether "
    "ALL listings are the same manufacturer model. Treat as the SAME model: retailer naming "
    "differences, Greek vs Latin text, added marketing words (e.g. 'Total No Frost', litres, colour "
    "words), and colour/finish suffixes that denote the same model. Treat as DIFFERENT if any listing "
    "is a distinct model (different model code, capacity class, or product type). "
    "Respond with ONLY a JSON array, one object per group: "
    '{"i": <index>, "verdict": "same"|"different"|"uncertain", "reason": "<max 12 words>"}. '
    "Use 'same' only when confident every listing is the same model; 'different' when at least one "
    "differs; 'uncertain' when the data is insufficient.\n\nGroups:\n"
)


def _call_claude(prompt: str, model: str, max_tokens: int = 1500):
    """Anthropic Messages API via stdlib (no extra backend dependency)."""
    import urllib.request
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        return None
    body = json.dumps({"model": model, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read())
    return "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict))


def _parse_adj(txt: str):
    if not txt:
        return {}
    m = _re.search(r"\[.*\]", txt, _re.S)
    if not m:
        return {}
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return {}
    out = {}
    for o in arr:
        if isinstance(o, dict) and "i" in o and o.get("verdict") in ("same", "different", "uncertain"):
            out[int(o["i"])] = {"verdict": o["verdict"], "reason": str(o.get("reason", ""))[:160]}
    return out


@app.post("/api/matches/adjudicate")
def adjudicate_matches(limit: int = 40, db: Session = Depends(get_db)):
    """Send conflict/code-only groups lacking a suggestion to the LLM and store
    its advisory verdicts. Idempotent + progressive: already-suggested groups
    are skipped, so repeated calls chew through the backlog cheaply."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(503, "ANTHROPIC_API_KEY is not set on the server — add it on Railway to enable AI review.")
    _refresh_matches(db)
    from collections import defaultdict
    gm = defaultdict(list)
    for r in db.query(ProductMatch).filter(ProductMatch.status.in_(["conflict", "codeonly"])).all():
        gm[r.group_key].append(r.product_id)
    have = {s.sig for s in db.query(MatchSuggestion).all()}
    todo = []
    for ids in gm.values():
        sig = ",".join(str(i) for i in sorted(ids))
        if sig in have:
            continue
        todo.append((sig, sorted(ids)))
        if len(todo) >= max(1, min(limit, 80)):
            break
    total_pending = len([1 for ids in gm.values()
                         if ",".join(str(i) for i in sorted(ids)) not in have])
    if not todo:
        return {"adjudicated": 0, "pending": 0}
    allids = [i for _, ids in todo for i in ids]
    prod = {p.id: p for p in db.query(Product).filter(Product.id.in_(allids)).all()}
    latest, seen = {}, {}
    for pid, price, ts in (db.query(PriceHistory.product_id, PriceHistory.price, PriceHistory.scraped_at)
                           .filter(PriceHistory.product_id.in_(allids)).all()):
        if pid not in seen or (ts and ts > seen[pid]):
            seen[pid] = ts
            latest[pid] = price
    groups = []
    for gi, (sig, ids) in enumerate(todo):
        listings = []
        for i in ids:
            p = prod.get(i)
            if not p:
                continue
            listings.append({"site": p.site, "name": p.name,
                             "mpn": p.mpn or "", "price": latest.get(i)})
        groups.append({"i": gi, "listings": listings})
    try:
        txt = _call_claude(_ADJ_PROMPT + json.dumps(groups, ensure_ascii=False),
                           os.getenv("ADJUDICATE_MODEL", "claude-haiku-4-5-20251001"))
    except Exception as e:
        raise HTTPException(502, f"LLM call failed: {str(e)[:120]}")
    verdicts = _parse_adj(txt)
    model = os.getenv("ADJUDICATE_MODEL", "claude-haiku-4-5-20251001")
    saved = 0
    for gi, (sig, ids) in enumerate(todo):
        v = verdicts.get(gi)
        if not v:
            continue
        rec = db.query(MatchSuggestion).filter(MatchSuggestion.sig == sig).first()
        if rec:
            rec.verdict, rec.reason, rec.model = v["verdict"], v["reason"], model
            rec.created_at = datetime.utcnow()
        else:
            db.add(MatchSuggestion(sig=sig, verdict=v["verdict"], reason=v["reason"], model=model))
        saved += 1
    db.commit()
    return {"adjudicated": saved, "pending": max(0, total_pending - saved)}


@app.post("/api/matches/review")
def review_match(payload: MatchReviewPayload, db: Session = Depends(get_db)):
    global _MATCHES_DIRTY
    if payload.verdict not in ("same", "different"):
        raise HTTPException(400, "verdict must be 'same' or 'different'")
    ids = sorted(set(payload.product_ids))
    rest = sorted(set(payload.rest) - set(ids))
    if len(ids) < 2 and not rest:
        raise HTTPException(400, "need at least two product_ids (or a rest to split off)")

    def put(a, b, verdict):
        a, b = min(a, b), max(a, b)               # canonical pair order
        rec = (db.query(MatchOverride)
               .filter(MatchOverride.product_a == a, MatchOverride.product_b == b).first())
        if rec:
            rec.verdict = verdict
        else:
            db.add(MatchOverride(product_a=a, product_b=b, verdict=verdict))

    saved = 0
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            put(ids[i], ids[j], payload.verdict); saved += 1
    for a in ids:                                  # selected ≠ every unselected listing
        for b in rest:
            put(a, b, "different"); saved += 1
    # the human verdict supersedes any AI suggestion for this group
    db.query(MatchSuggestion).filter(
        MatchSuggestion.sig == ",".join(str(i) for i in sorted(ids + rest))).delete()
    db.commit()
    _MATCHES_DIRTY = True
    _rebuild_matches(db)
    _MATCHES_DIRTY = False
    return {"saved": saved, "verdict": payload.verdict}


# ── Promo analytics ──────────────────────────────────────────────────────
@app.get("/api/promo-stats")
def get_promo_stats(request: Request, days: int = 30, db: Session = Depends(get_db)):
    days = 90 if days >= 60 else 30
    return respcache.serve(request, db, f"promo:{days}", ("products", "price_history"),
                           lambda d: promo_stats(d, days))


def promo_stats(db: Session, days: int = 30):
    """Promo activity over a window, computed from price history old_price
    readings. Returns per-retailer aggregates plus one record per product
    that had any promo activity (promo days, spell count, longest spell,
    depths). Brand-level aggregation happens in the dashboard, which owns
    the brand-extraction logic and the active filters."""
    days = 90 if days >= 60 else 30
    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = (
        db.query(PriceHistory.product_id, PriceHistory.price,
                 PriceHistory.old_price, PriceHistory.scraped_at)
        .join(Product, Product.id == PriceHistory.product_id)
        .filter(Product.active == True, PriceHistory.scraped_at >= cutoff)
        .all()
    )
    # collapse to one observation per product per day: on-promo + deepest cut
    from collections import defaultdict
    daily = defaultdict(dict)          # pid -> {date: depth% (0 = not on promo)}
    for pid, price, old, ts in rows:
        if ts is None:
            continue
        d = ts.date()
        depth = 0.0
        if price and old and old > price + 0.5:
            depth = (1 - price / old) * 100
        if depth > daily[pid].get(d, -1):
            daily[pid][d] = depth
    prod_site = dict(db.query(Product.id, Product.site)
                     .filter(Product.active == True).all())
    site_tot = defaultdict(lambda: {"skus": 0, "promoted": 0, "depths": []})
    products_out = []
    for pid, by_day in daily.items():
        ds = sorted(by_day)
        promo_days = [d for d in ds if by_day[d] > 0]
        depths = [by_day[d] for d in promo_days]
        st = site_tot[prod_site.get(pid, "?")]
        st["skus"] += 1
        if not promo_days:
            continue
        st["promoted"] += 1
        st["depths"].extend(depths)
        # promo spells: runs of promo days, tolerating <=3-day scrape gaps
        spells, max_spell = 1, 0
        start = prev = promo_days[0]
        for d in promo_days[1:]:
            if (d - prev).days <= 3:
                prev = d
            else:
                max_spell = max(max_spell, (prev - start).days + 1)
                spells += 1
                start = prev = d
        max_spell = max(max_spell, (prev - start).days + 1)
        products_out.append({
            "id": pid,
            "days_observed": len(ds),
            "promo_days": len(promo_days),
            "spells": spells,
            "max_spell_days": max_spell,
            "avg_depth": round(sum(depths) / len(depths), 1),
            "max_depth": round(max(depths), 1),
            "current": bool(ds and by_day[ds[-1]] > 0),
        })
    sites = {
        s: {
            "skus_seen": v["skus"],
            "skus_promoted": v["promoted"],
            "promo_share": round(v["promoted"] / v["skus"] * 100, 1) if v["skus"] else 0,
            "avg_depth": round(sum(v["depths"]) / len(v["depths"]), 1) if v["depths"] else 0,
        }
        for s, v in site_tot.items()
    }
    return {"days": days, "sites": sites, "products": products_out}


# ── Price history ────────────────────────────────────────────────────────
@app.get("/api/history/daily")
def get_history_daily(request: Request, days: int = 90, db: Session = Depends(get_db)):
    days = max(1, min(days, 180))
    return respcache.serve(request, db, f"history:{days}", ("products", "price_history"),
                           lambda d: history_daily(d, days))


def history_daily(db: Session, days: int = 90):
    """Compact price history for the dashboard: per product, its reading on
    the first day of the window and then only the days its price, was-price
    or stock status changed (the day's last reading). The dashboard carries
    values forward across `days` (every day with a scrape), so this covers
    90 days in a fraction of the rows the raw log needs.

    {"days": ["2026-10-01", ...],
     "p":    {"<product id>": [name, site], ...},
     "rows": [[product_id, day_index, price, old_price, availability, "HH:MM"], ...]}"""
    days = max(1, min(days, 180))
    since = datetime.utcnow() - timedelta(days=days)
    q = (db.query(PriceHistory.product_id, PriceHistory.price, PriceHistory.old_price,
                  PriceHistory.availability, PriceHistory.scraped_at)
         .filter(PriceHistory.scraped_at >= since)
         .order_by(PriceHistory.product_id, PriceHistory.scraped_at))
    day_ix, rows = {}, []
    cur_pid = cur_day = None
    cur = None            # (price, old, avail, scraped_at) - last reading of cur_day
    emitted = None        # (price, old, avail) last emitted for cur_pid

    def flush():
        nonlocal emitted
        if cur is None:
            return
        sig = (cur[0], cur[1], cur[2] or "")
        if sig != emitted:
            rows.append([cur_pid, cur_day, cur[0], cur[1], cur[2] or "", cur[3].strftime("%H:%M")])
            emitted = sig

    for pid, price, old, avail, at in q.yield_per(5000):
        if at is None:
            continue
        d = at.date().isoformat()
        if pid != cur_pid:
            flush()
            cur_pid, cur_day, cur, emitted = pid, d, None, None
        elif d != cur_day:
            flush()
            cur_day = d
        day_ix.setdefault(d, None)
        cur = (price, old, avail, at)
    flush()
    day_list = sorted(day_ix)
    pos = {d: i for i, d in enumerate(day_list)}
    for r in rows:
        r[1] = pos[r[1]]
    pids = {r[0] for r in rows}
    names = {}
    for i in range(0, len(pids), 900):          # SQLite's bound-parameter limit
        chunk = list(pids)[i:i + 900]
        for pid, name, site in db.query(Product.id, Product.name, Product.site).filter(Product.id.in_(chunk)).all():
            names[str(pid)] = [name, site]
    val = {"days": day_list, "p": names, "rows": rows}
    return val


@app.get("/api/history")
def get_history(product_id: Optional[int] = None, limit: int = 200,
                days: Optional[int] = None, db: Session = Depends(get_db)):
    q = db.query(PriceHistory, Product).join(Product, PriceHistory.product_id == Product.id)
    if product_id:
        q = q.filter(PriceHistory.product_id == product_id)
    if days:
        q = q.filter(PriceHistory.scraped_at >= datetime.utcnow() - timedelta(days=days))
    rows = q.order_by(PriceHistory.scraped_at.desc()).limit(limit).all()
    return [
        {
            "id": h.id, "product_id": h.product_id,
            "product": p.name, "site": p.site,
            "price": h.price, "old_price": h.old_price,
            "availability": h.availability,
            "scraped_at": h.scraped_at.isoformat() if h.scraped_at else None,
        }
        for h, p in rows
    ]


# ── Alerts ───────────────────────────────────────────────────────────────
@app.get("/api/alerts")
def get_alerts(limit: int = 50, db: Session = Depends(get_db)):
    alerts = db.query(Alert).order_by(Alert.triggered_at.desc()).limit(limit).all()
    return [
        {
            "id": a.id, "product_name": a.product_name, "site": a.site,
            "condition": a.condition, "threshold": a.threshold,
            "current_price": a.current_price, "email_sent": a.email_sent,
            "triggered_at": a.triggered_at.isoformat() if a.triggered_at else None,
        }
        for a in alerts
    ]


# ── Competitor comparison ────────────────────────────────────────────────
@app.get("/api/competitors")
def competitor_comparison(db: Session = Depends(get_db)):
    products = db.query(Product).filter(Product.active == True).all()
    result = []
    for p in products:
        latest = _latest_history(db, p.id)
        result.append({
            "product_id": p.id,
            "name": p.name,
            "site": p.site,
            "url": p.url,
            "latest_price": latest.price if latest else None,
            "scraped_at": latest.scraped_at.isoformat() if latest and latest.scraped_at else None,
        })
    return result


# ── Dashboard summary ────────────────────────────────────────────────────
@app.get("/api/dashboard")
def dashboard_summary(db: Session = Depends(get_db)):
    products = db.query(Product).filter(Product.active == True).all()
    alert_count = db.query(Alert).count()
    sites = list(set(p.site for p in products))
    return {
        "products_tracked": len(products),
        "sites_monitored": len(sites),
        "active_alerts": alert_count,
        "sites": sites,
        "schedule": "09:00 & 17:00 Europe/Athens (local runner)",
    }


# ── Exports ──────────────────────────────────────────────────────────────
def _csv_history_response(db: Session):
    products = db.query(Product).all()
    history = db.query(PriceHistory).order_by(PriceHistory.scraped_at.desc()).all()
    data = export_price_history_csv(products, history)
    return StreamingResponse(
        iter([data]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=price_history.csv"},
    )


def _xlsx_response(db: Session):
    products = db.query(Product).all()
    history = db.query(PriceHistory).order_by(PriceHistory.scraped_at.desc()).all()
    alerts = db.query(Alert).order_by(Alert.triggered_at.desc()).all()
    data = export_full_excel(products, history, alerts)
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=pricedge_report.xlsx"},
    )


@app.get("/api/export/csv/history")
def export_csv_history(db: Session = Depends(get_db)):
    return _csv_history_response(db)


@app.get("/api/export/csv")
def export_csv_alias(db: Session = Depends(get_db)):
    return _csv_history_response(db)


@app.get("/api/export/excel")
def export_excel_alias(db: Session = Depends(get_db)):
    return _xlsx_response(db)


@app.get("/api/export/xlsx")
def export_xlsx(db: Session = Depends(get_db)):
    return _xlsx_response(db)


# ── Monthly competitor prices ─────────────────────────────────────────────
_EXPORT_DEPTS = {"washing_machine": "Laundry", "washer_dryer": "Laundry", "dryer": "Laundry",
                 "dw_free_60": "Dishwashing", "dw_free_45": "Dishwashing", "dw_bi_60": "Dishwashing",
                 "dw_bi_45": "Dishwashing", "dw_compact": "Dishwashing"}
_EXPORT_SKIP = {"cooker", "oven", "hob", "hood", "microwave"}     # cooking is out of scope
_OWN = {"WHIRLPOOL", "INDESIT", "BEKO"}


def _is_own(brand, dept):
    return brand in _OWN or (brand == "HOTPOINT" and dept == "Dishwashing")


@app.get("/api/export/monthly")
def export_monthly(db: Session = Depends(get_db)):
    """Competitor models in Cooling, Laundry and Dishwashing (every brand but
    Whirlpool / Indesit / Beko, and Hotpoint in dishwashing), one price per
    month for as far back as history goes. A month's price is the median of
    that month's daily shelf prices (a day = its last reading), so a one-day
    promo or a glitch doesn't set it. Each row names your closest model: same
    subcategory, nearest current price."""
    from collections import defaultdict
    prods = {}
    for p in db.query(Product).all():
        if p.category in _EXPORT_SKIP:
            continue
        dept = _EXPORT_DEPTS.get(p.category, "Cooling")
        brand, code = extract_model(p.name)
        prods[p.id] = dict(dept=dept, cat=p.category, brand=brand, code=code, name=p.name,
                           site=p.site, sku=p.retailer_sku, active=p.active)
    # daily price per product (last reading of the day), then per month
    daily = defaultdict(dict)                     # pid -> {day: price}
    q = (db.query(PriceHistory.product_id, PriceHistory.scraped_at, PriceHistory.price)
         .filter(PriceHistory.price != None).order_by(PriceHistory.product_id, PriceHistory.scraped_at))
    for pid, at, price in q.yield_per(5000):
        if pid in prods and at and price and price > 0:
            daily[pid][at.date().isoformat()] = price
    # merge listings of the same model at the same retailer (URL changes)
    rows = {}
    for pid, info in prods.items():
        if pid not in daily:
            continue
        key = (info["site"], info["brand"], info["code"] or info["name"].upper())
        r = rows.setdefault(key, dict(info, days={}, pids=[]))
        r["pids"].append(pid)
        r["active"] = r["active"] or info["active"]
        for d, v in daily[pid].items():
            r["days"][d] = min(v, r["days"].get(d, v))
    months_all = set()
    for r in rows.values():
        bym = defaultdict(list)
        for d, v in r["days"].items():
            bym[d[:7]].append(v)
        r["months"] = {m: _median(v) for m, v in bym.items()}
        months_all.update(r["months"])
        last_day = max(r["days"])
        r["latest"] = r["days"][last_day]
    months = sorted(months_all)
    # your models by subcategory, for "closest model of yours"
    own_by_cat = defaultdict(list)
    for r in rows.values():
        if _is_own(r["brand"], r["dept"]) and r["active"]:
            own_by_cat[r["cat"]].append(r)
    comp = [r for r in rows.values() if not _is_own(r["brand"], r["dept"])]
    for r in comp:
        cands = own_by_cat.get(r["cat"]) or []
        near = min(cands, key=lambda o: abs(o["latest"] - r["latest"]), default=None)
        r["closest"] = (f"{near['brand'].title()} {near['code'] or near['name']}".strip(), near["latest"]) if near else ("", None)
    from exports import export_monthly_excel
    data = export_monthly_excel(comp, months)
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=competitor_monthly_prices.xlsx"},
    )


@app.get("/api/export/csv/alerts")
def export_csv_alerts(db: Session = Depends(get_db)):
    alerts = db.query(Alert).order_by(Alert.triggered_at.desc()).all()
    data = export_alerts_csv(alerts)
    return StreamingResponse(
        iter([data]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=alerts.csv"},
    )


# ── Run ──────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    # Railway injects PORT; locally it falls back to 8000. Auto-reload only
    # when developing locally (never under a PORT-managed deployment).
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port,
                reload="PORT" not in os.environ)
