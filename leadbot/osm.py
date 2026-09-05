"""OpenStreetMap / Overpass source: businesses with a website tag, no API key.

The HTML directories (yellowpages, clutch) are almost always behind Cloudflare
and return 403 to plain HTTP. OpenStreetMap's Overpass API is built for
programmatic access and is *not* bot-walled, so it actually returns data: every
node/way tagged with a `website` (or `contact:website`) inside a city.

Coverage is best for physical, local businesses (restaurants, cafes, dentists,
salons, gyms, plumbers, ...). Online-only niches like "web design agency" are
sparsely mapped. City names are matched at admin_level 8; a name shared across
states (e.g. Portland) may return businesses from more than one — refine the
niche or city if that matters.
"""
from __future__ import annotations

import itertools
import time

from common import make_session, normalize_domain, setup_logging

log = setup_logging("osm")

OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
# Overpass rejects a spoofed browser UA (HTTP 406); identify honestly instead.
OVERPASS_HEADERS = {
    "User-Agent": "leadbot/1.0 (OpenStreetMap Overpass client)",
    "Accept": "*/*",
}

# Overpass rate-limits hard (HTTP 429). We want to fail over to the NEXT mirror
# instantly instead of letting the shared "patient" session burn ~15-30s on slow
# per-mirror retries first, so this source uses its own fail-fast session (no
# status retries) and rotates mirrors itself: try each mirror once; if the only
# thing stopping us is rate limiting, cool down briefly and go round again a few
# times. We return None (search deferred, NOT completed) only if every mirror is
# still throttled after that — so a transient 429 never marks a city "done".
_OVERPASS_SESSION = make_session(retries=0, connect=0, read=0)
_MIRROR_ROUNDS = 3
_MIRROR_COOLDOWN = 5.0
# Per-mirror HTTP timeout. Long enough for a genuinely big city (server-side
# query is [timeout:90], but most cities answer in <15s), short enough that a
# hung/overloaded mirror is abandoned quickly so we rotate to the next one
# instead of stalling ~45s on a single dead mirror.
_MIRROR_TIMEOUT = 30
_RATE_LIMIT_STATUSES = {429, 503, 504}
# Rotate which mirror each query STARTS at. Always starting at mirror [0] sent
# every query to overpass-api.de first, so it alone absorbed our whole rate and
# throttled fast while the others sat unused. Round-robin spreads the queries
# evenly — each mirror sees ~1/N of the rate, which is both politer per mirror
# and drastically cuts the 429s that were pausing collection.
_MIRROR_START = itertools.count()

