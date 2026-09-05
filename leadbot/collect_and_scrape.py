"""Free all-in-one pipeline: directory search -> business domains -> emails.

One streaming pass, no Google API, no key. For each "niche|city|state" line in
searches.txt it queries a public directory (--source), then immediately scrapes
each new business site for emails, writing a row to data/leads.csv the instant a
business is done -- so a crash or Ctrl+C never loses finished work.

Robustness / never-lose-work:
  * every row is flushed + fsync'd to disk as soon as it's scraped
  * progress.json is updated after EACH business
  * finalize (flush CSV, save progress, write leads.xlsx, print summary) ALWAYS
    runs -- via try/finally, atexit, and SIGINT/SIGTERM handlers
  * --resume (DEFAULT) skips completed searches and already-scraped domains
  * --restart ignores saved progress and starts clean (existing files backed up)

Every business is also enriched entirely from its OWN website (no paid APIs, no
LinkedIn scraping): owner name, phone, a linkedin URL if literally present, the
site platform (Shopify/WooCommerce/Wix/...), and an MX-record check on the email
domain (format_ok / mx_ok / unknown — NOT SMTP mailbox verification). Each row
gets a lead_quality score and an A/B/C/D grade (see enrich.py).

Outputs, all refreshed on every autosave/finalize (Ctrl+C, crash, or finish):
  data/leads.csv        - ALL rows, with lead_quality + grade
  data/leads_high.csv   - only grade A and B rows
  data/leads_medium.csv - only grade C rows
  data/leads_low.csv    - only grade D rows
  data/leads.xlsx       - tabs: "All", "High Quality (A-B)", "Medium (C)", "Low (D)"

best_email_page is the clickable URL of the exact page best_email was found on;
source_pages lists every page that yielded any address. what_they_sell is the
site's own meta description / title (verbatim — extracted, never generated).
Businesses with no email found are still written (blank email fields) for
manual review. export.py turns leads.csv into outreach.csv unchanged.

Usage:
    python collect_and_scrape.py --source yellowpages
    python collect_and_scrape.py --source clutch --max-pages 5 --limit 20
    python collect_and_scrape.py --restart --source yellowpages
    python collect_and_scrape.py --to-excel        # just rebuild leads.xlsx
"""
from __future__ import annotations

import argparse
import atexit
import csv
import json
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from queue import Empty, Full, Queue
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from common import (
    DATA_DIR,
    LEADS_CSV,
    ROOT,
    ensure_data_dir,
    make_session,
    normalize_domain,
    read_csv_rows,
    setup_logging,
)
from directories import get_directory
from osm import OVERPASS_MIRRORS
# Reuse — do not duplicate: pagination/input helpers from collect_free, the
# email logic from scrape, the polite-HTTP helpers from web, and all
# website-only enrichment + quality grading from enrich.
from collect_free import collect_pages, load_searches, search_key
from scrape import extract_description, extract_emails, pick_best_email, score_email
from enrich import (
    MXCache,
    detect_platform,
    email_format_status,
    extract_linkedin,
    extract_owner_name,
    extract_phone,
    extract_structured,
    grade_for,
    sanitize_owner,
    score_lead,
)
from web import REQUEST_DELAY, USER_AGENT, fetch, robots_allows

log = setup_logging("collect_and_scrape")

SEARCHES_FILE = ROOT / "searches.txt"
PROGRESS_JSON = DATA_DIR / "progress.json"
LEADS_XLSX = DATA_DIR / "leads.xlsx"
LEADS_HIGH_CSV = DATA_DIR / "leads_high.csv"
LOCK_FILE = DATA_DIR / ".run.lock"
BUSINESS_PATHS = ["", "/contact", "/contact-us", "/about", "/about-us", "/team"]
MAX_SUBPAGES = 5  # hard cap on contact-ish subpages fetched per business
# The tier CSVs are cheap to rebuild (~1s at 50k rows), so they stay minute-fresh.
TIER_CSV_REFRESH_SECONDS = 60
# The xlsx is NOT cheap — openpyxl takes ~22s to build 50k rows x 3 tabs, and it
# grows with the file. Rebuild it far less often than the CSVs.
XLSX_REFRESH_SECONDS = 300
# progress.json holds every scraped domain, so it grows without bound (~6MB at
# 237k domains). Rewriting it after every business cost O(n) per row; save it on
# a wall-clock timer instead. Completed searches still force an immediate save,
# and finalize always forces one, so nothing unique is ever left unsaved.
PROGRESS_SAVE_SECONDS = 30
# Push the high-quality CSV to its Google Sheet at most this often. Each push
# re-uploads every row (a minute-plus of network), and the sheet only needs to
# be minutes-fresh, not seconds-fresh.
SHEET_SYNC_SECONDS = 300
HIGH_GRADES = {"A", "B"}   # which grades land in leads_high.csv / the High tab
MEDIUM_GRADES = {"C"}      # which grades land in leads_medium.csv / the Medium tab
LOW_GRADES = {"D"}         # which grades land in leads_low.csv / the Low tab
# A/B, C, D partition every row, so each business lands in exactly one tier file.
# How many searches the background fetchers may run ahead of the scraper. Deep
# enough that an Overpass cooldown (all mirrors 429ing for a while) never idles
# the scrape pool — it keeps working the queued backlog while fetching pauses.
PREFETCH_SEARCHES = 24
# Concurrent Overpass fetches. Small niches (florist, dentist, ...) return only
# ~20 businesses each, so the scrape pool drains a batch in seconds and then
# STARVES for 30-50s on the next single, rate-limited Overpass query — that, not
# scraping, is the real throughput ceiling. Fetching several searches at once,
# spread across the 4 mirrors (osm.py round-robins the start mirror), keeps the
# queue full. Matches the mirror count exactly: each mirror gets ~1 concurrent
# query on average — full use of every mirror, without piling 2+ queries onto
# any single one (which is what would actually trip rate limits harder).
FETCH_WORKERS = len(OVERPASS_MIRRORS)
# When every mirror is throttled, a fetcher breathes this long before trying the
# next search (which would otherwise just 429 too). Scraping continues on the
# backlog the whole time, so this pause is invisible in the output.
DEFER_PAUSE_SECONDS = 20
FIELDS = [
    "business_name", "domain",
    "owner_first_name", "owner_last_name",
    "best_email", "best_email_page", "all_emails", "email_count", "email_format_valid",
    "business_phone", "linkedin_url",
    "city", "state", "niche", "what_they_sell",
    "website_active", "platform", "source_pages",
    "lead_quality", "grade",
    "scraped_at",
]


