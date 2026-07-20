#!/usr/bin/env python3
"""Reset stuck 'failed' events back to 'pending' so the engine retries them.

Targets rows where status='failed' AND error LIKE '%stuck in processing%'.
Dry-run by default. Use --apply to execute changes.

Safety: refuses to run if the Onlime daemon is currently alive.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path("~/.onlime/onlime.db").expanduser()
PID_PATH = Path("~/.onlime/onlime.pid").expanduser()

QUERY_SELECT = """
    SELECT id, source_id, status, retry_count, error
    FROM events
    WHERE status = 'failed'
      AND error LIKE '%stuck in processing%'
"""

QUERY_UPDATE = """
    UPDATE events
    SET status = 'pending', retry_count = retry_count + 1, error = NULL
    WHERE status = 'failed'
      AND error LIKE '%stuck in processing%'
"""


def _check_daemon_alive() -> None:
    """Raise SystemExit if the Onlime daemon process is running."""
    if not PID_PATH.exists():
        return
    pid_text = PID_PATH.read_text().strip()
    if not pid_text.isdigit():
        return
    pid = int(pid_text)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return  # PID file stale, process gone
    except PermissionError:
        pass  # process exists but owned by another user — treat as alive

    print(
        f"ERROR: Onlime daemon is running (PID {pid}).\n"
        "Stop it first:  kill $(cat ~/.onlime/onlime.pid)\n"
        "Then re-run this script.",
        file=sys.stderr,
    )
    sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually update the DB (default is dry-run).",
    )
    args = parser.parse_args()
    apply: bool = args.apply

    _check_daemon_alive()

    print(f"{'APPLY' if apply else 'DRY-RUN'} mode")
    print(f"DB: {DB_PATH}\n")

    if not DB_PATH.exists():
        print(f"ERROR: DB not found at {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row

    try:
        rows = con.execute(QUERY_SELECT).fetchall()

        if not rows:
            print("No stuck events found.")
            return

        print(f"Stuck events ({len(rows)}):")
        for row in rows:
            print(f"  id={row['id']}  retry_count={row['retry_count']}")
            print(f"    source_id : {row['source_id']}")
            print(f"    error     : {row['error']}")

        if not apply:
            print("\nDry-run complete. Use --apply to reset these events.")
            return

        cur = con.execute(QUERY_UPDATE)
        con.commit()
        print(f"\nUpdated {cur.rowcount} row(s) → status='pending', retry_count bumped, error=NULL.")
    finally:
        con.close()


if __name__ == "__main__":
    main()
