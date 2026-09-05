"""Write a fresh, clean data/leads2.csv (+ .xlsx) from data/leads.csv.

A convenience for viewing: it re-exports the current leads to brand-new files
your editor has never cached, so every row shows up immediately. De-duplicates
by domain (keeping the row that actually has an email), and puts leads with an
email first so the useful ones are at the top.
"""
from __future__ import annotations

import csv

from collect_and_scrape import FIELDS, export_xlsx
from common import DATA_DIR, LEADS_CSV, read_csv_rows, setup_logging

log = setup_logging("clean-copy")

OUT_CSV = DATA_DIR / "leads2.csv"
OUT_XLSX = DATA_DIR / "leads2.xlsx"


def main() -> None:
    rows = read_csv_rows(LEADS_CSV)
    if not rows:
        log.error("no rows in %s", LEADS_CSV)
        raise SystemExit(1)

    # De-dup by domain, preferring the copy that has an email.
    best: dict[str, dict] = {}
    for r in rows:
        d = (r.get("domain") or "").lower()
        if not d:
            continue
        has_email = bool((r.get("best_email") or "").strip())
        cur = best.get(d)
        if cur is None or (has_email and not (cur.get("best_email") or "").strip()):
            best[d] = r

    ordered = sorted(
        best.values(),
        key=lambda r: (not bool((r.get("best_email") or "").strip()), r.get("domain", "")),
    )

    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for r in ordered:
            writer.writerow({k: r.get(k, "") for k in FIELDS})

    with_email = sum(1 for r in ordered if (r.get("best_email") or "").strip())
    log.info("wrote %s: %d unique businesses (%d with an email)", OUT_CSV, len(ordered), with_email)

    n = export_xlsx(OUT_CSV, OUT_XLSX)
    log.info("wrote %s: %d rows", OUT_XLSX, n)
    log.info("open these fresh files — leads with an email are sorted to the top.")


if __name__ == "__main__":
    main()
