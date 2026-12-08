import json
import os
import subprocess
import sys
import zoneinfo
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock, skipUnless

from zoneinfo import ZoneInfoNotFoundError

import tzskew
from tzskew import (
    disagreement_spans, format_offset, probe_instants, python_environment, python_zone,
)

try:
    import pytz
except ImportError:
    pytz = None


ROOT = Path(__file__).resolve().parents[1]
STEP = timedelta(minutes=15)
VANCOUVER_SPAN = {
    "first_utc": "2026-11-01T09:00:00+00:00",
    "last_utc": "2026-11-09T23:45:00+00:00",
    "python_offset": "-08:00", "postgres_offset": "-07:00",
    "samples": 828, "samples_on_other_date": 32,
}


def run_probe(*args, dsn=None):
    env = {**os.environ}
    if dsn is None:
        env.pop("TZSKEW_DSN", None)
    else:
        env["TZSKEW_DSN"] = dsn
    return subprocess.run(
        [sys.executable, "-m", "tzskew", "probe", *args],
        env=env, cwd=ROOT, capture_output=True, text=True, timeout=60,
    )


class OffsetTests(TestCase):
    def test_formats_offsets(self):
        for seconds, text in [
            (0, "+00:00"), (-25200, "-07:00"), (19800, "+05:30"),
            (20700, "+05:45"), (-29548, "-08:12:28"),
        ]:
            with self.subTest(seconds=seconds):
                self.assertEqual(format_offset(seconds), text)


class GridTests(TestCase):
    def test_grid_is_half_open_and_utc_aligned(self):
        instants = probe_instants(date(2026, 11, 1), date(2026, 11, 2), STEP)
        self.assertEqual(len(instants), 96)
        self.assertEqual(instants[0], datetime(2026, 11, 1, tzinfo=UTC))
        self.assertEqual(instants[-1], datetime(2026, 11, 1, 23, 45, tzinfo=UTC))

    def test_rejects_empty_and_oversized_ranges(self):
        with self.assertRaisesRegex(ValueError, "after --start"):
            probe_instants(date(2026, 11, 2), date(2026, 11, 2), STEP)
        with self.assertRaisesRegex(ValueError, "limit"):
            probe_instants(date(2000, 1, 1), date(2030, 1, 1), timedelta(minutes=1))


