"""Shared helpers for the leadbot pipeline (logging, paths, domain parsing)."""
from __future__ import annotations

import csv
import inspect
import logging
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

try:  # urllib3 is a transitive dep of requests; import defensively.
    from urllib3.util.retry import Retry
except ImportError:  # pragma: no cover - very old requests bundling
    from requests.packages.urllib3.util.retry import Retry  # type: ignore

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DOMAINS_CSV = DATA_DIR / "domains.csv"
LEADS_CSV = DATA_DIR / "leads.csv"
OUTREACH_CSV = DATA_DIR / "outreach.csv"


def setup_logging(name: str) -> logging.Logger:
    # Line-buffer stdout so progress shows up in the VS Code terminal in real
    # time instead of arriving in a delayed burst, and force UTF-8: Windows
    # defaults stdout to cp1252, which raises UnicodeEncodeError on the umlauts,
    # accents and Greek in European business names and drops the log line.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except (AttributeError, ValueError):
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # urllib3 logs a WARNING for every retry; on a scraper hitting many dead or
    # misconfigured sites that floods the terminal and buries our progress.
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    return logging.getLogger(name)


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


# Transient statuses worth retrying: rate limiting + server-side hiccups.
RETRY_STATUSES = (429, 500, 502, 503, 504)
# Hard ceilings on how long a single retry may block. urllib3 otherwise sleeps
# for whatever `Retry-After` a remote site asks for — a scraped site once pinned
# a worker for minutes that way. Never let a third party set our sleep.
BACKOFF_MAX = 5.0
RETRY_AFTER_MAX = 10.0
_RETRY_PARAMS = set(inspect.signature(Retry.__init__).parameters)


def make_session(
    retries: int = 3, backoff: float = 0.5, connect: int = 1, read: int = 1
) -> requests.Session:
    """A requests.Session that transparently retries transient failures.

    Retries the statuses in ``RETRY_STATUSES`` with exponential backoff, honoring
    ``Retry-After``. ``raise_on_status=False`` so a still-failing status is
    returned to the caller rather than raised once retries are exhausted.

    ``connect``/``read`` are kept low (1) on purpose: while scraping, connection
    and read failures — dead DNS, self-signed certs, blackholed hosts — are
    almost always permanent, and retrying an 8s timeout three times burns half a
    minute per dead site. Transient *server* errors (5xx/429, e.g. an Overpass
    504) still get the full ``retries`` via the status budget.
    """
    kwargs = dict(
        total=retries,
        connect=connect,
        read=read,
        status=retries,
        backoff_factor=backoff,
        status_forcelist=RETRY_STATUSES,
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    # Cap retry sleeps where the installed urllib3 supports it.
    if "backoff_max" in _RETRY_PARAMS:
        kwargs["backoff_max"] = BACKOFF_MAX
    if "retry_after_max" in _RETRY_PARAMS:
        kwargs["retry_after_max"] = RETRY_AFTER_MAX
    try:
        retry = Retry(allowed_methods=frozenset({"GET", "POST"}), **kwargs)
    except TypeError:  # pragma: no cover - urllib3 < 1.26 spelling
        retry = Retry(method_whitelist=frozenset({"GET", "POST"}), **kwargs)

    session = requests.Session()
    # Roomy pools so concurrent workers scraping many different hosts don't
    # starve each other for connections (sized for the 32-worker default).
    adapter = HTTPAdapter(max_retries=retry, pool_connections=64, pool_maxsize=64)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def normalize_domain(url_or_host: str) -> str:
    """Return a bare, lowercased registrable host: 'https://www.Foo.com/x' -> 'foo.com'."""
    if not url_or_host:
        return ""
    value = url_or_host.strip()
    if "//" not in value:
        value = "//" + value
    host = urlparse(value).netloc or urlparse(value).path
    host = host.split("@")[-1].split(":")[0].strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def read_csv_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    # utf-8-sig: transparently strips the BOM Excel prepends when a user opens
    # and re-saves the CSV; a BOM'd header otherwise mangles the first column
    # name and silently breaks resume/de-dup.
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def load_queries(path: Path) -> list[str]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out
