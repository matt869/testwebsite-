"""Tests for the all-in-one free pipeline: multi-email capture, resume, autosave.

No network: a routing stub session serves canned HTML per URL.
"""
import json

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from collect_and_scrape import FIELDS, SingleRunLock, export_xlsx, run, scrape_business
from common import read_csv_rows
from directories import DIRECTORIES


class FakeMX:
    """Stand-in for enrich.MXCache so tests never touch DNS. Default: 'unknown'."""

    def __init__(self, value=None):
        self.value = value

    def status(self, _domain):
        return self.value


# --------------------------------------------------------------------------- #
# Stub HTTP session
# --------------------------------------------------------------------------- #
class StubResp:
    def __init__(self, text="", status=200, ctype="text/html"):
        self.text = text
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        self.encoding = "utf-8"

    def iter_content(self, chunk_size=None):
        yield self.text.encode("utf-8")

    def close(self):
        pass


class RouteSession:
    """Returns canned responses by URL substring; can raise to simulate Ctrl+C."""

    def __init__(self, routes, raise_on=()):
        self.routes = routes          # list of (fragment, StubResp), first match wins
        self.raise_on = raise_on      # fragments whose fetch raises KeyboardInterrupt
        self.gets = []

    def get(self, url, **_kw):
        self.gets.append(url)
        for frag in self.raise_on:
            if frag in url:
                raise KeyboardInterrupt()
        for frag, resp in self.routes:
            if frag in url:
                return resp
        return StubResp(status=404)


def _yp_html(businesses):
    """Build a YellowPages-shaped results page from (name, website) pairs."""
    cards = "".join(
        f'<div class="result"><a class="business-name">{name}</a>'
        f'<a class="track-visit-website" href="{href}">Visit Website</a></div>'
        for name, href in businesses
    )
    return f"<html><body>{cards}</body></html>"


YELLOWPAGES = DIRECTORIES["yellowpages"]
ONE_SEARCH = [("marketing agency", "Austin", "TX")]


# --------------------------------------------------------------------------- #
# 1. Capture ALL emails, not just the best one
# --------------------------------------------------------------------------- #
def test_scrape_business_captures_all_emails_ranked():
    routes = [
        ("acme.com/contact", StubResp("reach sales@acme.com or info@acme.com")),
        ("acme.com/about", StubResp("our founder jane@acme.com")),
        ("acme.com", StubResp('<a href="mailto:info@acme.com">info</a>')),  # homepage
    ]
    session = RouteSession(routes)

    summary = scrape_business(
        session, "acme.com", paths=["", "/contact", "/about"], respect_robots=False, delay=0
    )

    assert summary["email_count"] == 3
    assert set(summary["all_emails"].split(";")) == {
        "jane@acme.com", "info@acme.com", "sales@acme.com",
    }
    # best_email (personal, on-domain) ranks first in all_emails too.
    assert summary["best_email"] == "jane@acme.com"
    assert summary["all_emails"].split(";")[0] == "jane@acme.com"
    assert set(summary["source_pages"].split(";")) == {"/", "/contact", "/about"}
    # and the row points at the exact page the best email sits on
    assert summary["best_email_page"] == "https://acme.com/about"


def test_gives_up_immediately_when_homepage_is_unreachable():
    # A dead/blocking site must not cost six timeouts — one strike and move on.
    session = RouteSession([])  # nothing routed -> every fetch fails
    summary = scrape_business(
        session, "dead.com", paths=["", "/contact", "/about", "/team"],
        respect_robots=False, delay=0,
    )
    assert summary["email_count"] == 0
    assert len(session.gets) == 1  # only the homepage was tried


def test_scrape_business_with_no_emails_is_blank():
    session = RouteSession([("acme.com", StubResp("<p>no contact details here</p>"))])
    summary = scrape_business(session, "acme.com", paths=[""], respect_robots=False, delay=0)
    # emails blank; enrichment present (site was reachable, so website_active=true)
    assert summary["best_email"] == "" and summary["all_emails"] == ""
    assert summary["email_count"] == 0 and summary["pages_by_email"] == {}
    assert summary["website_active"] == "true"
    assert summary["owner_first_name"] == "" and summary["business_phone"] == ""


