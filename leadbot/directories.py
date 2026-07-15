"""Directory adapters: turn a (niche, city, state) search into result cards.

Each directory is one `Directory` object built from two small functions — a
URL builder and an HTML card parser — so adding a site is a localized change.
Directory markup changes often; keep every site-specific selector *here* and
nowhere else, and the rest of the pipeline stays untouched.

Add a directory in three steps:
    1. write `def _mysite_url(niche, city, state, page) -> str`
    2. write `def _mysite_cards(html) -> list[(name, raw_website_url)]`
    3. register `Directory("mysite", {"mysite.com"}, _mysite_url, _mysite_cards)`
"""
from __future__ import annotations

from typing import Callable
from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup

from common import normalize_domain
from osm import OverpassSource
from web import USER_AGENT, fetch, robots_allows

# html -> [(business_name, raw_website_url)]
CardParser = Callable[[str], "list[tuple[str, str]]"]
# (niche, city, state, page) -> url
UrlBuilder = Callable[[str, str, str, int], str]


class Directory:
    """One business directory: builds search URLs and parses its result cards."""

    def __init__(
        self,
        name: str,
        own_domains: set[str],
        url_builder: UrlBuilder,
        card_parser: CardParser,
    ) -> None:
        self.name = name
        self.own_domains = frozenset(d.lower() for d in own_domains)
        self._url_builder = url_builder
        self._card_parser = card_parser
        self._robots_cache: dict[str, object] = {}

    def search_url(self, niche: str, city: str, state: str, page: int) -> str:
        return self._url_builder(niche, city, state, page)

    def page_cards(self, session, niche, city, state, page, respect_robots=True):
        """Fetch one results page and return its [(name, domain)] cards.

        Returns None to signal "stop this search" (robots disallow or fetch
        failed); an empty list means the page had no listings (also stop).
        This is the uniform entry point the collector calls, so a JSON source
        like OpenStreetMap can implement the same method without any HTML.
        """
        url = self.search_url(niche, city, state, page)
        if respect_robots:
            host = urlparse(url).netloc
            if host not in self._robots_cache:
                self._robots_cache[host] = robots_allows(host)
            rp = self._robots_cache[host]
            if rp is not None and not rp.can_fetch(USER_AGENT, url):
                return None
        html = fetch(session, url)
        if html is None:
            return None
        return self.cards(html)

    def cards(self, html: str) -> list[tuple[str, str]]:
        """Return [(business_name, domain)] with directory/empty links removed.

        The business's OWN domain is kept; links pointing back at the directory
        (or with no resolvable host) are dropped. Domains are normalized and
        lowercased via `normalize_domain`, so callers can dedupe case-blind.
        """
        out: list[tuple[str, str]] = []
        for name, raw_url in self._card_parser(html):
            domain = normalize_domain(raw_url)
            if not domain or self._is_own(domain):
                continue
            out.append((name.strip(), domain))
        return out

    def _is_own(self, domain: str) -> bool:
        return any(
            domain == own or domain.endswith("." + own) for own in self.own_domains
        )


# --------------------------------------------------------------------------- #
# YellowPages (yellowpages.com)
# --------------------------------------------------------------------------- #
def _yellowpages_url(niche: str, city: str, state: str, page: int) -> str:
    terms = quote_plus(niche)
    geo = quote_plus(f"{city}, {state}")
    return (
        "https://www.yellowpages.com/search"
        f"?search_terms={terms}&geo_location_terms={geo}&page={page}"
    )


def _yellowpages_cards(html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    cards: list[tuple[str, str]] = []
    # Each organic listing is a `div.result`; the outbound site is the
    # "Visit Website" link (`a.track-visit-website`), NOT the business-name
    # link (which points back into yellowpages.com).
    for card in soup.select("div.result, div.v-card, div.search-results .result"):
        name_el = card.select_one("a.business-name")
        link_el = card.select_one("a.track-visit-website")
        if name_el is None or link_el is None:
            continue  # no outbound website on this card -> skip, don't error
        name = name_el.get_text(" ", strip=True)
        href = link_el.get("href", "")
        if name and href:
            cards.append((name, href))
    return cards


# --------------------------------------------------------------------------- #
# Clutch (clutch.co)
# --------------------------------------------------------------------------- #
def _clutch_url(niche: str, city: str, state: str, page: int) -> str:
    keyword = quote_plus(f"{niche} {city} {state}".strip())
    # Clutch paginates with a 0-indexed `page` param.
    return f"https://clutch.co/agencies?keyword={keyword}&page={max(page - 1, 0)}"


def _clutch_cards(html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    cards: list[tuple[str, str]] = []
    # Clutch is JS/Cloudflare-heavy; selectors are best-effort and are exactly
    # the kind of thing you update when the layout shifts.
    for card in soup.select("li.provider-row, div.provider-info, li.provider, .provider"):
        name_el = card.select_one(
            "a.company_title, h3.company_info__wrap-title a, a.provider__title-link"
        )
        link_el = card.select_one(
            "a.website-link__item, a.website-link, a.provider__cta-link, a.ppc-website-link"
        )
        if name_el is None or link_el is None:
            continue
        name = name_el.get_text(" ", strip=True)
        href = link_el.get("href", "")
        if name and href:
            cards.append((name, href))
    return cards


DIRECTORIES: dict[str, object] = {
    "yellowpages": Directory(
        "yellowpages", {"yellowpages.com", "yp.com"}, _yellowpages_url, _yellowpages_cards
    ),
    "clutch": Directory("clutch", {"clutch.co"}, _clutch_url, _clutch_cards),
    # OpenStreetMap / Overpass — a JSON source, but exposes the same page_cards
    # contract. This is the one source that isn't Cloudflare-blocked in practice.
    "osm": OverpassSource(),
}


def get_directory(source: str):
    """Look up a source by --source name, with a helpful error if unknown."""
    try:
        return DIRECTORIES[source]
    except KeyError:
        known = ", ".join(sorted(DIRECTORIES))
        raise SystemExit(f"unknown --source {source!r}; choose one of: {known}")
