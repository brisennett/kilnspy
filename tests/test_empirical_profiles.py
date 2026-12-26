from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dashboard_service_core as core
from dashboard_service_history import fetch_history_between
from dashboard_service_profiles import (
    activate_profile,
    create_profile,
    fetch_profiles,
    install_empirical_profiles,
    stop_profile_tracking,
)
from profiles import (
    empirical_profiles,
    expected_profile_state,
    generate_profile_overlay,
    profile_total_duration_seconds,
    profile_to_payload,
)
from storage.sqlite_logger import SQLiteLogger


BISQUE = [
    ("Candling", 149.0, 55.0, 0.0),
    ("Mid Climb", 510.0, 125.0, 0.0),
    ("Quartz Inversion", 635.0, 58.0, 0.0),
    ("Carbon Burnout", 816.0, 111.0, 0.0),
    ("Final Push", 1070.0, 153.0, 0.0),
]
GLAZE = [
    ("Warmup Sandwich", 538.0, 175.0, 0.0),
    ("Mid Sprint", 871.0, 130.0, 0.0),
    ("High Push", 1177.0, 145.0, 0.0),
    ("Maturity Soak", 1180.0, 60.0, 20.0),
    ("Final Sitter Trip", 1192.0, 100.0, 0.0),
]


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.started = datetime(2026, 6, 17, 9, tzinfo=timezone.utc)
        self.start_temp = 10.0
        self.bisque, self.glaze = empirical_profiles()

    def test_every_segment_ramp_midpoint_and_total(self):
        for profile, segments in [(self.bisque, BISQUE), (self.glaze, GLAZE)]:
            with self.subTest(cone=profile.cone):
                elapsed = 0.0
                actual_temp = self.start_temp
                for index, (name, target, rate, soak) in enumerate(segments):
                    ramp = (target - actual_temp) * 3600 / rate
                    middle = self.started + timedelta(seconds=elapsed + ramp / 2)
                    state = expected_profile_state(profile, self.started, self.start_temp, middle)
                    self.assertEqual(state["segment_name"], name)
                    self.assertEqual(state["segment_index"], index)
                    self.assertEqual(state["phase"], "RAMP")
                    self.assertAlmostEqual(state["expected_temp_c"], (actual_temp + target) / 2, places=5)
                    elapsed += ramp
                    if soak:
                        hold = self.started + timedelta(seconds=elapsed + soak * 30)
                        state = expected_profile_state(profile, self.started, self.start_temp, hold)
                        self.assertEqual(state["phase"], "SOAK")
                        self.assertEqual(state["expected_temp_c"], target)
                        self.assertAlmostEqual(state["segment_total_seconds"], 1200)
                    elapsed += soak * 60
                    actual_temp = target
                self.assertAlmostEqual(profile_total_duration_seconds(profile, self.start_temp), elapsed)
                end = self.started + timedelta(seconds=elapsed + 1)
                final = expected_profile_state(profile, self.started, self.start_temp, end)
                self.assertTrue(final["complete"])
                self.assertEqual(final["expected_temp_c"], segments[-1][1])

    def test_coarse_overlay_keeps_exact_breakpoints_for_both_profiles(self):
        for profile, segments in [(self.bisque, BISQUE), (self.glaze, GLAZE)]:
            with self.subTest(cone=profile.cone):
                end = self.started + timedelta(hours=24)
                points = generate_profile_overlay(
                    profile, self.started, self.start_temp, self.started, end, 3600
                )
                timestamps = [datetime.fromisoformat(point["timestamp_utc"]) for point in points]
                self.assertEqual(timestamps, sorted(set(timestamps)))
                self.assertEqual(points[0]["temp_c"], self.start_temp)
                by_time = dict(zip(timestamps, points))
                elapsed = 0.0
                previous = self.start_temp
                for name, target, rate, soak in segments:
                    elapsed += abs(target - previous) / rate * 3600
                    ramp_end = self.started + timedelta(seconds=elapsed)
                    self.assertEqual(by_time[ramp_end]["temp_c"], target)
                    if soak:
                        elapsed += soak * 60
                        soak_end = self.started + timedelta(seconds=elapsed)
                        self.assertEqual(by_time[soak_end]["temp_c"], target)
                        self.assertEqual((soak_end - ramp_end).total_seconds(), 1200)
                        self.assertTrue(all(
                            point["temp_c"] == target
                            for timestamp, point in by_time.items()
                            if ramp_end <= timestamp <= soak_end
                        ))
                    previous = target
                self.assertEqual(timestamps[-1], self.started + timedelta(seconds=elapsed))
                self.assertEqual(points[-1]["temp_c"], segments[-1][1])

    def test_partial_window_keeps_absolute_firing_timeline(self):
        begin = self.started + timedelta(hours=4)
        end = begin + timedelta(minutes=10)
        points = generate_profile_overlay(
            self.glaze, self.started, self.start_temp, begin, end, 3600
        )
        expected = 538 + (4 - (538 - self.start_temp) / 175) * 130
        self.assertAlmostEqual(points[0]["temp_c"], expected)
        self.assertEqual(points[0]["segment_name"], "Mid Sprint")
        self.assertEqual(points[-1]["timestamp_utc"], end.isoformat())
        self.assertAlmostEqual(points[-1]["temp_c"], expected + 130 / 6)
        self.assertEqual(generate_profile_overlay(
            self.glaze, self.started, self.start_temp,
            self.started - timedelta(hours=2), self.started - timedelta(hours=1), 3600
        ), [])


class ProfileDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db = Path(self.temp_dir.name) / "kiln.db"
        database_patch = patch.object(core, "DATABASE_PATH", self.db)
        database_patch.start()
        self.addCleanup(database_patch.stop)
        SQLiteLogger(self.db).close()

    def test_install_update_idempotence_and_preserve_other_profiles(self):
        bisque, glaze = empirical_profiles()
        old = profile_to_payload(bisque)
        old["description"] = "My bisque notes"
        old["segments"][0]["target_temp_c"] = 100
        create_profile(old)
        unrelated = profile_to_payload(glaze)
        unrelated["name"] = "My original glaze profile"
        create_profile(unrelated)
        before = {row["name"]: row for row in fetch_profiles()["profiles"]}
        result = install_empirical_profiles()
        self.assertEqual([row["action"] for row in result], ["updated", "created"])
        after = {row["name"]: row for row in fetch_profiles()["profiles"]}
        self.assertEqual(len(after), 3)
        self.assertEqual(after[bisque.name]["id"], before[bisque.name]["id"])
        self.assertEqual(after[bisque.name]["created_at"], before[bisque.name]["created_at"])
        self.assertEqual(after[bisque.name]["description"], "My bisque notes")
        self.assertEqual(after[unrelated["name"]], before[unrelated["name"]])
        for profile, expected in [(bisque, BISQUE), (glaze, GLAZE)]:
            saved = after[profile.name]
            self.assertEqual(saved["cone"], profile.cone)
            self.assertEqual([
                (s["name"], s["target_temp_c"], s["ramp_rate_c_per_hour"], s["soak_minutes"])
                for s in saved["segments"]
            ], expected)
        self.assertEqual([row["action"] for row in install_empirical_profiles()],
                         ["unchanged", "unchanged"])
        self.assertEqual({row["name"]: row for row in fetch_profiles()["profiles"]}, after)

    def test_installer_does_not_modify_tracked_profile(self):
        bisque, glaze = empirical_profiles()
        old = profile_to_payload(glaze)
        old["segments"][0]["target_temp_c"] = 500
        create_profile(old)
        profile_id = fetch_profiles()["profiles"][0]["id"]
        activate_profile(profile_id)
        with self.assertRaisesRegex(ValueError, "Stop tracking"):
            install_empirical_profiles()
        saved = fetch_profiles()["profiles"]
        self.assertEqual(len(saved), 1)  # entire transaction rolled back
        self.assertEqual(saved[0]["segments"][0]["target_temp_c"], 500)
        stop_profile_tracking()
        self.assertEqual([row["action"] for row in install_empirical_profiles()],
                         ["created", "updated"])

    def test_activate_and_history_use_latest_good_sample(self):
        result = install_empirical_profiles()
        profile_id = result[1]["id"]
        sample_time = datetime.now(timezone.utc)
        with sqlite3.connect(self.db) as connection:
            connection.executemany(
                """INSERT INTO temperature_log
                (timestamp_utc, temp_c, temp_f, status, detail) VALUES (?, ?, ?, ?, ?)""",
                [
                    (sample_time.isoformat(), 10.0, 50.0, "OK", ""),
                    (sample_time.isoformat(), None, None, "ERROR", "test fault"),
                ],
            )
        activate_profile(profile_id)
        active = fetch_profiles()["active_run"]
        start = datetime.fromisoformat(active["started_at"])
        self.assertEqual(active["start_temp_c"], 10.0)
        profile = empirical_profiles()[1]
        self.assertAlmostEqual(active["total_duration_seconds"],
                               profile_total_duration_seconds(profile, 10.0))
        end = start + timedelta(hours=10)
        history = fetch_history_between(start - timedelta(minutes=1), end, "3600")
        overlay = history["profile_overlay"]
        self.assertEqual(overlay[0]["timestamp_utc"], start.isoformat())
        self.assertEqual(overlay[0]["temp_c"], 10.0)
        self.assertEqual(overlay[-1]["temp_c"], 1192.0)
        soak_endpoints = [point for point in overlay if point["temp_c"] == 1180.0]
        self.assertGreaterEqual(len(soak_endpoints), 2)
        self.assertEqual((datetime.fromisoformat(soak_endpoints[-1]["timestamp_utc"])
                          - datetime.fromisoformat(soak_endpoints[0]["timestamp_utc"])).total_seconds(),
                         1200)


if __name__ == "__main__":
    unittest.main()
