import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import TestCase, skipUnless

import psycopg


ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ.get("TZSKEW_PGBOUNCER_DSN")


def run(*args):
    return subprocess.run(
        [sys.executable, "-m", "tzskew", *args],
        env={**os.environ, "TZSKEW_DSN": DSN}, cwd=ROOT,
        capture_output=True, text=True, timeout=60,
    )


@skipUnless(DSN, "Set TZSKEW_PGBOUNCER_DSN to a transaction-mode PgBouncer")
class PgBouncerTests(TestCase):
    def test_unsupported_zone_rolls_back_before_next_zone(self):
        result = run("probe", "--zone", "US/Eastern", "--zone", "UTC",
                     "--start", "2026-12-01", "--end", "2026-12-02")
        self.assertEqual(result.returncode, 1, result.stderr)
        missing, utc = json.loads(result.stdout)["reports"]
        self.assertFalse(missing["postgres_recognizes_zone"])
        self.assertEqual(utc["checked"], 96)
        self.assertEqual(utc["disagreements"], [])

    def test_pooler_refuses_startup_options(self):
        # Control: tzskew 0.3.0 connected with options="-c ...", which fails here.
        with self.assertRaisesRegex(psycopg.OperationalError, "unsupported startup parameter"):
            psycopg.connect(DSN, connect_timeout=5, options="-c statement_timeout=15000").close()

    def test_check_runs_through_the_pooler(self):
        result = run("check", "--zone", "America/Vancouver", "examples/vancouver.csv")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([row["id"] for row in report["moved_transactions"]], ["txn-2"])

    def test_probe_batches_run_through_the_pooler(self):
        result = run(
            "probe", "--zone", "America/Vancouver",
            "--start", "2026-10-25", "--end", "2026-11-10",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["checked"], 1536)
        self.assertEqual(
            [(span["first_utc"], span["samples"]) for span in report["disagreements"]],
            [("2026-11-01T09:00:00+00:00", 828)],
        )
