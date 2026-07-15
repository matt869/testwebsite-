"""Stage 1: Google Places Text Search -> data/domains.csv.

Reads "{niche} in {city}" lines from queries.txt, calls the Places API (New)
searchText endpoint, and stores each business with a website as
(business_name, domain, query). Entries without a website are skipped.

Resumable: a checkpoint file records which queries are finished, and existing
domains are re-loaded so a re-run neither re-queries nor duplicates work.
Quota-safe: a hard request cap and a per-query page cap keep runs inside the
Places free tier.

Usage:
    python collect.py
"""
from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

from common import (
    DOMAINS_CSV,
    ROOT,
    ensure_data_dir,
    load_queries,
    make_session,
    normalize_domain,
    read_csv_rows,
    setup_logging,
)

log = setup_logging("collect")

QUERIES_FILE = ROOT / "queries.txt"
STATE_FILE = ROOT / "data" / ".collect_state.json"
PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = "places.displayName,places.websiteUri,nextPageToken"
PAGE_DELAY = 2.0  # nextPageToken needs a moment to become valid


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("checkpoint unreadable; starting fresh")
    return {"done_queries": []}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def search_query(
    session: requests.Session,
    api_key: str,
    query: str,
    max_pages: int,
    budget: list[int],
) -> list[dict]:
    """Return [{name, domain}] for a query, paginating up to max_pages."""
    results: list[dict] = []
    page_token = None
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": FIELD_MASK,
    }
    for page in range(max_pages):
        if budget[0] <= 0:
            log.warning("request budget exhausted mid-query")
            break
        body = {"textQuery": query, "regionCode": "US"}
        if page_token:
            body["pageToken"] = page_token
            time.sleep(PAGE_DELAY)
        try:
            resp = session.post(PLACES_URL, headers=headers, json=body, timeout=15)
            budget[0] -= 1
        except requests.RequestException as exc:
            log.error("request failed for %r: %s", query, exc)
            break
        if resp.status_code == 429:
            log.error("rate limited (429); stopping this query")
            break
        if resp.status_code != 200:
            log.error("HTTP %s for %r: %s", resp.status_code, query, resp.text[:200])
            break
        try:
            data = resp.json()
        except ValueError:
            log.error("invalid JSON in response for %r; stopping this query", query)
            break
        for place in data.get("places", []):
            website = place.get("websiteUri")
            if not website:
                continue
            domain = normalize_domain(website)
            if not domain:
                continue
            name = (place.get("displayName") or {}).get("text", "").strip()
            results.append({"name": name, "domain": domain})
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return results


def main() -> None:
    load_dotenv(ROOT / ".env")
    api_key = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    if not api_key or api_key == "your_api_key_here":
        log.error("GOOGLE_PLACES_API_KEY missing. Copy .env.example to .env and set it.")
        raise SystemExit(1)

    max_requests = int(os.getenv("COLLECT_MAX_REQUESTS", "250"))
    max_pages = int(os.getenv("COLLECT_MAX_PAGES", "2"))
    budget = [max_requests]  # mutable so search_query can decrement it
    session = make_session()

    ensure_data_dir()
    queries = load_queries(QUERIES_FILE)
    if not queries:
        log.error("no queries found in %s", QUERIES_FILE)
        raise SystemExit(1)

    state = load_state()
    done = set(state.get("done_queries", []))

    existing = read_csv_rows(DOMAINS_CSV)
    seen_domains = {row["domain"] for row in existing if row.get("domain")}
    log.info(
        "%d queries | %d already done | %d domains on file | budget %d requests",
        len(queries), len(done), len(seen_domains), max_requests,
    )

    new_file = not DOMAINS_CSV.exists()
    with DOMAINS_CSV.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["business_name", "domain", "query"])
        if new_file:
            writer.writeheader()

        for query in queries:
            if query in done:
                log.info("skip (done): %s", query)
                continue
            if budget[0] <= 0:
                log.warning("hit request cap (%d); stopping. Re-run to continue.", max_requests)
                break

            log.info("search: %s", query)
            found = search_query(session, api_key, query, max_pages, budget)
            added = 0
            for item in found:
                if item["domain"] in seen_domains:
                    continue
                seen_domains.add(item["domain"])
                writer.writerow(
                    {"business_name": item["name"], "domain": item["domain"], "query": query}
                )
                added += 1
            fh.flush()

            done.add(query)
            state["done_queries"] = sorted(done)
            save_state(state)
            log.info("  -> %d with website, %d new (budget left: %d)", len(found), added, budget[0])
            time.sleep(1)

    log.info("done. domains.csv now has %d unique domains.", len(seen_domains))


if __name__ == "__main__":
    main()