def test_scrape_business_fetches_only_linked_contact_pages():
    # The homepage links its real contact page, so the static path guesses
    # (/contact, /about, /team...) are skipped entirely — fewer requests.
    routes = [
        ("acme.com/get-in-contact", StubResp("write jane@acme.com")),
        ("acme.com", StubResp('<a href="/get-in-contact/">Contact</a> welcome!')),
    ]
    session = RouteSession(routes)
    summary = scrape_business(
        session, "acme.com", paths=["", "/contact", "/about", "/team"],
        respect_robots=False, delay=0,
    )
    assert summary["best_email"] == "jane@acme.com"
    assert session.gets == ["https://acme.com", "https://acme.com/get-in-contact"]


def test_scrape_business_visits_subpages_for_enrichment():
    # Even with the best email already on the homepage, the contact page is
    # still fetched — that's where the owner name / phone live.
    session = RouteSession([
        ("acme.com/contact", StubResp(
            '<a href="tel:+1 415 555 0100">call</a> Owner: Jane Smith')),
        ("acme.com", StubResp('<a href="/contact">Contact</a> mail owner@acme.com')),
    ])
    summary = scrape_business(
        session, "acme.com", paths=["", "/contact"], respect_robots=False, delay=0,
    )
    assert summary["best_email"] == "owner@acme.com"
    assert "https://acme.com/contact" in session.gets  # subpage was visited
    assert summary["business_phone"] == "+1 415 555 0100"
    assert (summary["owner_first_name"], summary["owner_last_name"]) == ("Jane", "Smith")


def test_scrape_business_extracts_what_they_sell():
    html = (
        '<head><meta name="description" content="Hand-made garlic presses and '
        'kitchen tools"><title>Acme</title></head>owner@acme.com'
    )
    session = RouteSession([("acme.com", StubResp(html))])
    summary = scrape_business(session, "acme.com", paths=[""], respect_robots=False, delay=0)
    assert summary["what_they_sell"] == "Hand-made garlic presses and kitchen tools"


def test_run_upgrades_old_schema_leads_csv(tmp_path):
    # A leads.csv from before what_they_sell/best_email_page keeps its rows and
    # gains the new (blank) columns instead of aborting the run.
    leads = tmp_path / "leads.csv"
    leads.write_text(
        "business_name,domain,best_email,all_emails,email_count,source_pages,city,niche,scraped_at\n"
        "Old Co,old.com,a@old.com,a@old.com,1,/,Austin,cafe,2026-07-14T00:00:00\n",
        encoding="utf-8",
    )
    session = RouteSession([
        ("yellowpages.com/search", StubResp(_yp_html([("Beta", "https://beta.com")]))),
        ("beta.com", StubResp("write b@beta.com")),
    ])
    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=tmp_path / "leads.xlsx",
        paths=["", "/contact"], max_pages=1, resume=True, respect_robots=False, delay=0,
    )
    rows = read_csv_rows(leads)
    by_domain = {r["domain"]: r for r in rows}
    assert by_domain["old.com"]["best_email"] == "a@old.com"   # old row survived
    assert by_domain["old.com"]["what_they_sell"] == ""        # new columns, blank
    assert by_domain["old.com"]["best_email_page"] == ""
    assert by_domain["beta.com"]["best_email"] == "b@beta.com"
    assert by_domain["beta.com"]["best_email_page"] == "https://beta.com/"


# --------------------------------------------------------------------------- #
# 2. Resume — skip already-scraped domains
# --------------------------------------------------------------------------- #
def test_resume_skips_already_scraped_domains(tmp_path):
    results = _yp_html([("Acme Agency", "https://acme.com"), ("Beta Design", "https://beta.com")])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("beta.com", StubResp("contact us at hello@beta.com")),
        ("acme.com", StubResp("should not be fetched: x@acme.com")),
    ])
    progress = tmp_path / "progress.json"
    progress.write_text(
        json.dumps({"completed_searches": [], "scraped_domains": ["acme.com"]}), encoding="utf-8"
    )
    leads = tmp_path / "leads.csv"
    xlsx = tmp_path / "leads.xlsx"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=True, respect_robots=False, delay=0,
    )

    rows = read_csv_rows(leads)
    assert [r["domain"] for r in rows] == ["beta.com"]      # acme skipped
    assert rows[0]["best_email"] == "hello@beta.com"
    assert rows[0]["city"] == "Austin" and rows[0]["niche"] == "marketing agency"
    assert not any("acme.com" in u for u in session.gets)   # never even fetched


