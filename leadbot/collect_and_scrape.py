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

Output columns in data/leads.csv:
  business_name, domain, best_email, all_emails, email_count, source_pages,
  city, niche, scraped_at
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
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from common import (
    DATA_DIR,
    LEADS_CSV,
    ROOT,
    ensure_data_dir,
    make_session,
    read_csv_rows,
    setup_logging,
)
from directories import get_directory
# Reuse — do not duplicate: pagination/input helpers from collect_free, the
# email logic from scrape, the polite-HTTP helpers from web.
from collect_free import collect_pages, load_searches, search_key
from scrape import extract_emails, pick_best_email, score_email
from web import REQUEST_DELAY, USER_AGENT, fetch, robots_allows

log = setup_logging("collect_and_scrape")

SEARCHES_FILE = ROOT / "searches.txt"
PROGRESS_JSON = DATA_DIR / "progress.json"
LEADS_XLSX = DATA_DIR / "leads.xlsx"
LOCK_FILE = DATA_DIR / ".run.lock"
BUSINESS_PATHS = ["", "/contact", "/contact-us", "/about", "/about-us", "/team"]
FIELDS = [
    "business_name", "domain", "best_email", "all_emails", "email_count",
    "source_pages", "city", "niche", "scraped_at",
]


# --------------------------------------------------------------------------- #
# Email scraping for a single business
# --------------------------------------------------------------------------- #
def _rank_key(email: str, domain: str) -> tuple[bool, tuple[int, int]]:
    """Same ranking pick_best_email uses, so all_emails[0] == best_email."""
    on_domain = email.endswith("@" + domain) or email.endswith("." + domain)
    return (on_domain, score_email(email))


def summarize_emails(email_sources: dict[str, set[str]], domain: str) -> dict:
    """Turn {email: {pages}} into the row's email columns."""
    emails = list(email_sources)
    if not emails:
        return {"best_email": "", "all_emails": "", "email_count": 0, "source_pages": ""}
    reps = {email: sorted(pages)[0] for email, pages in email_sources.items()}
    best_email, _ = pick_best_email(reps, domain)
    ordered = sorted(emails, key=lambda e: _rank_key(e, domain), reverse=True)
    pages = sorted(
        {p for ps in email_sources.values() for p in ps}, key=lambda p: (p != "/", p)
    )
    return {
        "best_email": best_email,
        "all_emails": ";".join(ordered),
        "email_count": len(emails),
        "source_pages": ";".join(pages),
    }


def scrape_business(
    session,
    domain: str,
    paths: list[str] = BUSINESS_PATHS,
    respect_robots: bool = True,
    delay: float = REQUEST_DELAY,
) -> dict:
    """Fetch a business's pages and return ALL emails found (junk-filtered)."""
    rp = robots_allows(domain, session) if respect_robots else None
    email_sources: dict[str, set[str]] = {}
    for index, path in enumerate(paths):
        url = f"https://{domain}{path}"
        if rp is not None and not rp.can_fetch(USER_AGENT, url):
            continue
        html = fetch(session, url)
        time.sleep(delay)
        if not html:
            if index == 0:
                # Homepage unreachable -> the site is dead/blocking us. Don't
                # burn another five timeouts on subpages that can't exist.
                break
            continue
        page = path or "/"
        emails_here = extract_emails(html)
        if emails_here:
            log.info("      +%d email(s) on %s%s", len(emails_here), domain, page)
        for email in emails_here:
            email_sources.setdefault(email, set()).add(page)
    return summarize_emails(email_sources, domain)


