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
from html import unescape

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

# Quantifiers are length-bounded to real email limits (local part <=64, domain
# <=255, TLD 2-24) ON PURPOSE. The unbounded `+` form is O(n^2) on a long run of
# email-ish characters, so one pathological page (a huge inline <script>/JSON/
# base64 blob) made `findall` grind for minutes while holding the GIL — the whole
# scraper hung on a single site. The bounds cap per-position work, making it
# linear, and no real address exceeds them, so nothing valid is lost.
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}\.[A-Za-z]{2,24}")
MAILTO_RE = re.compile(r"mailto:([^\"'?>\s]+)", re.IGNORECASE)
# Cloudflare "email protection" attribute: XOR-encoded hex, first byte is the key.
CFEMAIL_RE = re.compile(r"data-cfemail=[\"']([0-9a-fA-F]{4,})[\"']")
# Bracketed human obfuscation: "name [at] acme [dot] com". Only bracketed forms —
# the bare words "at"/"dot" in prose are far too false-positive-prone.
#
# Anchored on the rare "[at]" marker and expanded outwards in bounded windows,
# rather than as one pattern starting with `([A-Za-z0-9._%+\-]+)`: a leading
# unbounded run like that backtracks quadratically across the long character
# runs inside base64 data: URIs. `re` holds the GIL, so one such page froze
# every worker in the pool at once.
_AT_MARKER_RE = re.compile(r"[\[\(]\s*at\s*[\]\)]", re.IGNORECASE)
_LOCAL_WINDOW = 80   # chars before "[at]" to look back for the local part
_DOMAIN_WINDOW = 200  # chars after it to look forward for the domain
_LOCAL_TAIL_RE = re.compile(r"([A-Za-z0-9._%+\-]{1,64})\s*$")
_DOMAIN_HEAD_RE = re.compile(
    r"\s*((?:[A-Za-z0-9\-]{1,63}\s*[\[\(]\s*dot\s*[\]\)]\s*){1,8}[A-Za-z]{2,24})",
    re.IGNORECASE,
)
_DOT_RE = re.compile(r"\s*[\[\(]\s*dot\s*[\]\)]\s*", re.IGNORECASE)
# data: URIs carry 100KB+ base64 blobs. They never hold a contact address, and
# their long character runs are exactly what makes the email patterns backtrack
# — drop them before any matching runs.
_DATA_URI_RE = re.compile(
    r"data:[a-z0-9.+\-]+/[a-z0-9.+\-]+;base64,[A-Za-z0-9+/=]*", re.IGNORECASE
)
# JS/JSON \uXXXX escapes: ">press@x.com" otherwise matches with the
# "u003e" (">") glued on, writing a mangled duplicate of a real address.
_JS_UNICODE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
# Emails inside these are licenses/credits (web-font copyright headers name
# their designers' addresses), not the business's contact.
_STYLE_BLOCK_RE = re.compile(r"<style\b.*?</style>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)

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


def _decode_cfemail(encoded: str) -> str:
    """Decode a Cloudflare data-cfemail value (XOR with the leading key byte)."""
    try:
        data = bytes.fromhex(encoded)
    except ValueError:
        return ""
    if len(data) < 2:
        return ""
    key = data[0]
    return bytes(b ^ key for b in data[1:]).decode("utf-8", errors="ignore")


def _deobfuscated_emails(text: str) -> set[str]:
    """'name [at] acme [dot] com' -> 'name@acme.com'.

    Linear in page size: scanning for the "[at]" marker is a plain scan, and
    each hit does a fixed, bounded amount of work around it.
    """
    out = set()
    for m in _AT_MARKER_RE.finditer(text):
        left = _LOCAL_TAIL_RE.search(text, max(0, m.start() - _LOCAL_WINDOW), m.start())
        if not left:
            continue
        right = _DOMAIN_HEAD_RE.match(
            text, m.end(), min(len(text), m.end() + _DOMAIN_WINDOW)
        )
        if right:
            out.add(f"{left.group(1)}@{_DOT_RE.sub('.', right.group(1))}")
    return out


# A contact/about page bigger than this is an inline-blob outlier, not real
# content — scanning all of it (and the copy each cleanup .sub() allocates) just
# burns CPU and RAM. Contact details always sit far inside this budget.
_MAX_SCAN_CHARS = 2_000_000


def extract_emails(html: str) -> set[str]:
    if len(html) > _MAX_SCAN_CHARS:
        html = html[:_MAX_SCAN_CHARS]
    text = unescape(html)  # &#64;-style entity obfuscation -> literal @
    text = _JS_UNICODE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = _STYLE_BLOCK_RE.sub(" ", text)
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _CSS_COMMENT_RE.sub(" ", text)
    text = _DATA_URI_RE.sub(" ", text)
    found = set()
    for m in MAILTO_RE.findall(text):
        found.add(m.split("?")[0].strip())
    found.update(EMAIL_RE.findall(text))
    found.update(_deobfuscated_emails(text))
    for encoded in CFEMAIL_RE.findall(html):
        found.add(_decode_cfemail(encoded))
    cleaned = set()
    for e in found:
        e = e.strip().strip(".").lower()
        # fullmatch so a half-decoded or malformed candidate can never reach
        # the CSV — every address we keep is a syntactically real email.
        if e and EMAIL_RE.fullmatch(e) and not is_junk(e):
            cleaned.add(e)
    return cleaned


# what_they_sell: taken verbatim from the site's own words (meta description /
# og:description / <title>) — extracted, never generated, so it can't be made up.
_META_DESC_RES = [
    re.compile(
        r"<meta[^>]+name=[\"']description[\"'][^>]*content=[\"']([^\"']+)[\"']",
        re.IGNORECASE,
    ),
    re.compile(
        r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]*name=[\"']description[\"']",
        re.IGNORECASE,
    ),
    re.compile(
        r"<meta[^>]+property=[\"']og:description[\"'][^>]*content=[\"']([^\"']+)[\"']",
        re.IGNORECASE,
    ),
    re.compile(
        r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]*property=[\"']og:description[\"']",
        re.IGNORECASE,
    ),
]
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def extract_description(html: str, max_len: int = 200) -> str:
    """The site's own one-liner about itself: meta description, else <title>."""
    text = ""
    for rx in _META_DESC_RES:
        m = rx.search(html)
        if m and m.group(1).strip():
            text = m.group(1)
            break
    if not text:
        m = _TITLE_RE.search(html)
        text = m.group(1) if m else ""
    text = re.sub(r"\s+", " ", unescape(text)).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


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