# --------------------------------------------------------------------------- #
# 3. Finalize writes a formatted xlsx
# --------------------------------------------------------------------------- #
def test_finalize_writes_formatted_xlsx(tmp_path):
    session = RouteSession([
        ("yellowpages.com/search", StubResp(_yp_html([("Acme Agency", "https://acme.com")]))),
        ("acme.com", StubResp("mail us at hello@acme.com")),
    ])
    leads = tmp_path / "leads.csv"
    xlsx = tmp_path / "leads.xlsx"
    progress = tmp_path / "progress.json"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
    )

    assert xlsx.exists()
    wb = load_workbook(xlsx)
    assert wb.sheetnames == ["All", "High Quality (A-B)", "Medium (C)", "Low (D)"]
    ws = wb["All"]
    assert [c.value for c in ws[1]] == FIELDS      # header row
    assert ws["A1"].font.bold                       # bold header
    assert ws.freeze_panes == "A2"                  # frozen header
    # all_emails is wide — look it up by name so adding a column can't break this
    all_emails_col = get_column_letter(FIELDS.index("all_emails") + 1)
    assert ws.column_dimensions[all_emails_col].width >= 50
    assert ws["B2"].value == "acme.com"             # one data row


def test_grading_writes_high_quality_outputs(tmp_path):
    # One rich business (A) and one bare one (D). leads_high.csv and the
    # "High Quality (A-B)" tab must contain only the A/B row.
    results = _yp_html([("Acme", "https://acme.com"), ("Weak", "https://weak.com")])
    rich = (
        '<html><head><script src="https://cdn.shopify.com/x.js"></script></head>'
        '<body><a href="tel:+1 415 555 0100">call</a>'
        "<p>Owner: Jane Smith</p> mail owner@acme.com</body></html>"
    )
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("acme.com", StubResp(rich)),
        ("weak.com", StubResp("questions? info@weak.com")),
    ])
    leads = tmp_path / "leads.csv"
    high = tmp_path / "leads_high.csv"
    medium = tmp_path / "leads_medium.csv"
    xlsx = tmp_path / "leads.xlsx"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
        mx_cache=FakeMX(True),  # every domain reports mx_ok
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=xlsx, high_csv_path=high, medium_csv_path=medium,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,
    )

    all_rows = {r["domain"]: r for r in read_csv_rows(leads)}
    # Acme: +2 personal on-domain, +1 mx_ok, +2 owner, +1 phone, +1 platform = 7 -> A
    assert all_rows["acme.com"]["grade"] == "A"
    assert all_rows["acme.com"]["owner_first_name"] == "Jane"
    assert all_rows["acme.com"]["platform"] == "Shopify"
    # Weak: generic email, mx_ok only = 1 -> D
    assert all_rows["weak.com"]["grade"] == "D"

    high_rows = read_csv_rows(high)
    assert [r["domain"] for r in high_rows] == ["acme.com"]  # only the A row
    assert all(r["grade"] in ("A", "B") for r in high_rows)

    high_ws = load_workbook(xlsx)["High Quality (A-B)"]
    body = [row[1].value for row in high_ws.iter_rows(min_row=2)]  # domain column
    assert body == ["acme.com"]


def test_medium_tier_gets_its_own_csv_and_tab(tmp_path):
    # mid.com: personal on-domain email (+2) only = 2 -> C (medium).
    # weak.com: generic email, nothing else = 0 -> D (neither tier).
    results = _yp_html([("Mid", "https://mid.com"), ("Weak", "https://weak.com")])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("mid.com", StubResp("write jane@mid.com")),
        ("weak.com", StubResp("questions? info@weak.com")),
    ])
    leads = tmp_path / "leads.csv"
    high = tmp_path / "leads_high.csv"
    medium = tmp_path / "leads_medium.csv"
    xlsx = tmp_path / "leads.xlsx"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
        mx_cache=FakeMX(None),  # MX unknown -> no mx_ok point
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=xlsx, high_csv_path=high, medium_csv_path=medium,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,
    )

    by_domain = {r["domain"]: r for r in read_csv_rows(leads)}
    assert by_domain["mid.com"]["grade"] == "C"
    assert by_domain["weak.com"]["grade"] == "D"

    # the medium CSV holds exactly the C row — not the D, not anything high
    medium_rows = read_csv_rows(medium)
    assert [r["domain"] for r in medium_rows] == ["mid.com"]
    assert all(r["grade"] == "C" for r in medium_rows)
    assert read_csv_rows(high) == []  # nothing qualified as A/B

    medium_ws = load_workbook(xlsx)["Medium (C)"]
    assert [row[1].value for row in medium_ws.iter_rows(min_row=2)] == ["mid.com"]


