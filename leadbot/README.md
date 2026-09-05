# leadbot

A tiny, resumable, three-stage lead-collection pipeline. No database — just CSVs
in `data/`. Each stage is a standalone script you can stop and re-run safely.

```
queries.txt ──collect.py──> data/domains.csv ──scrape.py──> data/leads.csv ──export.py──> data/outreach.csv
```

## Setup

```bash
cd leadbot
python -m venv .venv && source .venv/Scripts/activate   # Windows Git Bash
#                                    ^ or: .venv\Scripts\activate  (PowerShell)
pip install -r requirements.txt
cp .env.example .env        # then edit .env and paste your API key
```

Get a key from Google Cloud Console → APIs & Services → Credentials, and enable
**Places API (New)** for the project.

## Stage 1 — collect.py (Places API → domains.csv)

Reads `queries.txt` (one `"{niche} in {city}"` per line) and calls the Places
API Text Search endpoint. Businesses **with a website** are saved as
`business_name, domain, query`; entries with no website are skipped.

```bash
python collect.py
```

- **Resumable.** Finished queries are recorded in `data/.collect_state.json`,
  and existing domains are de-duplicated, so a re-run continues where it stopped.
- **Quota-safe.** `COLLECT_MAX_REQUESTS` (default 250) hard-caps HTTP calls per
  run and `COLLECT_MAX_PAGES` (default 2) limits pagination per query. The single
  Text Search call returns the website directly (field mask), so there's no
  extra Place Details call to burn quota.

## Stage 2 — scrape.py (domains.csv → leads.csv)

For each domain, politely fetches `/`, `/contact`, `/contact-us`, `/about`,
`/team`, extracts emails from page text and `mailto:` links, filters junk
(image filenames, `example.com`, platform addresses like `*.wixpress.com`), and
keeps the **single best email per domain** — a personal `name@domain` is
preferred over `info@`, and on-domain addresses beat off-domain ones.

```bash
python scrape.py
```

- **Polite.** Honors `robots.txt`, 1s delay between requests, real browser
  User-Agent, 8s timeout.
- **Resumable.** Domains already handled are tracked in `data/.scrape_done.txt`.

Output `data/leads.csv`: `domain, email, business_name, source_page`.

## Stage 3 — export.py (leads.csv → outreach.csv)

```bash
python export.py
```

Builds `data/outreach.csv` with `name, company, email, website,
personalization_note, status`. `personalization_note` is left blank and
`status` defaults to `new` — both are **preserved** across re-runs (keyed by
email), so you won't lose manual edits when you regenerate.

## Free alternative — no Google API key

Two scripts replace the Places API with public-directory scraping. Both read
`searches.txt`, one search per line as `niche|city|state`:

```
marketing agency|Austin|TX
web design|Tampa|FL
```

Pick a source with `--source`:

| `--source`    | What it is | Works? |
|---------------|------------|--------|
| `osm`         | OpenStreetMap via the Overpass API (JSON, no key) | **Yes** — not bot-walled |
| `yellowpages` | yellowpages.com HTML | No — Cloudflare 403 in practice |
| `clutch`      | clutch.co HTML | No — Cloudflare / JS in practice |

**Use `osm`.** As of 2026 essentially every consumer directory (YellowPages,
Clutch, Manta, BBB, Yelp, …) sits behind Cloudflare/DataDome and returns `403`
to plain HTTP, so the HTML adapters are kept as a template but produce nothing.
OpenStreetMap's Overpass API is built for programmatic access and actually
returns businesses with websites. With `--source osm` the niche maps to an OSM
tag (see `NICHE_TAGS` in [osm.py](osm.py)); coverage is best for physical/local
businesses (restaurants, cafes, dentists, salons, gyms, plumbers…) and thin for
online-only niches like "web design agency".

Adding another source is one small object in [directories.py](directories.py) /
[osm.py](osm.py) exposing a `page_cards(...)` method — an HTML directory parses
cards, a JSON source runs a query — so the collector drives them identically.

### collect_free.py (searches.txt → domains.csv)

A drop-in swap for `collect.py`: same `domains.csv` schema, so `scrape.py →
export.py` run unchanged.

```bash
python collect_free.py --source osm --resume
```

### collect_and_scrape.py (searches.txt → leads.csv, one pass)

Directory search **and** email scraping **and** enrichment in a single streaming
run — no separate `scrape.py` step. Each business is written to `data/leads.csv`
the moment it's scraped, and every email found is kept:

`business_name, domain, owner_first_name, owner_last_name, best_email,
best_email_page, all_emails, email_count, email_format_valid, business_phone,
linkedin_url, city, state, niche, what_they_sell, website_active, platform,
source_pages, lead_quality, grade, scraped_at`

Every enrichment field comes from the business's **own website** — no paid APIs,
no LinkedIn scraping, no SMTP mailbox probing:

- **owner_first_name / owner_last_name** — parsed from about/team/contact pages
  where a role word (Founder/Owner/CEO/Principal/…) sits next to a name. Blank
  when not clearly present — never guessed.
- **best_email / all_emails / email_count** — as before. Cloudflare-protected
  and `[at]/[dot]` obfuscated emails are decoded deterministically; every
  address must pass a strict format check.
- **email_format_valid** — `mx_ok` (domain publishes MX and can accept mail),
  `format_ok` (well-formed but no MX), or `unknown` (DNS lookup failed). This is
  **not** SMTP mailbox verification — we never claim an address is "verified".
- **business_phone** — from `tel:` links and phone-shaped text (dates, versions,
  coordinates are rejected).
