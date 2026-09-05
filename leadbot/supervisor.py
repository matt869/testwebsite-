"""Keep collect_and_scrape.py alive: relaunch it whenever it exits.

The scraper keeps getting killed externally (session teardown), not crashing —
each time it then sits idle for hours until someone restarts it by hand. This
watches the process and relaunches it with resume (the default), so a kill costs
seconds instead of hours. It stops on its own once the searches are actually
exhausted: a completed run adds no new rows, so after a couple of no-growth
runs there's nothing left to do.

    python supervisor.py --out data/leads3.csv --sync-sheets

Meant to run unattended (e.g. from a Scheduled Task), but works fine foregrounded.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def _rows(path: Path) -> int:
    try:
        with path.open(encoding="utf-8-sig") as fh:
            return sum(1 for _ in fh)
    except FileNotFoundError:
        return 0


def _part_path(base: Path, n: int) -> Path:
    """data/leads3.csv + n -> data/leads3_partN.csv (n<=1 keeps the base name)."""
    if n <= 1:
        return base
    return base.with_name(f"{base.stem}_part{n}{base.suffix}")


def _resolve_out(base: Path, roll_rows: int) -> Path:
    """Pick which part file to write into, rolling over when the current is full.

    The periodic tier/xlsx rebuilds scale with the output file, so one huge CSV
    slowly starves the scrape pool (a 70k-row file cost ~26s per xlsx rebuild).
    Rolling to a fresh part keeps those cheap. This used to be a manual step —
    which also meant the auto-resume script pointed at a stale filename after
    every roll. Now the supervisor picks the target itself on each launch.

    Progress is shared (progress.json), so a new part never re-scrapes anything.
    """
    n = 1
    while _part_path(base, n + 1).exists():
        n += 1
    current = _part_path(base, n)
    if roll_rows and _rows(current) >= roll_rows:
        return _part_path(base, n + 1)
    return current


def _log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  [supervisor] {msg}"
    print(line, flush=True)
    with (ROOT / "data" / "supervisor.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="Auto-restart the lead scraper until searches are exhausted.")
    ap.add_argument("--out", default="data/leads3.csv", help="leads CSV the scraper writes")
    ap.add_argument("--source", default="osm")
    ap.add_argument("--workers", type=int, default=None,
                    help="scrape workers passed through to collect_and_scrape.py")
    ap.add_argument("--sync-sheets", action="store_true")
    ap.add_argument("--restart-delay", type=int, default=10, help="seconds to wait before relaunching")
    ap.add_argument("--roll-rows", type=int, default=60000,
                    help="roll to the next _partN file once the current one has this "
                         "many rows (0 disables); keeps tier/xlsx rebuilds cheap")
    ap.add_argument("--max-idle-restarts", type=int, default=3,
                    help="treat the search list as exhausted after this many consecutive "
                         "runs that add no new rows")
    ap.add_argument("--keep-alive", action="store_true",
                    help="never exit: when the search list is exhausted, idle and re-check "
                         "periodically instead of stopping (picks up an expanded searches.txt "
                         "on its own)")
    ap.add_argument("--idle-recheck", type=int, default=1800,
                    help="seconds to idle before re-checking, with --keep-alive (default 30min)")
    args = ap.parse_args()

    base = ROOT / args.out
    run_out = ROOT / "data" / "run.out"
    _log(f"start; base {base.name} (roll at {args.roll_rows or 'never'} rows)")
    idle = 0
    out = None
    while True:
        previous, out = out, _resolve_out(base, args.roll_rows)
        if previous is not None and out != previous:
            _log(f"rolled over: {previous.name} is full -> now writing {out.name}")
        elif previous is None:
            _log(f"writing {out.name}")
        rel = out.relative_to(ROOT).as_posix()
        cmd = [PY, "collect_and_scrape.py", "--source", args.source, "--out", rel]
        if args.workers:
            cmd += ["--workers", str(args.workers)]
        if args.sync_sheets:
            cmd.append("--sync-sheets")

        before = _rows(out)
        # Route the child's log to data/run.out so `status.py` / tailing still
        # work — under pythonw our own stdout is discarded. Truncate per launch
        # (matches the old behaviour); supervisor.log keeps the restart history.
        with run_out.open("w", encoding="utf-8") as log_fh:
            rc = subprocess.call(cmd, cwd=str(ROOT), stdout=log_fh, stderr=subprocess.STDOUT)
        gained = _rows(out) - before
        _log(f"scraper exited (code {rc}); +{gained} new rows this run")

        if gained > 0:
            idle = 0
        else:
            idle += 1
            if idle >= args.max_idle_restarts:
                if not args.keep_alive:
                    _log(f"no new rows in {idle} runs — searches exhausted; supervisor stopping.")
                    return
                # Always-on: don't exit, just idle. The scraper is cheap to
                # re-run when there is nothing to do (it starts, sees zero
                # remaining searches, and exits), so a periodic re-check costs
                # almost nothing and means an expanded searches.txt is picked up
                # by itself — no manual restart, no dead days.
                _log(f"no new rows in {idle} runs — searches exhausted; "
                     f"idling {args.idle_recheck}s then re-checking (--keep-alive).")
                time.sleep(args.idle_recheck)
                idle = 0
                continue
        time.sleep(args.restart_delay)


if __name__ == "__main__":
    main()