class SpanTests(TestCase):
    def test_merges_matching_runs_and_counts_date_moves(self):
        start = datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
        instants = [start + index * STEP for index in range(8)]
        python = [-28800] * 8
        postgres = [-28800, -25200, -25200, -25200, -25200, -25200, -28800, -25200]
        spans = disagreement_spans(instants, python, postgres, STEP)
        self.assertEqual(spans, [
            {
                "first_utc": "2026-11-02T06:45:00+00:00",
                "last_utc": "2026-11-02T07:45:00+00:00",
                "python_offset": "-08:00", "postgres_offset": "-07:00",
                # 07:00-07:45 UTC is 23:xx in Python and 00:xx in PostgreSQL.
                "samples": 5, "samples_on_other_date": 4,
            },
            {
                "first_utc": "2026-11-02T08:15:00+00:00",
                "last_utc": "2026-11-02T08:15:00+00:00",
                "python_offset": "-08:00", "postgres_offset": "-07:00",
                "samples": 1, "samples_on_other_date": 0,
            },
        ])

    def test_splits_when_the_offset_pair_changes(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        instants = [start, start + STEP]
        spans = disagreement_spans(instants, [0, 0], [3600, 7200], STEP)
        self.assertEqual([span["postgres_offset"] for span in spans], ["+01:00", "+02:00"])

    def test_agreement_has_no_spans(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        self.assertEqual(disagreement_spans([start], [3600], [3600], STEP), [])


class EnvironmentTests(TestCase):
    def test_reports_system_directory_and_release(self):
        with TemporaryDirectory() as directory:
            Path(directory, "Etc").mkdir()
            Path(directory, "Etc", "UTC").write_bytes(b"TZif")
            Path(directory, "tzdata.zi").write_text("# version 2099z\n", encoding="utf-8")
            with mock.patch.object(zoneinfo, "TZPATH", (directory,)):
                info = python_environment("Etc/UTC")
        self.assertEqual(info["tz_source"], directory)
        self.assertEqual(info["iana_version"], "2099z")

    def test_reports_tzdata_package_when_no_system_file(self):
        import tzdata
        with mock.patch.object(zoneinfo, "TZPATH", ()):
            info = python_environment("America/Vancouver")
        self.assertEqual(info["tz_source"], "tzdata package")
        self.assertEqual(info["iana_version"], tzdata.IANA_VERSION)


@skipUnless(pytz, "Install pytz")
class PytzTests(TestCase):
    def test_reports_pytz_release(self):
        zone, info = python_zone("America/Vancouver", "pytz")
        self.assertEqual(zone.zone, "America/Vancouver")
        self.assertEqual(info["library"], "pytz")
        self.assertEqual(info["tz_source"], "pytz package")
        self.assertEqual(info["iana_version"], pytz.OLSON_VERSION)

    def test_unknown_zone_is_reported_like_zoneinfo(self):
        with self.assertRaises(ZoneInfoNotFoundError):
            python_zone("Mars/Base", "pytz")

    def test_pytz_override_reports_directory_release(self):
        with TemporaryDirectory() as directory:
            key = "Europe/Lisbon"
            path = Path(directory, key)
            path.parent.mkdir()
            with pytz.open_resource(key) as source:
                path.write_bytes(source.read())
            Path(directory, "+VERSION").write_text("2099z\n", encoding="utf-8")
            with mock.patch.dict(os.environ, PYTZ_TZDATADIR=directory):
                _, info = python_zone(key, "pytz")
            self.assertEqual(info["tz_source"], directory)
            self.assertEqual(info["iana_version"], "2099z")

    def test_converts_with_the_zone_rules(self):
        # Plain datetime + pytz tzinfo would pick LMT; astimezone must not.
        zone, _ = python_zone("America/Vancouver", "pytz")
        local = datetime(2026, 7, 1, 12, tzinfo=UTC).astimezone(zone)
        self.assertEqual(local.utcoffset(), timedelta(hours=-7))


class ProbeCliTests(TestCase):
    def test_sample_limits_apply_before_connecting(self):
        args = ["--zone", "UTC", "--start", "2026-01-01", "--end", "2026-01-07", "--step-seconds", "1"]
        for extra, message in [
            ([], "518400 instants (limit 500000)"),
            (["--max-samples", "0"], "must be positive"),
            (["--max-samples", "518400"], "TZSKEW_DSN"),
        ]:
            with self.subTest(extra=extra):
                result = run_probe(*args, *extra)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)

    def test_missing_connection_exits_two(self):
        result = run_probe("--zone", "UTC", "--start", "2026-01-01", "--end", "2026-01-02")
        self.assertEqual(result.returncode, 2)
        self.assertIn("TZSKEW_DSN", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_invalid_range_exits_two(self):
        result = run_probe("--zone", "UTC", "--start", "2026-01-02", "--end", "2026-01-01")
        self.assertEqual(result.returncode, 2)
        self.assertIn("after --start", result.stderr)


@skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
class ProbePostgresTests(TestCase):
    def probe(self, zone, *extra):
        result = run_probe(
            "--zone", zone, "--start", "2026-10-25", "--end", "2026-11-10", *extra,
            dsn=os.environ["TZSKEW_DSN"],
        )
        return result, json.loads(result.stdout) if result.stdout else None

    @skipUnless(pytz and pytz.OLSON_VERSION == "2025b", "Install pytz==2025.2")
    def test_pytz_rules_are_compared_too(self):
        result, report = self.probe("America/Vancouver", "--python-engine", "pytz")
        self.assertEqual(result.returncode, 1, result.stderr)
        python = report["environment"]["python"]
        self.assertEqual((python["library"], python["iana_version"]), ("pytz", "2025b"))
        self.assertEqual(report["disagreements"], [VANCOUVER_SPAN])

    def test_vancouver_rule_change_is_found_without_a_fixture(self):
        result, report = self.probe("America/Vancouver")
        self.assertEqual(result.returncode, 1, result.stderr)
        # 1,536 samples, so PostgreSQL batching is exercised too.
        self.assertEqual(report["checked"], 16 * 96)
        self.assertGreater(report["checked"], tzskew.BATCH_SIZE)
        self.assertEqual(report["environment"]["postgres"]["engine"], "postgres")
        self.assertNotIn("timezone_abbreviation", report["environment"]["postgres"])
        # Old rules end PDT at 09:00 UTC on November 1; new rules keep -07:00.
        self.assertEqual(report["disagreements"], [VANCOUVER_SPAN])

    def test_utc_agrees(self):
        result, report = self.probe("UTC")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["disagreements"], [])

    def test_server_recognizes_cet_abbreviation(self):
        result, report = self.probe("CET", "--start", "2026-07-01", "--end", "2026-07-02")
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertEqual(report["zone"], "CET")
        self.assertEqual(report["environment"]["postgres"]["timezone_abbreviation"], "CET")
