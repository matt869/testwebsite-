"""Free Stage 1: scrape a business directory -> data/domains.csv (no API key).

A drop-in alternative to collect.py that needs no Google Places key and no
billing. It reads "niche|city|state" lines from searches.txt, queries a public
directory (--source), and writes the same (business_name, domain, query) rows
collect.py produces, so scrape.py -> export.py run unchanged.

Adding a directory is one small parser function in directories.py.

Usage:
    python collect_free.py --source yellowpages
    python collect_free.py --source clutch --max-pages 5 --resume
"""
from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path

from common import (
    DOMAINS_CSV,
    ROOT,
    ensure_data_dir,
    make_session,
    read_csv_rows,
    setup_logging,
)
from directories import get_directory

log = setup_logging("collect_free")

SEARCHES_FILE = ROOT / "searches.txt"
STATE_FILE = ROOT / "data" / ".collect_free_state.json"
FIELDNAMES = ["business_name", "domain", "query"]  # matches collect.py


def load_searches(path: Path) -> list[tuple[str, str, str]]:
    """Parse 'niche|city|state' lines, skipping blanks/comments and warning on
    malformed rows."""
    out: list[tuple[str, str, str]] = []
    if not path.exists():
        return out
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not all(parts):
            log.warning("skipping malformed line %d: %r (want 'niche|city|state')", lineno, raw)
            continue
        out.append((parts[0], parts[1], parts[2]))
    return out


def search_key(source: str, niche: str, city: str, state: str) -> str:
    return f"{source}|{niche}|{city}|{state}"


def load_progress(path: Path) -> set[str]:
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")).get("done", []))
        except (json.JSONDecodeError, OSError):
            log.warning("progress file unreadable; ignoring it")
    return set()


def save_progress(path: Path, done: set[str]) -> None:
    path.write_text(json.dumps({"done": sorted(done)}, indent=2), encoding="utf-8")


def dedupe_new(pairs: list[tuple[str, str]], seen: set[str]) -> list[tuple[str, str]]:
    """Return the (name, domain) pairs whose domain is new, case-insensitively.

    Domains from `Directory.cards` are already lowercased; we lower() again
    defensively so a mixed-case `seen` set (e.g. loaded from a hand-edited CSV)
    still dedupes correctly. `seen` is updated in place.
    """
    out: list[tuple[str, str]] = []
    for name, domain in pairs:
        key = domain.lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append((name, domain))
    return out


def collect_pages(
    session,
    source,
    niche: str,
    city: str,
    state: str,
    max_pages: int,
    respect_robots: bool,
    delay: float = 1.0,
) -> list[tuple[str, str]]:
    """Fetch up to `max_pages` result pages and return all (name, domain) cards.

    Delegates the actual fetch+parse to `source.page_cards`, so an HTML
    directory and a JSON source (OpenStreetMap) are driven identically.
    """
    pairs: list[tuple[str, str]] = []
    for page in range(1, max_pages + 1):
        log.info("  fetching %s results page %d ...", source.name, page)
        cards = source.page_cards(session, niche, city, state, page, respect_robots)
        time.sleep(delay)
        if cards is None:
            log.warning(
                "  fetch failed or disallowed for %s (page %d); stopping this search",
                source.name, page,
            )
            # If we never fetched anything, propagate the failure (None) so the
            # caller leaves the search for a later run instead of marking it done
            # — a transient block must not silently skip a whole city. If earlier
            # pages did come back, keep those.
            return pairs if pairs else None
        if not cards:
            break  # ran past the last page of results (or page 1 was empty)
        log.info("    page %d: %d listings with a website", page, len(cards))
        pairs.extend(cards)
    return pairs


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect business domains from a public directory.")
    parser.add_argument("--source", required=True,
                        help="source: osm (works, no key), yellowpages, clutch")
    parser.add_argument("--max-pages", type=int, default=3, help="result pages per search (default 3)")
    parser.add_argument("--resume", action="store_true", help="skip searches already completed")
    parser.add_argument("--searches", type=Path, default=SEARCHES_FILE, help="path to searches file")
    parser.add_argument("--no-robots", action="store_true", help="do not consult robots.txt (use responsibly)")
    args = parser.parse_args()

    directory = get_directory(args.source)
    ensure_data_dir()
    searches = load_searches(args.searches)
    if not searches:
        log.error("no searches found in %s", args.searches)
        raise SystemExit(1)

    session = make_session()
    progress = load_progress(STATE_FILE)
    existing = read_csv_rows(DOMAINS_CSV)
    seen = {row["domain"].lower() for row in existing if row.get("domain")}
    log.info(
        "%d searches | %d on file | %d domains known | source=%s",
        len(searches), len(progress), len(seen), directory.name,
    )

    new_total = 0
    new_file = not DOMAINS_CSV.exists()
    with DOMAINS_CSV.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDNAMES)
        if new_file:
            writer.writeheader()

        for niche, city, state in searches:
            key = search_key(directory.name, niche, city, state)
            if args.resume and key in progress:
                log.info("skip (done): %s | %s | %s", niche, city, state)
                continue

            log.info("search: %s in %s, %s", niche, city, state)
            try:
                pairs = collect_pages(
                    session, directory, niche, city, state,
                    args.max_pages, respect_robots=not args.no_robots,
                )
            except Exception as exc:  # never let one bad search kill the run
                log.error("  error on %s | %s | %s: %s", niche, city, state, exc)
                pairs = []

            if pairs is None:
                # Fetch failed (e.g. every Overpass mirror rate-limited us).
                # Leave the search UNMARKED so a later run retries it, rather
                # than recording it done and skipping the city forever.
                log.warning(
                    "  fetch failed for '%s | %s | %s' (rate-limited/unavailable); "
                    "will retry on a later run", niche, city, state,
                )
                continue

            if not pairs:
                log.warning(
                    "  no cards from %s for '%s | %s | %s' (layout changed or blocked?)",
                    directory.name, niche, city, state,
                )

            new = dedupe_new(pairs, seen)
            for name, domain in new:
                writer.writerow(
                    {"business_name": name, "domain": domain, "query": f"{niche} in {city}, {state}"}
                )
            fh.flush()
            new_total += len(new)
            log.info("  -> %d cards, %d new domains (%d total)", len(pairs), len(new), len(seen))

            progress.add(key)
            save_progress(STATE_FILE, progress)

    log.info("done. domains.csv now has %d unique domains (+%d new this run).", len(seen), new_total)


if __name__ == "__main__":
    main()
