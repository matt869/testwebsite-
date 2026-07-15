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

Directory search **and** email scraping in a single streaming run — no separate
`scrape.py` step. Each business is written to `data/leads.csv` the moment it's
scraped, and every email found is kept:

`business_name, domain, best_email, all_emails, email_count, source_pages,
city, niche, scraped_at`

Businesses with no email are still written (blank email fields) for manual
review. `export.py` turns this `leads.csv` into `outreach.csv` unchanged.

```bash
python collect_and_scrape.py --source osm               # resume is the default
python collect_and_scrape.py --source osm --limit 20    # quick test run
python collect_and_scrape.py --restart --source osm     # ignore saved progress
python collect_and_scrape.py --to-excel                 # just rebuild leads.xlsx
```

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
