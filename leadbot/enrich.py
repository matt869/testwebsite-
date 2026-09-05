"""Lead enrichment + quality grading — all from the business's OWN website.

No third-party paid APIs, no LinkedIn scraping, no SMTP mailbox probing. Every
field here is either extracted verbatim from HTML the site served us, or a
DNS MX-record check on a domain (does it accept mail at all — NOT whether a
specific mailbox exists).

Pure and side-effect-free except for ``MXCache``, which does cached DNS lookups.
Kept out of collect_and_scrape.py so it can be unit-tested without any network.
"""
from __future__ import annotations

import json
import re
import threading
from html import unescape

from scrape import EMAIL_RE, score_email

# dnspython is optional at import time: if it isn't installed we degrade every
# MX check to "unknown" rather than crashing the whole pipeline.
try:
    import dns.resolver
    _HAVE_DNS = True
except ImportError:  # pragma: no cover - exercised only without the dep
    _HAVE_DNS = False


# --------------------------------------------------------------------------- #
# Plain-text helpers
# --------------------------------------------------------------------------- #
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _text(html: str) -> str:
    """Strip tags/entities to a single-spaced text run for prose matching."""
    return _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", html))).strip()


# --------------------------------------------------------------------------- #
# Phone
# --------------------------------------------------------------------------- #
# tel: links are the reliable source. The loose regex is only a fallback and is
# deliberately bounded ({6,18}) so it stays linear — no catastrophic backtracking.
_TEL_RE = re.compile(r"tel:\s*(\+?[0-9()\-.\s]{6,20})", re.IGNORECASE)
_PHONE_RE = re.compile(r"\+?\(?\d[\d()\-.\s]{6,18}\d")
# ISO-ish date / datetime, e.g. "2018-02-06" or "2023.07.08 14:30" — a common
# false positive: 8-10 digits that satisfy a loose phone shape but aren't phones.
_DATEISH_RE = re.compile(r"\d{4}[-./]\d{1,2}[-./]\d{1,2}")


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _looks_like_phone(cand: str, min_digits: int) -> bool:
    """True if ``cand`` is plausibly a phone (not a date / version / coordinate)."""
    digits = _digits(cand)
    if not (min_digits <= len(digits) <= 15):
        return False
    if digits.startswith("000"):
        return False  # 00 is a real international prefix; 000 never is
    if _DATEISH_RE.search(cand):
        return False  # a date / datetime, not a phone
    groups = [g for g in re.split(r"[^\d]+", cand) if g]
    if cand.count(".") >= 2 and any(len(g) <= 2 for g in groups):
        return False  # looks like 1.2.3 version / lat.long, not a phone
    return True


def sanitize_phone(value: str) -> str:
    """Return ``value`` if it's a plausible phone, else "". No network.

    Used to re-validate a phone already stored in a row (regrade), applying the
    same rules the text fallback uses so junk that slipped through an older
    version of extract_phone can be scrubbed without re-scraping the site.
    """
    value = (value or "").strip()
    return _WS_RE.sub(" ", value) if value and _looks_like_phone(value, 7) else ""


def extract_phone(html: str) -> str:
    """Best-effort business phone from tel: links, else a phone-shaped run.

    Returns the number as written (trimmed), or "" if nothing plausible.
    """
    # tel: links are explicit and trustworthy — accept from 7 digits up, but
    # still through the same sanity check (no 000-prefix, no date shapes).
    for m in _TEL_RE.finditer(html):
        cand = m.group(1).strip()
        if _looks_like_phone(cand, 7):
            return _WS_RE.sub(" ", cand)
    # Text fallback is noisy (version strings like "1.15311.0", coordinates,
    # dates, prices), so it's stricter: a full 10-15 digit, non-date number.
    text = _text(html)
    for m in _PHONE_RE.finditer(text):
        cand = m.group(0).strip()
        if _looks_like_phone(cand, 10):
            return _WS_RE.sub(" ", cand)
    return ""


# --------------------------------------------------------------------------- #
# LinkedIn — only if literally present on their own site
# --------------------------------------------------------------------------- #
_LINKEDIN_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/[^\s\"'<>)]+", re.IGNORECASE
)
# "Share this page" widgets point at linkedin.com too — those are not the
# business's profile, just a share button around the current article's URL.
_LINKEDIN_SHARE_RE = re.compile(r"linkedin\.com/(?:sharing|shareArticle|share\b)", re.IGNORECASE)


def extract_linkedin(html: str) -> str:
    """Return the first non-share-widget linkedin.com URL on the page, or ""."""
    for m in _LINKEDIN_RE.finditer(html):
        url = m.group(0).rstrip("/.,);'\"")
        if _LINKEDIN_SHARE_RE.search(url):
            continue
        return url
    return ""


