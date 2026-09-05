"""Shared polite-HTTP helpers used by every scraping stage.

Kept in one place so `scrape.py`, `collect_free.py`, and `collect_and_scrape.py`
all fetch the same way: a real browser User-Agent, an 8s timeout, and a
robots.txt check. Pair these with `common.make_session()` for retry/backoff.
"""
from __future__ import annotations

import time
from urllib.robotparser import RobotFileParser

import requests

# One-second courtesy pause between requests to the same host.
REQUEST_DELAY = 1.0
TIMEOUT = 8
# Hard ceilings on one response body. `timeout=` only bounds the gap *between*
# bytes: a tarpit dripping a byte per second, or a multi-hundred-MB page, can
# otherwise pin a worker for hours and make the whole run look stuck. Contact
# emails live in the first bytes of a page; 2 MB is already generous.
MAX_HTML_BYTES = 2_000_000
FETCH_DEADLINE = 20.0  # seconds of wall clock per body, no matter how it drips
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT}


def robots_allows(domain: str, session: requests.Session | None = None) -> RobotFileParser:
    """Return a parsed robots.txt for ``domain`` (allow-all if unreachable).

    Fetches with requests so the TIMEOUT is honored. RobotFileParser.read() does
    its own urllib fetch with *no timeout*, which hangs forever on a blackholed
    host and stalls the whole worker — never use it here.
    """
    rp = RobotFileParser()
    url = f"https://{domain}/robots.txt"
    rp.set_url(url)
    getter = session.get if session is not None else requests.get
    try:
        resp = getter(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
    except requests.RequestException:
        rp.parse([])  # unreachable -> default to allowed (common for small sites)
        return rp
    if resp.status_code == 200 and resp.text:
        rp.parse(resp.text.splitlines())
    else:
        rp.parse([])  # no robots.txt -> allowed
    return rp


def fetch(session: requests.Session, url: str) -> str | None:
    """GET ``url`` and return HTML text, or None on error / non-HTML / non-200.

    Streams the body under MAX_HTML_BYTES / FETCH_DEADLINE caps so no single
    site — however slow or huge — can own a worker thread.
    """
    try:
        resp = session.get(
            url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, stream=True
        )
    except requests.RequestException:
        return None
    try:
        ctype = resp.headers.get("Content-Type", "")
        if resp.status_code != 200 or "html" not in ctype.lower():
            return None
        start = time.monotonic()
        total = 0
        chunks: list[bytes] = []
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_HTML_BYTES or time.monotonic() - start >= FETCH_DEADLINE:
                    break  # keep what we have — emails sit near the top anyway
        except requests.RequestException:
            return None  # died mid-body
        body = b"".join(chunks)
        # A site can declare a charset Python has no codec for ("utf8mb4" — a
        # MySQL name — is a real one we hit). That raises LookupError on the
        # NAME, which errors="replace" cannot help with, and it killed the whole
        # business's scrape. Fall back to utf-8 instead of losing the page.
        try:
            return body.decode(resp.encoding or "utf-8", errors="replace")
        except LookupError:
            return body.decode("utf-8", errors="replace")
    finally:
        resp.close()
