# tzskew

Check whether Python and PostgreSQL put the same transactions into the same reporting day. tzskew reports which transactions moved and how daily counts change, so you can catch timezone rule differences before a runtime upgrade.

For pipelines that already produce business dates, compare two Python datasets or two Spark DataFrames by transaction ID. Save the affected rows and use them to decide whether to publish the batch. See [Compare business dates in a pipeline](#compare-business-dates-in-a-pipeline).

tzskew was called ClockDrift up to version 0.2.0. The name changed because `clockdrift` on PyPI belongs to an unrelated project, and because the tool checks timezone rules, not system clocks.

## Try it

`check` and `probe` require Python 3.11+ and a reachable PostgreSQL instance. Each zone uses its own read-only transaction and needs no tables or schema setup. tzskew sets no startup options and prepares no statements, so it also works through PgBouncer in transaction mode. Pass the connection string through `TZSKEW_DSN`, ideally using your CI secret store. Connection and query errors show the database's message with the password removed. If the string cannot be parsed, only the error type is shown, because libpq may quote it. The blocks below use Bash.

```sh
python -m pip install tzskew
export TZSKEW_DSN='postgresql://user:password@localhost/database'
tzskew probe --zone America/Vancouver
```

Install tzskew into the application's own Python environment, so it checks the timezone data the application uses. Installing it never upgrades that data. On Windows, where Python has no system timezone files, it requires the `tzdata` package at any version and leaves an installed one alone.

`probe` needs no data. It samples every 15 minutes from today for two years and compares the UTC offset Python and PostgreSQL apply to each instant. Use `--start`, `--end` (UTC dates, end exclusive) and `--step-minutes` to change the grid. Disagreements come back as spans:

```json
{
  "first_utc": "2026-11-01T09:00:00+00:00",
  "last_utc": "2026-11-09T23:45:00+00:00",
  "python_offset": "-08:00",
  "postgres_offset": "-07:00",
  "samples": 828,
  "samples_on_other_date": 32
}
```

`samples_on_other_date` counts the samples that land on a different local date. A span can have offsets that disagree while every sample keeps its date. That is still a rule difference, and the exit code is still **1**.

A probe can miss a disagreement between samples. For a suspected transition, narrow the date range and set `--step-seconds` (1–86,400). The default limit is 500,000 samples per zone. Use `--max-samples` to set a different budget. The probe reads each grid in batches of 1,000 and retains the disagreement spans. A finer grid increases database work for each zone.

```sh
tzskew probe --zone Europe/Paris --start 2026-10-24 --end 2026-10-26 --step-seconds 1
```

Reports show the spacing in `step_seconds` when using this option. The default and `--step-minutes` continue to report `step_minutes`.

## Several reporting zones

Repeat `--zone` on `check` or `probe` to cover every zone you report in, in one run:

```sh
tzskew probe --zone America/Vancouver --zone Europe/London --zone Asia/Kolkata
```

One zone returns one report. Each `check` or `probe` report for a Python-recognized zone includes `postgres_recognizes_zone`. If PostgreSQL rejects the name, the flag is false, `checked` is zero, and the result lists are empty. The other zones still run. An explicitly requested name unknown to Python exits **2** before connecting. A PostgreSQL baseline needs reporting dates, so an unsupported name exits **2** for capture or compare.

Multi-zone output contains `zones`, `reports` and `summary`. Explicit names keep their input order. The summary counts total zones, zones that agree and zones that disagree. The disagreement count includes all names in `postgres_unrecognized`, `python_unrecognized` and `disagreeing`. The last list contains recognized zones with differing offsets (probe) or moved transactions (check).

To inventory all names, run:

```sh
tzskew probe --zone all --start 2026-12-08
```

Use `all` by itself on `probe`. It sorts the union of names from the selected Python engine and PostgreSQL's `pg_timezone_names`, excluding `localtime` and `posixrules`. The inventory tries every remaining Python name in PostgreSQL. Names the server accepts only as abbreviations are probed and carry `environment.postgres.timezone_abbreviation`. Rejected names get `postgres_recognizes_zone: false`. PostgreSQL catalog names unknown to Python get `{"zone": "...", "python_recognizes_zone": false}`.

Inventory mode defaults to a 60-minute step. Explicit zones default to 15 minutes. Use `--step-minutes` or `--step-seconds` to override either default. Before sampling, inventory mode prints one estimate to stderr based on the full list of names. The actual sample count can be lower when a name is unsupported. Stdout contains the JSON report.

## Check your own transactions

```sh
tzskew check --zone America/Vancouver examples/vancouver.csv
```

Use a CSV with unique transaction IDs and ISO 8601 timestamps that include a UTC offset. The report includes those IDs and timestamps. Use representative synthetic data when publishing CI logs. Leap seconds (`23:59:60`) are rejected, because Python datetimes cannot represent them.

Supply fractions on seconds, with values exactly representable in microseconds. Extra trailing zeros are accepted. `check` compares dates in batches. The validated fixture and the reports for all requested zones still need to fit in memory. Baseline capture and comparison also hold the fixture and snapshot in memory.

The shorter `tzskew --zone ZONE events.csv` also runs `check`. A CSV file named `check`, `probe` or `baseline` needs the explicit form, such as `tzskew check --zone ZONE probe`.

A fixture only finds disagreements at the instants it contains. Transactions from last month will not show a rule change that starts next month, so run `probe` across the dates you will report on.

## Compare business dates in a pipeline

Read the same batch on both sides, using the business dates each system actually produced. For example, read approved dates from PostgreSQL over JDBC and candidate dates from staged Parquet using your existing Spark session.

```python
from tzskew import compare_spark_dates

reference = spark.read.jdbc(jdbc_url, "reporting.approved_batch", properties=jdbc_properties)
candidate = spark.read.parquet(staged_batch_path)
issues = compare_spark_dates(
    reference, candidate,
    id_col="transaction_id", candidate_id="event_id",
    reference_date="approved_date", candidate_date="business_date",
)

# Supply a fresh path per run. Gate on the exact output saved.
issues.write.parquet(audit_run_path)
if not spark.read.parquet(audit_run_path).isEmpty():
    raise RuntimeError(f"Business-date validation failed. Review {audit_run_path}")
# Publish the validated batch here.
```

`compare_spark_dates` returns a lazy Spark DataFrame with one row per affected ID. Defaults are `id` and `business_date` on both sides. ID columns must have the same string or integral Spark type. Both date columns must have `DateType`. Derive each side's dates using its actual session settings and business cutoff. The comparison uses Spark SQL expressions and works with any two DataFrames. Install plain `tzskew` on clusters with PySpark already installed, or `tzskew[spark]` for a standalone PySpark environment.

| Output | Meaning |
| --- | --- |
| `id`, `reference_date`, `candidate_date` | A date is populated when that side has exactly one row with a known date. |
| `reference_count`, `candidate_count` | Number of input rows with this ID on each side. |
| `reason` | First applicable issue in order: `invalid_id` (null or blank), `duplicate_id`, `missing_reference`, `missing_candidate`, `null_date`, `date_changed`. |

Agreement gives zero issues. Two empty inputs also agree, so check expected batch volume separately if required. Join `date_changed` IDs to the amounts in the staged batch to quantify their impact. Reconcile missing and duplicate keys separately.

### Python API

```python
from datetime import UTC, date, datetime
from tzskew import check_events, compare_dates

# Compare dates already calculated by any two systems.
approved = [("txn-2", date(2026, 11, 1))]
actual = [("txn-2", date(2026, 11, 2))]
issues = compare_dates(approved, actual)
assert issues[0]["reason"] == "date_changed"

# Compare Python's timezone conversion with PostgreSQL on the same timestamps.
events = [("txn-2", datetime(2026, 11, 2, 7, 30, tzinfo=UTC))]
report = check_events(events, zone="America/Vancouver")  # reads TZSKEW_DSN
if not report["postgres_recognizes_zone"] or report["moved_transactions"]:
    raise RuntimeError("Reporting zone or transaction dates differ between Python and PostgreSQL")
```

`compare_dates(reference, candidate)` accepts iterables of `(id, date)` pairs and returns an in-memory list with the same issue fields as the Spark API. Use one integer or string ID type across both inputs and `datetime.date` values or `None`. Issue order is unspecified. Neither business-date API needs a database connection of its own.

`check_events` validates a nonempty iterable of unique, nonblank string IDs and aware datetimes, normalizes the timestamps to UTC, and returns the CLI `check` report as a dictionary. Pass `dsn=` to supply a connection string or `library="pytz"` to select pytz. Database failures raise `RuntimeError`.

## Reproduce a reporting-day mismatch

The examples below use the fixtures in [`examples/`](https://github.com/Kishanr7/tzskew/tree/main/examples). Run them from a clone of the repository, or download the CSV files.

Run against PostgreSQL with IANA data **2026b or newer** for Vancouver. In the same Python environment, install the older timezone package and force Python to use it by setting an empty `PYTHONTZPATH`.

```sh
python -m pip install tzdata==2025.2
PYTHONTZPATH="" tzskew check --zone America/Vancouver examples/vancouver.csv
```

The 07:30 UTC transaction lands on November 1 in Python and November 2 in PostgreSQL.

| Reporting day | Python count | PostgreSQL count | Delta |
| --- | ---: | ---: | ---: |
| 2026-11-01 | 2 | 1 | -1 |
| 2026-11-02 | 1 | 2 | +1 |

Without the override, Python uses its normal `zoneinfo` lookup, which prefers system timezone files when present. PostgreSQL uses its own active timezone data. For a preflight check, run tzskew in the application's Python environment against the intended database.

## Which timezone data was compared

Every report has an `environment` section, so a failure says which side to update.

- **Python:** `tz_source` is the system directory `zoneinfo` loaded the zone from, or `tzdata package`. `iana_version` is the IANA release, read from the package or from the directory's `tzdata.zi` or `+VERSION` file. It is `null` when the directory records no release.
- **PostgreSQL:** `server_version` is the server build. PostgreSQL has no SQL function that returns its IANA release. Distribution builds, including the official Docker images, usually read the operating system's tzdata, so update that package rather than PostgreSQL itself.

For a short zone name, `environment.postgres.timezone_abbreviation` records the matching entry in the server's active abbreviation table, when present. PostgreSQL can interpret `CET` as a fixed offset while Python applies summer time. Use the exact name your application uses to reproduce its behavior, or a geographic zone such as `Europe/Paris` to compare regional rules. The diagnostic leaves exit codes unchanged.

To decide which reporting dates are correct for your business, compare each engine against approved dates using `baseline capture --dates` and `baseline compare --engine`.

## pytz and other timezone libraries

pytz bundles its own copy of the IANA rules, separate from `zoneinfo`, and is a common source of skew in older Django and pandas code. If your reporting code uses it, install `tzskew[pytz]` and pass `--python-engine pytz` to `check` or `probe`, or `--engine pytz` to `baseline`. The environment shows `"library": "pytz"` and the bundled IANA release by default. With `PYTZ_TZDATADIR` set, it reports the selected directory and the release recorded there, if available.

Other libraries, such as dateutil, are not built in. Export their dates and compare them with `--dates` (below).

## Use in CI

Standard output is JSON. For `check` and `probe`, **0** means all requested zones and samples agree. Exit **1** means a zone is missing on one side, a transaction moved reporting day, or a probe found an offset mismatch. Exit **2** means invalid input or another error prevented the run. A swap can move two transactions while leaving daily counts unchanged. The transaction list and exit code will still show the disagreement.

tzskew compares Python's `ZoneInfo` conversion and PostgreSQL's `AT TIME ZONE` date bucketing. It reports disagreement and leaves the choice of reporting date to your application.

## Compare reporting dates before and after an upgrade

Capture the dates in the current environment, then replay the same fixture in the candidate environment. Keep the baseline JSON and the fixture together as CI artifacts. A comparison exits **1** if any transaction changes reporting date, even if daily totals still balance. Exit **2** means the comparison could not run.

```sh
tzskew baseline capture --zone America/Vancouver events.csv > baseline.json
tzskew baseline compare baseline.json events.csv
```

The default source is the current Python environment's `zoneinfo`. Use `--engine pytz` for pytz, or `--engine postgres` with `TZSKEW_DSN` to capture or replay a PostgreSQL environment. To test your own reporting logic, export one row per fixture ID with columns `id,reporting_date` and dates in `YYYY-MM-DD` format, then pass `--dates path/to/report.csv` to either command.

The baseline stores the capturing environment, and the comparison reports `before_environment` and `after_environment`. Baselines from ClockDrift 0.2.0 still load; their `before_environment` is `null`.

The fixture accepts `id,timestamp` or `id,timestamp,amount_minor`. The optional amount is a signed integer in a single currency's minor units, such as cents. The report includes moved transactions, daily count deltas and, if provided, daily amount deltas. tzskew rejects changes to fixture IDs, normalized UTC instants or amounts. Reordering rows and expressing the same instant with a different offset are allowed.

To reproduce the Vancouver upgrade using the two sources, reuse the older Python and updated PostgreSQL setup above.

```sh
PYTHONTZPATH="" tzskew baseline capture --zone America/Vancouver examples/vancouver-amounts.csv > baseline.json
tzskew baseline compare baseline.json examples/vancouver-amounts.csv --engine postgres
```

The sample moves one transaction and 25,000 cents from November 1 to November 2. Its overall transaction count and amount stay the same.

## Test

```sh
python -m pip install -e . tzdata==2025.2 pytz==2025.2
PYTHONTZPATH="" python -m unittest discover -s tests -v
```

Set `TZSKEW_DSN` to run the integration tests. Their Vancouver expectations require PostgreSQL with the updated timezone rules described above.

CI pins the Linux/amd64 PostgreSQL image by digest in [.github/workflows/test.yml](.github/workflows/test.yml). A rebuilt image can include newer Debian timezone data and change the expected disagreements or spans. Review and update the digest and timezone-dependent test expectations together in the same PR.