# niche (lowercased) -> list of OSM (key, value) tag filters that select it.
NICHE_TAGS: dict[str, list[tuple[str, str]]] = {
    "restaurant": [("amenity", "restaurant")],
    "cafe": [("amenity", "cafe")],
    "coffee": [("amenity", "cafe")],
    "coffee shop": [("amenity", "cafe")],
    "coffee roaster": [("amenity", "cafe"), ("craft", "coffee_roaster")],
    "bar": [("amenity", "bar")],
    "pub": [("amenity", "pub")],
    "fast food": [("amenity", "fast_food")],
    "ice cream": [("amenity", "ice_cream")],
    "bakery": [("shop", "bakery")],
    "butcher": [("shop", "butcher")],
    "guest house": [("tourism", "guest_house")],
    "hostel": [("tourism", "hostel")],
    "dentist": [("amenity", "dentist")],
    "dental clinic": [("amenity", "dentist")],
    "doctor": [("amenity", "doctors")],
    "clinic": [("amenity", "clinic")],
    "pharmacy": [("amenity", "pharmacy")],
    "veterinary": [("amenity", "veterinary")],
    "vet": [("amenity", "veterinary")],
    "gym": [("leisure", "fitness_centre")],
    "fitness": [("leisure", "fitness_centre")],
    "hotel": [("tourism", "hotel")],
    "plumber": [("craft", "plumber")],
    "electrician": [("craft", "electrician")],
    "hairdresser": [("shop", "hairdresser")],
    "hair salon": [("shop", "hairdresser")],
    "salon": [("shop", "hairdresser"), ("shop", "beauty")],
    "beauty salon": [("shop", "beauty")],
    "spa": [("leisure", "spa")],
    "florist": [("shop", "florist")],
    "car repair": [("shop", "car_repair")],
    "auto repair": [("shop", "car_repair")],
    "car dealer": [("shop", "car")],
    "lawyer": [("office", "lawyer")],
    "law firm": [("office", "lawyer")],
    "accountant": [("office", "accountant")],
    "insurance": [("office", "insurance")],
    "real estate": [("office", "estate_agent")],
    "marketing agency": [("office", "advertising_agency")],
    "advertising agency": [("office", "advertising_agency")],
    "architect": [("office", "architect")],
    # ---- Wave 2: further OSM business tags, all commercial and website-bearing.
    # Every entry below is a DISTINCT tag not covered above, so none of these
    # re-query data an earlier niche already returned.
    # Professional services / offices
    "it company": [("office", "it")],
    "financial advisor": [("office", "financial")],
    "tax advisor": [("office", "tax_advisor")],
    "notary": [("office", "notary")],
    "employment agency": [("office", "employment_agency")],
    "travel agency": [("shop", "travel_agency")],
    # Trades / craft
    "carpenter": [("craft", "carpenter")],
    "painter": [("craft", "painter")],
    "roofer": [("craft", "roofer")],
    "locksmith": [("craft", "locksmith")],
    "gardener": [("craft", "gardener")],
    "photographer": [("craft", "photographer")],
    # Health / wellbeing
    "physiotherapist": [("healthcare", "physiotherapist")],
    "optician": [("shop", "optician")],
    "chemist": [("shop", "chemist")],
    "massage": [("shop", "massage")],
    "tattoo": [("shop", "tattoo")],
    # Retail
    "jewelry": [("shop", "jewelry")],
    "furniture": [("shop", "furniture")],
    "bicycle shop": [("shop", "bicycle")],
    "hardware store": [("shop", "hardware")],
    "diy store": [("shop", "doityourself")],
    "clothes shop": [("shop", "clothes")],
    "shoe shop": [("shop", "shoes")],
    "bookshop": [("shop", "books")],
    "pet shop": [("shop", "pet")],
    "garden centre": [("shop", "garden_centre")],
    "computer shop": [("shop", "computer")],
    "mobile phone shop": [("shop", "mobile_phone")],
    "car parts": [("shop", "car_parts")],
    "tyre shop": [("shop", "tyres")],
    "deli": [("shop", "deli")],
    "greengrocer": [("shop", "greengrocer")],
    "confectionery": [("shop", "confectionery")],
    "wine shop": [("shop", "wine")],
    "laundry": [("shop", "laundry")],
    "dry cleaning": [("shop", "dry_cleaning")],
    "funeral directors": [("shop", "funeral_directors")],
    "copyshop": [("shop", "copyshop")],
    # Services / leisure
    "driving school": [("amenity", "driving_school")],
    "nightclub": [("amenity", "nightclub")],
    "cinema": [("amenity", "cinema")],
    "theatre": [("amenity", "theatre")],
    "kindergarten": [("amenity", "kindergarten")],
    "car rental": [("amenity", "car_rental")],
    "car wash": [("amenity", "car_wash")],
    "sports centre": [("leisure", "sports_centre")],
    "golf course": [("leisure", "golf_course")],
    "museum": [("tourism", "museum")],
    "holiday apartment": [("tourism", "apartment")],
    "campsite": [("tourism", "camp_site")],
}