# --------------------------------------------------------------------------- #
# JSON-LD structured data (schema.org) — the site's own machine-readable facts
# --------------------------------------------------------------------------- #
_JSONLD_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_MAX_JSONLD_BYTES = 200_000  # a sane LocalBusiness blob is a few KB, not megabytes
_MAX_JSONLD_NODES = 500      # walk cap so a pathological blob can't pin a worker


def _jsonld_nodes(html: str) -> list[dict]:
    """Every dict inside every parseable ld+json block, flattened."""
    nodes: list[dict] = []
    for m in _JSONLD_RE.finditer(html):
        raw = m.group(1).strip()
        if not raw or len(raw) > _MAX_JSONLD_BYTES:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue  # malformed JSON-LD is common; just skip the block
        stack = [data]
        while stack and len(nodes) < _MAX_JSONLD_NODES:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                nodes.append(node)
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return nodes


def extract_structured(html: str) -> dict:
    """Phone + founder/owner name from schema.org JSON-LD, or blanks.

    This is the site's own structured declaration ("telephone": ...,
    "founder": {"name": ...}) — machine-readable facts, no heuristics, so it's
    both more accurate than regex-on-prose and hallucination-free by
    construction. Values are still validated (phone shape, person-name check).
    """
    phone = ""
    first = last = ""
    for node in _jsonld_nodes(html):
        if not phone:
            tel = node.get("telephone")
            if isinstance(tel, str) and _looks_like_phone(tel.strip(), 7):
                phone = _WS_RE.sub(" ", tel.strip())
        if not (first and last):
            founder = node.get("founder")
            candidates = founder if isinstance(founder, list) else [founder]
            for cand in candidates:
                name = ""
                if isinstance(cand, dict):
                    name = cand.get("name") or ""
                elif isinstance(cand, str):
                    name = cand
                parts = name.split()
                if 2 <= len(parts) <= 3 and _plausible_person(parts):
                    first, last = parts[0], parts[-1]
                    break
        if phone and first and last:
            break
    return {"phone": phone, "owner_first": first, "owner_last": last}


# --------------------------------------------------------------------------- #
# Owner name — role keyword adjacent to a Titlecase name
# --------------------------------------------------------------------------- #
_ROLE = (
    r"Co[\-\s]?Founder|Founder|Owner|CEO|Principal|President|Proprietor"
    r"|Managing\s+Director|Director|Partner"
)
# A name word: Titlecase (upper then lowercase), allowing O'Brien / Smith-Jones.
# The negative lookahead stops a role word (which is also Titlecase) from being
# swallowed as part of the name — "Jane Smith Founder" must split name/role, not
# read as a three-word name. Titlecase also keeps "OUR TEAM" from matching.
_NAME_WORD = rf"(?!(?:{_ROLE})\b)[A-Z][a-z]+(?:['’\-][A-Za-z]+)?"
_NAME = rf"{_NAME_WORD}(?:\s+{_NAME_WORD}){{1,2}}"
# A real punctuation connector is REQUIRED between name and role — not bare
# whitespace. Flattening HTML puts unrelated Titlecase words (business names,
# nav items, "Berlin Germany") next to role keywords; demanding a "," / ":" / "-"
# is what separates a genuine "Jane Smith, Founder" from that noise. Precision
# over recall here: a blank owner is honest, a wrong one is a hallucination.
_SEP = r"\s*[,:\-–—|]\s*"
# name-then-role: "Jane Smith, Founder"  /  "Jane Smith - Owner & CEO"
_NAME_ROLE_RE = re.compile(rf"({_NAME}){_SEP}(?:the\s+|our\s+)?(?:{_ROLE})\b")
# role-then-name: "Founder: Jane Smith"  /  "Owner - Jane Smith"
_ROLE_NAME_RE = re.compile(rf"(?:{_ROLE})\b{_SEP}(?:is\s+|our\s+)?({_NAME})")
# "... founded/owned/run by Jane Smith". Only the trigger word is
# case-insensitive (via a scoped (?i:...) group); the name itself must stay
# Titlecase, or IGNORECASE would let lowercase words like "in" match as names.
_BY_NAME_RE = re.compile(
    rf"(?i:founded|owned|run|led|managed|established|created|started)\s+by\s+({_NAME})"
)


