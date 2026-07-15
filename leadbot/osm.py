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

from common import normalize_domain, setup_logging

log = setup_logging("osm")

OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
# Overpass rejects a spoofed browser UA (HTTP 406); identify honestly instead.
OVERPASS_HEADERS = {
    "User-Agent": "leadbot/1.0 (OpenStreetMap Overpass client)",
    "Accept": "*/*",
}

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
        for base in OVERPASS_MIRRORS:
            host = base.split("/")[2]
            try:
                resp = session.get(base, params={"data": query}, headers=OVERPASS_HEADERS, timeout=45)
            except Exception as exc:  # network error -> try the next mirror
                log.warning("  overpass %s error: %s", host, exc)
                continue
            last_status = resp.status_code
            if resp.status_code == 200:
                try:
                    return parse_overpass(resp.json())
                except ValueError:
                    log.warning("  overpass %s returned non-JSON; trying next mirror", host)
                    continue
            log.warning("  overpass %s -> HTTP %s; trying next mirror", host, resp.status_code)
        log.warning("  overpass unavailable (last status %s)", last_status)
        return None  # signal "stop this search"
