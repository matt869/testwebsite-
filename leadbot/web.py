"""Shared polite-HTTP helpers used by every scraping stage.

Kept in one place so `scrape.py`, `collect_free.py`, and `collect_and_scrape.py`
all fetch the same way: a real browser User-Agent, an 8s timeout, and a
robots.txt check. Pair these with `common.make_session()` for retry/backoff.
"""
from __future__ import annotations

from urllib.robotparser import RobotFileParser

import requests

# One-second courtesy pause between requests to the same host.
REQUEST_DELAY = 1.0
TIMEOUT = 8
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
    """GET ``url`` and return HTML text, or None on error / non-HTML / non-200."""
    try:
        resp = session.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
    except requests.RequestException:
        return None
    ctype = resp.headers.get("Content-Type", "")
    if resp.status_code == 200 and "html" in ctype.lower():
        return resp.text
    return None
