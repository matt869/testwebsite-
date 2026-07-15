"""Stage 3: merge data/leads.csv into an outreach-ready data/outreach.csv.

Columns: name, company, email, website, personalization_note (blank), status.
Idempotent: re-running rebuilds outreach.csv from leads.csv, preserving any
personalization_note / status you have already filled in for a given email.

Usage:
    python export.py
"""
from __future__ import annotations

import csv

from common import LEADS_CSV, OUTREACH_CSV, ensure_data_dir, read_csv_rows, setup_logging

log = setup_logging("export")

FIELDS = ["name", "company", "email", "website", "personalization_note", "status"]


def build_outreach_rows(leads: list[dict], prior: dict[str, dict]) -> list[dict]:
    """Turn lead rows into outreach rows, de-duplicated by email.

    ``prior`` maps email -> a previous outreach row; its personalization_note
    and status are carried over so manual edits survive a rebuild.
    """
    seen: set[str] = set()
    out_rows = []
    for lead in leads:
        # Support both schemas: scrape.py writes `email`, collect_and_scrape.py
        # writes `best_email` (plus an `all_emails` column we ignore here).
        email = (lead.get("best_email") or lead.get("email") or "").strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)
        keep = prior.get(email, {})
        out_rows.append({
            "name": "",  # personal contact name — fill during research
            "company": lead.get("business_name", ""),
            "email": email,
            "website": lead.get("domain", ""),
            "personalization_note": keep.get("personalization_note", ""),
            "status": keep.get("status", "new"),
        })
    return out_rows


def main() -> None:
    ensure_data_dir()
    leads = read_csv_rows(LEADS_CSV)
    if not leads:
        log.error("no leads found in %s. Run scrape.py first.", LEADS_CSV)
        raise SystemExit(1)

    # Preserve manual edits (notes/status) from a previous outreach.csv, keyed by email.
    prior = {r["email"]: r for r in read_csv_rows(OUTREACH_CSV) if r.get("email")}
    out_rows = build_outreach_rows(leads, prior)

    with OUTREACH_CSV.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(out_rows)

    log.info("wrote %d rows to %s", len(out_rows), OUTREACH_CSV)


if __name__ == "__main__":
    main()