# --------------------------------------------------------------------------- #
# Email scraping for a single business
# --------------------------------------------------------------------------- #
def _rank_key(email: str, domain: str) -> tuple[bool, tuple[int, int]]:
    """Same ranking pick_best_email uses, so all_emails[0] == best_email."""
    on_domain = email.endswith("@" + domain) or email.endswith("." + domain)
    return (on_domain, score_email(email))


def page_url(domain: str, page: str) -> str:
    """'acme.com' + '/contact' -> 'https://acme.com/contact' — clickable in Excel."""
    return f"https://{domain}{page}" if page else ""


def summarize_emails(email_sources: dict[str, set[str]], domain: str) -> dict:
    """Turn {email: {pages}} into the row's email columns.

    ``pages_by_email`` maps every email to the page it was found on. It is not a
    CSV column: Runner.write consumes it to rebuild best_email_page after global
    de-dup, which can promote a different address to best_email.
    """
    emails = list(email_sources)
    if not emails:
        return {
            "best_email": "", "best_email_page": "", "all_emails": "",
            "email_count": 0, "source_pages": "", "pages_by_email": {},
        }
    reps = {email: sorted(pages)[0] for email, pages in email_sources.items()}
    best_email, best_page = pick_best_email(reps, domain)
    ordered = sorted(emails, key=lambda e: _rank_key(e, domain), reverse=True)
    pages = sorted(
        {p for ps in email_sources.values() for p in ps}, key=lambda p: (p != "/", p)
    )
    return {
        "best_email": best_email,
        "best_email_page": page_url(domain, best_page),
        "all_emails": ";".join(ordered),
        "email_count": len(emails),
        "source_pages": ";".join(pages),
        "pages_by_email": reps,
    }


_LINK_RE = re.compile(r"<a\s[^>]*href=[\"']([^\"'#]+)[\"']", re.IGNORECASE)
_CONTACT_HINT_RE = re.compile(r"contact|about|team|impressum|kontakt", re.IGNORECASE)


def _path_priority(path: str) -> int:
    """Contact pages first — that's where emails live — then about, then team."""
    p = path.lower()
    if "contact" in p or "kontakt" in p:
        return 0
    if "about" in p or "impressum" in p:
        return 1
    return 2


def discover_contact_paths(html: str, domain: str) -> list[str]:
    """Same-domain contact/about-ish paths the homepage actually links to.

    Fetching only real links instead of guessing common paths saves a request
    plus a courtesy delay for every guess that would have 404'd — usually most
    of them — while finding the pages a fixed list would miss (/contact-us.html,
    /kontakt, ...).
    """
    paths: list[str] = []
    for href in _LINK_RE.findall(html):
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        parsed = urlparse(href)
        if parsed.netloc and normalize_domain(parsed.netloc) != domain:
            continue
        path = parsed.path.strip()
        if not _CONTACT_HINT_RE.search(path):
            continue
        while path.startswith("./"):
            path = path[2:]
        if not path.startswith("/"):
            path = "/" + path
        path = path.rstrip("/")
        if path and path not in paths:
            paths.append(path)
    paths.sort(key=_path_priority)
    return paths


_EMPTY_ENRICHMENT = {
    "owner_first_name": "", "owner_last_name": "", "business_phone": "",
    "linkedin_url": "", "website_active": "false", "platform": "",
}


def _enrich_from_pages(pages: list[tuple[str, str]], home_html: str | None,
                       business_name: str = "") -> dict:
    """Derive owner/phone/linkedin/platform from pages already fetched.

    ``pages`` is (page_path, html) in fetch order (homepage first). No new
    requests: this only reads HTML we already have. Contact/about pages are
    where owner names and phones live, so they're searched first; platform is
    read from the homepage where the builder's fingerprint sits.
    """
    enr = dict(_EMPTY_ENRICHMENT)
    if not pages:
        return enr
    enr["website_active"] = "true" if (home_html and home_html.strip()) else "false"
    enr["platform"] = detect_platform(home_html) if home_html else detect_platform(pages[0][1])

    # Prefer contact/about pages for the human details; fall back to homepage.
    # On each page, schema.org JSON-LD (the site's own machine-readable
    # "telephone"/"founder" declarations) wins over prose heuristics.
    ordered = sorted(pages, key=lambda ph: _path_priority(ph[0]))
    for _page, html in ordered:
        sd = extract_structured(html)
        if not enr["business_phone"]:
            enr["business_phone"] = sd["phone"] or extract_phone(html)
        if not enr["linkedin_url"]:
            enr["linkedin_url"] = extract_linkedin(html)
        if not (enr["owner_first_name"] and enr["owner_last_name"]):
            first, last = sanitize_owner(sd["owner_first"], sd["owner_last"], business_name)
            if not (first and last):
                first, last = extract_owner_name(html, business_name)
            if first and last:
                enr["owner_first_name"], enr["owner_last_name"] = first, last
        if (enr["business_phone"] and enr["linkedin_url"]
                and enr["owner_first_name"] and enr["owner_last_name"]):
            break  # nothing left to find
    return enr


