"""Durable reports for completed firings; raw monitoring retention is independent."""
from __future__ import annotations

import csv
import gzip
import io
import json
import math
import re
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import ARCHIVE_DIR, READ_INTERVAL_SECONDS
from profiles import FiringProfile, ProfileSegment, generate_profile_overlay

BUCKET_SECONDS = 60
ARCHIVE_PATTERN = re.compile(r"kiln_samples_(\d{8}T\d{6}Z)_to_(\d{8}T\d{6}Z)_id\d+-id\d+\.csv\.gz")
BASE_FIELDS = ["id", "timestamp_utc", "temp_c", "temp_f", "status", "detail"]


def utc(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (result if result.tzinfo else result.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def ensure_report_schema(connection: sqlite3.Connection) -> None:
    statements = [
        """CREATE TABLE IF NOT EXISTS profile_tracking_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER,
            started_at_utc TEXT NOT NULL, stopped_at_utc TEXT,
            start_temp_c REAL NOT NULL, profile_json TEXT NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS idx_profile_tracking_runs_started
            ON profile_tracking_runs(started_at_utc)""",
        """CREATE TABLE IF NOT EXISTS firing_log_summary (
            firing_log_id INTEGER PRIMARY KEY REFERENCES firing_logs(id),
            started_at_utc TEXT NOT NULL, ended_at_utc TEXT NOT NULL,
            captured_at_utc TEXT NOT NULL, status TEXT NOT NULL,
            summary_json TEXT NOT NULL, raw_samples_gzip BLOB NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS firing_log_samples (
            firing_log_id INTEGER NOT NULL REFERENCES firing_log_summary(firing_log_id),
            minute_index INTEGER NOT NULL, timestamp_utc TEXT NOT NULL,
            sample_count INTEGER NOT NULL, good_count INTEGER NOT NULL,
            fault_count INTEGER NOT NULL, min_temp_c REAL, max_temp_c REAL,
            avg_temp_c REAL, ramp_c_per_hour REAL,
            PRIMARY KEY (firing_log_id, minute_index)
        )""",
    ]
    for statement in statements:
        connection.execute(statement)


def archive_may_overlap(path: Path, start: datetime, end: datetime) -> bool:
    match = ARCHIVE_PATTERN.fullmatch(path.name)
    if not match:
        return True
    try:
        first, last = (
            datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            for value in match.groups()
        )
    except ValueError:
        return True
    # Retention names use whole seconds and bounds ordered by sample ID.
    return first > last or (first <= end and last + timedelta(seconds=1) >= start)


def finite_number(value) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def sample_temp(row: dict) -> float | None:
    if row.get("status") != "OK":
        return None
    return finite_number(row.get("temp_c"))


def collect_samples(
    connection: sqlite3.Connection, start: datetime, end: datetime,
    archive_dir: Path, prior: bytes | None = None,
) -> tuple[list[dict], list[str]]:
    samples: dict[tuple[str, datetime], dict] = {}
    warnings: list[str] = []

    def add(row: dict, source: str) -> None:
        stamp = utc(str(row["timestamp_utc"]))
        sample_id = int(row["id"])
        if not start <= stamp <= end:
            return
        row = {key: value for key, value in row.items() if key is not None}
        row["timestamp_utc"] = stamp.isoformat()
        row.setdefault("source", source)
        key = (str(sample_id), stamp)
        # Prefer the most complete copy; an archived copy may omit diagnostics.
        previous = samples.get(key, {})
        samples[key] = {
            **previous,
            **{key: value for key, value in row.items() if value not in (None, "") or key not in previous},
        }

    for archive in sorted(archive_dir.glob("kiln_samples_*.csv.gz")):
        if not archive_may_overlap(archive, start, end):
            continue
        try:
            with gzip.open(archive, "rt", encoding="utf-8", newline="") as file:
                for row in csv.DictReader(file):
                    add(row, "archive")
        except (OSError, EOFError, UnicodeError, ValueError, TypeError, KeyError, csv.Error, zlib.error) as error:
            warnings.append(f"{archive.name}: {error}")

    # Previous permanent copy can fill data no longer available during a rebuild.
    if prior:
        with gzip.GzipFile(fileobj=io.BytesIO(prior)) as compressed:
            with io.TextIOWrapper(compressed, encoding="utf-8", newline="") as stream:
                for row in csv.DictReader(stream):
                    add(row, "previous report")

    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='temperature_log'"
    ).fetchone()
    if exists:
        for row in connection.execute(
            "SELECT * FROM temperature_log WHERE timestamp_utc >= ? AND timestamp_utc <= ? ORDER BY timestamp_utc, id",
            (start.isoformat(), end.isoformat()),
        ):
            add(dict(row), "raw")
    return sorted(samples.values(), key=lambda row: (row["timestamp_utc"], int(row["id"]))), warnings


def compress_samples(samples: list[dict]) -> bytes:
    columns = BASE_FIELDS + sorted({key for row in samples for key in row} - set(BASE_FIELDS))
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    writer.writerows(samples)
    return gzip.compress(stream.getvalue().encode("utf-8"), mtime=0)


def summarize(samples: list[dict], start: datetime, end: datetime, warnings: list[str]) -> tuple[dict, list[dict]]:
    good = [(row, sample_temp(row)) for row in samples if sample_temp(row) is not None]
    peak = max(good, key=lambda item: item[1]) if good else None
    first = good[0] if good else None
    duration = (end - start).total_seconds()
    gap_limit = max(60.0, READ_INTERVAL_SECONDS * 5)
    stamps = [start, *(utc(row["timestamp_utc"]) for row in samples), end]
    gaps = [(right - left).total_seconds() for left, right in zip(stamps, stamps[1:])]
    fault_count = sum(row.get("status") == "ERROR" for row in samples)
    longest_fault_streak = streak = 0
    for row in samples:
        streak = streak + 1 if row.get("status") == "ERROR" else 0
        longest_fault_streak = max(longest_fault_streak, streak)
    avg_climb = None
    if peak and first:
        hours = (utc(peak[0]["timestamp_utc"]) - utc(first[0]["timestamp_utc"])).total_seconds() / 3600
        if hours > 0:
            avg_climb = (peak[1] - first[1]) / hours
    buckets: dict[int, list[dict]] = {}
    for row in samples:
        index = int((utc(row["timestamp_utc"]) - start).total_seconds() // BUCKET_SECONDS)
        buckets.setdefault(index, []).append(row)
    points = []
    previous = None
    for index, rows in sorted(buckets.items()):
        temps = [value for row in rows if (value := sample_temp(row)) is not None]
        avg = sum(temps) / len(temps) if temps else None
        ramp = None
        if previous and index == previous["minute_index"] + 1 and avg is not None and previous["avg_temp_c"] is not None:
            ramp = (avg - previous["avg_temp_c"]) * 60
        point = {
            "minute_index": index,
            "timestamp_utc": (start + timedelta(seconds=index * BUCKET_SECONDS)).isoformat(),
            "sample_count": len(rows),
            "good_count": len(temps),
            "fault_count": sum(row.get("status") == "ERROR" for row in rows),
            "min_temp_c": min(temps) if temps else None,
            "max_temp_c": max(temps) if temps else None,
            "avg_temp_c": avg,
            "ramp_c_per_hour": ramp,
        }
        points.append(point)
        previous = point

    summary = {
        "duration_seconds": duration,
        "sample_count": len(samples),
        "good_count": len(good),
        "fault_count": fault_count,
        "longest_fault_streak": longest_fault_streak,
        "first_sample_utc": samples[0]["timestamp_utc"] if samples else None,
        "last_sample_utc": samples[-1]["timestamp_utc"] if samples else None,
        "peak_temp_c": peak[1] if peak else None,
        "peak_at_utc": peak[0]["timestamp_utc"] if peak else None,
        "average_climb_c_per_hour": avg_climb,
        "gap_count": sum(gap > gap_limit for gap in gaps),
        "largest_gap_seconds": max(gaps, default=0),
        "gap_threshold_seconds": gap_limit,
        "sources": sorted({row["source"] for row in samples}),
        "warnings": warnings,
        "bucket_seconds": BUCKET_SECONDS,
    }
    return summary, points


def snapshot_planned_runs(connection: sqlite3.Connection, start: datetime, end: datetime) -> list[dict]:
    runs = []
    for row in connection.execute(
        """SELECT * FROM profile_tracking_runs
           WHERE started_at_utc <= ? AND (stopped_at_utc IS NULL OR stopped_at_utc >= ?)
           ORDER BY started_at_utc, id""",
        (end.isoformat(), start.isoformat()),
    ):
        payload = json.loads(row["profile_json"])
        profile = FiringProfile(
            id=payload.get("id"), name=payload["name"], description=payload["description"],
            cone=payload["cone"], segments=[
                ProfileSegment(segment["name"], segment["target_temp_c"], segment["ramp_rate_c_per_hour"], segment["soak_minutes"])
                for segment in payload["segments"]
            ],
        )
        started = utc(row["started_at_utc"])
        stopped = utc(row["stopped_at_utc"]) if row["stopped_at_utc"] else end
        points = generate_profile_overlay(profile, started, row["start_temp_c"], start, min(end, stopped), BUCKET_SECONDS)
        if points:
            runs.append({
                "id": row["id"], "profile": payload, "started_at_utc": row["started_at_utc"],
                "start_temp_c": row["start_temp_c"], "stopped_at_utc": row["stopped_at_utc"],
                "points": points,
            })
    return runs


def capture_firing_report(
    connection: sqlite3.Connection, log_id: int, *, rebuild: bool = False,
    archive_dir: Path | None = None,
) -> str:
    """Capture within the caller's transaction; never replace a saved report implicitly."""
    row = connection.execute("SELECT started_at_utc, ended_at_utc FROM firing_logs WHERE id=?", (log_id,)).fetchone()
    if not row:
        raise ValueError("firing log not found")
    if not row["ended_at_utc"]:
        if rebuild:
            raise ValueError("Save an end time before building the report.")
        return "open"
    prior = connection.execute("SELECT * FROM firing_log_summary WHERE firing_log_id=?", (log_id,)).fetchone()
    if prior and not rebuild:
        return "unchanged"
    start, end = utc(row["started_at_utc"]), utc(row["ended_at_utc"])
    if end <= start:
        raise ValueError("Firing end time must be after start time.")
    if end > datetime.now(timezone.utc):
        raise ValueError("Firing end time must not be in the future.")
    samples, warnings = collect_samples(connection, start, end, archive_dir or ARCHIVE_DIR,
                                         prior["raw_samples_gzip"] if prior else None)
    summary, points = summarize(samples, start, end, warnings)
    summary["planned_runs"] = snapshot_planned_runs(connection, start, end)
    status = "missing" if not samples else "partial" if summary["gap_count"] or warnings else "complete"
    if prior and not samples and prior["status"] != "missing":
        raise ValueError("No readings found for the revised window; previous report preserved.")
    compressed = compress_samples(samples)
    connection.execute(
        """INSERT INTO firing_log_summary
           (firing_log_id, started_at_utc, ended_at_utc, captured_at_utc, status, summary_json, raw_samples_gzip)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(firing_log_id) DO UPDATE SET
             started_at_utc=excluded.started_at_utc, ended_at_utc=excluded.ended_at_utc,
             captured_at_utc=excluded.captured_at_utc, status=excluded.status,
             summary_json=excluded.summary_json, raw_samples_gzip=excluded.raw_samples_gzip""",
        (log_id, start.isoformat(), end.isoformat(), datetime.now(timezone.utc).isoformat(),
         status, json.dumps(summary, allow_nan=False), compressed),
    )
    connection.execute("DELETE FROM firing_log_samples WHERE firing_log_id=?", (log_id,))
    connection.executemany(
        """INSERT INTO firing_log_samples
           (firing_log_id, minute_index, timestamp_utc, sample_count, good_count, fault_count,
            min_temp_c, max_temp_c, avg_temp_c, ramp_c_per_hour)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(log_id, *(point[key] for key in (
            "minute_index", "timestamp_utc", "sample_count", "good_count", "fault_count",
            "min_temp_c", "max_temp_c", "avg_temp_c", "ramp_c_per_hour",
        ))) for point in points],
    )
    return status


def read_firing_report(connection: sqlite3.Connection, log: sqlite3.Row) -> dict | None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='firing_log_summary'"
    ).fetchone()
    if not exists:
        return None
    row = connection.execute(
        """SELECT firing_log_id, started_at_utc, ended_at_utc, captured_at_utc, status, summary_json,
                  length(raw_samples_gzip) AS raw_size
           FROM firing_log_summary WHERE firing_log_id=?""", (log["id"],)
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["summary"] = json.loads(result.pop("summary_json"))
    result["stale"] = (not log["ended_at_utc"] or utc(log["started_at_utc"]) != utc(row["started_at_utc"])
                       or utc(log["ended_at_utc"]) != utc(row["ended_at_utc"]))
    result["samples"] = [dict(point) for point in connection.execute(
        "SELECT * FROM firing_log_samples WHERE firing_log_id=? ORDER BY minute_index", (log["id"],)
    )]
    return result