def test_low_tier_gets_its_own_csv_and_tab(tmp_path):
    # mid.com: personal on-domain email (+2) = 2 -> C (medium, NOT low).
    # weak.com: generic email only = 0 -> D (low).
    # blank.com: no email at all -> D (low). Every grade-D row, email or not,
    # must land in leads_low.csv so no business is dropped from the tiers.
    results = _yp_html([
        ("Mid", "https://mid.com"), ("Weak", "https://weak.com"), ("Blank", "https://blank.com"),
    ])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("mid.com", StubResp("write jane@mid.com")),
        ("weak.com", StubResp("questions? info@weak.com")),
        ("blank.com", StubResp("no contact details here at all")),
    ])
    leads = tmp_path / "leads.csv"
    high = tmp_path / "leads_high.csv"
    medium = tmp_path / "leads_medium.csv"
    low = tmp_path / "leads_low.csv"
    xlsx = tmp_path / "leads.xlsx"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
        mx_cache=FakeMX(None),  # MX unknown -> no mx_ok point
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=xlsx, high_csv_path=high, medium_csv_path=medium, low_csv_path=low,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,
    )

    # the low CSV holds exactly the two D rows — not the C row, nothing high
    low_rows = read_csv_rows(low)
    assert {r["domain"] for r in low_rows} == {"weak.com", "blank.com"}
    assert all(r["grade"] == "D" for r in low_rows)
    assert [r["domain"] for r in read_csv_rows(medium)] == ["mid.com"]  # C not in low
    assert read_csv_rows(high) == []

    low_ws = load_workbook(xlsx)["Low (D)"]
    assert {row[1].value for row in low_ws.iter_rows(min_row=2)} == {"weak.com", "blank.com"}


def test_prefetch_processes_every_search(tmp_path):
    # Search results for the NEXT search are fetched while the current batch
    # scrapes; both searches must still land all their businesses and be marked
    # done exactly like the sequential version.
    import json as _json

    searches = [("marketing agency", "Austin", "TX"), ("marketing agency", "Dallas", "TX")]
    results = _yp_html([("Acme", "https://acme.com"), ("Beta", "https://beta.com")])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),  # same cards for both searches
        ("acme.com", StubResp("write a@acme.com")),
        ("beta.com", StubResp("write b@beta.com")),
    ])
    leads = tmp_path / "leads.csv"
    progress = tmp_path / "progress.json"

    run(
        searches=searches, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=tmp_path / "leads.xlsx",
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
    )

    rows = read_csv_rows(leads)
    assert {r["domain"] for r in rows} == {"acme.com", "beta.com"}
    assert len(rows) == 2  # second search's cards were all dupes — no double rows
    saved = _json.loads(progress.read_text(encoding="utf-8"))
    assert len(saved["completed_searches"]) == 2  # both searches marked done