def scrape_business(
    session,
    domain: str,
    paths: list[str] = BUSINESS_PATHS,
    respect_robots: bool = True,
    delay: float = REQUEST_DELAY,
    business_name: str = "",
) -> dict:
    """Fetch a business's pages; return emails + what_they_sell + enrichment."""
    rp = robots_allows(domain, session) if respect_robots else None
    email_sources: dict[str, set[str]] = {}
    pages: list[tuple[str, str]] = []  # (path, html) for every page we fetched
    what_they_sell = ""

    def allowed(url: str) -> bool:
        return rp is None or rp.can_fetch(USER_AGENT, url)

    def harvest(html: str, page: str) -> None:
        pages.append((page, html))
        emails_here = extract_emails(html)
        if emails_here:
            log.info("      +%d email(s) on %s%s", len(emails_here), domain, page)
        for email in emails_here:
            email_sources.setdefault(email, set()).add(page)

    home_url = f"https://{domain}"
    home_html = None
    if allowed(home_url):
        home_html = fetch(session, home_url)
        if home_html is None:
            # Homepage unreachable -> the site is dead/blocking us. Don't burn
            # another five timeouts on subpages that can't exist.
            return {
                **summarize_emails(email_sources, domain),
                "what_they_sell": "",
                **_EMPTY_ENRICHMENT,
            }
        harvest(home_html, "/")
        what_they_sell = extract_description(home_html)

    # Prefer the contact/about pages the homepage actually links to; fall back
    # to the static guesses only when it links none (or was robots-disallowed).
    subpaths = discover_contact_paths(home_html, domain) if home_html else []
    if not subpaths:
        subpaths = [p for p in paths if p]
    for path in subpaths[:MAX_SUBPAGES]:
        url = f"https://{domain}{path}"
        if not allowed(url):
            continue
        time.sleep(delay)  # pace between requests to the same host — never after the last
        html = fetch(session, url)
        if html:
            harvest(html, path)
    return {
        **summarize_emails(email_sources, domain),
        "what_they_sell": what_they_sell,
        **_enrich_from_pages(pages, home_html, business_name),
    }


def _scrape_one(session, name, domain, city, state, niche, paths, respect_robots,
                delay, mx_cache) -> dict:
    """Scrape one business (runs in a worker thread) and return its leads row.

    Ordinary errors are swallowed so a single broken site never breaks the pool;
    the row is still returned with empty email fields for manual review.
    """
    log.info("    -> scraping %s ...", domain)  # so a slow/stuck site is visible
    try:
        summary = scrape_business(session, domain, paths, respect_robots, delay, name)
    except Exception as exc:  # noqa: BLE001 - keep the pool alive
        log.error("  error scraping %s: %s", domain, exc)
        summary = {
            "best_email": "", "best_email_page": "", "all_emails": "",
            "email_count": 0, "source_pages": "", "what_they_sell": "",
            "pages_by_email": {}, **_EMPTY_ENRICHMENT,
        }

    # Warm the MX cache in this worker thread for every email domain we found,
    # so the single-threaded writer never blocks on DNS: whichever address
    # survives de-dup, its domain is already resolved. Failures cache as None.
    for email in (summary.get("all_emails") or "").split(";"):
        email = email.strip()
        if "@" in email:
            mx_cache.status(email.split("@", 1)[1])

    return {
        "business_name": name,
        "domain": domain,
        "owner_first_name": summary["owner_first_name"],
        "owner_last_name": summary["owner_last_name"],
        "best_email": summary["best_email"],
        "best_email_page": summary["best_email_page"],
        "all_emails": summary["all_emails"],
        "email_count": summary["email_count"],
        "email_format_valid": "",  # filled in Runner.write, after de-dup picks best_email
        "business_phone": summary["business_phone"],
        "linkedin_url": summary["linkedin_url"],
        "city": city,
        "state": state,
        "niche": niche,
        "what_they_sell": summary["what_they_sell"],
        "website_active": summary["website_active"],
        "platform": summary["platform"],
        "source_pages": summary["source_pages"],
        "lead_quality": "",  # filled in Runner.write, once all fields are known
        "grade": "",
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "pages_by_email": summary["pages_by_email"],  # popped by Runner.write
    }


# --------------------------------------------------------------------------- #
# Excel export
# --------------------------------------------------------------------------- #
def _atomic_replace(tmp: Path, dest: Path) -> None:
    """Swap tmp -> dest atomically, retrying the Windows 'file is open' race.

    os.replace is atomic, so a reader/Excel never sees a half-written file — and
    an interrupted write only ever truncates the throwaway tmp, never dest. On
    Windows os.replace raises PermissionError while the target is held open
    (Excel, antivirus, the indexer); retry briefly, then give up leaving the
    previous good dest intact.
    """
    for attempt in range(5):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))
    raise PermissionError(f"{dest} is held open by another program (e.g. Excel)")


def is_high_quality(row: dict) -> bool:
    """True if the row's grade puts it in leads_high.csv / the High Quality tab."""
    return (row.get("grade") or "").strip().upper() in HIGH_GRADES


def is_medium_quality(row: dict) -> bool:
    """True if the row's grade puts it in leads_medium.csv / the Medium tab."""
    return (row.get("grade") or "").strip().upper() in MEDIUM_GRADES


def is_low_quality(row: dict) -> bool:
    """True if the row's grade puts it in leads_low.csv / the Low tab (grade D)."""
    return (row.get("grade") or "").strip().upper() in LOW_GRADES


