"""Push data/leads3_high.csv into its Google Sheet — the only real "sync" there is.

A CSV imported into Sheets by hand is a one-time snapshot: Sheets keeps no link
to the file and never checks back, so the sheet freezes while the scraper keeps
writing. This replaces the sheet's contents with the current CSV over the Sheets
API, so it can be re-run (or run automatically) to keep the sheet current.

Only the HIGH-quality file is synced, on purpose — that's the client-facing set.

Setup (already done once):
  * a Google Cloud service account with the Sheets API enabled
  * its JSON key saved OUTSIDE this repo (see KEY_FILE) so it can't be committed
  * the target sheet shared with the service account's client_email as *Editor*

Usage:
    python sync_sheets.py                 # push data/leads3_high.csv
    python sync_sheets.py --file X.csv --sheet-id ID
    python sync_sheets.py --dry-run       # check auth/access, change nothing
"""
from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path

from common import ROOT, setup_logging

log = setup_logging("sync_sheets")

# The key lives outside the repo so a `git add .` can never stage it. Override
# with the LEADBOT_GCP_KEY env var if you move it.
KEY_FILE = Path(os.environ.get("LEADBOT_GCP_KEY", Path.home() / ".leadbot" / "gcp-service-account.json"))
HIGH_CSV = ROOT / "data" / "leads3_high.csv"
# "data/leads3_high.csv — only grade A & B"
HIGH_SHEET_ID = "1hFo02vT1GO8fB5cwL_WLjHrDaTd_hDRQcqZgQGLFJGc"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]


def read_rows(csv_path: Path) -> list[list[str]]:
    """CSV -> list of rows (header first), exactly as Sheets wants them."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [row for row in csv.reader(fh)]


def open_sheet(sheet_id: str, key_file: Path):
    """Authorize and return the first worksheet of ``sheet_id``."""
    import gspread
    from google.oauth2.service_account import Credentials

    if not key_file.exists():
        raise SystemExit(
            f"no service-account key at {key_file}\n"
            "Set LEADBOT_GCP_KEY to its path, or put the JSON there."
        )
    creds = Credentials.from_service_account_file(str(key_file), scopes=SCOPES)
    client = gspread.authorize(creds)
    try:
        return client.open_by_key(sheet_id).sheet1, creds.service_account_email
    except Exception as exc:  # noqa: BLE001 - turn API errors into a clear fix
        raise SystemExit(
            f"could not open sheet {sheet_id}: {exc}\n\n"
            f"Most likely the sheet isn't shared with the service account.\n"
            f"Open the sheet -> Share -> add {creds.service_account_email} as Editor."
        ) from exc


def sync(csv_path: Path, sheet_id: str, key_file: Path = KEY_FILE, dry_run: bool = False) -> int:
    """Replace the sheet's contents with ``csv_path``. Returns data-row count."""
    if not csv_path.exists():
        raise SystemExit(f"no such file: {csv_path}")
    rows = read_rows(csv_path)
    if not rows:
        raise SystemExit(f"{csv_path} is empty; refusing to wipe the sheet")

    ws, sa_email = open_sheet(sheet_id, key_file)
    data_rows = len(rows) - 1  # minus header
    if dry_run:
        log.info("dry run: would push %d rows (+header) from %s to '%s'",
                 data_rows, csv_path.name, ws.title)
        log.info("  authorized as %s", sa_email)
        return data_rows

    # Clear first: the CSV shrinks as well as grows (a regrade can drop rows),
    # and a plain update would leave stale trailing rows behind forever.
    ws.clear()
    ws.update(values=rows, range_name="A1")
    ws.freeze(rows=1)  # keep the header visible, like the xlsx
    log.info("synced %d rows (+header) from %s -> '%s'", data_rows, csv_path.name, ws.title)
    log.info("  https://docs.google.com/spreadsheets/d/%s/edit", sheet_id)
    return data_rows


def main() -> None:
    ap = argparse.ArgumentParser(description="Push the high-quality leads CSV into its Google Sheet.")
    ap.add_argument("--file", type=Path, default=HIGH_CSV, help="CSV to push (default data/leads3_high.csv)")
    ap.add_argument("--sheet-id", default=HIGH_SHEET_ID, help="target spreadsheet id")
    ap.add_argument("--key", type=Path, default=KEY_FILE, help="service-account JSON key path")
    ap.add_argument("--dry-run", action="store_true", help="verify auth + access, write nothing")
    args = ap.parse_args()
    sync(args.file, args.sheet_id, args.key, args.dry_run)


if __name__ == "__main__":
    main()
