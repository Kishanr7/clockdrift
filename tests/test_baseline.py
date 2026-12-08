import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from tzskew import compare_baseline, fixture_digest, load_baseline, read_events

try:
    import pytz
except ImportError:
    pytz = None


ROOT = Path(__file__).resolve().parents[1]
VANCOUVER = ROOT / "examples" / "vancouver-amounts.csv"


class BaselineTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.baseline = self.directory / "baseline.json"

    def run_cli(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-m", "tzskew", "baseline", *map(str, args)],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, status, result.stderr or result.stdout)
        if status == 2:
            self.assertEqual(result.stdout, "")
            return result.stderr
        return json.loads(result.stdout)

    def write(self, name, value):
        path = self.directory / name
        path.write_text(value, encoding="utf-8")
        return path

    def capture(self, fixture, *source):
        result = self.run_cli("capture", "--zone", "America/Vancouver", fixture, *source)
        self.baseline.write_text(json.dumps(result), encoding="utf-8")
        return result

    def test_fixture_digest_ignores_order_and_offset_spelling(self):
        first, second, third = VANCOUVER.read_text(encoding="utf-8").splitlines()[1:]
        equivalent = self.write(
            "equivalent.csv",
            f"id,timestamp,amount_minor\n{third}\n"
            f"{second.replace('07:30:00Z', '08:30:00+01:00')}\n{first}\n",
        )
        baseline = self.capture(VANCOUVER)
        self.assertEqual(baseline["fixture_sha256"], fixture_digest(read_events(equivalent, include_amounts=True)))
        report = self.run_cli("compare", self.baseline, equivalent)
        self.assertEqual(report["moved_transactions"], [])
        self.assertEqual(report["changed_days"], [])

    def test_fixture_mutation_is_a_usage_error(self):
        self.capture(VANCOUVER)
        original = VANCOUVER.read_text(encoding="utf-8")
        for old, new in [("txn-2", "different-id"), ("07:30:00", "07:31:00"), ("25000", "25001")]:
            with self.subTest(old=old):
                changed = self.write("changed.csv", original.replace(old, new))
                error = self.run_cli("compare", self.baseline, changed, status=2)
                self.assertIn("Fixture differs from baseline", error)

    def test_pipeline_dates_require_exact_fixture_ids(self):
        self.capture(VANCOUVER)
        partial = self.write(
            "partial.csv", "id,reporting_date\ntxn-1,2026-11-01\nextra,2026-11-02\n",
        )
        error = self.run_cli("compare", self.baseline, VANCOUVER, "--dates", partial, status=2)
        self.assertIn("2 missing, 1 extra", error)

    def test_pipeline_date_changes_fail_even_when_aggregates_cancel(self):
        events = self.write(
            "events.csv", "id,timestamp\na,2026-11-02T07:30:00Z\nb,2026-11-02T08:30:00Z\n",
        )
        before = self.write("before.csv", "id,reporting_date\na,2026-11-01\nb,2026-11-02\n")
        after = self.write("after.csv", "id,reporting_date\na,2026-11-02\nb,2026-11-01\n")
        self.capture(events, "--dates", before)
        report = self.run_cli("compare", self.baseline, events, "--dates", after, status=1)
        self.assertEqual([row["id"] for row in report["moved_transactions"]], ["a", "b"])
        self.assertEqual(report["changed_days"], [])

    def test_money_can_change_when_counts_stay_the_same(self):
        events = self.write(
            "events.csv", "id,timestamp,amount_minor\na,2026-11-02T07:30:00Z,-2\nb,2026-11-02T08:30:00Z,3\n",
        )
        before = {"zone": "UTC", "source": "csv", "fixture_sha256": "test",
                  "dates": {"a": "2026-11-01", "b": "2026-11-02"}}
        report = compare_baseline(
            read_events(events, include_amounts=True),
            before, {"a": "2026-11-02", "b": "2026-11-01"}, "csv",
        )
        self.assertEqual(
            [(row["count_delta"], row["amount_delta_minor"]) for row in report["changed_days"]],
            [(0, 5), (0, -5)],
        )

    def test_rejects_invalid_amounts_and_snapshot_format(self):
        invalid = self.write("events.csv", "id,timestamp,amount_minor\na,2026-11-02T07:30:00Z,1.5\n")
        with self.assertRaisesRegex(ValueError, "integer amount_minor"):
            read_events(invalid, include_amounts=True)
        self.baseline.write_text('{"schema_version": 2}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unsupported tzskew baseline"):
            load_baseline(self.baseline)

    def test_baseline_records_both_environments(self):
        baseline = self.capture(VANCOUVER)
        self.assertEqual(baseline["environment"]["engine"], "python")
        self.assertIn("tz_source", baseline["environment"])
        report = self.run_cli("compare", self.baseline, VANCOUVER)
        self.assertEqual(report["before_environment"], baseline["environment"])
        self.assertEqual(report["after_environment"], baseline["environment"])

    @skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
    def test_postgres_baseline_requires_recognized_zone(self):
        args = ("capture", "--zone", "US/Eastern", VANCOUVER)
        before = self.run_cli(*args)
        self.baseline.write_text(json.dumps(before), encoding="utf-8")
        for command in (args, ("compare", self.baseline, VANCOUVER)):
            message = self.run_cli(*command, "--engine", "postgres", status=2)
            self.assertIn("PostgreSQL does not recognize time zone 'US/Eastern'", message)

    def test_rejects_duplicate_dates_in_baseline(self):
        self.capture(VANCOUVER)
        snapshot = self.baseline.read_text(encoding="utf-8").replace(
            '"txn-2":', '"txn-2": "2026-11-03", "txn-2":'
        )
        self.baseline.write_text(snapshot, encoding="utf-8")
        error = self.run_cli("compare", self.baseline, VANCOUVER, status=2)
        self.assertIn("Duplicate key", error)

    @skipUnless(pytz, "Install pytz")
    def test_capture_resolves_zone_with_selected_engine(self):
        report = self.run_cli("capture", "--engine", "pytz", "--zone", "america/vancouver", VANCOUVER)
        self.assertEqual(report["environment"]["library"], "pytz")

    def test_csv_source_has_no_environment(self):
        dates = self.write(
            "dates.csv",
            "id,reporting_date\ntxn-1,2026-11-01\ntxn-2,2026-11-01\ntxn-3,2026-11-02\n",
        )
        baseline = self.capture(VANCOUVER, "--dates", dates)
        self.assertIsNone(baseline["environment"])

    @skipUnless(pytz and pytz.OLSON_VERSION == "2025b", "Install pytz==2025.2")
    def test_replays_a_zoneinfo_baseline_with_pytz(self):
        # tzdata 2025.2 and pytz 2025.2 carry the same 2025b rules.
        self.capture(VANCOUVER)
        report = self.run_cli("compare", self.baseline, VANCOUVER, "--engine", "pytz")
        self.assertEqual(report["after_source"], "pytz")
        self.assertEqual(report["before_environment"]["library"], "zoneinfo")
        self.assertEqual(report["after_environment"]["library"], "pytz")
        self.assertEqual(report["moved_transactions"], [])

    def test_loads_baselines_without_environment(self):
        # Baselines written by clockdrift 0.2.0 have no environment field.
        baseline = self.capture(VANCOUVER)
        del baseline["environment"]
        self.baseline.write_text(json.dumps(baseline), encoding="utf-8")
        report = self.run_cli("compare", self.baseline, VANCOUVER)
        self.assertIsNone(report["before_environment"])
        self.assertEqual(report["moved_transactions"], [])

    @skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
    def test_upgrade_moves_one_transaction_and_25000_minor_units(self):
        baseline = self.capture(VANCOUVER)
        self.assertEqual(baseline["dates"]["txn-2"], "2026-11-01")
        report = self.run_cli("compare", self.baseline, VANCOUVER, "--engine", "postgres", status=1)
        self.assertEqual(report["after_source"], "postgres")
        self.assertEqual(report["before_environment"]["engine"], "python")
        self.assertEqual(report["after_environment"]["engine"], "postgres")
        self.assertEqual(report["moved_transactions"], [{
            "id": "txn-2", "timestamp_utc": "2026-11-02T07:30:00+00:00",
            "before_date": "2026-11-01", "after_date": "2026-11-02", "amount_minor": 25000,
        }])
        self.assertEqual(
            [(row["date"], row["count_delta"], row["amount_delta_minor"])
             for row in report["changed_days"]],
            [("2026-11-01", -1, -25000), ("2026-11-02", 1, 25000)],
        )