def test_slow_refresh_does_not_block_row_writing(tmp_path, monkeypatch):
    # export_xlsx takes ~22s at 50k rows; running it inline in write() stalled
    # the CSV for minutes while the worker pool kept scraping. The refresh must
    # run in the background so writing a row never waits on it.
    import time as _time

    import collect_and_scrape as cas

    monkeypatch.setattr(cas, "XLSX_REFRESH_SECONDS", 0)   # due on every row
    monkeypatch.setattr(cas, "TIER_CSV_REFRESH_SECONDS", 0)
    started = []

    def slow_xlsx(*_a, **_k):
        started.append(1)
        _time.sleep(3.0)
        return 0

    monkeypatch.setattr(cas, "export_xlsx", slow_xlsx)

    runner = cas.Runner(
        tmp_path / "leads.csv", tmp_path / "progress.json", tmp_path / "leads.xlsx",
        {"completed_searches": set(), "scraped_domains": set(), "seen_emails": set()},
        mx_cache=FakeMX(),
    )
    runner.open()
    try:
        row = {k: "" for k in FIELDS}
        row.update(domain="acme.com", all_emails="a@acme.com", pages_by_email={})

        t0 = _time.monotonic()
        runner.write(row)                       # triggers a 3s refresh
        first = _time.monotonic() - t0

        row2 = {k: "" for k in FIELDS}
        row2.update(domain="beta.com", all_emails="b@beta.com", pages_by_email={})
        t0 = _time.monotonic()
        runner.write(row2)                      # refresh still in flight
        second = _time.monotonic() - t0
    finally:
        runner.finalize()

    assert started, "the refresh should have been kicked off"
    # Neither write waited on the 3s rebuild.
    assert first < 1.0, f"write() blocked on the refresh ({first:.1f}s)"
    assert second < 1.0, f"write() blocked on the refresh ({second:.1f}s)"
    assert {r["domain"] for r in read_csv_rows(tmp_path / "leads.csv")} == {"acme.com", "beta.com"}


def test_sheet_sync_failure_never_loses_leads(tmp_path, monkeypatch):
    # Google being down / the sheet unshared must never break the scrape or the
    # local CSVs — the sync is best-effort and only warns.
    import collect_and_scrape as cas

    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise SystemExit("sheet not shared with the service account")

    monkeypatch.setattr(cas, "SHEET_SYNC_SECONDS", 0)  # sync on every row
    monkeypatch.setitem(__import__("sys").modules, "sync_sheets",
                        type("m", (), {"HIGH_SHEET_ID": "x", "sync": staticmethod(boom)}))

    session = RouteSession([
        ("yellowpages.com/search", StubResp(_yp_html([("Acme", "https://acme.com")]))),
        ("acme.com", StubResp("mail owner@acme.com")),
    ])
    leads = tmp_path / "leads.csv"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=tmp_path / "leads.xlsx",
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        sync_sheets=True,
    )

    assert calls, "sync should have been attempted"
    rows = read_csv_rows(leads)
    assert [r["domain"] for r in rows] == ["acme.com"]   # lead still written
    assert rows[0]["best_email"] == "owner@acme.com"


def test_scrapes_multiple_businesses_concurrently(tmp_path):
    results = _yp_html([
        ("Acme", "https://acme.com"),
        ("Beta", "https://beta.com"),
        ("Gamma", "https://gamma.com"),
    ])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("acme.com", StubResp("write us at a@acme.com")),
        ("beta.com", StubResp("write us at b@beta.com")),
        ("gamma.com", StubResp("write us at g@gamma.com")),
    ])
    leads = tmp_path / "leads.csv"
    xlsx = tmp_path / "leads.xlsx"
    progress = tmp_path / "progress.json"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=4,  # scrape all three at once
    )

    rows = read_csv_rows(leads)
    assert {r["domain"] for r in rows} == {"acme.com", "beta.com", "gamma.com"}
    assert {r["best_email"] for r in rows} == {"a@acme.com", "b@beta.com", "g@gamma.com"}


def test_does_not_write_the_same_email_twice(tmp_path):
    # Both businesses list shared@chain.com; only the first to be written keeps it.
    results = _yp_html([("Acme", "https://acme.com"), ("Beta", "https://beta.com")])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("acme.com", StubResp("mail shared@chain.com or owner@acme.com")),
        ("beta.com", StubResp("mail shared@chain.com")),
    ])
    leads = tmp_path / "leads.csv"
    xlsx = tmp_path / "leads.xlsx"
    progress = tmp_path / "progress.json"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,  # deterministic write order: acme before beta
    )

    rows = read_csv_rows(leads)
    by_domain = {r["domain"]: r for r in rows}
    flat = [e for r in rows for e in r["all_emails"].split(";") if e]
    assert flat.count("shared@chain.com") == 1          # never doubled
    assert "owner@acme.com" in by_domain["acme.com"]["all_emails"]
    assert by_domain["beta.com"]["all_emails"] == ""    # its only email was a dup
    assert by_domain["beta.com"]["email_count"] == "0"
    # a dropped email must not leave its location behind
    assert by_domain["beta.com"]["best_email_page"] == ""


