from pathlib import Path
import csv
import time

csv_path = Path("data/leads.csv")

while True:
    if not csv_path.exists():
        print("leads.csv missing")
        time.sleep(5)
        continue

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)

    total = len(rows)
    email_rows = [r for r in rows if (r.get("best_email") or "").strip()]
    email_count = len(email_rows)
    latest = rows[-5:]

    print("--- progress ---")
    print(f"total rows: {total}")
    print(f"rows with best_email: {email_count}")
    print(f"rows with all_emails: {len([r for r in rows if (r.get('all_emails') or '').strip()])}")
    print("latest rows with email:")
    for row in reversed(latest):
        print(
            f"{row.get('business_name','')} | {row.get('domain','')} | "
            f"{row.get('best_email','')} | {row.get('all_emails','')}"
        )
    print("---")
    time.sleep(5)
