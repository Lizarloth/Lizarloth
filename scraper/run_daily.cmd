@echo off
rem Daily Pricedge scrape, run by the "Pricedge daily scrape" scheduled task.
rem Listings (only the subcategories that are due, with customer ratings),
rem price enrichment, the BestPrice market pass, the stock check and a
rem 20-minute batch of Kotsovolos review texts, and up to 150 product pages
rem read for missing specs (energy class first), pushed to Railway.
rem INGEST_TOKEN comes from the user's environment variables. Output is
rem appended to logs\daily.log.
cd /d "%~dp0"
rem Never wait for a GitHub sign-in window (a night run has nobody to answer it).
set GIT_TERMINAL_PROMPT=0
set GCM_INTERACTIVE=never
if not exist logs mkdir logs
echo. >> logs\daily.log
echo ===== %date% %time% ===== >> logs\daily.log
rem Pick up the latest code first; if the pull fails (offline, local edits) run what is here.
rem All lines sit in one ( ) block: cmd reads the block before running it, so a
rem pull that rewrites this file cannot shift what runs next.
(
  git pull --ff-only >> logs\daily.log 2>&1 || echo git pull failed - running the local copy >> logs\daily.log
  py -X utf8 local_runner.py --plp --enrich-prices --market --check-stock --reviews --enrich-specs --due --max-minutes 120 >> logs\daily.log 2>&1
  rem Stop here: if the pull changed this file, cmd would otherwise read on at the
  rem old position in the new file and could start the run a second time.
  exit /b
)