def _scrape_one(session, name, domain, city, niche, paths, respect_robots, delay) -> dict:
    """Scrape one business (runs in a worker thread) and return its leads row.

    Ordinary errors are swallowed so a single broken site never breaks the pool;
    the row is still returned with empty email fields for manual review.
    """
    log.info("    -> scraping %s ...", domain)  # so a slow/stuck site is visible
    try:
        summary = scrape_business(session, domain, paths, respect_robots, delay)
    except Exception as exc:  # noqa: BLE001 - keep the pool alive
        log.error("  error scraping %s: %s", domain, exc)
        summary = {"best_email": "", "all_emails": "", "email_count": 0, "source_pages": ""}
    return {
        "business_name": name,
        "domain": domain,
        "best_email": summary["best_email"],
        "all_emails": summary["all_emails"],
        "email_count": summary["email_count"],
        "source_pages": summary["source_pages"],
        "city": city,
        "niche": niche,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------------- #
# Excel export
# --------------------------------------------------------------------------- #
def export_xlsx(csv_path: Path, xlsx_path: Path) -> int:
    """Write leads.csv to a formatted .xlsx (bold+frozen header, auto widths)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    rows = read_csv_rows(csv_path)
    wb = Workbook()
    ws = wb.active
    ws.title = "leads"
    ws.append(FIELDS)
    for r in rows:
        ws.append([r.get(h, "") for h in FIELDS])

    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"

    for idx, header in enumerate(FIELDS, 1):
        longest = max([len(header)] + [len(str(r.get(header, ""))) for r in rows], default=len(header))
        width = min(longest + 2, 50)
        if header == "all_emails":
            width = max(width, 60)  # keep the wide, semicolon-joined column readable
        ws.column_dimensions[get_column_letter(idx)].width = width

    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(xlsx_path)
    return len(rows)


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

    def __init__(self, leads_csv: Path, progress_json: Path, xlsx_path: Path, state: dict):
        self.leads_csv = leads_csv
        self.progress_json = progress_json
        self.xlsx_path = xlsx_path
        self.completed_searches: set[str] = state["completed_searches"]
        self.scraped_domains: set[str] = state["scraped_domains"]
        self.seen_emails: set[str] = state.get("seen_emails", set())
        self._fh = None
        self._writer: csv.DictWriter | None = None
        self.businesses = 0
        self.emails_found = 0
        self._finalized = False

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
        emails = [e for e in (row.get("all_emails") or "").split(";") if e]
        kept = [e for e in emails if e not in self.seen_emails]  # all_emails is ranked best-first
        self.seen_emails.update(kept)
        row["all_emails"] = ";".join(kept)
        row["best_email"] = kept[0] if kept else ""
        row["email_count"] = len(kept)

        self._writer.writerow(row)
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self.businesses += 1
        self.emails_found += len(kept)
        self.scraped_domains.add(row["domain"].lower())
        self._save_progress()

    def mark_search_done(self, key: str) -> None:
        self.completed_searches.add(key)
        self._save_progress()

    def _save_progress(self) -> None:
        """Save progress atomically, but never at the cost of the run.

        On Windows os.replace raises PermissionError if anything else holds the
        target open for even a moment (antivirus, the search indexer, an editor).
        Retry, then fall back to a plain write; progress.json is rewritten after
        every business, so a torn file self-heals on the next save. Every lead is
        already fsync'd to leads.csv regardless.
        """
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
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except (OSError, ValueError):
                pass
            self._fh.close()
        self._save_progress()
        try:
            export_xlsx(self.leads_csv, self.xlsx_path)
        except Exception as exc:  # never let the xlsx step mask a finished run
            log.error("could not write %s: %s", self.xlsx_path, exc)
        log.info(
            "finalize: this run %d businesses / %d emails  |  TOTAL %d businesses / %d unique emails",
            self.businesses, self.emails_found,
            len(self.scraped_domains), len(self.seen_emails),
        )
        log.info("  leads:    %s", self.leads_csv)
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
    with path.open("r", encoding="utf-8", newline="") as fh:
        return next(csv.reader(fh), None)


def run(
    *,
    searches: list[tuple[str, str, str]],
    directory,
    session,
    scrape_session=None,
    leads_csv: Path,
    progress_json: Path,
    xlsx_path: Path,
    paths: list[str] = BUSINESS_PATHS,
    max_pages: int = 3,
    limit: int | None = None,
    resume: bool = True,
    respect_robots: bool = True,
    delay: float = REQUEST_DELAY,
    workers: int = 8,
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
        raise SystemExit(
            f"{leads_csv} has a different schema {header}; it looks like it came "
            "from scrape.py. Move it aside or run with --restart."
        )

    if resume:
        state = load_resume_state(progress_json, leads_csv)
    else:
        state = {"completed_searches": set(), "scraped_domains": set()}

    runner = Runner(leads_csv, progress_json, xlsx_path, state)
    if register_handlers:
        _install_finalize_handlers(runner)
    runner.open()

    remaining = [s for s in searches if search_key(directory.name, *s) not in runner.completed_searches]
    if resume:
        log.info(
            "Resuming: %d domains already done, %d searches remaining.",
            len(runner.scraped_domains), len(remaining),
        )
    else:
        log.info("Starting clean: %d searches.", len(searches))

    processed = 0
    try:
        for niche, city, state_code in searches:
            if limit is not None and processed >= limit:
                log.info("hit --limit %d; stopping (progress saved).", limit)
                return runner  # finally -> finalize()
            key = search_key(directory.name, niche, city, state_code)
            if resume and key in runner.completed_searches:
                continue

            log.info("search: %s in %s, %s", niche, city, state_code)
            try:
                pairs = collect_pages(
                    session, directory, niche, city, state_code, max_pages, respect_robots, delay
                )
            except Exception as exc:  # a bad results page must not kill the run
                log.error("  error fetching results for %s | %s | %s: %s", niche, city, state_code, exc)
                pairs = []
            if not pairs:
                log.warning(
                    "  no cards from %s for '%s | %s | %s' (layout changed or blocked?)",
                    directory.name, niche, city, state_code,
                )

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
                    pool.submit(_scrape_one, scrape_session, name, domain, city, niche,
                                paths, respect_robots, delay)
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
    parser.add_argument("--workers", type=int, default=8,
                        help="how many businesses to scrape in parallel (default 8)")
    parser.add_argument("--limit", type=int, default=None, help="stop after N new businesses (quick test runs)")
    parser.add_argument("--restart", action="store_true", help="ignore saved progress and start clean")
    parser.add_argument("--resume", action="store_true", help="(default) resume from progress.json")
    parser.add_argument("--to-excel", action="store_true", help="export leads.csv -> leads.xlsx and exit")
    parser.add_argument("--no-robots", action="store_true", help="do not consult robots.txt (use responsibly)")
    parser.add_argument("--searches", type=Path, default=SEARCHES_FILE, help="path to searches file")
    args = parser.parse_args()

    ensure_data_dir()

    if args.to_excel:
        if not LEADS_CSV.exists():
            log.error("no %s to export; run a scrape first.", LEADS_CSV)
            raise SystemExit(1)
        n = export_xlsx(LEADS_CSV, LEADS_XLSX)
        log.info("wrote %d rows to %s", n, LEADS_XLSX)
        return

    if not args.source:
        log.error("--source is required (or use --to-excel).")
        raise SystemExit(1)
    directory = get_directory(args.source)

    if args.restart:
        _backup_existing([LEADS_CSV, PROGRESS_JSON, LEADS_XLSX])

    searches = load_searches(args.searches)
    if not searches:
        log.error("no searches found in %s", args.searches)
        raise SystemExit(1)

    session = make_session()  # directory/Overpass: patient, retries 429/504
    # Business sites: fail fast. If a site errors or rate-limits us, skip it —
    # there are thousands more, and retrying just pins a worker.
    scrape_session = make_session(retries=0, connect=0, read=0)
    lock = SingleRunLock(LOCK_FILE)
    if not lock.acquire():
        log.error(
            "another collect_and_scrape run is already writing %s (lock: %s). "
            "Stop that run first, or wait for it to finish — two runs at once "
            "would write duplicate rows.", LEADS_CSV, LOCK_FILE,
        )
        raise SystemExit(1)
    try:
        run(
            searches=searches,
            directory=directory,
            session=session,
            scrape_session=scrape_session,
            leads_csv=LEADS_CSV,
            progress_json=PROGRESS_JSON,
            xlsx_path=LEADS_XLSX,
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
