"""Stage 2: politely scrape each domain for contact emails -> data/leads.csv.

For every domain in domains.csv it fetches the homepage plus a few common
contact pages, extracts emails (text + mailto: links), filters junk, and keeps
the single best email per domain (personal name@domain preferred over info@).

Polite by default: honors robots.txt, 1s delay between requests, a real
browser User-Agent, and an 8s timeout. Resumable: domains already present in
leads.csv (or recorded as email-less) are skipped on re-run.

Usage:
    python scrape.py
"""
from __future__ import annotations

import csv
import re
import time

import requests

from common import (
    DOMAINS_CSV,
    LEADS_CSV,
    ROOT,
    ensure_data_dir,
    make_session,
    read_csv_rows,
    setup_logging,
)
from web import REQUEST_DELAY, USER_AGENT, fetch, robots_allows

log = setup_logging("scrape")

STATE_FILE = ROOT / "data" / ".scrape_done.txt"
PATHS = ["", "/contact", "/contact-us", "/about", "/team"]

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
MAILTO_RE = re.compile(r"mailto:([^\"'?>\s]+)", re.IGNORECASE)

# Emails whose local part or domain marks them as noise, not a real contact.
JUNK_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "domain.com", "email.com",
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "wix.com",
    "godaddy.com", "squarespace.com", "sentry.wixpress.com", "schema.org",
    "w3.org", "googleapis.com", "cloudflare.com", "gravatar.com",
    "yourdomain.com", "yoursite.com", "test.com", "placeholder.com",
    # Store/site-builder template placeholders that ship in demo content.
    "mystore.com", "yourstore.com", "yourcompany.com", "companyname.com",
    "yourbusiness.com", "brandname.com", "domain.tld", "sentry-cdn.com",
}
IMAGE_EXT_RE = re.compile(r"\.(png|jpe?g|gif|svg|webp|bmp|ico|tiff?)$", re.IGNORECASE)
# Generic mailbox local-parts, ranked. Lower index = more preferred fallback.
GENERIC_LOCALPARTS = [
    "info", "contact", "hello", "hi", "sales", "team", "office",
    "admin", "support", "help", "enquiries", "inquiries", "mail",
    "marketing", "press", "media", "careers", "jobs", "hr", "billing",
    "no-reply", "noreply", "donotreply", "webmaster", "postmaster",
]


def is_junk(email: str) -> bool:
    email = email.lower()
    if IMAGE_EXT_RE.search(email):
        return True
    local, _, domain = email.partition("@")
    if not local or not domain:
        return True
    if domain in JUNK_EMAIL_DOMAINS:
        return True
    if domain.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
        return True
    if len(local) > 64 or any(c in email for c in "<>()[]{}\\ "):
        return True
    return False


def score_email(email: str) -> tuple[int, int]:
    """Higher is better. Personal (name@) beats generic (info@)."""
    local = email.lower().split("@", 1)[0]
    if local in GENERIC_LOCALPARTS:
        # Generic: rank so 'info'/'contact' beat 'noreply'.
        return (0, len(GENERIC_LOCALPARTS) - GENERIC_LOCALPARTS.index(local))
    return (1, 0)  # personal


def pick_best_email(candidates: dict[str, str], domain: str) -> tuple[str, str]:
    """Pick the best (email, source_page) from candidates for a domain.

    Ranking, highest first: on-domain address, then personal (name@) over
    generic (info@), then generic preference order. ``candidates`` must be
    non-empty.
    """
    def sort_key(item: tuple[str, str]) -> tuple[bool, int, int]:
        email, _ = item
        on_domain = email.endswith("@" + domain) or email.endswith("." + domain)
        pref, sub = score_email(email)
        return (on_domain, pref, sub)

    return max(candidates.items(), key=sort_key)


def extract_emails(html: str) -> set[str]:
    found = set()
    for m in MAILTO_RE.findall(html):
        found.add(m.split("?")[0].strip())
    found.update(EMAIL_RE.findall(html))
    cleaned = set()
    for e in found:
        e = e.strip().strip(".").lower()
        if e and not is_junk(e):
            cleaned.add(e)
    return cleaned


def load_done() -> set[str]:
    if STATE_FILE.exists():
        return {l.strip() for l in STATE_FILE.read_text(encoding="utf-8").splitlines() if l.strip()}
    return set()


def mark_done(domain: str) -> None:
    with STATE_FILE.open("a", encoding="utf-8") as fh:
        fh.write(domain + "\n")


def scrape_domain(session: requests.Session, domain: str) -> tuple[str, str] | None:
    """Return (best_email, source_page) or None if nothing usable."""
    rp = robots_allows(domain, session)
    candidates: dict[str, str] = {}  # email -> source page
    for path in PATHS:
        url = f"https://{domain}{path}"
        if rp is not None and not rp.can_fetch(USER_AGENT, url):
            log.info("  robots disallow: %s", url)
            continue
        html = fetch(session, url)
        time.sleep(REQUEST_DELAY)
        if not html:
            continue
        for email in extract_emails(html):
            # Prefer emails on the domain itself; keep first-seen source.
            candidates.setdefault(email, path or "/")
    if not candidates:
        return None
    return pick_best_email(candidates, domain)


def main() -> None:
    ensure_data_dir()
    rows = read_csv_rows(DOMAINS_CSV)
    if not rows:
        log.error("no domains found in %s. Run collect.py first.", DOMAINS_CSV)
        raise SystemExit(1)

    name_by_domain = {r["domain"]: r.get("business_name", "") for r in rows if r.get("domain")}
    domains = list(dict.fromkeys(r["domain"] for r in rows if r.get("domain")))
    done = load_done()
    session = make_session()

    new_file = not LEADS_CSV.exists()
    processed = 0
    hits = 0
    with LEADS_CSV.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["domain", "email", "business_name", "source_page"]
        )
        if new_file:
            writer.writeheader()

        for i, domain in enumerate(domains, 1):
            if domain in done:
                continue
            log.info("[%d/%d] %s", i, len(domains), domain)
            try:
                result = scrape_domain(session, domain)
            except Exception as exc:
                log.error("  error scraping %s: %s", domain, exc)
                result = None
            processed += 1
            if result:
                email, source = result
                writer.writerow({
                    "domain": domain,
                    "email": email,
                    "business_name": name_by_domain.get(domain, ""),
                    "source_page": source,
                })
                fh.flush()
                hits += 1
                log.info("  found: %s (%s)", email, source)
            else:
                log.info("  no email")
            mark_done(domain)

    log.info("done. processed %d new domains this run, %d emails found.", processed, hits)


if __name__ == "__main__":
    main()
