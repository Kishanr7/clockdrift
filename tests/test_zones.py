"""Several --zone values on check and probe.

The unit tests replace the PostgreSQL layer with a stand-in that agrees with
Python except in zones listed in SHIFTED, where it runs one hour ahead. The
integration tests at the bottom use a real server.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from unittest import TestCase, mock, skipUnless
from zoneinfo import ZoneInfo

import tzskew


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "vancouver.csv"
RANGE = ["--start", "2026-07-01", "--end", "2026-07-02"]


def fake_postgres(shifted):
    @contextlib.contextmanager
    def postgres_samples(query, instants, zone, dsn):
        instants = list(instants)
        shift = timedelta(hours=1) if zone in shifted else timedelta()
        local = [instant.astimezone(ZoneInfo(zone)) + shift for instant in instants]
        if query == tzskew.UTC_OFFSETS:
            values = [int((moment.utcoffset() + shift).total_seconds()) for moment in local]
        else:
            values = [moment.date().isoformat() for moment in local]
        yield zip(instants, values, strict=True), {"engine": "postgres", "server_version": "stand-in"}
    return postgres_samples


def run_main(*args, shifted=()):
    stdout = io.StringIO()
    with (
        mock.patch.object(tzskew, "postgres_samples", fake_postgres(shifted)),
        mock.patch.dict(os.environ, {"TZSKEW_DSN": "host=stand-in"}),
        contextlib.redirect_stdout(stdout),
    ):
        status = tzskew.main(list(args))
    return status, json.loads(stdout.getvalue())


class ProbeZonesTests(TestCase):
    def test_one_zone_keeps_the_single_report_shape(self):
        status, report = run_main("probe", "--zone", "UTC", *RANGE)
        self.assertEqual(status, 0)
        self.assertEqual(report["zone"], "UTC")
        self.assertNotIn("reports", report)
        self.assertEqual(list(report), [
            "zone", "environment", "start", "end", "step_minutes", "checked", "disagreements",
        ])

    def test_several_zones_report_each_and_fail_if_any_disagree(self):
        status, report = run_main(
            "probe", "--zone", "UTC", "--zone", "Asia/Kolkata", *RANGE,
            shifted={"Asia/Kolkata"},
        )
        self.assertEqual(status, 1)
        self.assertEqual(report["zones"], ["UTC", "Asia/Kolkata"])
        utc, kolkata = report["reports"]
        self.assertEqual(utc["disagreements"], [])
        self.assertEqual(utc["checked"], 96)
        self.assertEqual(len(kolkata["disagreements"]), 1)
        self.assertEqual(
            (kolkata["disagreements"][0]["python_offset"],
             kolkata["disagreements"][0]["postgres_offset"]),
            ("+05:30", "+06:30"),
        )

    def test_several_zones_that_agree_exit_zero(self):
        status, report = run_main(
            "probe", "--zone", "UTC", "--zone", "America/Vancouver", *RANGE,
        )
        self.assertEqual(status, 0)
        self.assertEqual([r["disagreements"] for r in report["reports"]], [[], []])

    def test_repeated_zones_are_checked_once(self):
        status, report = run_main("probe", "--zone", "UTC", "--zone", "UTC", *RANGE)
        self.assertEqual(status, 0)
        self.assertEqual(report["zone"], "UTC")

    def test_seconds_grid_restarts_for_each_zone(self):
        status, report = run_main("probe", "--zone", "UTC", "--zone", "Asia/Kolkata",
                                  *RANGE, "--step-seconds", "61", "--max-samples", "1417")
        self.assertEqual(status, 0)
        for result in report["reports"]:
            self.assertEqual(result["checked"], 1417)
            self.assertEqual(result["step_seconds"], 61)
            self.assertNotIn("step_minutes", result)


class CheckZonesTests(TestCase):
    def test_several_zones_report_each(self):
        status, report = run_main(
            "check", "--zone", "UTC", "--zone", "America/Vancouver", str(EXAMPLE),
            shifted={"America/Vancouver"},
        )
        self.assertEqual(status, 1)
        self.assertEqual(report["zones"], ["UTC", "America/Vancouver"])
        utc, vancouver = report["reports"]
        self.assertEqual(utc["moved_transactions"], [])
        # Only 07:30 UTC is 23:30 in Python and 00:30 next day when an hour ahead.
        self.assertEqual([row["id"] for row in vancouver["moved_transactions"]], ["txn-2"])

    def test_unknown_zone_fails_before_any_query(self):
        stand_in = mock.Mock(side_effect=AssertionError("queried PostgreSQL"))
        stderr = io.StringIO()
        with (
            mock.patch.object(tzskew, "postgres_samples", stand_in),
            mock.patch.dict(os.environ, {"TZSKEW_DSN": "host=stand-in"}),
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            tzskew.main(["check", "--zone", "UTC", "--zone", "Mars/Base", str(EXAMPLE)])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("'Mars/Base'", stderr.getvalue())
        stand_in.assert_not_called()


@skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
class PostgresZonesTests(TestCase):
    def run_cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "tzskew", *args],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        return result, json.loads(result.stdout) if result.stdout else None

    def test_check_two_zones(self):
        result, report = self.run_cli(
            "check", "--zone", "UTC", "--zone", "America/Vancouver", str(EXAMPLE),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["zones"], ["UTC", "America/Vancouver"])
        self.assertEqual(
            [[row["id"] for row in r["moved_transactions"]] for r in report["reports"]],
            [[], ["txn-2"]],
        )

    def test_probe_two_zones(self):
        result, report = self.run_cli(
            "probe", "--zone", "UTC", "--zone", "America/Vancouver",
            "--start", "2026-10-25", "--end", "2026-11-10",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(
            [len(r["disagreements"]) for r in report["reports"]], [0, 1],
        )
        self.assertEqual(report["reports"][1]["disagreements"][0]["samples"], 828)