def test_best_email_page_follows_the_email_that_survives_dedup(tmp_path):
    # acme takes owner@shared.com from its homepage first; beta's best email is
    # then that same (now duplicate) address, so beta must fall back to its own
    # /contact address — and point at /contact, not at the homepage.
    results = _yp_html([("Acme", "https://acme.com"), ("Beta", "https://beta.com")])
    session = RouteSession([
        ("yellowpages.com/search", StubResp(results)),
        ("beta.com/contact", StubResp("or info@beta.com")),
        ("acme.com", StubResp("mail owner@shared.com")),
        ("beta.com", StubResp('<a href="/contact">Contact</a> owner@shared.com')),
    ])
    leads = tmp_path / "leads.csv"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=tmp_path / "progress.json",
        xlsx_path=tmp_path / "leads.xlsx",
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,  # deterministic write order: acme before beta
    )

    by_domain = {r["domain"]: r for r in read_csv_rows(leads)}
    assert by_domain["acme.com"]["best_email"] == "owner@shared.com"
    assert by_domain["acme.com"]["best_email_page"] == "https://acme.com/"
    assert by_domain["beta.com"]["best_email"] == "info@beta.com"
    assert by_domain["beta.com"]["best_email_page"] == "https://beta.com/contact"


def test_save_progress_survives_a_locked_file(tmp_path, monkeypatch):
    # Windows denies os.replace while antivirus/an indexer holds the target
    # open. That must never kill a run — fall back to a plain write.
    import collect_and_scrape as cas

    runner = cas.Runner(
        tmp_path / "leads.csv", tmp_path / "progress.json", tmp_path / "leads.xlsx",
        {"completed_searches": {"osm|cafe|Austin|TX"}, "scraped_domains": {"acme.com"},
         "seen_emails": set()},
    )
    monkeypatch.setattr(cas.time, "sleep", lambda *_: None)  # don't idle in tests
    monkeypatch.setattr(
        cas.os, "replace",
        lambda *a, **k: (_ for _ in ()).throw(PermissionError(5, "Access is denied")),
    )

    runner._save_progress(force=True)  # must not raise

    saved = json.loads((tmp_path / "progress.json").read_text(encoding="utf-8"))
    assert saved["scraped_domains"] == ["acme.com"]
    assert saved["completed_searches"] == ["osm|cafe|Austin|TX"]


def test_save_progress_is_throttled_but_forced_saves_always_land(tmp_path):
    # progress.json grows without bound (every scraped domain), so rewriting it
    # per row cost O(n) per business. It's now on a wall-clock timer. The data
    # that is NOT recoverable from the leads CSV — completed searches — still
    # forces an immediate save, as does finalize.
    import collect_and_scrape as cas

    progress = tmp_path / "progress.json"
    runner = cas.Runner(
        tmp_path / "leads.csv", progress, tmp_path / "leads.xlsx",
        {"completed_searches": set(), "scraped_domains": {"acme.com"}, "seen_emails": set()},
    )

    runner._save_progress()             # throttled: clock was just started
    assert not progress.exists()

    runner.mark_search_done("osm|cafe|Austin|TX")   # forced -> lands immediately
    saved = json.loads(progress.read_text(encoding="utf-8"))
    assert saved["completed_searches"] == ["osm|cafe|Austin|TX"]

    # Once the interval has elapsed, an ordinary save writes again.
    runner.scraped_domains.add("beta.com")
    runner._last_progress_save -= cas.PROGRESS_SAVE_SECONDS + 1
    runner._save_progress()
    saved = json.loads(progress.read_text(encoding="utf-8"))
    assert saved["scraped_domains"] == ["acme.com", "beta.com"]


def test_single_run_lock_blocks_a_second_run(tmp_path):
    # Two concurrent runs each keep their own de-dup state and write duplicate
    # rows; the lock makes the second one refuse instead.
    path = tmp_path / ".run.lock"
    first, second = SingleRunLock(path), SingleRunLock(path)
    assert first.acquire() is True
    assert second.acquire() is False   # blocked while the first holds it
    first.release()
    assert second.acquire() is True    # free again once released
    second.release()


