"""Compare the business dates already produced by two data sources."""

from collections.abc import Iterable
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pyspark.sql import DataFrame


DateRow = tuple[int | str | None, date | None]


def compare_dates(reference: Iterable[DateRow], candidate: Iterable[DateRow]) -> list[dict]:
    """Return one issue per affected ID from two in-memory streams of (ID, date).

    Both inputs must use the same ID type (integer or string). Null/blank IDs,
    duplicates, missing IDs and null dates are reported alongside date changes.
    """
    id_type = None

    def index(rows):
        nonlocal id_type
        indexed = {}
        for key, day in rows:
            if key is not None:
                if type(key) not in (int, str) or (id_type is not None and type(key) != id_type):
                    raise TypeError("Both sources must use one ID type: integer or string")
                id_type = type(key)
            if day is not None and type(day) is not date:
                raise TypeError("Expected a datetime.date or None for the business date")
            count = indexed.get(key, (0, None))[0] + 1
            indexed[key] = (count, day if count == 1 else None)
        return indexed

    before, after = index(reference), index(candidate)
    issues = []
    for key in before.keys() | after.keys():
        left, old_date = before.get(key, (0, None))
        right, new_date = after.get(key, (0, None))
        if key is None or (isinstance(key, str) and not key.strip()):
            reason = "invalid_id"
        elif left > 1 or right > 1:
            reason = "duplicate_id"
        elif not left:
            reason = "missing_reference"
        elif not right:
            reason = "missing_candidate"
        elif old_date is None or new_date is None:
            reason = "null_date"
        elif old_date != new_date:
            reason = "date_changed"
        else:
            continue
        issues.append(dict(id=key, reference_date=old_date, candidate_date=new_date,
                           reference_count=left, candidate_count=right, reason=reason))
    return issues


def compare_spark_dates(reference: "DataFrame", candidate: "DataFrame", *,
                        id_col: str = "id", reference_date: str = "business_date",
                        candidate_date: str = "business_date",
                        candidate_id: str | None = None) -> "DataFrame":
    """Return a lazy Spark DataFrame of issues with the same columns as compare_dates.

    Date columns must have DateType. ID types must match. All grouping and
    comparisons use Spark SQL expressions; the caller controls execution and writes.
    """
    from pyspark.sql import functions as F
    from pyspark.sql.types import DateType, IntegralType, StringType

    right_id = id_col if candidate_id is None else candidate_id

    def project(frame, key, day, source):
        for name in (key, day):
            if frame.columns.count(name) != 1:
                raise ValueError(f"{source} must contain exactly one column named {name!r}")
        key_type = frame.schema[key].dataType
        if not isinstance(key_type, (StringType, IntegralType)):
            raise TypeError(f"{source} ID must be a string or integer")
        if not isinstance(frame.schema[day].dataType, DateType):
            raise TypeError(f"{source} business date must have DateType")
        # Quoting makes source field names containing dots or backticks literal.
        def column(name):
            return F.col("`" + name.replace("`", "``") + "`")
        return key_type, frame.select(column(key).alias("id"), column(day).alias("day"),
                                      F.lit(source).alias("source"))

    key_type, left = project(reference, id_col, reference_date, "reference")
    other_type, right = project(candidate, right_id, candidate_date, "candidate")
    if key_type != other_type:
        raise TypeError("Reference and candidate ID columns must have the same Spark type")

    # One group per ID prevents a many-to-many join when either source has duplicates.
    aggregates = []
    for source in ("reference", "candidate"):
        on_side = F.col("source") == source
        aggregates.extend([
            F.count(F.when(on_side, 1)).alias(f"{source}_count"),
            F.min(F.when(on_side, F.col("day"))).alias(f"{source}_date"),
        ])
    grouped = left.unionByName(right).groupBy("id").agg(*aggregates)
    old_count, new_count = F.col("reference_count"), F.col("candidate_count")
    old_date, new_date = F.col("reference_date"), F.col("candidate_date")
    invalid_id = F.col("id").isNull()
    if isinstance(key_type, StringType):
        # Python str.strip() also treats U+001C through U+001F as whitespace.
        invalid_id = invalid_id | F.col("id").rlike(r"(?U)^[\s\u001c-\u001f]*$")
    reason = (F.when(invalid_id, "invalid_id")
               .when((old_count > 1) | (new_count > 1), "duplicate_id")
               .when(old_count == 0, "missing_reference")
               .when(new_count == 0, "missing_candidate")
               .when(old_date.isNull() | new_date.isNull(), "null_date")
               .when(old_date != new_date, "date_changed"))
    return grouped.select(
        "id", F.when(old_count == 1, old_date).alias("reference_date"),
        F.when(new_count == 1, new_date).alias("candidate_date"),
        "reference_count", "candidate_count", reason.alias("reason"),
    ).where(F.col("reason").isNotNull())
