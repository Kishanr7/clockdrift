import os
import unittest
from datetime import date, datetime
from unittest.mock import patch

from tzskew import check_events, compare_dates


DAY = date(2026, 11, 1)
NEXT = date(2026, 11, 2)


class BusinessDateTests(unittest.TestCase):
    def test_reports_changes_and_data_quality_issues(self):
        reference = [("ok", DAY), ("moved", DAY), ("lost", DAY), ("dup", DAY), ("dup", NEXT),
                     ("null", None), (None, DAY), (" ", DAY)]
        candidate = [("new", NEXT), ("ok", DAY), ("moved", NEXT), ("dup", DAY),
                     ("null", None), (None, DAY), (" ", DAY)]
        issues = {r["id"]: r for r in compare_dates(iter(reference), iter(candidate))}
        self.assertEqual({k: v["reason"] for k, v in issues.items()}, {
            "moved": "date_changed", "lost": "missing_candidate", "new": "missing_reference",
            "dup": "duplicate_id", "null": "null_date", None: "invalid_id", " ": "invalid_id",
        })
        self.assertIsNone(issues["dup"]["reference_date"])
        self.assertEqual(issues["dup"]["reference_count"], 2)
        self.assertEqual((issues["moved"]["reference_date"], issues["moved"]["candidate_date"]),
                         (DAY, NEXT))
        self.assertEqual(compare_dates([(1, DAY)], [(1, DAY)]), [])
        self.assertEqual(compare_dates([], []), [])

    def test_rejects_implicit_conversions(self):
        for ref, cand in [([(1, DAY)], [("1", DAY)]), ([(True, DAY)], []),
                          ([(1, datetime.now())], []), ([(1, "2026-11-01")], [])]:
            with self.subTest(ref=ref, cand=cand), self.assertRaises(TypeError):
                compare_dates(ref, cand)


class EventTests(unittest.TestCase):
    def test_input_errors_precede_database_access(self):
        aware = datetime.fromisoformat("2026-11-02T07:30:00Z")
        with patch("tzskew.psycopg.connect") as connect:
            for events in ([], [("a", datetime.now())], [(" ", aware)], [("a", aware)] * 2):
                with self.subTest(events=events), self.assertRaises(ValueError):
                    check_events(iter(events), zone="UTC")
            connect.assert_not_called()

    @unittest.skipUnless(os.environ.get("TZSKEW_DSN"), "Set TZSKEW_DSN for PostgreSQL")
    def test_generator_matches_cli_report(self):
        event = ("txn-2", datetime.fromisoformat("2026-11-02T00:30:00-07:00"))
        report = check_events(iter([event]), zone="America/Vancouver")
        self.assertEqual(report["moved_transactions"], [{
            "id": "txn-2", "timestamp_utc": "2026-11-02T07:30:00+00:00",
            "python_date": "2026-11-01", "postgres_date": "2026-11-02",
        }])
