"""Backfill permanent reports for completed firing logs. Run between firings."""
from __future__ import annotations

import argparse
import sqlite3

from config import DATABASE_PATH
from dashboard_service_core import open_readonly_connection, open_readwrite_connection, table_exists
from firing_reports import capture_firing_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Persist missing reports (default is a read-only preview).")
    args = parser.parse_args()
    if not DATABASE_PATH.is_file():
        print(f"Database not found: {DATABASE_PATH}")
        return 1
    connection = open_readonly_connection()
    try:
        if not table_exists(connection, "firing_logs"):
            print("No firing logs found.")
            return 0
        existing = table_exists(connection, "firing_log_summary")
        condition = (
            "AND NOT EXISTS (SELECT 1 FROM firing_log_summary WHERE firing_log_id=firing_logs.id)"
            if existing else ""
        )
        logs = connection.execute(
            f"""SELECT id, title, started_at_utc, ended_at_utc FROM firing_logs
                WHERE ended_at_utc IS NOT NULL AND ended_at_utc <> '' {condition}
                ORDER BY started_at_utc, id"""
        ).fetchall()
    finally:
        connection.close()

    print(f"{len(logs)} completed firing log(s) without reports.")
    if not args.apply:
        for log in logs:
            print(f"  #{log['id']} {log['title']} | {log['started_at_utc']} to {log['ended_at_utc']}")
        print("Use --apply to create reports. Existing reports will not be replaced.")
        return 0

    failed = 0
    for log in logs:
        connection = open_readwrite_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = capture_firing_report(connection, log["id"])
            connection.commit()
            print(f"#{log['id']} {log['title']}: {result}", flush=True)
        except (ValueError, sqlite3.Error, OSError) as error:
            connection.rollback()
            print(f"#{log['id']} {log['title']}: FAILED — {error}", flush=True)
            failed += 1
        finally:
            connection.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
