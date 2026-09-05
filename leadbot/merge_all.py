"""Merge every leads part file into one combined set: leads_all.csv + tiers.

The scraper rolls to a new part file when one grows large (the periodic xlsx /
tier rebuilds get expensive past ~60k rows), so the leads live in leads3.csv,
leads3_part2.csv, leads3_part3.csv, ... This stitches them back into a single
leads_all.csv plus leads_all_high/medium/low.csv and a 4-tab leads_all.xlsx, so
there is ONE place to look.

De-dupes by domain, keeping the richest row per domain (most non-empty fields,
tie-broken by the better grade) — a domain re-scraped in a later part keeps its
best version rather than whichever landed last.

    python merge_all.py                 # merge the default part files
    python merge_all.py --out data/leads_all.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

from collect_and_scrape import (
    FIELDS, export_high, export_low, export_medium, export_xlsx,
)
from common import DATA_DIR, read_csv_rows, setup_logging

log = setup_logging("merge_all")

def discover_parts() -> list[Path]:
    """Every leads part file on disk, oldest first.

    Auto-discovered rather than hardcoded: the scraper rolls to a new part file
    as one grows large, and a stale hardcoded list silently drops the newest
    part — exactly the file with the freshest leads.
    """
    parts = [p for p in DATA_DIR.glob("leads*.csv")
             if not any(t in p.stem for t in ("_high", "_medium", "_low", "_all"))]
    return sorted(parts, key=lambda p: p.stat().st_mtime)
_GRADE_RANK = {"A": 4, "B": 3, "C": 2, "D": 1, "": 0}


def _richness(row: dict) -> tuple[int, int]:
    """Rank a row: more filled fields wins, then the better grade."""
    filled = sum(1 for f in FIELDS if (row.get(f) or "").strip())
    return filled, _GRADE_RANK.get((row.get("grade") or "").strip().upper(), 0)


def merge(parts: list[Path], out: Path) -> dict:
    best: dict[str, dict] = {}
    stats = {"files": 0, "rows_read": 0, "duplicates": 0}
    for p in parts:
        if not p.exists():
            log.warning("skip (missing): %s", p)
            continue
        rows = read_csv_rows(p)
        stats["files"] += 1
        stats["rows_read"] += len(rows)
        log.info("read %-22s %7d rows", p.name, len(rows))
        for r in rows:
            d = (r.get("domain") or "").strip().lower()
            if not d:
                continue
            prev = best.get(d)
            if prev is None:
                best[d] = r
            else:
                stats["duplicates"] += 1
                if _richness(r) > _richness(prev):
                    best[d] = r

    import csv
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for r in best.values():
            w.writerow({k: r.get(k, "") for k in FIELDS})
    tmp.replace(out)
    stats["unique"] = len(best)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description="Merge all leads part files into one set.")
    ap.add_argument("--parts", nargs="*", default=None, help="part CSVs to merge")
    ap.add_argument("--out", type=Path, default=DATA_DIR / "leads_all.csv")
    args = ap.parse_args()

    parts = [Path(p) for p in args.parts] if args.parts else discover_parts()
    stats = merge(parts, args.out)

    stem = args.out.with_suffix("")
    high = Path(f"{stem}_high.csv")
    medium = Path(f"{stem}_medium.csv")
    low = Path(f"{stem}_low.csv")
    h = export_high(args.out, high)
    m = export_medium(args.out, medium)
    lo = export_low(args.out, low)
    export_xlsx(args.out, args.out.with_suffix(".xlsx"))

    log.info("")
    log.info("merged %d files, %d rows read", stats["files"], stats["rows_read"])
    log.info("  duplicate domains collapsed: %d", stats["duplicates"])
    log.info("  UNIQUE businesses          : %d", stats["unique"])
    log.info("  %-24s %7d", high.name, h)
    log.info("  %-24s %7d", medium.name, m)
    log.info("  %-24s %7d", low.name, lo)
    log.info("  %-24s (4 tabs)", args.out.with_suffix(".xlsx").name)


if __name__ == "__main__":
    main()