# Titlecase words that are NOT personal names — nav items, legal/section
# headings, social/plugin names, common nouns. Flattening HTML puts these next
# to role keywords, which is how "Impressum", "Home" and "Borlabs" got picked as
# owner first-names. A name token matching any of these voids the whole name.
_NAME_STOPWORDS = {
    # English nav / sections
    "home", "login", "logout", "link", "links", "about", "contact", "team",
    "news", "blog", "shop", "store", "menu", "welcome", "privacy", "cookie",
    "cookies", "terms", "policy", "copyright", "rights", "reserved", "company",
    "gallery", "services", "service", "products", "product", "events", "event",
    "catering", "reservation", "reservations", "newsletter", "more", "read",
    "view", "book", "order", "buy", "search", "message", "business", "buffet",
    "jobs", "career", "careers", "press", "media", "partner", "partners",
    "hotel", "restaurant", "cafe", "bar", "kitchen", "menu",
    # German nav / legal / sections
    "impressum", "datenschutz", "kontakt", "unsere", "unser", "startseite",
    "speisekarte", "angebot", "angebote", "reservierung", "karriere",
    "willkommen", "öffnungszeiten", "standort", "anfahrt", "gutschein",
    "galerie", "presse", "aktuelles", "leistungen", "produkte",
    # social / plugins / brands that appear near role-ish text
    "facebook", "instagram", "twitter", "google", "borlabs", "wordpress",
    "tiktok", "youtube", "linkedin", "opentable", "table",
    # business / marketing / legal terms that flatten next to role words
    "franchise", "franchising", "leadership", "referenzen", "referenz",
    "pressemitteilungen", "pressemitteilung", "fotogalerie", "historie",
    "kooperation", "kooperations", "kooperationen", "beziehungen",
    "internationale", "international", "inhouse", "legal", "praxis", "erfolg",
    "regenbogenfonds", "managing", "management", "aktuelles", "downloads",
    "als", "feld", "platz", "hi", "freunde", "friends",
    # places / nationalities that show up as two-word Titlecase runs
    "germany", "deutschland", "berlin", "prenzlauer", "augsburg", "hamburg",
    "munich", "münchen", "slovakia", "sweden", "lancaster", "florida", "usa",
    # generic filler
    "the", "our", "your", "and", "with", "for", "in", "of", "at", "by",
}


def _name_subtokens(part: str) -> list[str]:
    """Split a name token on hyphens/slashes so 'Kontakt-Impressum' is checked
    as ['kontakt', 'impressum'] — a stopword hiding inside a compound still voids it."""
    return [t for t in re.split(r"[\-–/]+", part.lower().strip(".,")) if t]


def _plausible_person(parts: list[str]) -> bool:
    """A 2-3 word name with no stopword token is treated as a real person."""
    if len(parts) < 2:
        return False
    for p in parts:
        if any(sub in _NAME_STOPWORDS for sub in _name_subtokens(p)):
            return False
    return True


def owner_is_business_name(first: str, last: str, business_name: str) -> bool:
    """True if the 'owner' is really just the business name (not a person).

    "Koneko Sushi" / "Bagel Culture" show up next to role-ish words and get
    mistaken for people; if both name tokens appear in the business name, it's
    the company, not its owner.
    """
    bn = (business_name or "").lower()
    if not bn or not first or not last:
        return False
    return first.lower() in bn and last.lower() in bn


def sanitize_owner(first: str, last: str, business_name: str = "") -> tuple[str, str]:
    """Blank an owner name that's a nav/section word or just the business name."""
    first, last = (first or "").strip(), (last or "").strip()
    if (first and last and _plausible_person([first, last])
            and not owner_is_business_name(first, last, business_name)):
        return first, last
    return "", ""


def extract_owner_name(html: str, business_name: str = "") -> tuple[str, str]:
    """(first, last) for an owner/founder named on the page, or ("", "").

    Only fills when a role keyword (Founder/Owner/CEO/Principal/...) is joined to
    a Titlecase name by a real connector (","/":"/"-"/"by"), the name isn't a
    nav/section word, and it isn't merely the business name — so a random
    capitalized phrase is never invented into a person. Ambiguous -> blank.
    """
    text = _text(html)
    for rx in (_NAME_ROLE_RE, _ROLE_NAME_RE, _BY_NAME_RE):
        for m in rx.finditer(text):
            parts = m.group(1).split()
            if _plausible_person(parts) and not owner_is_business_name(
                parts[0], parts[-1], business_name
            ):
                return parts[0], parts[-1]
    return "", ""


