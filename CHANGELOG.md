# Changelog

## 0.4.0 (2026-12-07)

### Added

- `--python-engine pytz` on `check` and `probe`, and `--engine pytz` on `baseline`, compare pytz's bundled timezone rules instead of `zoneinfo`. Install with `tzskew[pytz]`. Reports show `"library": "pytz"` and pytz's IANA release.
- `tzskew --version`.
- Explicit `check` subcommand. `tzskew --help` lists `check`, `probe` and `baseline`.

### Changed

- PostgreSQL errors show the error type and message, with the password removed, instead of only a SQLSTATE. If the connection string cannot be parsed, only the error type is shown.
- The tzdata package is required only on Windows, at any version. Installing tzskew no longer upgrades the timezone data it measures.
- The Python environment in reports gains a `library` field (`zoneinfo` or `pytz`).

### Fixed

- Works through PgBouncer and other transaction-mode poolers. tzskew sets no startup options and prepares no statements, and runs in one read-only transaction.
- Reporting dates no longer depend on the server's `DateStyle`.
- The source distribution includes `examples/`, which the tests need.

The 0.x form `tzskew --zone ZONE events.csv` still works and runs `check`.

## 0.3.0 (2026-12-07)

Renamed from ClockDrift to tzskew. The `clockdrift` name on PyPI belongs to an unrelated project.

### Added

- `tzskew probe` compares Python and PostgreSQL UTC offsets on a time grid, with no fixture or production data.
- Every report has an `environment` section: Python's timezone source and IANA release, and the PostgreSQL server version. Baselines record it, and comparisons report `before_environment` and `after_environment`.

### Changed

- The package, module and command are `tzskew`. The connection string moves from `CLOCKDRIFT_DSN` to `TZSKEW_DSN`.

Baselines from 0.2.0 still load.

## 0.2.0 (2026-12-06)

### Added

- `baseline capture` and `baseline compare` record reporting dates and replay the same transactions after a runtime or database upgrade.
- Dates can come from Python, PostgreSQL, or an exported pipeline CSV.
- Optional `amount_minor` column. Reports include daily amount changes.
- Changes to the fixture's IDs, instants or amounts are rejected.

## 0.1.0 (2026-12-06)

First release, as ClockDrift. Compares the reporting dates Python and PostgreSQL give timestamped transactions, and reports the transactions and daily counts that move. Emits JSON for CI and exits 1 when any date differs.
