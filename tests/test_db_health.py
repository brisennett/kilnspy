from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from db_health import inspect_database
from storage.sqlite_logger import SQLiteLogger


class DatabaseHealthTests(unittest.TestCase):
    def test_reports_storage_and_archive_eligibility_without_modifying_samples(self):
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "kiln.db"
            archive = root / "archive"
            archive.mkdir()
            (archive / "kiln_samples_example.csv.gz").write_bytes(b"archive")
            SQLiteLogger(db).close()
            with sqlite3.connect(db) as connection:
                connection.executemany(
                    """INSERT INTO temperature_log
                        (timestamp_utc, temp_c, temp_f, status, detail) VALUES (?, 20, 68, 'OK', '')""",
                    [
                        ((now - timedelta(days=31)).isoformat(),),
                        ((now - timedelta(days=3)).isoformat(),),
                    ],
                )
            db_before = db.read_bytes()
            report = inspect_database(db, archive, 30, now=now, quick_check=True)
            self.assertEqual(report["sample_rows"], 2)
            self.assertEqual(report["eligible"], 1)
            self.assertEqual(report["archive_count"], 1)
            self.assertEqual(report["archive_bytes"], 7)
            self.assertEqual(report["integrity"], ["ok"])
            self.assertEqual(db.read_bytes(), db_before)

    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "missing.db"
            with self.assertRaises(sqlite3.Error):
                inspect_database(db, root, 30)
            self.assertFalse(db.exists())


if __name__ == "__main__":
    unittest.main()