def _esc(value: str) -> str:
    """Escape a string for use inside an Overpass QL double-quoted literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_query(niche: str, city: str, cap: int | None = None) -> str:
    """Build an Overpass QL query for `niche` businesses with a website in `city`.

    Known niches map to specific OSM tags; an unknown niche falls back to a
    case-insensitive name match over website-bearing POIs. ``cap`` limits the
    number of results; ``None`` (the default) returns every match so the
    pipeline keeps finding leads until the city is exhausted.
    """
    city_e = _esc(city)
    filters = NICHE_TAGS.get(niche.strip().lower())
    clauses: list[str] = []
    if filters:
        for key, value in filters:
            for site in ("website", "contact:website"):
                clauses.append(f'node["{key}"="{value}"]["{site}"](area.a);')
                clauses.append(f'way["{key}"="{value}"]["{site}"](area.a);')
    else:
        term = _esc(niche.strip())
        for site in ("website", "contact:website"):
            clauses.append(f'node["name"~"{term}",i]["{site}"](area.a);')
            clauses.append(f'way["name"~"{term}",i]["{site}"](area.a);')
    body = "\n  ".join(clauses)
    out = f"out tags {cap};" if cap else "out tags;"
    # Match the city's administrative area by local name AND English name so
    # both US cities and European ones (whose OSM `name` is local, e.g. "Wien"
    # for Vienna) resolve. No admin_level filter: normal cities sit at 6-8 while
    # city-states (Vienna, Berlin) sit at 4, so pinning a level would miss them.
    return (
        "[out:json][timeout:90];\n"
        "(\n"
        f'  area["name"="{city_e}"]["boundary"="administrative"];\n'
        f'  area["name:en"="{city_e}"]["boundary"="administrative"];\n'
        ")->.a;\n"
        f"(\n  {body}\n);\n"
        f"{out}"
    )


def parse_overpass(data: dict) -> list[tuple[str, str]]:
    """Turn an Overpass JSON response into [(business_name, domain)] pairs."""
    out: list[tuple[str, str]] = []
    for element in data.get("elements", []):
        tags = element.get("tags", {})
        name = (tags.get("name") or "").strip()
        website = tags.get("website") or tags.get("contact:website") or ""
        domain = normalize_domain(website)
        if name and domain:
            out.append((name, domain))
    return out


class OverpassSource:
    """A pipeline source backed by OpenStreetMap's Overpass API.

    Implements the same `page_cards` contract as `directories.Directory`, so the
    collector treats it identically. Overpass returns everything in one request,
    so there is no page 2.
    """

    name = "osm"

    def page_cards(self, session, niche, city, state, page, respect_robots=True):
        if page > 1:
            return []  # single-shot API; nothing more to paginate
        query = build_query(niche, city)
        last_status = None
        start = next(_MIRROR_START) % len(OVERPASS_MIRRORS)
        mirrors = OVERPASS_MIRRORS[start:] + OVERPASS_MIRRORS[:start]
        # `session` (the shared patient one) is intentionally ignored: Overpass
        # wants fast mirror failover, not slow same-mirror retries. See above.
        for round_i in range(_MIRROR_ROUNDS):
            saw_rate_limit = False
            for base in mirrors:
                host = base.split("/")[2]
                try:
                    resp = _OVERPASS_SESSION.get(
                        base, params={"data": query}, headers=OVERPASS_HEADERS,
                        timeout=_MIRROR_TIMEOUT,
                    )
                except Exception as exc:  # network error -> try the next mirror
                    # Log the KIND of failure, not the exception text: requests
                    # embeds the full URL-encoded Overpass query in its message,
                    # which made single log lines 1200+ characters and buried
                    # the actual progress. The host + error type is what matters.
                    log.warning("  overpass %s error: %s; next mirror",
                                host, type(exc).__name__)
                    continue
                last_status = resp.status_code
                if resp.status_code == 200:
                    try:
                        return parse_overpass(resp.json())
                    except ValueError:
                        log.warning("  overpass %s returned non-JSON; next mirror", host)
                        continue
                if resp.status_code in _RATE_LIMIT_STATUSES:
                    saw_rate_limit = True
                    log.warning("  overpass %s -> HTTP %s (rate-limited); next mirror",
                                host, resp.status_code)
                    continue
                log.warning("  overpass %s -> HTTP %s; next mirror", host, resp.status_code)
            # A full pass over every mirror produced no data. If the blocker was
            # only rate limiting, a short cooldown then another round usually gets
            # through; a hard error (400/406/...) is not worth waiting on.
            if saw_rate_limit and round_i < _MIRROR_ROUNDS - 1:
                log.info("  all overpass mirrors rate-limited; cooling down %.0fs then retrying",
                         _MIRROR_COOLDOWN)
                time.sleep(_MIRROR_COOLDOWN)
                continue
            break
        log.warning("  overpass unavailable (last status %s); deferring this search to a later run",
                    last_status)
        return None  # transient failure: caller must NOT mark the search done
