# Pricedge: notes for Claude sessions

Competitor price monitoring for a Greek appliance seller (own brands: Whirlpool,
Indesit, Beko). Rivals are tracked at three retailers: Kotsovolos, Plaisio, Public.
The owner is not a developer: explain in plain words, and do the work rather than
handing over commands where possible.

## Layout

- `frontend/` - the dashboard, one file (`index.html`), served by Netlify at
  pricedge.com. Netlify publishes `frontend/` from the default branch
  `claude/price-intelligence-audit-5xh7xs`; merging into it deploys.
  The build label in the page (e.g. `build 2026-11-27-S58`) changes only when
  `index.html` changes. Also here: `robots.txt` (Allow: / on purpose, so Google
  can read the noindex), `_headers` (X-Robots-Tag: noindex, nofollow), `404.html`.
- `backend/` - FastAPI on Railway (pricedge-backend-production.up.railway.app).
  Dashboard reads need `X-API-Key`; scraper writes under `/api/ingest/*` need
  `X-Ingest-Token` (Railway env var `INGEST_TOKEN`). These are two different values.
- `scraper/` - runs on the owner's Windows PC, not in the cloud: the retailers
  block cloud servers (Plaisio product pages return 403 there).
  - `run_daily.cmd` is run by the Windows scheduled task "Pricedge daily scrape".
    It does `git pull --ff-only` first, then
    `local_runner.py --plp --enrich-prices --market --check-stock --reviews --enrich-specs --due`.
    Output goes to `scraper\logs\daily.log`.
  - Needs env vars `INGEST_TOKEN` and `PRICEDGE_API_KEY` (set with `setx`).
  - Run Python as `py -X utf8 ...` (Greek text).
- `AUDIT.md` - earlier audit; notes the backend write endpoints lack proper auth.

## What the dashboard has