def _fill_sheet(ws, rows: list[dict]) -> None:
    """Populate one worksheet with FIELDS header + rows, formatted and sized."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    def clean(value):
        # Control characters scraped from a page (a phone number glued to an
        # email by a stray \x0c, etc.) make openpyxl reject the whole workbook
        # with "<value> cannot be used in worksheets" — which silently froze
        # leads.xlsx for the entire rest of the run. Strip them per cell.
        return ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value

    ws.append(FIELDS)
    for r in rows:
        ws.append([clean(r.get(h, "")) for h in FIELDS])

    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"

    for idx, header in enumerate(FIELDS, 1):
        longest = max([len(header)] + [len(str(r.get(header, ""))) for r in rows], default=len(header))
        width = min(longest + 2, 50)
        if header in ("all_emails", "what_they_sell"):
            width = max(width, 50)  # keep the wide columns readable
        ws.column_dimensions[get_column_letter(idx)].width = width


def export_xlsx(csv_path: Path, xlsx_path: Path) -> int:
    """Write leads.csv to a formatted .xlsx: All + High (A-B) + Medium (C) + Low (D)."""
    from openpyxl import Workbook

    rows = read_csv_rows(csv_path)
    wb = Workbook()
    all_ws = wb.active
    all_ws.title = "All"
    _fill_sheet(all_ws, rows)

    high_ws = wb.create_sheet("High Quality (A-B)")
    _fill_sheet(high_ws, [r for r in rows if is_high_quality(r)])

    medium_ws = wb.create_sheet("Medium (C)")
    _fill_sheet(medium_ws, [r for r in rows if is_medium_quality(r)])

    low_ws = wb.create_sheet("Low (D)")
    _fill_sheet(low_ws, [r for r in rows if is_low_quality(r)])

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    # Save to a temp file then swap in: a save interrupted mid-write (a killed
    # process, a full disk) truncates only the tmp, never the real xlsx — which
    # is exactly how leads3.xlsx ended up a corrupt 2 KB "not a zip file".
    tmp = xlsx_path.with_name(xlsx_path.name + ".tmp")
    wb.save(tmp)
    _atomic_replace(tmp, xlsx_path)
    return len(rows)


def _export_tier(csv_path: Path, out_path: Path, keep) -> int:
    """Write the subset of leads.csv matching ``keep`` to its own CSV, atomically."""
    rows = [r for r in read_csv_rows(csv_path) if keep(r)]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in FIELDS})
    _atomic_replace(tmp, out_path)
    return len(rows)


def export_high(csv_path: Path, high_csv_path: Path) -> int:
    """Write only grade A/B rows of leads.csv to a separate leads_high.csv."""
    return _export_tier(csv_path, high_csv_path, is_high_quality)


def export_medium(csv_path: Path, medium_csv_path: Path) -> int:
    """Write only grade C rows of leads.csv to a separate leads_medium.csv."""
    return _export_tier(csv_path, medium_csv_path, is_medium_quality)


def export_low(csv_path: Path, low_csv_path: Path) -> int:
    """Write only grade D rows of leads.csv to a separate leads_low.csv."""
    return _export_tier(csv_path, low_csv_path, is_low_quality)


# --------------------------------------------------------------------------- #
# Progress / resume
# --------------------------------------------------------------------------- #
def load_resume_state(progress_json: Path, leads_csv: Path) -> dict:
    completed: set[str] = set()
    scraped: set[str] = set()
    seen_emails: set[str] = set()
    if progress_json.exists():
        try:
            data = json.loads(progress_json.read_text(encoding="utf-8"))
            completed = set(data.get("completed_searches", []))
            scraped = {d.lower() for d in data.get("scraped_domains", [])}
        except (json.JSONDecodeError, OSError):
            log.warning("progress.json unreadable; starting without it")
    # Also treat any domain already in leads.csv as done (belt and suspenders),
    # and remember every email already recorded so we never write it twice.
    for r in read_csv_rows(leads_csv):
        d = (r.get("domain") or "").lower()
        if d:
            scraped.add(d)
        for e in (r.get("all_emails") or "").split(";"):
            e = e.strip().lower()
            if e:
                seen_emails.add(e)
    return {"completed_searches": completed, "scraped_domains": scraped, "seen_emails": seen_emails}


class Runner:
    """Owns the streaming CSV handle + progress, and an idempotent finalize()."""

    def __init__(self, leads_csv: Path, progress_json: Path, xlsx_path: Path,
                 state: dict, high_csv_path: Path | None = None, mx_cache=None,
                 medium_csv_path: Path | None = None, low_csv_path: Path | None = None,
                 sync_sheets: bool = False):
        self.leads_csv = leads_csv
        self.progress_json = progress_json
        self.xlsx_path = xlsx_path
        self.high_csv_path = high_csv_path or leads_csv.with_name(leads_csv.stem + "_high.csv")
        self.medium_csv_path = medium_csv_path or leads_csv.with_name(leads_csv.stem + "_medium.csv")
        self.low_csv_path = low_csv_path or leads_csv.with_name(leads_csv.stem + "_low.csv")
        self.mx_cache = mx_cache if mx_cache is not None else MXCache()
        self.completed_searches: set[str] = state["completed_searches"]
        self.scraped_domains: set[str] = state["scraped_domains"]
        self.seen_emails: set[str] = state.get("seen_emails", set())
        self._fh = None
        self._writer: csv.DictWriter | None = None
        self.businesses = 0
        self.emails_found = 0
        self.grade_counts: dict[str, int] = {"A": 0, "B": 0, "C": 0, "D": 0}
        self.sync_sheets = sync_sheets
        self._finalized = False
        # Start the clocks now so the first refresh lands one interval in, not on
        # row 1 (which would rebuild the whole file before any real progress).
        now = time.monotonic()
        self._last_tier_refresh = now
        self._last_xlsx_refresh = now
        # Start "already saved" so a restart doesn't rewrite 6MB on row 1.
        self._last_progress_save = now
        self._last_sheet_sync = now
        # Derived outputs are rebuilt OFF the main thread. Rebuilding the xlsx
        # (~22s at 50k rows) and pushing to Sheets (a minute-plus) inline used to
        # block write(), stalling the CSV for minutes at a time while the worker
        # pool kept scraping. One worker, so refreshes never overlap each other.
        self._refresh_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="refresh")
        self._refresh_future: Future | None = None

    def open(self) -> None:
        new = not self.leads_csv.exists() or self.leads_csv.stat().st_size == 0
        self._fh = self.leads_csv.open("a", encoding="utf-8", newline="")
        self._writer = csv.DictWriter(self._fh, fieldnames=FIELDS)
        if new:
            self._writer.writeheader()
            self._fh.flush()

    def write(self, row: dict) -> None:
        """Write one business row and flush it all the way to disk immediately.

        De-duplicates emails globally: any address already recorded for an
        earlier business is dropped, so no email is ever written twice. Runs in
        the main thread only, so `seen_emails` needs no lock.
        """
        assert self._writer is not None and self._fh is not None
        pages_by_email = row.pop("pages_by_email", {})  # internal, never a column
        emails = [e for e in (row.get("all_emails") or "").split(";") if e]
        kept = [e for e in emails if e not in self.seen_emails]  # all_emails is ranked best-first
        self.seen_emails.update(kept)
        row["all_emails"] = ";".join(kept)
        row["best_email"] = kept[0] if kept else ""
        row["email_count"] = len(kept)
        # De-dup may have promoted a different address, so point the location at
        # whichever email actually survived — never at a dropped one.
        row["best_email_page"] = (
            page_url(row["domain"], pages_by_email.get(kept[0], "")) if kept else ""
        )
        # Now that best_email is final, judge its domain's MX (cache hit — the
        # worker already warmed it) and grade the fully-enriched row.
        row["email_format_valid"] = email_format_status(row["best_email"], self.mx_cache)
        row["lead_quality"] = score_lead(row)
        row["grade"] = grade_for(row["lead_quality"])

        self._writer.writerow(row)
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self.businesses += 1
        self.emails_found += len(kept)
        self.grade_counts[row["grade"]] = self.grade_counts.get(row["grade"], 0) + 1
        self.scraped_domains.add(row["domain"].lower())
        self._save_progress()
        # Refresh the derived outputs (xlsx + leads_high.csv) on a wall-clock
        # timer, not a row count: the run gets restarted often, and a per-process
        # counter resets to 0 each time and would almost never fire — that's
        # exactly how leads.xlsx once went a day stale and read as "stuck".
        self._maybe_refresh()

    def _maybe_refresh(self) -> None:
        """Kick off due refresh work in the background. Never blocks the writer.

        If the previous refresh is still running the work is simply skipped —
        the timers mean it comes around again shortly, and letting them queue
        would just build a backlog of stale rebuilds.
        """
        if self._refresh_future is not None and not self._refresh_future.done():
            return
        now = time.monotonic()
        do_tiers = now - self._last_tier_refresh >= TIER_CSV_REFRESH_SECONDS
        do_xlsx = now - self._last_xlsx_refresh >= XLSX_REFRESH_SECONDS
        do_sync = self.sync_sheets and now - self._last_sheet_sync >= SHEET_SYNC_SECONDS
        if not (do_tiers or do_xlsx or do_sync):
            return
        if do_tiers:
            self._last_tier_refresh = now
        if do_xlsx:
            self._last_xlsx_refresh = now
        if do_sync:
            self._last_sheet_sync = now
        self._refresh_future = self._refresh_pool.submit(
            self._refresh_worker, do_tiers, do_xlsx, do_sync
        )

    def _refresh_worker(self, do_tiers: bool, do_xlsx: bool, do_sync: bool) -> None:
        """Background refresh. Reads leads.csv from disk; never touches writer state.

        Safe against the concurrent appender: every row is flushed+fsync'd, so a
        reader always sees whole rows, and each output is written to a temp file
        and swapped in atomically.
        """
        if do_tiers:
            self._refresh_tier_csvs()
        if do_xlsx:
            self._refresh_xlsx()
        if do_sync:
            self._sync_high_sheet()

    def _refresh_tier_csvs(self) -> None:
        try:
            h = export_high(self.leads_csv, self.high_csv_path)
            m = export_medium(self.leads_csv, self.medium_csv_path)
            lo = export_low(self.leads_csv, self.low_csv_path)
            log.info("refreshed %s (%d A/B) + %s (%d C) + %s (%d D)",
                     self.high_csv_path.name, h, self.medium_csv_path.name, m,
                     self.low_csv_path.name, lo)
        except Exception as exc:  # e.g. open in Excel — retried next interval
            log.warning("could not refresh tier CSVs (%s); continuing", exc)

    def _refresh_xlsx(self) -> None:
        try:
            n = export_xlsx(self.leads_csv, self.xlsx_path)
            log.info("refreshed %s (%d rows)", self.xlsx_path.name, n)
        except Exception as exc:  # e.g. open in Excel — retried next interval
            log.warning("could not refresh %s (%s); continuing", self.xlsx_path.name, exc)

    def refresh_on_start(self) -> None:
        """Bring the derived files up to date once, immediately, at startup.

        The master CSV is fsync'd per row so it never lags, but the tier CSVs and
        xlsx refresh on a timer — after a shutdown + restart they'd look stale
        until the first interval fires (which, if fetching is slow, can be a
        while). Rebuilding them here means a resumed run's leads_high / _medium /
        _low + xlsx are current the moment it starts, so an abrupt shutdown is
        never mistaken for lost work. No-op on a fresh (empty) file.
        """
        if not self.leads_csv.exists() or self.leads_csv.stat().st_size == 0:
            return
        self._refresh_tier_csvs()  # fast (~1-2s): high/medium/low CSVs, synchronously
        # xlsx is slow (~26s at 70k rows); rebuild it off-thread so startup isn't blocked.
        self._refresh_future = self._refresh_pool.submit(self._refresh_xlsx)

    def _sync_high_sheet(self) -> None:
        """Push the high-quality CSV to its Google Sheet. Never fatal.

        Google being slow/down/unshared must never cost us scraped leads, so
        every failure is a warning: the local CSVs remain the source of truth
        and the next interval simply tries again.
        """
        try:
            from sync_sheets import HIGH_SHEET_ID, sync
            n = sync(self.high_csv_path, HIGH_SHEET_ID)
            log.info("sheet sync: pushed %d high-quality rows to Google Sheets", n)
        # SystemExit (raised by sync() for a missing key / unshared sheet) is a
        # BaseException, so it needs naming explicitly alongside Exception.
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            log.warning("sheet sync failed (%s); continuing — local CSVs are unaffected", exc)

    def mark_search_done(self, key: str) -> None:
        self.completed_searches.add(key)
        # Forced: a finished search is the one piece of progress that is NOT
        # recoverable from the leads CSV, and this only fires once per search.
        self._save_progress(force=True)

    def _save_progress(self, force: bool = False) -> None:
        """Save progress atomically, but never at the cost of the run.

        THROTTLED (unless ``force``). This file holds every scraped domain, so it
        grows without bound — at 237k domains one save serializes and writes
        ~6MB, which took ~85ms. Doing that after every business made saving cost
        O(n) per row (O(n^2) over a run) and, at full speed, burned a quarter of
        a core plus ~18MB/s of disk writes purely on rewriting the same file.

        Throttling is safe because it is belt-and-suspenders, not the source of
        truth: ``load_resume_state`` re-derives every scraped domain from the
        leads CSV, which is flushed+fsync'd per row, and completed searches are
        saved with force=True. A crash inside the window can at worst re-scrape a
        few domains into a later part file, where the merge de-dupes them.

        On Windows os.replace raises PermissionError if anything else holds the
        target open for even a moment (antivirus, the search indexer, an editor).
        Retry, then fall back to a plain write; a torn file self-heals on the
        next save. Every lead is already fsync'd to leads.csv regardless.
        """
        now = time.monotonic()
        if not force and now - self._last_progress_save < PROGRESS_SAVE_SECONDS:
            return
        self._last_progress_save = now
        payload = json.dumps(
            {
                "completed_searches": sorted(self.completed_searches),
                "scraped_domains": sorted(self.scraped_domains),
            },
            indent=2,
        )
        tmp = self.progress_json.with_name(self.progress_json.name + ".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, self.progress_json)  # atomic swap
                    return
                except PermissionError:
                    time.sleep(0.1 * (attempt + 1))
            self.progress_json.write_text(payload, encoding="utf-8")  # fallback
            tmp.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not save progress (%s); continuing", exc)

    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        # Let any in-flight background refresh finish before rebuilding here, so
        # it can't land on top of the final outputs we're about to write.
        self._refresh_pool.shutdown(wait=True)
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except (OSError, ValueError):
                pass
            self._fh.close()
        self._save_progress(force=True)
        high = medium = low = 0
        try:
            high = export_high(self.leads_csv, self.high_csv_path)
            medium = export_medium(self.leads_csv, self.medium_csv_path)
            low = export_low(self.leads_csv, self.low_csv_path)
            export_xlsx(self.leads_csv, self.xlsx_path)
        except Exception as exc:  # never let the export step mask a finished run
            log.error("could not write outputs: %s", exc)
        if self.sync_sheets:
            self._sync_high_sheet()  # push the final, complete set before exiting
        gc = self.grade_counts
        log.info(
            "finalize: this run %d businesses / %d emails  |  TOTAL %d businesses / %d unique emails",
            self.businesses, self.emails_found,
            len(self.scraped_domains), len(self.seen_emails),
        )
        log.info(
            "  this run by grade: A=%d B=%d C=%d D=%d  |  totals: %d high (A/B), %d medium (C), %d low (D)",
            gc.get("A", 0), gc.get("B", 0), gc.get("C", 0), gc.get("D", 0), high, medium, low,
        )
        log.info("  leads:    %s", self.leads_csv)
        log.info("  high:     %s", self.high_csv_path)
        log.info("  medium:   %s", self.medium_csv_path)
        log.info("  low:      %s", self.low_csv_path)
        log.info("  excel:    %s", self.xlsx_path)
        log.info("  progress: %s", self.progress_json)


class SingleRunLock:
    """An OS-level file lock so two runs can never write leads.csv at once.

    Two concurrent runs each keep their own in-memory de-dup state, so they
    happily append the same business twice — which is exactly how duplicate rows
    got into leads.csv once. The OS drops the lock automatically if the process
    dies, so a stale lock never blocks a restart.
    """

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False  # someone else holds it
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._fh.close()
        self._fh = None
        try:
            self.path.unlink()
        except OSError:
            pass


def _install_finalize_handlers(runner: Runner) -> None:
    """Guarantee finalize() on atexit and on SIGINT/SIGTERM (and SIGBREAK)."""
    atexit.register(runner.finalize)

    def handler(signum, _frame):
        log.warning("signal %s received; finalizing...", signum)
        runner.finalize()
        sys.exit(0)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass  # not in main thread, or unsupported on this platform


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def _existing_header(path: Path) -> list[str] | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    # utf-8-sig, matching read_csv_rows: an Excel re-save must not fail resume.
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return next(csv.reader(fh), None)


def _upgrade_schema(leads_csv: Path, header: list[str]) -> None:
    """Rewrite an older leads.csv in place, adding whichever columns it lacks.

    Existing rows keep every value they had; new columns are blank for them.
    """
    added = [f for f in FIELDS if f not in header]
    rows = read_csv_rows(leads_csv)
    tmp = leads_csv.with_name(leads_csv.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in FIELDS})
    os.replace(tmp, leads_csv)
    log.info(
        "upgraded %s: added %s (%d rows kept)", leads_csv, ", ".join(added), len(rows)
    )


def run(
    *,
    searches: list[tuple[str, str, str]],
    directory,
    session,
    scrape_session=None,
    leads_csv: Path,
    progress_json: Path,
    xlsx_path: Path,
    high_csv_path: Path | None = None,
    medium_csv_path: Path | None = None,
    low_csv_path: Path | None = None,
    mx_cache=None,
    sync_sheets: bool = False,
    paths: list[str] = BUSINESS_PATHS,
    max_pages: int = 3,
    limit: int | None = None,
    resume: bool = True,
    respect_robots: bool = True,
    delay: float = REQUEST_DELAY,
    workers: int = 32,
    register_handlers: bool = False,
) -> Runner:
    """Run the full pipeline. Returns the Runner (finalize always runs).

    ``session`` talks to the directory/Overpass (patient: a 504 there is worth
    retrying). ``scrape_session`` hits third-party business sites and should be
    fail-fast — retrying a site that rate-limits us just stalls a worker.
    Defaults to ``session`` when not given.
    """
    scrape_session = scrape_session if scrape_session is not None else session
    header = _existing_header(leads_csv)
    if header is not None and header != FIELDS:
        if set(header) <= set(FIELDS):
            _upgrade_schema(leads_csv, header)  # older run: keep its rows, add columns
        else:
            raise SystemExit(
                f"{leads_csv} has a different schema {header}; it looks like it came "
                "from scrape.py. Move it aside or run with --restart."
            )

    if resume:
        state = load_resume_state(progress_json, leads_csv)
    else:
        state = {"completed_searches": set(), "scraped_domains": set()}

    runner = Runner(leads_csv, progress_json, xlsx_path, state,
                    high_csv_path=high_csv_path, mx_cache=mx_cache,
                    medium_csv_path=medium_csv_path, low_csv_path=low_csv_path,
                    sync_sheets=sync_sheets)
    if register_handlers:
        _install_finalize_handlers(runner)
        # Real runs (main): after a shutdown+restart, make the tier files/xlsx
        # current at once rather than waiting for the first refresh timer.
        runner.refresh_on_start()
    runner.open()

    remaining = [s for s in searches if search_key(directory.name, *s) not in runner.completed_searches]
    if resume:
        log.info(
            "Resuming: %d domains already done, %d searches remaining.",
            len(runner.scraped_domains), len(remaining),
        )
    else:
        log.info("Starting clean: %d searches.", len(searches))

    def _collect(niche: str, city: str, state_code: str) -> list:
        try:
            return collect_pages(
                session, directory, niche, city, state_code, max_pages, respect_robots, delay
            )
        except Exception as exc:  # a bad results page must not kill the run
            log.error("  error fetching results for %s | %s | %s: %s", niche, city, state_code, exc)
            return []

    # Deep, PARALLEL prefetch: FETCH_WORKERS background threads walk the search
    # list ahead of the scraper and queue each search's results, so the scrape
    # pool always has a backlog to chew through. Small niches return only ~20
    # businesses per search, so a single fetcher can't keep 48 workers fed while
    # each Overpass query is rate-limited — fetching in parallel (spread across
    # the 4 mirrors) does. When Overpass throttles, FETCHING slows but SCRAPING
    # keeps running on the queue, so the cooldown stays invisible in the output.
    fetch_queue: Queue = Queue(maxsize=PREFETCH_SEARCHES)
    stop_fetching = threading.Event()
    _DONE = object()  # sentinel: the fetchers exhausted the search list
    search_iter = iter(remaining)
    iter_lock = threading.Lock()

    def _next_search():
        # Hand out the next search atomically so no two fetchers grab the same one.
        with iter_lock:
            return next(search_iter, None)

    def _put(item) -> None:
        # put() in a timeout loop so a fetcher can never deadlock on a full
        # queue after the consumer has stopped (limit hit / Ctrl+C).
        while not stop_fetching.is_set():
            try:
                fetch_queue.put(item, timeout=1.0)
                return
            except Full:
                continue

    def _fetch_worker() -> None:
        while not stop_fetching.is_set():
            search = _next_search()
            if search is None:
                return
            log.info("fetching: %s in %s, %s", *search)
            pairs = _collect(*search)
            _put((search, pairs))
            if pairs is None:
                # Every mirror is throttled right now, so the next search would
                # just 429 too. Breathe here — the scraper stays busy on the
                # queued backlog, so this wait costs no output.
                stop_fetching.wait(DEFER_PAUSE_SECONDS)

    fetchers = [
        threading.Thread(target=_fetch_worker, name=f"prefetch{i}", daemon=True)
        for i in range(FETCH_WORKERS)
    ]
    for f in fetchers:
        f.start()

    # One watcher joins all fetchers, then enqueues a SINGLE _DONE so the
    # consumer loop below terminates exactly once, no matter how many fetchers ran.
    def _await_done() -> None:
        for f in fetchers:
            f.join()
        _put(_DONE)

    threading.Thread(target=_await_done, name="prefetch-done", daemon=True).start()

    processed = 0
    try:
        while True:
            try:
                # A timeout keeps the main thread responsive to Ctrl+C on
                # Windows, where a bare Queue.get() can block KeyboardInterrupt.
                item = fetch_queue.get(timeout=1.0)
            except Empty:
                continue
            if item is _DONE:
                break
            (niche, city, state_code), pairs = item
            if limit is not None and processed >= limit:
                log.info("hit --limit %d; stopping (progress saved).", limit)
                break
            key = search_key(directory.name, niche, city, state_code)

            log.info("search: %s in %s, %s", niche, city, state_code)
            if pairs is None:
                # Every Overpass mirror was rate-limited/unavailable. Leave this
                # search UNMARKED (skip mark_search_done below) so resume retries
                # it later instead of burning the whole city on a transient 429.
                log.warning(
                    "  fetch failed for '%s | %s | %s' (rate-limited/unavailable); "
                    "leaving it for a later run", niche, city, state_code,
                )
                continue
            if not pairs:
                # The fetch SUCCEEDED and returned nothing — a real, normal
                # answer ("no butchers with a website are mapped in Tulsa"), not
                # a failure: a blocked/throttled fetch returns None and is
                # reported above. Sparse niches make this ~a third of searches,
                # so logging it as a WARNING was pure false alarm.
                log.info("  no %s businesses with a website in %s, %s",
                         niche, city, state_code)

            # Unique, not-yet-scraped domains for this search.
            todo: list[tuple[str, str]] = []
            seen_here: set[str] = set()
            for name, domain in pairs:
                d = domain.lower()
                if d in runner.scraped_domains or d in seen_here:
                    continue
                seen_here.add(d)
                todo.append((name, domain))

            # Respect --limit by only taking as many as we have room for. If we
            # cap the search short, don't mark it done so resume finishes it later.
            capped = False
            if limit is not None and processed + len(todo) > limit:
                todo = todo[: max(0, limit - processed)]
                capped = True

            total = len(todo)
            log.info("  scraping %d business(es) with %d workers", total, workers)

            # Scrape many sites at once (each site is still paced politely to
            # itself inside scrape_business). Rows are written here in the main
            # thread as workers finish, so the CSV/progress stay single-writer.
            done = 0
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = [
                    pool.submit(_scrape_one, scrape_session, name, domain, city,
                                state_code, niche, paths, respect_robots, delay,
                                runner.mx_cache)
                    for name, domain in todo
                ]
                for future in as_completed(futures):
                    row = future.result()  # _scrape_one never raises on ordinary errors
                    runner.write(row)
                    processed += 1
                    done += 1
                    # Report the CUMULATIVE totals, not this process's counters:
                    # the run gets restarted often, and a per-process count
                    # resets to zero every time and reads as "it started over".
                    log.info(
                        "[%d/%d] %s -> %s  (%d email(s) | TOTAL: %d businesses, %d emails)",
                        done, total, row["domain"], row["best_email"] or "(no email)",
                        int(row["email_count"] or 0),
                        len(runner.scraped_domains), len(runner.seen_emails),
                    )

            if not capped:
                runner.mark_search_done(key)
    except KeyboardInterrupt:
        log.warning("interrupted; finalizing...")
    finally:
        stop_fetching.set()
        # Drain so a fetcher blocked on put() exits promptly; it's a daemon
        # thread, so one mid-flight request just dies with the process.
        try:
            while True:
                fetch_queue.get_nowait()
        except Empty:
            pass
        runner.finalize()
    return runner


def _backup_existing(paths: list[Path]) -> None:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    for p in paths:
        if p.exists():
            backup = p.with_name(f"{p.name}.bak-{ts}")
            try:
                p.rename(backup)
                log.info("restart: moved %s -> %s", p.name, backup.name)
            except (PermissionError, OSError) as exc:
                log.warning("restart: could not move %s (in use); continuing: %s", p.name, exc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Directory search + inline email scrape, in one streaming pass.")
    parser.add_argument("--source", help="source: osm (works, no key), yellowpages, clutch")
    parser.add_argument("--max-pages", type=int, default=3, help="result pages per search (default 3)")
    parser.add_argument("--workers", type=int, default=32,
                        help="how many businesses to scrape in parallel (default 32; "
                             "each site is still paced politely to itself)")
    parser.add_argument("--limit", type=int, default=None, help="stop after N new businesses (quick test runs)")
    parser.add_argument("--restart", action="store_true", help="ignore saved progress and start clean")
    parser.add_argument("--resume", action="store_true", help="(default) resume from progress.json")
    parser.add_argument("--to-excel", action="store_true", help="export leads.csv -> leads.xlsx and exit")
    parser.add_argument("--sync-sheets", action="store_true",
                        help="also push the high-quality CSV to its Google Sheet every "
                             f"{SHEET_SYNC_SECONDS}s and on finish (needs a service-account key; "
                             "see sync_sheets.py). Failures only warn — never lose leads.")
    parser.add_argument("--no-robots", action="store_true", help="do not consult robots.txt (use responsibly)")
    parser.add_argument("--searches", type=Path, default=SEARCHES_FILE, help="path to searches file")
    parser.add_argument(
        "--out", type=Path, default=None,
        help="write leads to this CSV instead of data/leads.csv (e.g. data/leads3.csv). "
             "The .xlsx and lock are derived from it; progress.json is still shared, "
             "so an existing run's finished domains are skipped and only NEW ones append here.",
    )
    args = parser.parse_args()

    ensure_data_dir()

    # Output targets: default to leads.csv, or whatever --out points at. The
    # xlsx and single-run lock ride alongside the chosen CSV so two different
    # output files can't collide, while progress.json stays shared so resume
    # continues across them.
    leads_csv = args.out if args.out else LEADS_CSV
    xlsx_path = leads_csv.with_suffix(".xlsx")
    high_csv_path = leads_csv.with_name(leads_csv.stem + "_high.csv")
    medium_csv_path = leads_csv.with_name(leads_csv.stem + "_medium.csv")
    low_csv_path = leads_csv.with_name(leads_csv.stem + "_low.csv")
    lock_file = leads_csv.with_name(f".{leads_csv.name}.run.lock")

    if args.to_excel:
        if not leads_csv.exists():
            log.error("no %s to export; run a scrape first.", leads_csv)
            raise SystemExit(1)
        h = export_high(leads_csv, high_csv_path)
        m = export_medium(leads_csv, medium_csv_path)
        lo = export_low(leads_csv, low_csv_path)
        n = export_xlsx(leads_csv, xlsx_path)
        log.info("wrote %d rows to %s (%d A/B -> %s, %d C -> %s, %d D -> %s)",
                 n, xlsx_path, h, high_csv_path.name, m, medium_csv_path.name,
                 lo, low_csv_path.name)
        return

    if not args.source:
        log.error("--source is required (or use --to-excel).")
        raise SystemExit(1)
    directory = get_directory(args.source)

    if args.restart:
        _backup_existing([leads_csv, PROGRESS_JSON, xlsx_path])

    searches = load_searches(args.searches)
    if not searches:
        log.error("no searches found in %s", args.searches)
        raise SystemExit(1)

    session = make_session()  # directory/Overpass: patient, retries 429/504
    # Business sites: fail fast. If a site errors or rate-limits us, skip it —
    # there are thousands more, and retrying just pins a worker.
    scrape_session = make_session(retries=0, connect=0, read=0)
    mx_cache = MXCache()  # shared across workers; each mail domain resolved once
    lock = SingleRunLock(lock_file)
    if not lock.acquire():
        log.error(
            "another collect_and_scrape run is already writing %s (lock: %s). "
            "Stop that run first, or wait for it to finish — two runs at once "
            "would write duplicate rows.", leads_csv, lock_file,
        )
        raise SystemExit(1)
    try:
        run(
            searches=searches,
            directory=directory,
            session=session,
            scrape_session=scrape_session,
            leads_csv=leads_csv,
            progress_json=PROGRESS_JSON,
            xlsx_path=xlsx_path,
            high_csv_path=high_csv_path,
            medium_csv_path=medium_csv_path,
            low_csv_path=low_csv_path,
            mx_cache=mx_cache,
            sync_sheets=args.sync_sheets,
            paths=BUSINESS_PATHS,
            max_pages=args.max_pages,
            limit=args.limit,
            resume=not args.restart,
            respect_robots=not args.no_robots,
            workers=args.workers,
            register_handlers=True,
        )
    finally:
        lock.release()


if __name__ == "__main__":
    main()
