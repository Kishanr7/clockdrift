"""Compare the local reporting dates assigned by Python and PostgreSQL."""

import argparse
import csv
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg


# Keep the order of the CSV intact and bind all user inputs as values.
REPORTING_DATES = """
    SELECT ((instant AT TIME ZONE %s)::date)::text
    FROM unnest(%s::timestamptz[]) WITH ORDINALITY AS events(instant, position)
    ORDER BY position
"""


def read_transactions(path):
    transactions = []
    ids = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != ["id", "timestamp"]:
            raise ValueError("CSV header must be id,timestamp")
        for row in reader:
            line = reader.line_num
            if len(row) != 2 or not row[0].strip():
                raise ValueError(f"CSV line {line} requires an ID and timestamp")
            transaction_id, timestamp = row
            if transaction_id in ids:
                raise ValueError(f"Duplicate ID on CSV line {line}")
            try:
                instant = datetime.fromisoformat(timestamp)
                if instant.utcoffset() is None:
                    raise ValueError
                instant = instant.astimezone(UTC)
            except (ValueError, OverflowError):
                raise ValueError(
                    f"CSV line {line} requires an ISO 8601 timestamp with an offset"
                ) from None
            ids.add(transaction_id)
            transactions.append((transaction_id, instant))
    if not transactions:
        raise ValueError("CSV must contain at least one transaction")
    return transactions


def compare(transactions, zone, dsn):
    postgres_dates = []
    with psycopg.connect(
        dsn, connect_timeout=5, options="-c default_transaction_read_only=on "
        "-c statement_timeout=15000 -c DateStyle=ISO,YMD"
    ) as connection:
        for start in range(0, len(transactions), 1000):
            batch = transactions[start : start + 1000]
            rows = connection.execute(
                REPORTING_DATES, (zone.key, [instant for _, instant in batch])
            )
            postgres_dates.extend(day for (day,) in rows)

    python_counts = Counter()
    postgres_counts = Counter()
    moved = []
    for (transaction_id, instant), postgres_day in zip(
        transactions, postgres_dates, strict=True
    ):
        python_day = instant.astimezone(zone).date().isoformat()
        python_counts[python_day] += 1
        postgres_counts[postgres_day] += 1
        if python_day != postgres_day:
            moved.append({
                "id": transaction_id,
                "timestamp_utc": instant.isoformat(),
                "python_date": python_day,
                "postgres_date": postgres_day,
            })

    changed_days = []
    for day in sorted(python_counts.keys() | postgres_counts.keys()):
        delta = postgres_counts[day] - python_counts[day]
        if delta:
            changed_days.append({
                "date": day,
                "python_count": python_counts[day],
                "postgres_count": postgres_counts[day],
                "delta": delta,
            })
    return {
        "zone": zone.key,
        "checked": len(transactions),
        "moved_transactions": moved,
        "changed_daily_counts": changed_days,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="CSV with id,timestamp columns")
    parser.add_argument("--zone", required=True, help="IANA reporting timezone")
    args = parser.parse_args()

    dsn = os.environ.get("CLOCKDRIFT_DSN")
    if not dsn:
        parser.error("Set CLOCKDRIFT_DSN to the PostgreSQL connection string")

    try:
        zone = ZoneInfo(args.zone)
    except (ValueError, ZoneInfoNotFoundError):
        parser.error("Unknown Python timezone. Use an IANA key such as America/Vancouver.")
    try:
        report = compare(read_transactions(args.csv), zone, dsn)
    except psycopg.Error as exc:
        code = f" (SQLSTATE {exc.sqlstate})" if exc.sqlstate else ""
        parser.exit(2, f"clockdrift: PostgreSQL connection or query failed{code}.\n")
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        parser.exit(2, f"clockdrift: {exc}\n")

    json.dump(report, sys.stdout, indent=2)
    print()
    return int(bool(report["moved_transactions"]))


if __name__ == "__main__":
    sys.exit(main())
