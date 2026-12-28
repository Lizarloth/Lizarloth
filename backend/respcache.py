"""Ready-made answers for the dashboard's big read endpoints.

/api/products, the price history and friends take seconds to build and change
only when the scraper (or a review, an SRP import...) writes something. Each is
built once, kept compressed in memory and reused until its tables change.

* What changed: SQLite triggers bump a counter per table (data_rev), so every
  write counts, including bulk updates and in-place edits, with no code to
  remember at the write sites.
* ETag: a hash of the answer. The browser keeps its copy and sends the tag back;
  if nothing changed the reply is an empty 304 instead of megabytes.
* warm(): rebuilds what is out of date once writes have gone quiet, so the
  first visitor after a scrape or a deploy doesn't wait for it.
"""
import gzip
import hashlib
import json
import threading
import time

from sqlalchemy import text
from starlette.responses import Response

TABLES = ("products", "price_history", "product_matches", "match_suggestions",
          "market_stats", "reviews")
MAX_AGE_S = 3 * 3600    # some answers count back from "now" in days: rebuild now and then anyway
_MAX_ENTRIES = 24       # different ?days= values can't pile up without limit

_entries = {}           # name -> (revs, built_at, etag, gzipped body)
_locks = {}             # name -> lock: simultaneous visitors share one build
_guard = threading.Lock()


def install(engine):
    """Create the counters and their triggers (safe to run on every start)."""
    with engine.connect() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS data_rev (tbl TEXT PRIMARY KEY, rev INTEGER NOT NULL)"))
        for t in TABLES:
            conn.execute(text("INSERT OR IGNORE INTO data_rev (tbl, rev) VALUES (:t, 0)"), {"t": t})
            for op in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(text(
                    f"CREATE TRIGGER IF NOT EXISTS trg_rev_{t}_{op.lower()} AFTER {op} ON {t} "
                    f"BEGIN UPDATE data_rev SET rev = rev + 1 WHERE tbl = '{t}'; END"))
        conn.commit()


def revs(db, tables):
    have = {t: r for t, r in db.execute(text("SELECT tbl, rev FROM data_rev")).all()}
    return tuple(have.get(t) for t in tables)


def _fresh(entry, now_revs):
    return entry is not None and entry[0] == now_revs and time.time() - entry[1] < MAX_AGE_S


def _get(db, name, tables, build):
    entry = _entries.get(name)
    if _fresh(entry, revs(db, tables)):
        return entry
    with _guard:
        lock = _locks.setdefault(name, threading.Lock())
    with lock:
        # read the counters BEFORE building: a write that lands meanwhile makes
        # this entry out of date rather than hiding the new data
        now_revs = revs(db, tables)
        entry = _entries.get(name)
        if _fresh(entry, now_revs):
            return entry
        body = json.dumps(build(db), ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
        etag = 'W/"' + hashlib.sha256(body).hexdigest()[:24] + '"'
        entry = (now_revs, time.time(), etag, gzip.compress(body, 6))
        with _guard:
            if name not in _entries and len(_entries) >= _MAX_ENTRIES:
                _entries.pop(min(_entries, key=lambda k: _entries[k][1]))
            _entries[name] = entry
        return entry


def serve(request, db, name, tables, build):
    """The answer for `name`, built with build(db) only if `tables` changed."""
    _, _, etag, gz = _get(db, name, tables, build)
    # private: only the visitor's own browser may keep it; no-cache: it must ask
    # (and pass the sign-in check) every time before using its copy
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Accept-Encoding"}
    if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(gz, media_type="application/json", headers={**headers, "Content-Encoding": "gzip"})
    return Response(gzip.decompress(gz), media_type="application/json", headers=headers)


_last_seen = None


def warm(session_factory, jobs, before=None):
    """Run every minute: jobs = [(name, tables, build)], before(db) runs first.
    The first call (after a deploy) works at once; later ones wait until two
    checks in a row see the same counters, so a running scrape isn't chased."""
    global _last_seen
    db = session_factory()
    try:
        now_revs = revs(db, TABLES)
        quiet, _last_seen = _last_seen in (None, now_revs), now_revs
        if quiet:
            if before:
                before(db)
            for name, tables, build in jobs:
                _get(db, name, tables, build)
    finally:
        db.close()
