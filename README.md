# ClockDrift

Check whether Python and PostgreSQL put the same transactions into the same reporting day. ClockDrift reports which transactions moved and how daily counts change, so you can catch timezone rule differences before a runtime upgrade.

## Try it

Requires Python 3.11+ and a reachable PostgreSQL instance. ClockDrift uses a read-only connection and needs no tables or schema setup. Pass the connection string through `CLOCKDRIFT_DSN`, ideally using your CI secret store. The blocks below use Bash.

```sh
python -m pip install .
export CLOCKDRIFT_DSN='postgresql://user:password@localhost/database'
clockdrift --zone America/Vancouver examples/vancouver.csv
```

Use a CSV with unique transaction IDs and ISO 8601 timestamps that include a UTC offset. The report includes those IDs and timestamps. Use representative synthetic data when publishing CI logs.

## Reproduce a reporting-day mismatch

Run against PostgreSQL with IANA data **2026b or newer** for Vancouver. In the same Python environment, install the older timezone package and force Python to use it by setting an empty `PYTHONTZPATH`.

```sh
python -m pip install tzdata==2025.2
PYTHONTZPATH="" clockdrift --zone America/Vancouver examples/vancouver.csv
```

The 07:30 UTC transaction lands on November 1 in Python and November 2 in PostgreSQL.

| Reporting day | Python count | PostgreSQL count | Delta |
| --- | ---: | ---: | ---: |
| 2026-11-01 | 2 | 1 | -1 |
| 2026-11-02 | 1 | 2 | +1 |

Without the override, Python uses its normal `zoneinfo` lookup, which prefers system timezone files when present. PostgreSQL uses its own active timezone data. For a preflight check, run ClockDrift in the application's Python environment against the intended database.

## Use in CI

Standard output is JSON. Exit code **0** means every date agrees, **1** means at least one transaction moved, and **2** means the check could not run. A swap can move two transactions while leaving daily counts unchanged. The transaction list and exit code will still show the disagreement.

ClockDrift compares Python's `ZoneInfo` conversion and PostgreSQL's `AT TIME ZONE` date bucketing. It reports disagreement and leaves the choice of reporting date to your application.

## Test

```sh
python -m pip install -e . tzdata==2025.2
PYTHONTZPATH="" python -m unittest discover -s tests -v
```

Set `CLOCKDRIFT_DSN` to run the integration tests. Their Vancouver expectations require PostgreSQL with the updated timezone rules described above.
