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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase, mock, skipUnless
from zoneinfo import ZoneInfo

import tzskew
from psycopg import errors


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
        mock.patch.object(tzskew, "postgres_connection", return_value=contextlib.nullcontext(None)),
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
            "zone", "environment", "postgres_recognizes_zone", "start", "end", "step_minutes", "checked", "disagreements",
        ])

    def test_several_zones_report_each_and_fail_if_any_disagree(self):
        status, report = run_main(
            "probe", "--zone", "UTC", "--zone", "Asia/Kolkata", *RANGE,
            shifted={"Asia/Kolkata"},
        )
        self.assertEqual(status, 1)
        self.assertEqual(report["zones"], ["UTC", "Asia/Kolkata"])
        self.assertEqual(report["summary"], {
            "zones": 2, "agree": 1, "disagree": 1, "postgres_unrecognized": [],
            "python_unrecognized": [], "disagreeing": ["Asia/Kolkata"],
        })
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
        self.assertEqual(report["summary"]["disagreeing"], ["America/Vancouver"])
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


class ZoneErrorTests(TestCase):
    def setUp(self):
        self.connection = mock.MagicMock()
        connect = self.enterContext(mock.patch.object(tzskew, "postgres_connection"))
        connect.return_value.__enter__.return_value = self.connection
        self.connect = connect
        self.enterContext(mock.patch.dict(os.environ, TZSKEW_DSN="host=db password=test-secret"))
        self.failure = errors.InvalidParameterValue('time zone "US/Eastern" not recognized')
        self.queried = []
        self.connection.execute.side_effect = self.execute

    def execute(self, query, params=None):
        if query == "SHOW server_version":
            return mock.Mock(fetchone=lambda: ("stand-in",))
        if query == "SELECT name FROM pg_catalog.pg_timezone_names":
            return [(name,) for name in ("UTC", "Server/Only", "localtime")]
        if query == tzskew.UTC_OFFSETS or query == tzskew.REPORTING_DATES:
            zone, batch = params
            self.queried.append(zone)
            if zone == "US/Eastern":
                raise self.failure
            return [(0 if query == tzskew.UTC_OFFSETS else instant.date().isoformat(),)
                    for instant in batch]
        return mock.Mock(fetchone=lambda: None)

    def run_report(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = tzskew.main(list(args))
        return status, json.loads(out.getvalue())

    def test_only_unknown_zone_error_becomes_a_finding(self):
        for command in (["probe", *RANGE], ["check", str(EXAMPLE)]):
            with self.subTest(command=command):
                self.connect.reset_mock()
                status, result = self.run_report(*command, "--zone", "US/Eastern", "--zone", "UTC")
                self.connect.assert_called_once()
                self.assertEqual(self.connection.transaction.call_count, 2)
                self.assertEqual(status, 1)
                missing, utc = result["reports"]
                self.assertFalse(missing["postgres_recognizes_zone"])
                self.assertEqual(missing["environment"]["postgres"]["server_version"], "stand-in")
                self.assertEqual(missing["checked"], 0)
                self.assertTrue(utc["postgres_recognizes_zone"])
                self.assertGreater(utc["checked"], 0)
                self.assertEqual(result["summary"], {
                    "zones": 2, "agree": 1, "disagree": 1, "postgres_unrecognized": ["US/Eastern"],
                    "python_unrecognized": [], "disagreeing": [],
                })

    def test_other_database_errors_remain_fatal_and_redacted(self):
        for error in (errors.InvalidParameterValue("unrelated test-secret"),
                      errors.InsufficientPrivilege('time zone "US/Eastern" not recognized')):
            self.failure = error
            with (self.subTest(error=error), contextlib.redirect_stdout(io.StringIO()) as out,
                  contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised):
                tzskew.main(["probe", "--zone", "US/Eastern", *RANGE])
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn(error.sqlstate, err.getvalue())
            self.assertNotIn("test-secret", err.getvalue())

    def test_all_mixed_with_explicit_zone_fails_before_connecting(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            tzskew.main(["probe", "--zone", "UTC", "--zone", "all", *RANGE])
        self.assertEqual(raised.exception.code, 2)
        self.connect.assert_not_called()

    def test_inventory_probes_only_shared_names_for_each_engine(self):
        names = {"UTC", "US/Eastern", "posixrules"}
        fake_pytz = mock.Mock(all_timezones=list(names), OLSON_VERSION="stand-in")
        with (mock.patch.object(tzskew.zoneinfo, "available_timezones", return_value=names),
              mock.patch.object(tzskew, "pytz_module", return_value=fake_pytz)):
            fake_pytz.timezone.side_effect = ZoneInfo
            for engine in ("zoneinfo", "pytz"):
                self.queried.clear()
                status, result = self.run_report("probe", "--zone", "all", "--python-engine", engine, *RANGE)
                self.assertEqual(status, 1)
                self.assertEqual(self.queried, ["UTC"])
                self.assertEqual(result["zones"], ["Server/Only", "US/Eastern", "UTC"])
                self.assertEqual(result["reports"][0], {"zone": "Server/Only", "python_recognizes_zone": False})
                self.assertEqual(result["summary"], {
                    "zones": 3, "agree": 1, "disagree": 2, "postgres_unrecognized": ["US/Eastern"],
                    "python_unrecognized": ["Server/Only"], "disagreeing": [],
                })


@skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
class PostgresZonesTests(TestCase):
    def run_cli(self, *args, timeout=60):
        result = subprocess.run(
            [sys.executable, "-m", "tzskew", *args],
            cwd=ROOT, capture_output=True, text=True, timeout=timeout,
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

    def test_unrecognized_alias_and_utc(self):
        for args in (["probe", *RANGE], ["check", str(EXAMPLE)]):
            result, report = self.run_cli(*args, "--zone", "UTC", "--zone", "US/Eastern")
            self.assertEqual(result.returncode, 1, result.stderr)
            utc, missing = report["reports"]
            self.assertTrue(utc["postgres_recognizes_zone"])
            self.assertGreater(utc["checked"], 0)
            self.assertFalse(missing["postgres_recognizes_zone"])
            self.assertEqual(missing["checked"], 0)
            self.assertEqual(report["summary"]["postgres_unrecognized"], ["US/Eastern"])

    def test_check_events_on_unrecognized_alias(self):
        report = tzskew.check_events([("a", datetime(2026, 12, 1, tzinfo=UTC))], zone="US/Eastern")
        self.assertFalse(report["postgres_recognizes_zone"])
        self.assertEqual((report["checked"], report["moved_transactions"], report["changed_daily_counts"]),
                         (0, [], []))

    def test_all_hourly_over_two_years(self):
        result, report = self.run_cli("probe", "--zone", "all", "--start", "2026-12-08",
                                      "--step-minutes", "60", timeout=360)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report["summary"]["disagreeing"], [
            "Africa/Casablanca", "Africa/El_Aaiun", "America/Edmonton", "America/Havana",
            "America/Inuvik", "America/Rainy_River", "America/Vancouver", "America/Winnipeg",
            "America/Yellowknife", "Europe/Chisinau", "Europe/Tiraspol",
        ])
        self.assertIn("US/Eastern", report["summary"]["postgres_unrecognized"])
