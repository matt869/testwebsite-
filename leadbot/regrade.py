"""Re-validate + re-grade an existing leads CSV in place — no network.

Rows enriched by an older version of the extractors can carry junk (e.g. a date
or version string mistaken for a phone) and a grade computed from it. This pass
re-applies the current phone sanity check and recomputes lead_quality + grade
from the values already in the file, then rewrites the CSV plus its leads_high
and two-tab .xlsx. It does NOT re-scrape, so it only cleans/regrades what's
there; it can't fill fields that were never captured.

    python regrade.py                     # data/leads.csv
    python regrade.py --file data/leads3.csv
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path

from collect_and_scrape import FIELDS, export_high, export_xlsx
from common import LEADS_CSV, read_csv_rows, setup_logging
from enrich import grade_for, sanitize_owner, sanitize_phone, score_lead
from scrape import EMAIL_RE

log = setup_logging("regrade")


def regrade_rows(rows: list[dict], grade_ungraded: bool = False) -> tuple[list[dict], dict]:
    """Return (regraded rows, stats).

    Applies to every row: global email de-dup (first occurrence in file order
    wins — the same rule Runner.write enforces live, so this scrubs duplicates
    that predate that guarantee). Applies to graded rows only: phone/owner
    re-validation and grade recompute.

    ``grade_ungraded`` also scores rows that carry NO grade — ones written before
    grading existed. They are skipped by default because they were never
    enriched, so their score reflects only what was captured (usually just an
    email) and lands low. But a blank grade puts a row in NO tier file at all:
    leads_high/medium/low each select a grade, so those businesses are invisible
    in every usable output even when they have a working email. Grading them as
    the weak leads they are beats losing them entirely.
    """
    stats = {
        "phones_cleaned": 0, "owners_cleaned": 0, "grade_changed": 0,
        "emails_deduped": 0, "junk_emails_removed": 0, "newly_graded": 0,
    }
    seen_emails: set[str] = set()
    out = []
    for r in rows:
        row = {k: r.get(k, "") for k in FIELDS}

        emails = [e.strip() for e in (row.get("all_emails") or "").split(";") if e.strip()]
        kept: list[str] = []
        for e in emails:
            low = e.lower()
            if not EMAIL_RE.fullmatch(low):
                # pre-validation-era junk like '&lt' stored as an address
                stats["junk_emails_removed"] += 1
                continue
            if low in seen_emails:
                # duplicate — across rows, or listed twice within this row
                stats["emails_deduped"] += 1
                continue
            seen_emails.add(low)
            kept.append(e)
        if kept != emails:
            old_best = row.get("best_email", "")
            row["all_emails"] = ";".join(kept)
            row["best_email"] = kept[0] if kept else ""
            row["email_count"] = len(kept)
            if row["best_email"] != old_best:
                # The stored page/MX status belonged to the dropped address;
                # blank rather than claim something we can't verify offline.
                row["best_email_page"] = ""
                row["email_format_valid"] = ""

        if not (row.get("grade") or "").strip():
            if not grade_ungraded:
                out.append(row)  # never enriched — nothing to re-validate
                continue
            row["lead_quality"] = score_lead(row)
            row["grade"] = grade_for(row["lead_quality"])
            stats["newly_graded"] += 1
            out.append(row)
            continue
        cleaned = sanitize_phone(row.get("business_phone", ""))
        if cleaned != (row.get("business_phone") or ""):
            stats["phones_cleaned"] += 1
        row["business_phone"] = cleaned
        first, last = sanitize_owner(
            row.get("owner_first_name", ""), row.get("owner_last_name", ""),
            row.get("business_name", ""),
        )
        if (first, last) != (row.get("owner_first_name") or "", row.get("owner_last_name") or ""):
            stats["owners_cleaned"] += 1
        row["owner_first_name"], row["owner_last_name"] = first, last
        new_score = score_lead(row)
        new_grade = grade_for(new_score)
        if new_grade != row.get("grade"):
            stats["grade_changed"] += 1
        row["lead_quality"] = new_score
        row["grade"] = new_grade
        out.append(row)
    return out, stats


def main() -> None:
    ap = argparse.ArgumentParser(description="Re-validate + re-grade a leads CSV (no network).")
    ap.add_argument("--grade-ungraded", action="store_true",
                    help="also grade rows that have no grade at all (written before "
                         "grading existed). Without this they sit in NO tier file.")
    ap.add_argument("--file", type=Path, default=LEADS_CSV, help="leads CSV (default data/leads.csv)")
    args = ap.parse_args()

    if not args.file.exists():
        log.error("no such file: %s", args.file)
        raise SystemExit(1)

    rows = read_csv_rows(args.file)
    regraded, stats = regrade_rows(rows, grade_ungraded=args.grade_ungraded)

    tmp = args.file.with_name(args.file.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(regraded)
    tmp.replace(args.file)

    high = export_high(args.file, args.file.with_name(args.file.stem + "_high.csv"))
    export_xlsx(args.file, args.file.with_suffix(".xlsx"))
    log.info(
        "regraded %d rows: cleaned %d junk phone(s), %d bogus owner name(s), "
        "removed %d duplicate + %d junk email(s), changed %d grade(s), "
        "newly graded %d previously-ungraded row(s); %d high-quality (A/B)",
        len(regraded), stats["phones_cleaned"], stats["owners_cleaned"],
        stats["emails_deduped"], stats["junk_emails_removed"], stats["grade_changed"],
        stats["newly_graded"], high,
    )


if __name__ == "__main__":
    main()
