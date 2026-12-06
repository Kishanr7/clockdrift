"""Compare the local reporting dates assigned by Python and PostgreSQL."""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg


# Keep the order of the CSV intact and bind all user inputs as values.
REPORTING_DATES = """
    SELECT ((instant AT TIME ZONE %s)::date)::text
    FROM unnest(%s::timestamptz[]) WITH ORDINALITY AS events(instant, position)
    ORDER BY position
"""


def csv_records(path, headers):
    ids = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, None)
        if header not in headers:
            choices = " or ".join(",".join(fields) for fields in headers)
            raise ValueError(f"CSV header must be {choices}")
        for row in reader:
            line = reader.line_num
            if len(row) != len(header) or not row[0].strip():
                raise ValueError(f"CSV line {line} requires {len(header)} fields and an ID")
            if row[0] in ids:
                raise ValueError(f"Duplicate ID on CSV line {line}")
            ids.add(row[0])
            yield line, row
    if not ids:
        raise ValueError("CSV must contain at least one row")


def read_events(path, *, include_amounts=False):
    headers = [["id", "timestamp"]]
    if include_amounts:
        headers.append(["id", "timestamp", "amount_minor"])
    events = {}
    for line, (transaction_id, timestamp, *amount) in csv_records(path, headers):
        try:
            instant = datetime.fromisoformat(timestamp)
            if instant.utcoffset() is None:
                raise ValueError
            instant = instant.astimezone(UTC)
        except (ValueError, OverflowError):
            raise ValueError(
                f"CSV line {line} requires an ISO 8601 timestamp with an offset"
            ) from None
        if amount and not re.fullmatch(r"[+-]?[0-9]+", amount[0]):
            raise ValueError(f"CSV line {line} requires an integer amount_minor")
        events[transaction_id] = (instant, int(amount[0]) if amount else None)
    return events


def read_transactions(path):
    return [(key, instant) for key, (instant, _) in read_events(path).items()]


def postgres_reporting_dates(transactions, zone, dsn):
    postgres_dates = []
    with psycopg.connect(
        dsn, connect_timeout=5, options="-c default_transaction_read_only=on "
        "-c statement_timeout=15000 -c DateStyle=ISO,YMD"
    ) as connection:
        for start in range(0, len(transactions), 1000):
            batch = transactions[start : start + 1000]
            rows = connection.execute(
                REPORTING_DATES, (zone, [instant for _, instant in batch])
            )
            postgres_dates.extend(day for (day,) in rows)
    return postgres_dates


def compare(transactions, zone, dsn):
    postgres_dates = postgres_reporting_dates(transactions, zone.key, dsn)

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