def test_to_excel_export_standalone(tmp_path):
    leads = tmp_path / "leads.csv"
    leads.write_text(
        "business_name,domain,best_email,all_emails,email_count,source_pages,city,niche,scraped_at\n"
        "Acme,acme.com,a@acme.com,a@acme.com,1,/,Austin,marketing agency,2026-07-14T00:00:00\n",
        encoding="utf-8",
    )
    xlsx = tmp_path / "leads.xlsx"
    n = export_xlsx(leads, xlsx)
    assert n == 1 and xlsx.exists()


def test_export_xlsx_is_atomic_and_valid(tmp_path):
    # The output must always be a valid, reopenable workbook (a real zip), and
    # no leftover .tmp is left behind — guards against the corrupt-2KB xlsx.
    from openpyxl import load_workbook

    leads = tmp_path / "leads.csv"
    leads.write_text(
        "business_name,domain,best_email,all_emails,email_count,source_pages,city,niche,scraped_at\n"
        "Acme,acme.com,a@acme.com,a@acme.com,1,/,Austin,cafe,2026-07-14T00:00:00\n",
        encoding="utf-8",
    )
    xlsx = tmp_path / "leads.xlsx"

    # A stale tmp from a previous interrupted run must not break the next save.
    (tmp_path / "leads.xlsx.tmp").write_bytes(b"garbage, not a zip")

    export_xlsx(leads, xlsx)
    export_xlsx(leads, xlsx)  # overwrite path exercised too

    wb = load_workbook(xlsx)  # must not raise BadZipFile
    assert wb.sheetnames == ["All", "High Quality (A-B)", "Medium (C)", "Low (D)"]
    assert not (tmp_path / "leads.xlsx.tmp").exists()  # tmp swapped in, not left


def test_export_xlsx_survives_illegal_control_characters(tmp_path):
    # A value scraped with an embedded control char (here \x0c between a phone
    # and an email) makes openpyxl reject the whole workbook — which silently
    # froze leads.xlsx for the rest of a run. Export must strip it and still
    # write every row.
    from openpyxl import load_workbook

    leads = tmp_path / "leads.csv"
    leads.write_text(
        "business_name,domain,best_email,best_email_page,all_emails,email_count,"
        "source_pages,city,niche,what_they_sell,scraped_at\n"
        'Good Co,good.com,a@good.com,https://good.com/,a@good.com,1,/,Austin,cafe,fine,2026-07-14T00:00:00\n'
        'Bad Co,bad.com,,,,"0",,Austin,cafe,'
        '"call 215-790-2533\x0cinfo@bad.com",2026-07-14T00:00:01\n',
        encoding="utf-8",
    )
    xlsx = tmp_path / "leads.xlsx"
    n = export_xlsx(leads, xlsx)          # must not raise
    assert n == 2
    ws = load_workbook(xlsx, read_only=True).active
    assert ws.max_row == 3                # header + both rows
    # the control char is gone; the surrounding text is preserved
    values = [c.value for row in ws.iter_rows() for c in row if c.value]
    assert any("215-790-2533info@bad.com" in str(v) for v in values)
    assert not any("\x0c" in str(v) for v in values)


# --------------------------------------------------------------------------- #
# 4. Autosave — finished work survives a Ctrl+C mid-run
# --------------------------------------------------------------------------- #
def test_autosave_persists_finished_row_on_interrupt(tmp_path):
    results = _yp_html([("Acme Agency", "https://acme.com"), ("Beta Design", "https://beta.com")])
    session = RouteSession(
        [
            ("yellowpages.com/search", StubResp(results)),
            ("acme.com", StubResp("reach us: hello@acme.com")),
        ],
        raise_on=("beta.com",),  # scraping the 2nd business "crashes"
    )
    leads = tmp_path / "leads.csv"
    xlsx = tmp_path / "leads.xlsx"
    progress = tmp_path / "progress.json"

    run(
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session, mx_cache=FakeMX(),
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
        workers=1,  # single worker keeps the interrupt point deterministic
    )

    rows = read_csv_rows(leads)
    domains = [r["domain"] for r in rows]
    assert "acme.com" in domains        # flushed to disk before the interrupt
    assert "beta.com" not in domains    # interrupted before it finished
    assert rows[0]["best_email"] == "hello@acme.com"
    assert xlsx.exists()                # finalize still ran
    # progress.json recorded the finished domain
    saved = json.loads(progress.read_text(encoding="utf-8"))
    assert "acme.com" in saved["scraped_domains"]
