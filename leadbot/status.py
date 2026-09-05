"""Live snapshot of the lead pipeline — run anytime, no matter what else is going on.

    python status.py                       # one-shot snapshot of data/leads.csv
    python status.py --file data/leads3.csv  # any leads file
    python status.py --watch               # refresh every 5s until Ctrl+C

Reads the CSV directly, so it always shows the true on-disk state even when an
editor tab or the .xlsx is showing a stale view.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime
from pathlib import Path

from common import LEADS_CSV, read_csv_rows


def snapshot(path: Path = LEADS_CSV) -> dict:
    rows = read_csv_rows(path)
    with_email = [r for r in rows if (r.get("best_email") or "").strip()]
    grades = {g: 0 for g in ("A", "B", "C", "D")}
    for r in rows:
        g = (r.get("grade") or "").strip().upper()
        if g in grades:
            grades[g] += 1
    latest = rows[-1] if rows else {}
    return {
        "businesses": len(rows),
        "with_email": len(with_email),
        "hit_rate": (len(with_email) / len(rows) * 100) if rows else 0.0,
        "grades": grades,
        "high": grades["A"] + grades["B"],
        "last_domain": latest.get("domain", "-"),
        "last_email": latest.get("best_email", "") or "(none)",
        "last_page": latest.get("best_email_page", "") or "-",
        "last_time": latest.get("scraped_at", "-"),
    }


def render(s: dict) -> str:
    g = s["grades"]
    return (
        f"[{datetime.now():%H:%M:%S}]  "
        f"{s['businesses']:,} businesses  |  "
        f"{s['with_email']:,} with an email ({s['hit_rate']:.0f}%)  |  "
        f"grades A:{g['A']} B:{g['B']} C:{g['C']} D:{g['D']} "
        f"({s['high']:,} high-quality)  |  "
        f"latest: {s['last_domain']} -> {s['last_email']}"
    )


def find_parts() -> list[Path]:
    """Every leads part file on disk, oldest first, newest (the LIVE one) last.

    The scraper rolls to a new part file when one grows large, which is exactly
    how an open CSV tab ends up looking frozen: the run has moved on to the next
    part. Discovering them all means --all can never point at the wrong file.
    """
    data = LEADS_CSV.parent
    parts = [p for p in data.glob("leads*.csv")
             if not any(t in p.stem for t in ("_high", "_medium", "_low", "_all"))]
    return sorted(parts, key=lambda p: p.stat().st_mtime)


def render_all() -> str:
    """Combined view across every part file, flagging the live one.

    Totals are UNIQUE DOMAINS, not the sum of rows: the older leads.csv /
    leads2.csv runs are fully contained in the leads3* family, so adding row
    counts would double-count ~20k businesses and overstate the real haul.
    """
    parts = find_parts()
    if not parts:
        return "no leads files found in data/"
    lines = []
    newest = parts[-1]
    seen: set[str] = set()
    seen_email: set[str] = set()
    grades: dict[str, int] = {}
    for p in parts:
        rows = read_csv_rows(p)
        with_email = sum(1 for r in rows if (r.get("best_email") or "").strip())
        for r in rows:
            d = (r.get("domain") or "").strip().lower()
            if not d or d in seen:
                continue
            seen.add(d)
            if (r.get("best_email") or "").strip():
                seen_email.add(d)
            g = (r.get("grade") or "").strip().upper()
            if g:
                grades[g] = grades.get(g, 0) + 1
        live = "  <- LIVE (being written now)" if p == newest else ""
        lines.append(f"  {p.name:<26} {len(rows):>8,} rows  {with_email:>8,} emails{live}")
    hi = grades.get("A", 0) + grades.get("B", 0)
    rate = (len(seen_email) / len(seen) * 100) if seen else 0.0
    lines.append("  " + "-" * 64)
    lines.append(f"  {'UNIQUE BUSINESSES':<26} {len(seen):>8,}       "
                 f"{len(seen_email):>8,} with an email ({rate:.0f}%)")
    lines.append(f"  grades  A:{grades.get('A',0):,}  B:{grades.get('B',0):,}  "
                 f"C:{grades.get('C',0):,}  D:{grades.get('D',0):,}"
                 f"   ->  {hi:,} high-quality (A/B)")
    return f"[{datetime.now():%H:%M:%S}]  all lead files" + chr(10) + chr(10).join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Show lead-scraping progress.")
    ap.add_argument("--watch", action="store_true", help="refresh every 5s until Ctrl+C")
    ap.add_argument("--all", action="store_true",
                    help="combined totals across EVERY leads part file (shows which is live)")
    ap.add_argument("--file", type=Path, default=LEADS_CSV,
                    help="which leads CSV to read (default data/leads.csv)")
    args = ap.parse_args()

    if args.all:
        if not args.watch:
            print(render_all())
            return
        try:
            while True:
                print(render_all())
                time.sleep(5)
        except KeyboardInterrupt:
            print("stopped.")
        return

    if not args.watch:
        s = snapshot(args.file)
        print(render(s))
        print(f"           email found on: {s['last_page']}")
        return

    prev = None
    try:
        while True:
            s = snapshot(args.file)
            arrow = ""
            if prev is not None:
                arrow = f"  (+{s['businesses'] - prev} since last check)"
            print(render(s) + arrow)
            prev = s["businesses"]
            time.sleep(5)
    except KeyboardInterrupt:
        print("stopped.")


if __name__ == "__main__":
    main()