def fixture_digest(events):
    canonical = [
        (key, instant.isoformat(), amount)
        for key, (instant, amount) in sorted(events.items())
    ]
    data = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def iso_date(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Reporting dates must use YYYY-MM-DD")
    return value


def check_date_ids(dates, events):
    if dates.keys() != events.keys():
        missing = len(events.keys() - dates.keys())
        extra = len(dates.keys() - events.keys())
        raise ValueError(f"Reporting-date IDs differ from the fixture ({missing} missing, {extra} extra)")


def reporting_dates(args, events, zone):
    if args.dates:
        dates = {
            key: iso_date(value)
            for _, (key, value) in csv_records(args.dates, [["id", "reporting_date"]])
        }
        check_date_ids(dates, events)
        return "csv", dates

    if args.engine == "postgres":
        transactions = [(key, instant) for key, (instant, _) in events.items()]
        values = postgres_reporting_dates(transactions, zone, database_dsn())
        return "postgres", dict(zip(events, values, strict=True))

    timezone = ZoneInfo(zone)
    return "python", {
        key: instant.astimezone(timezone).date().isoformat()
        for key, (instant, _) in events.items()
    }


def load_baseline(path):
    snapshot = json.loads(path.read_text(encoding="utf-8-sig"))
    if not (
        isinstance(snapshot, dict)
        and type(snapshot.get("schema_version")) is int
        and snapshot["schema_version"] == 1
        and isinstance(snapshot.get("zone"), str)
        and snapshot.get("source") in ("csv", "python", "postgres")
        and isinstance(snapshot.get("fixture_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", snapshot["fixture_sha256"])
        and isinstance(snapshot.get("dates"), dict)
    ):
        raise ValueError("Invalid or unsupported ClockDrift baseline")
    for value in snapshot["dates"].values():
        iso_date(value)
    return snapshot


def compare_baseline(events, before, after, source):
    old_counts = Counter(before["dates"].values())
    new_counts = Counter(after.values())
    old_amounts, new_amounts = Counter(), Counter()
    moved = []
    has_amounts = next(iter(events.values()))[1] is not None
    for key, (instant, amount) in sorted(events.items()):
        old_day, new_day = before["dates"][key], after[key]
        if has_amounts:
            old_amounts[old_day] += amount
            new_amounts[new_day] += amount
        if old_day != new_day:
            moved.append({
                "id": key,
                "timestamp_utc": instant.isoformat(),
                "before_date": old_day,
                "after_date": new_day,
                **({"amount_minor": amount} if has_amounts else {}),
            })

    changed_days = []
    for day in sorted(old_counts.keys() | new_counts.keys()):
        count_delta = new_counts[day] - old_counts[day]
        amount_delta = new_amounts[day] - old_amounts[day]
        if count_delta or amount_delta:
            summary = {
                "date": day, "before_count": old_counts[day],
                "after_count": new_counts[day], "count_delta": count_delta,
            }
            if has_amounts:
                summary.update(
                    before_amount_minor=old_amounts[day],
                    after_amount_minor=new_amounts[day],
                    amount_delta_minor=amount_delta,
                )
            changed_days.append(summary)

    return {
        "zone": before["zone"],
        "before_source": before["source"],
        "after_source": source,
        "fixture_sha256": before["fixture_sha256"],
        "checked": len(events),
        "moved_transactions": moved,
        "changed_days": changed_days,
    }


def baseline_command(args):
    parser = argparse.ArgumentParser(
        prog="clockdrift baseline", description="Capture or replay reporting dates."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="Write baseline JSON to stdout")
    capture.add_argument("--zone", required=True, help="IANA reporting timezone")
    replay = commands.add_parser("compare", help="Compare a candidate with baseline JSON")
    replay.add_argument("baseline", type=Path, help="JSON from baseline capture")
    for command in (capture, replay):
        command.add_argument("csv", type=Path, help="The same fixture for both runs")
        source = command.add_mutually_exclusive_group()
        source.add_argument("--engine", choices=("python", "postgres"), default="python")
        source.add_argument("--dates", type=Path, help="Pipeline CSV with id,reporting_date")
    options = parser.parse_args(args)

    events = read_events(options.csv, include_amounts=True)
    digest = fixture_digest(events)
    if options.command == "capture":
        # Confirm the label is an IANA timezone even when dates come from a CSV.
        ZoneInfo(options.zone)
        source, dates = reporting_dates(options, events, options.zone)
        return {
            "schema_version": 1, "zone": options.zone, "source": source,
            "fixture_sha256": digest, "dates": dict(sorted(dates.items())),
        }, 0

    before = load_baseline(options.baseline)
    if before["fixture_sha256"] != digest:
        raise ValueError("Fixture differs from baseline. Reuse the same IDs, instants and amounts.")
    check_date_ids(before["dates"], events)
    source, dates = reporting_dates(options, events, before["zone"])
    report = compare_baseline(events, before, dates, source)
    return report, int(bool(report["moved_transactions"]))


def database_dsn():
    dsn = os.environ.get("CLOCKDRIFT_DSN")
    if not dsn:
        raise ValueError("Set CLOCKDRIFT_DSN to the PostgreSQL connection string")
    return dsn


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="For before/after comparisons, run clockdrift baseline --help.",
    )
    try:
        args = sys.argv[1:]
        if args[:1] == ["baseline"] and (len(args) == 1 or args[1] in {
            "capture", "compare", "-h", "--help"
        }):
            report, status = baseline_command(args[1:])
        else:
            parser.add_argument("csv", type=Path, help="CSV with id,timestamp columns")
            parser.add_argument("--zone", required=True, help="IANA reporting timezone")
            options = parser.parse_args(args)
            zone = ZoneInfo(options.zone)
            report = compare(read_transactions(options.csv), zone, database_dsn())
            status = int(bool(report["moved_transactions"]))
    except ZoneInfoNotFoundError:
        parser.exit(2, "clockdrift: Unknown Python timezone. Use an IANA key such as America/Vancouver.\n")
    except psycopg.Error as exc:
        code = f" (SQLSTATE {exc.sqlstate})" if exc.sqlstate else ""
        parser.exit(2, f"clockdrift: PostgreSQL connection or query failed{code}.\n")
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        parser.exit(2, f"clockdrift: {exc}\n")

    json.dump(report, sys.stdout, indent=2)
    print()
    return status


if __name__ == "__main__":
    sys.exit(main())
