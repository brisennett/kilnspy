import csv
import gzip
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import dashboard_service_core as core
import firing_reports
import retention
from dashboard_service_logs import (
    create_firing_log, download_firing_log_raw, fetch_firing_log_detail,
    update_firing_log, rebuild_firing_log_report, build_firing_log_markdown,
)
from dashboard_service_profiles import activate_profile, fetch_profiles, stop_profile_tracking, update_profile, install_empirical_profiles
from profiles import empirical_profiles, profile_to_payload
from storage.sqlite_logger import SQLiteLogger


class FiringReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "kiln.db"
        self.archive = self.root / "archive"
        self.archive.mkdir()
        for module, field, value in [
            (core, "DATABASE_PATH", self.db),
            (firing_reports, "ARCHIVE_DIR", self.archive),
            (retention, "DATABASE_PATH", self.db),
            (retention, "ARCHIVE_DIR", self.archive),
        ]:
            patcher = patch.object(module, field, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        SQLiteLogger(self.db).close()
        self.start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=35)
        self.end = self.start + timedelta(minutes=2)

    def insert(self, seconds, c, status="OK", detail=""):
        with sqlite3.connect(self.db) as con:
            cursor = con.execute(
                """INSERT INTO temperature_log(timestamp_utc,temp_c,temp_f,status,detail,sensor_model)
                   VALUES (?,?,?,?,?,?)""",
                ((self.start + timedelta(seconds=seconds)).isoformat(), c, c * 1.8 + 32 if c is not None else None,
                 status, detail, "MAX31856"),
            )
            return cursor.lastrowid

    def payload(self, start=None, end=None):
        return {"title": "Bisque", "firing_type": "BISQUE", "started_at_utc": (start or self.start).isoformat(),
                "ended_at_utc": (end or self.end).isoformat(), "description": "test", "planned_cone": "04"}

    def archive_rows(self, rows):
        path = self.archive / "kiln_samples_fixture.csv.gz"
        with gzip.open(path, "wt", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(firing_reports.BASE_FIELDS)
            writer.writerows(rows)
        return path

    def test_snapshot_merges_archive_and_raw_and_survives_retention(self):
        first = self.insert(0, 20)
        middle = self.insert(30, 100)
        self.insert(60, None, "ERROR", "fault")
        self.insert(90, 200)
        self.insert(120, 180)
        self.archive_rows([
            (first, self.start.isoformat(), 20, 68, "OK", ""),
            (middle, (self.start + timedelta(seconds=30)).isoformat(), 100, 212, "OK", ""),
            (900, (self.start + timedelta(seconds=15)).isoformat(), 60, 140, "OK", ""),
        ])
        log_id = create_firing_log(self.payload())["id"]
        report = fetch_firing_log_detail(log_id)["report"]
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["summary"]["sample_count"], 6)
        self.assertEqual(report["summary"]["fault_count"], 1)
        self.assertEqual(report["summary"]["peak_temp_c"], 200)
        self.assertEqual(report["summary"]["peak_at_utc"], (self.start + timedelta(seconds=90)).isoformat())
        self.assertEqual(report["samples"][0]["avg_temp_c"], 60)
        self.assertEqual(report["samples"][0]["min_temp_c"], 20)
        self.assertEqual(report["samples"][0]["max_temp_c"], 100)
        raw = download_firing_log_raw(log_id)
        restored = list(csv.DictReader(io.StringIO(gzip.decompress(raw).decode())))
        self.assertEqual(len(restored), 6)
        self.assertEqual(restored[0]["sensor_model"], "MAX31856")
        self.assertEqual(restored[1]["source"], "archive")
        self.assertIn("Permanent temperature report", build_firing_log_markdown(log_id))

        # Run the actual retention service, then simulate expiration of all archives.
        self.assertEqual(retention.run_retention(), 0)
        for path in self.archive.glob("*.csv.gz"):
            path.unlink()
        with sqlite3.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM temperature_log").fetchone()[0], 0)
        self.assertEqual(fetch_firing_log_detail(log_id)["report"], report)
        self.assertEqual(download_firing_log_raw(log_id), raw)

        # Normal note edits must not change the report, even without source readings.
        payload = self.payload()
        payload["description"] = "updated note"
        update_firing_log(log_id, payload)
        self.assertEqual(fetch_firing_log_detail(log_id)["report"], report)
        # Explicit rebuild can use the saved full-resolution copy.
        update_firing_log(log_id, self.payload(end=self.start + timedelta(seconds=90)))
        self.assertTrue(fetch_firing_log_detail(log_id)["report"]["stale"])
        rebuild_firing_log_report(log_id)
        revised = fetch_firing_log_detail(log_id)["report"]
        self.assertFalse(revised["stale"])
        self.assertEqual(revised["summary"]["sample_count"], 5)

    def test_partial_missing_and_open_log(self):
        self.insert(0, 20)
        payload = self.payload(end=self.start + timedelta(minutes=10))
        log_id = create_firing_log(payload)["id"]
        self.assertEqual(fetch_firing_log_detail(log_id)["report"]["status"], "partial")
        empty = self.payload(start=self.start + timedelta(days=1), end=self.end + timedelta(days=1))
        missing_id = create_firing_log(empty)["id"]
        self.assertEqual(fetch_firing_log_detail(missing_id)["report"]["status"], "missing")
        open_payload = self.payload()
        open_payload["ended_at_utc"] = None
        open_id = create_firing_log(open_payload)["id"]
        self.assertIsNone(fetch_firing_log_detail(open_id)["report"])
        update_firing_log(open_id, self.payload())
        self.assertIsNotNone(fetch_firing_log_detail(open_id)["report"])

    def test_active_tracking_freezes_profile_and_report_uses_saved_run(self):
        self.insert(0, 20)
        ids = install_empirical_profiles()
        profile_id = ids[0]["id"]
        activate_profile(profile_id)
        active = fetch_profiles()["active_run"]
        revised = profile_to_payload(empirical_profiles()[0])
        revised["segments"][0]["target_temp_c"] = 150
        update_profile(profile_id, revised)
        self.assertEqual(fetch_profiles()["active_run"]["segments"][0]["target_temp_c"], 149)
        stop_profile_tracking()
        # Store a historical tracking run with the same snapshot, for a completed log.
        con = core.open_readwrite_connection()
        try:
            snapshot = con.execute("SELECT profile_json FROM profile_tracking_runs").fetchone()["profile_json"]
            con.execute(
                """INSERT INTO profile_tracking_runs(profile_id, started_at_utc, stopped_at_utc, start_temp_c, profile_json)
                   VALUES (?,?,?,?,?)""",
                (profile_id, self.start.isoformat(), self.end.isoformat(), 20.0, snapshot),
            )
            con.commit()
        finally:
            con.close()
        log_id = create_firing_log(self.payload())["id"]
        runs = fetch_firing_log_detail(log_id)["report"]["summary"]["planned_runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["profile"]["segments"][0]["target_temp_c"], 149)
        self.assertEqual(runs[0]["points"][0]["temp_c"], 20)
        self.assertEqual(runs[0]["points"][-1]["timestamp_utc"], self.end.isoformat())

    def test_stopped_tracking_run_is_closed_and_excluded_from_later_reports(self):
        self.insert(0, 20)
        profile_id = install_empirical_profiles()[0]["id"]
        stopped_at = self.start + timedelta(minutes=30)
        with patch("dashboard_service_profiles.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.start
            activate_profile(profile_id)
            clock.now.return_value = stopped_at
            stop_profile_tracking()
            # Stopping again must not move the original stop timestamp.
            clock.now.return_value = stopped_at + timedelta(minutes=2)
            stop_profile_tracking()

        self.assertIsNone(fetch_profiles()["active_run"])
        with sqlite3.connect(self.db) as con:
            self.assertEqual(
                con.execute("SELECT stopped_at_utc FROM profile_tracking_runs").fetchone()[0],
                stopped_at.isoformat(),
            )

        # A firing that overlaps the run must end the planned overlay at Stop.
        overlapping_id = create_firing_log(self.payload(
            end=stopped_at + timedelta(minutes=10)
        ))["id"]
        runs = fetch_firing_log_detail(overlapping_id)["report"]["summary"]["planned_runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["stopped_at_utc"], stopped_at.isoformat())
        self.assertEqual(runs[0]["points"][-1]["timestamp_utc"], stopped_at.isoformat())

        # This later window is still within the original multi-hour plan,
        # but the actual tracking session had already been stopped.
        later_id = create_firing_log(self.payload(
            start=stopped_at + timedelta(minutes=1),
            end=stopped_at + timedelta(minutes=5),
        ))["id"]
        self.assertEqual(
            fetch_firing_log_detail(later_id)["report"]["summary"]["planned_runs"], []
        )

    def test_missing_data_rebuild_preserves_existing_snapshot(self):
        self.insert(0, 20)
        log_id = create_firing_log(self.payload())["id"]
        old_report = fetch_firing_log_detail(log_id)["report"]
        update_firing_log(log_id, self.payload(start=self.start + timedelta(days=1), end=self.end + timedelta(days=1)))
        with self.assertRaisesRegex(ValueError, "previous report preserved"):
            rebuild_firing_log_report(log_id)
        new_report = fetch_firing_log_detail(log_id)["report"]
        self.assertTrue(new_report.pop("stale"))
        old_report.pop("stale")
        self.assertEqual(old_report, new_report)


if __name__ == "__main__":
    unittest.main()