Overview tab: Price index (own brands vs same-spec rivals), Assortment ladder
(a brand's models by price band, staircase or list, with photos, specs and
technologies; up to 3 rival brands; technology filter), Shelf share by
retailer and week, Range gaps (spec segments rivals cover and we don't).
Signals tab: Promo frequency (incl. Plaisio, from price history).
Exports: Daily brief Excel (My models, Price changes, Stock issues, New listings,
Rivals on promo), Same-specs Excel (matches by identical specs and colour family),
Competitor monthly prices. Charts animate once when scrolled into view and respect
reduced-motion.

## Where things stand (28 Nov 2026)

- Spec / energy-class backlog: Plaisio fridge listings lack the energy class.
  The backend borrows it from the same model at another shop; the spec pass reads
  product pages to fill the rest. Backlog on 28 Nov: Plaisio 120 with no class,
  271 borrowed; Kotsovolos 91; Public 18. The daily run reads up to 150 pages a
  day, so it should clear in about three days. Check `daily.log` for
  `Spec pass DONE: N pages with a spec table, M with an energy class`.
- Public blocks the scraper (Akamai, since 13 Nov; still 403 on 2 Dec) but not the
  owner's own browser. Public prices now come from the "Send to Pricedge" bookmark
  (`frontend/capture.html` -> `POST /api/capture/public`): the owner opens Public
  categories, scrolls to the bottom and clicks it; it reads only the tiles already on
  screen. Plan: all categories on the 1st of each month plus a mid-month pass. First run
  2 Dec 2026: 2,550 of 3,052 Public listings captured, 327 new; the other ~500 were last
  seen 10-11 Nov and are probably no longer sold at Public. The daily run still sends
  one request to Public per run and stops on 403, so it resumes by itself if the block lifts.
- Shops 4 and 5 (3 Dec 2026, build S71): Praktiker is read by the daily run
  (`scraper/praktiker_plp.py`: white-goods listing pages only, 4 s apart; robots.txt
  allows them, terms only forbid republishing). Apothema refuses scripts ("Επαλήθευση"
  page), so it comes only through the "Send to Pricedge" button (v4) and is listed in
  `BROWSER_ONLY_SITES` in `local_runner.py`: never add it to an automated pass.
  The dashboard's `LIVE_SITES` lists only shops that have data.
- Photo library (3 Dec 2026, build S73): one gallery per model, shared by every shop
  that sells it (match groups confirmed/codeonly). Photos come only from product pages
  already loaded: the spec pass and the Kotsovolos stock check read the page's
  schema.org "image" list (`scraper/gallery.py`), and a "Send to Pricedge" capture of a
  Public/Apothema product page sends it. Stored once as `__images` in `pdp_specs` and
  never refetched; `/api/products` carries only `photos` (count), links come from
  `GET /api/gallery/{id}`. The spec pass asks for one page per model with no photos
  (need 4), inside its usual 150-page cap. The PC only updated itself from 3 Dec
  (its run_daily.cmd predated the self-update; fixed by a manual `git pull`).
- 1 vs 1 (4 Dec 2026, build S74): "Why buy it" cards built only from data held (prices
  and 30-day history, specs, technologies, reviews, stock), each line labelled with its
  source; anything missing is shown as "Not known yet". Ranked search (code, brand, specs
  like "1400 rpm", capacity). Brand positioning from the owner: Beko vs Candy, Hisense,
  Pitsos, Midea, TCL, Xiaomi (value); Whirlpool vs LG, Bosch, Haier, Samsung (premium);
  Indesit entry shelf (`BRAND_PEERS` / `BRAND_TIER` in index.html). A higher-tier brand
  priced within 8% of (or below) a lower-tier one is flagged.
- Shelf opportunities (4 Dec 2026, build S76), on the Segments & gaps page
  (`renderShelfOps`): per shop, empty slots = segment (GAP_SEG, front-load dropped) +
  spin speed + colour + price band (EUR 50/100) where other shops list 2+ models; "price
  hole" vs "not stocked"; "your fit" = own models in that slot sold elsewhere. A spec a
  listing leaves out counts as "could be anything" so missing specs don't fake a gap.
- Shop channels (build S77): `SHOP_CHANNEL` in index.html: Kotsovolos, Plaisio, Public =
  retailers; Apothema = online store; Praktiker = DIY. Shops are compared only within their
  channel (owner's rule): parity spread / parity breaks on the brand pages, 1 vs 1 "best
  retailer price" (other channels named separately), and Shelf opportunities (switchable
  to all shops). Shelf opportunities slots are user-built: type & size always, plus spin
  speed, colour, energy class, one technology ("with X") and price band (any/50/100/200).
  Each slot is rated Strong / Worth a look / Weak (build S78, owner: an empty slot may just
  not sell): gap inside the shop's range (+, needs 3+ models and close neighbours) vs above
  its dearest (-), at all peer shops, review counts, ready stock vs order-only, listed for
  months, own price vs slot median. Reasons are listed under each slot; weak hidden by default.
- Assortment ladder "Retailers" view (5 Dec 2026, build S79, `ladRetailHTML`): shops side by
  side per price band (each shop's own price) or size, all brands or the chosen ones: model
  count, own models, median price, quality mix (spin 1400+, energy class in the best ~30%,
  No Frost / heat pump, then technologies held by 15-85% of models). Technology shares use
  only models with Kotsovolos' feature list (`__tech`), the one shop that publishes it, so
  all shops use the same source; ▲▼ = 15+ points vs the other retailers (retailers only).
- Retailer prices first (build S80): `smRows` gives a model its cheapest retailer listing
  (`m.retail`; online/DIY only if no retailer sells it), so Segments & gaps price ladders and
  the Same-specs Excel use retailer prices; Segments & gaps drops online/DIY-only models. The
  Assortment ladder's price defaults to `LAD.site="retail"`, which (build S81, owner: Public
  is only captured twice a month) takes Kotsovolos' price, else Plaisio, else Public
  (`LAD_PRICE_ORDER`), and names the shop on each card; Segments & gaps keeps the cheapest retailer.
  The ladder's brand is the owner's choice (build S82): remembered per department in
  localStorage `pricedge_ladBrands` (with the rival brands); Whirlpool is only the first-visit default.
- Page speed (28 Dec 2026, build S83): `backend/respcache.py` builds each big read answer
  once and reuses it until its tables change (SQLite triggers bump `data_rev`, so writes
  need no extra code; a new table a cached answer reads must be added to `TABLES` and to that
  answer's table list). Answers carry an ETag; in index.html `apiIfNew(path, slot)` returns
  undefined when nothing changed, so the 2-minute refresh neither downloads nor redraws, and
  it pauses while the tab is hidden. `extractModel` results are shared: don't modify them.
- Email (live 4 Dec 2026): Railway Hobby blocks SMTP, so mail goes through Brevo's API
  (`BREVO_API_KEY` on the backend service as `${{shared.BREVO_API_KEY}}`, sender
  `MAIL_FROM` = pricedge.access@gmail.com, verified in Brevo; Brevo's IP blocking for API
  keys is off because Railway's IP changes). Check with `GET /api/admin/email-status` and
  `POST /api/admin/email-test` (admin). If a send fails, the code is shown on the owner's
  Access page ("Sign-in codes waiting", `GET /api/admin/codes`).
- Alert emails (`backend/alerts.py`) use the same Brevo route, to `ALERT_EMAIL` or else the first
  admin: "Alert me below" prices (Coverage & data health page; works for listings already tracked) once per
  drop, a missed daily run (36 h, checked 09:00/17:00 Athens), and a Monday reminder when Public or
  Apothema has had no "Send to Pricedge" capture for 20 days.
- BestPrice: its MCP terms forbid automated price monitoring without written
  permission; don't extend that pass without it.
- Waiting on the owner: their minimum-price (SRP/MAP) list, to fill the compliance
  columns already in the Daily brief.
- Cloud sessions cannot reach this PC's folders (Remote Control on this Windows
  install doesn't offer them), so PC-side checks happen in a session started here.

## Sign-in and access (built 1 Dec 2026, held back: restore with `git revert` of the
## commit "Ship the assortment ladder alone" on the working branch)

- `backend/auth.py`: Google or 6-digit email-code sign-in. New people are
  `pending` and see the demo; admins approve them on the Access page (`#access`).
  The access key (`X-API-Key`) still works for the owner's devices and scripts.
- `backend/demo.py` + `GET /api/demo/products`: anonymised catalogue (Retailer A/B/C,
  brands Alpha/Bravo/Charlie for your brands, invented model codes, prices scaled
  0.85-1.15 per model). The dashboard also swaps real names in page text while in demo.
- Railway variables to set before it goes live: `ADMIN_EMAILS` (owner's address),
  `GOOGLE_CLIENT_ID` (Google Cloud > OAuth client, type Web, authorised origin
  https://pricedge.com), and for email codes `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
  `SMTP_PASS`, `MAIL_FROM` (Gmail: smtp.gmail.com, 587, an App Password).

## Working rules

- Branch, then pull request into `claude/price-intelligence-audit-5xh7xs`; the
  owner has okayed merging small, checked changes.
- After a frontend change, confirm on pricedge.com that it deployed.
- Netlify deploy credits are limited: batch changes into few merges. Opening a
  pull request also builds a Netlify preview, so hold PRs until credits allow. `netlify.toml`
  makes Netlify skip builds when `frontend/` didn't change. A skipped build shows as "error: no
  content change" in Netlify; if `frontend/` did change, that is a missed update.
- Never commit tokens or keys.
- Retailers and data sources: never add a new kind of request (a new endpoint or API,
  or more pages per run) without the owner's OK. Derive new information from pages
  and data already fetched. Never call an address a site's robots.txt disallows
  (Public: `Disallow: /public/v2`). Read a source's terms before automating it
  (BestPrice's MCP terms forbid automated price monitoring without written permission).
  Background: on 10 Nov 2026 a stock check added ~740 calls/run to Public's
  /public/v2/sku instead of reading the product pages already fetched; Public's bot
  block followed on 13 Nov.