# --------------------------------------------------------------------------- #
# Platform / site tech, from HTML signatures
# --------------------------------------------------------------------------- #
# Ordered: more specific first. WooCommerce must beat WordPress (it *is* WP),
# and the hosted builders must beat WordPress too.
_PLATFORM_SIGNATURES = [
    ("Shopify", ("cdn.shopify.com", "shopify.theme", "myshopify.com", "x-shopify")),
    ("WooCommerce", ("woocommerce", "wp-content/plugins/woocommerce")),
    ("Wix", ("wixstatic.com", "wix.com", "_wixcssinjecter", "x-wix")),
    ("Squarespace", ("squarespace.com", "static1.squarespace", "sqsp.net")),
    ("Webflow", ("webflow.io", "assets.website-files.com", "data-wf-page", "webflow.com")),
    ("WordPress", ("wp-content", "wp-includes", "/wp-json", "wordpress")),
]
UNKNOWN_PLATFORM = "custom/unknown"


def detect_platform(html: str) -> str:
    """Identify the site builder from HTML fingerprints, or 'custom/unknown'."""
    low = html.lower()
    for name, needles in _PLATFORM_SIGNATURES:
        if any(n in low for n in needles):
            return name
    return UNKNOWN_PLATFORM


# --------------------------------------------------------------------------- #
# MX check (does the domain accept mail at all)
# --------------------------------------------------------------------------- #
class MXCache:
    """Thread-safe, cached MX lookups. status() -> True / False / None.

    True  = domain publishes MX records (accepts mail).
    False = domain resolves but has no MX (NXDOMAIN / NoAnswer).
    None  = couldn't determine (timeout, no dnspython, other DNS error).

    Never raises: a lookup problem degrades to None so the pipeline continues.
    """

    def __init__(self, timeout: float = 3.0):
        self.timeout = timeout
        self._cache: dict[str, bool | None] = {}
        self._lock = threading.Lock()

    def status(self, domain: str) -> bool | None:
        domain = (domain or "").lower().strip()
        if not domain:
            return None
        with self._lock:
            if domain in self._cache:
                return self._cache[domain]
        result = self._lookup(domain)
        with self._lock:
            self._cache[domain] = result
        return result

    def _lookup(self, domain: str) -> bool | None:
        if not _HAVE_DNS:
            return None
        try:
            resolver = dns.resolver.Resolver()
            resolver.timeout = self.timeout
            resolver.lifetime = self.timeout
            answers = resolver.resolve(domain, "MX")
            return len(answers) > 0
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return False  # domain exists (or not) but takes no mail
        except Exception:  # noqa: BLE001 - timeout / NoNameservers / anything
            return None  # unknown; never crash the run over DNS


def email_format_status(email: str, mx_cache: MXCache) -> str:
    """'mx_ok' / 'format_ok' / 'unknown' / '' for an email.

    NOT mailbox verification — 'mx_ok' only means the domain publishes MX and
    could accept mail. Blank when there's no email to judge.
    """
    email = (email or "").strip().lower()
    if not email or not EMAIL_RE.fullmatch(email):
        return ""
    domain = email.split("@", 1)[1]
    mx = mx_cache.status(domain)
    if mx is True:
        return "mx_ok"
    if mx is False:
        return "format_ok"  # well-formed, but the domain takes no mail
    return "unknown"  # lookup failed/timed out


# --------------------------------------------------------------------------- #
# Quality scoring / grading
# --------------------------------------------------------------------------- #
def is_personal_on_domain(email: str, domain: str) -> bool:
    """True for name@theirdomain.com — personal local-part on the business domain."""
    email = (email or "").lower()
    domain = (domain or "").lower()
    if not email or not domain:
        return False
    on_domain = email.endswith("@" + domain) or email.endswith("." + domain)
    personal = score_email(email)[0] == 1  # (1, 0) personal vs (0, n) generic
    return on_domain and personal


def score_lead(row: dict) -> int:
    """Lead-quality points from an already-enriched row (see module docstring)."""
    score = 0
    if is_personal_on_domain(row.get("best_email", ""), row.get("domain", "")):
        score += 2
    if row.get("email_format_valid") == "mx_ok":
        score += 1
    if (row.get("owner_first_name") or "").strip() and (row.get("owner_last_name") or "").strip():
        score += 2
    if (row.get("business_phone") or "").strip():
        score += 1
    if (row.get("linkedin_url") or "").strip():
        score += 1
    platform = (row.get("platform") or "").strip().lower()
    if platform and platform != UNKNOWN_PLATFORM:
        score += 1
    return score


def grade_for(score: int) -> str:
    """A (>=6), B (4-5), C (2-3), D (<2)."""
    if score >= 6:
        return "A"
    if score >= 4:
        return "B"
    if score >= 2:
        return "C"
    return "D"
