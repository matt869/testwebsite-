"""Tests for the all-in-one free pipeline: multi-email capture, resume, autosave.

No network: a routing stub session serves canned HTML per URL.
"""
import json

from openpyxl import load_workbook

from collect_and_scrape import FIELDS, SingleRunLock, export_xlsx, run, scrape_business
from common import read_csv_rows
from directories import DIRECTORIES


# --------------------------------------------------------------------------- #
# Stub HTTP session
# --------------------------------------------------------------------------- #
class StubResp:
    def __init__(self, text="", status=200, ctype="text/html"):
        self.text = text
        self.status_code = status
        self.headers = {"Content-Type": ctype}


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
    assert summary == {"best_email": "", "all_emails": "", "email_count": 0, "source_pages": ""}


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
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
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
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
        leads_csv=leads, progress_json=progress, xlsx_path=xlsx,
        paths=["", "/contact"], max_pages=1, resume=False, respect_robots=False, delay=0,
    )

    assert xlsx.exists()
    ws = load_workbook(xlsx).active
    assert [c.value for c in ws[1]] == FIELDS      # header row
    assert ws["A1"].font.bold                       # bold header
    assert ws.freeze_panes == "A2"                  # frozen header
    assert ws.column_dimensions["D"].width >= 60    # all_emails column is wide
    assert ws["B2"].value == "acme.com"             # one data row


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
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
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
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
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

    runner._save_progress()  # must not raise

    saved = json.loads((tmp_path / "progress.json").read_text(encoding="utf-8"))
    assert saved["scraped_domains"] == ["acme.com"]
    assert saved["completed_searches"] == ["osm|cafe|Austin|TX"]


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
        searches=ONE_SEARCH, directory=YELLOWPAGES, session=session,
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
