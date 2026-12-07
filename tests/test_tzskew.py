import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from zoneinfo import ZoneInfo

from tzskew import compare, read_transactions


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "vancouver.csv"


class CsvTests(TestCase):
    def test_normalizes_offsets_preserving_ids_and_order(self):
        rows = self.read_csv("\ufeffid,timestamp\n\"a,b\",2026-11-02T01:00:00-07:00\nz,2026-11-02T07:00:00Z\n")
        self.assertEqual(
            [(key, instant.isoformat()) for key, instant in rows],
            [("a,b", "2026-11-02T08:00:00+00:00"), ("z", "2026-11-02T07:00:00+00:00")],
        )

    def test_rejects_invalid_input(self):
        for text in [
            "transaction,time\n",
            "id,timestamp\n",
            "id,timestamp\na,2026-11-02T07:30:00\n",
            "id,timestamp\na,2026-11-02T07:30:00Z\na,2026-11-02T07:30:00Z\n",
            "id,timestamp\na,2026-11-02T07:30:00Z,extra\n",
            "id,timestamp\n,2026-11-02T07:30:00Z\n",
        ]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.read_csv(text)

    def read_csv(self, text):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.csv"
            path.write_text(text, encoding="utf-8")
            return read_transactions(path)


class CliTests(TestCase):
    def test_missing_connection_exits_two(self):
        result = run_cli("UTC", "")
        self.assertEqual(result.returncode, 2)
        self.assertIn("TZSKEW_DSN", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_inaccessible_database_hides_connection_details(self):
        result = run_cli(
            "UTC", "postgresql://nobody:test-secret@127.0.0.1:1/none"
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("PostgreSQL connection or query failed", result.stderr)
        self.assertNotIn("test-secret", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_help_lists_every_command(self):
        result = run_args("--help")
        self.assertEqual(result.returncode, 0)
        for command in ("check", "probe", "baseline"):
            self.assertIn(command, result.stdout)

    def test_check_command_and_legacy_form_behave_the_same(self):
        for args in (["check", "--zone", "UTC", str(EXAMPLE)], ["--zone", "UTC", str(EXAMPLE)]):
            with self.subTest(args=args):
                result = run_args(*args, dsn="")
                self.assertEqual(result.returncode, 2)
                self.assertIn("TZSKEW_DSN", result.stderr)

    def test_usage_errors_exit_two(self):
        for args in ([], ["baseline", "--zone", "UTC", str(EXAMPLE)], ["check"]):
            with self.subTest(args=args):
                result = run_args(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: tzskew", result.stderr)
                self.assertEqual(result.stdout, "")


def run_args(*args, dsn=None):
    env = {**os.environ}
    env.pop("TZSKEW_DSN", None)
    if dsn is not None:
        env["TZSKEW_DSN"] = dsn
    return subprocess.run(
        [sys.executable, "-m", "tzskew", *args],
        env=env, cwd=ROOT, capture_output=True, text=True, check=False, timeout=30,
    )


def run_cli(zone, dsn):
    return run_args("--zone", zone, str(EXAMPLE), dsn=dsn)


class PostgresTests(TestCase):
    def setUp(self):
        self.dsn = os.environ.get("TZSKEW_DSN")
        if not self.dsn:
            self.skipTest("Set TZSKEW_DSN to run PostgreSQL integration tests")

    def test_vancouver_reports_exact_movement_and_counts(self):
        result = run_cli("America/Vancouver", self.dsn)
        self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
        report = json.loads(result.stdout)
        environment = report.pop("environment")
        self.assertEqual(environment["python"]["engine"], "python")
        self.assertEqual(environment["postgres"]["engine"], "postgres")
        self.assertTrue(environment["postgres"]["server_version"])
        self.assertEqual(report, {
            "zone": "America/Vancouver",
            "checked": 3,
            "moved_transactions": [{
                "id": "txn-2", "timestamp_utc": "2026-11-02T07:30:00+00:00",
                "python_date": "2026-11-01", "postgres_date": "2026-11-02",
            }],
            "changed_daily_counts": [
                {"date": "2026-11-01", "python_count": 2, "postgres_count": 1, "delta": -1},
                {"date": "2026-11-02", "python_count": 1, "postgres_count": 2, "delta": 1},
            ],
        })

    def test_utc_agrees(self):
        result = run_cli("UTC", self.dsn)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["checked"], 3)
        self.assertEqual(report["moved_transactions"], [])
        self.assertEqual(report["changed_daily_counts"], [])

    def test_movement_at_end_of_second_batch(self):
        rows = read_transactions(EXAMPLE)
        first = [(str(index), rows[0][1]) for index in range(1001)]
        report = compare(first + [rows[1]], ZoneInfo("America/Vancouver"), self.dsn)
        self.assertEqual(report["checked"], 1002)
        self.assertEqual([row["id"] for row in report["moved_transactions"]], ["txn-2"])
