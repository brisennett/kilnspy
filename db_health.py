"""Read-only SQLite storage and retention diagnostics for Kiln Spy."""
from __future__ import annotations

import argparse
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import ARCHIVE_DIR, DATABASE_PATH, RETENTION_ARCHIVE_DAYS, RETENTION_SQLITE_DAYS


def file_size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else 0


def inspect_database(
    db_path: Path,
    archive_dir: Path,
    retention_days: int,
    *,
    quick_check: bool = False,
    now: datetime | None = None,
) -> dict:
    """Inspect without deleting, checkpointing, vacuuming, or writing SQL data."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        page_count = connection.execute("PRAGMA page_count").fetchone()[0]
        free_pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        sample_rows = connection.execute("SELECT COUNT(*) FROM temperature_log").fetchone()[0]
        oldest, newest = connection.execute(
            "SELECT MIN(timestamp_utc), MAX(timestamp_utc) FROM temperature_log"
        ).fetchone()
        eligible = connection.execute(
            "SELECT COUNT(*) FROM temperature_log WHERE timestamp_utc < ?", (cutoff.isoformat(),)
        ).fetchone()[0]
        integrity = (
            [row[0] for row in connection.execute("PRAGMA quick_check")]
            if quick_check
            else None
        )
    finally:
        connection.close()

    archives = list(archive_dir.glob("kiln_samples_*.csv.gz"))
    return {
        "sample_rows": sample_rows,
        "oldest": oldest,
        "newest": newest,
        "eligible": eligible,
        "cutoff": cutoff.isoformat(),
        "journal_mode": journal_mode,
        "page_count": page_count,
        "free_pages": free_pages,
        "reusable_bytes": free_pages * page_size,
        "db_bytes": file_size(db_path),
        "wal_bytes": file_size(Path(str(db_path) + "-wal")),
        "archive_count": len(archives),
        "archive_bytes": sum(file_size(archive) for archive in archives),
        "disk_free_bytes": shutil.disk_usage(db_path.parent).free,
        "integrity": integrity,
    }


def human_size(size: int) -> str:
    return f"{size / 1_048_576:,.1f} MiB"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick-check", action="store_true",
        help="Also scan SQLite integrity (use when the kiln is idle).",
    )
    args = parser.parse_args()
    try:
        report = inspect_database(
            DATABASE_PATH, ARCHIVE_DIR, RETENTION_SQLITE_DAYS, quick_check=args.quick_check
        )
    except (sqlite3.Error, OSError) as exc:
        print(f"Database health check failed: {exc}")
        return 1

    print(f"Database: {DATABASE_PATH}")
    print(f"Journal mode: {report['journal_mode']}")
    print(f"Database / WAL: {human_size(report['db_bytes'])} / {human_size(report['wal_bytes'])}")
    print(f"Reusable space in DB: {human_size(report['reusable_bytes'])} "
          f"({report['free_pages']:,} of {report['page_count']:,} pages)")
    print(f"Free disk space: {human_size(report['disk_free_bytes'])}")
    print(f"Temperature samples: {report['sample_rows']:,}")
    print(f"Oldest / newest: {report['oldest'] or 'none'} / {report['newest'] or 'none'}")
    print(f"Eligible for archival (older than {RETENTION_SQLITE_DAYS} days): {report['eligible']:,}")
    print(f"Archives: {report['archive_count']:,} files, {human_size(report['archive_bytes'])} "
          f"({RETENTION_ARCHIVE_DAYS} day file retention)")
    if report["integrity"] is not None:
        print("SQLite quick check: " + "; ".join(report["integrity"]))
        if report["integrity"] != ["ok"]:
            return 1
    else:
        print("SQLite quick check: skipped (use --quick-check when idle)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