- **linkedin_url** — only if a linkedin.com link is literally on their site.
- **city / state** — from the search input.
- **website_active** — `true` if the homepage returned HTTP 200 with real content.
- **platform** — Shopify / WooCommerce / Wix / Squarespace / WordPress / Webflow,
  or `custom/unknown`, from HTML fingerprints.
- **best_email_page** — the exact page `best_email` was found on (clickable URL).
- **what_they_sell** — the site's own meta description / title, verbatim.

**Quality grade.** Each row gets a `lead_quality` score and an A/B/C/D `grade`:
`+2` personal on-domain email, `+1` mx_ok, `+2` owner first+last name, `+1`
phone, `+1` linkedin, `+1` platform detected. **A** ≥6, **B** 4–5, **C** 2–3,
**D** <2.

**Three outputs, all refreshed on every autosave/finalize** (Ctrl+C, crash, or
finish):

- `data/leads.csv` — ALL rows, with `lead_quality` + `grade`
- `data/leads_high.csv` — only grade **A and B** rows (your best leads)
- `data/leads.xlsx` — two tabs: **All** and **High Quality (A-B)**

Businesses with no email are still written (blank email fields) for manual
review. `export.py` turns this `leads.csv` into `outreach.csv` unchanged.

```bash
python collect_and_scrape.py --source osm               # resume is the default
python collect_and_scrape.py --source osm --limit 20    # quick test run
python collect_and_scrape.py --restart --source osm     # ignore saved progress
python collect_and_scrape.py --source osm --out data/leads3.csv   # a separate output file
python collect_and_scrape.py --to-excel                 # just rebuild the xlsx + high file
```

MX lookups use `dnspython` and are cached per domain; a failed/timed-out lookup
degrades to `unknown` and never crashes the run.

**Watching progress.** Don't judge progress from an open `leads.csv` tab or
`leads.xlsx` — an editor caches the file and won't show new rows as they land.
Use `status.py`, which always reads the true on-disk state:

```bash
python status.py                        # counts, grade breakdown, latest lead
python status.py --file data/leads3.csv # any leads file
python status.py --watch                # refresh every 5s until Ctrl+C
```

`leads.xlsx` + `leads_high.csv` are also rebuilt on a wall-clock timer while
running (~60s), so they never go stale for long.

**Re-grading existing rows.** If rows were enriched by an older version of the
extractors, `regrade.py` re-validates stored phones and recomputes grades in
place (no network, no re-scrape):

```bash
python regrade.py --file data/leads3.csv
```

### Google Sheets sync (high-quality leads only)

Importing a CSV into Sheets by hand is a **one-time snapshot** — Sheets keeps no
link to the file and never checks back, so the sheet freezes while the scraper
keeps writing. `sync_sheets.py` is the only real sync: it replaces the sheet's
contents with the current `data/leads3_high.csv` over the Sheets API.

```bash
python sync_sheets.py            # push now
python sync_sheets.py --dry-run  # verify auth/access, change nothing
```

Automatic — the scraper pushes every `SHEET_SYNC_SECONDS` (5 min) and once more
on finish:

```bash
python collect_and_scrape.py --source osm --out data/leads3.csv --sync-sheets
```

A sync failure (Google down, sheet unshared, no key) only logs a warning — the
local CSVs are the source of truth and never depend on Google.

**Credentials.** A Google Cloud **service account** with the Sheets API enabled.
Its JSON key is read from `~/.leadbot/gcp-service-account.json` (override with
the `LEADBOT_GCP_KEY` env var). It is deliberately kept **outside this repo** so
it can't be committed; `.gitignore` also blocks common key filenames as a
backstop. The target sheet must be shared with the service account's
`client_email` as an **Editor**.

- **Never loses work.** Each row is flushed + fsync'd immediately;
  `data/progress.json` is updated after every business; and a finalize step
  (flush CSV, save progress, write `data/leads.xlsx`, print a summary) always
  runs — on normal completion, on Ctrl+C, or on SIGTERM.
- **Resume is the default.** Completed searches and already-scraped domains are
  skipped; `--restart` starts clean (existing files are backed up, not deleted).
- **Excel.** `data/leads.xlsx` is written on every finalize (bold + frozen
  header, auto column widths). `--to-excel` rebuilds it without scraping.

> **Caveats.** Business-site scraping honors `robots.txt`, waits 1s between
> requests, and uses an 8s timeout. The HTML directory adapters (`yellowpages`,
> `clutch`) are Cloudflare-blocked in practice — use `--source osm`. OSM matches
> cities by name at admin_level 8, so a name shared across states (e.g.
> Portland) may return businesses from more than one; refine the niche/city if
> that matters. Please follow the OSM/Overpass usage policy and respect each
> scraped site's terms and applicable anti-spam law (CAN-SPAM/GDPR).

## Development

Install the test deps and run the suite (pytest, no network — the tests cover
the pure logic: domain parsing, email filtering/scoring/selection, the
outreach-merge, and the retry-session config):

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

## Notes

- Both network stages use a shared `requests` session that **retries transient
  failures** (connection/read errors and 429/500/502/503/504) with exponential
  backoff, honoring `Retry-After`. A persistently failing status is still handed
  back to the caller's existing checks rather than raised.
- Everything lives in `data/`. Delete the `.collect_state.json` /
  `.scrape_done.txt` files to force a full re-run.
- `.env`, and the CSVs are git-ignored.
- Respect each site's terms and applicable anti-spam law (CAN-SPAM/GDPR) when
  you actually reach out.
