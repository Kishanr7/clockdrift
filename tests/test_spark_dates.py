import os
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from tzskew import compare_dates, compare_spark_dates

try:
    from pyspark.sql import SparkSession
except ImportError:
    SparkSession = None


@unittest.skipUnless(SparkSession, "Install pyspark to run the Spark tests")
class SparkDateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        builder = (SparkSession.builder.master("local[2]").appName("tzskew-tests")
                   .config("spark.ui.enabled", "false").config("spark.sql.shuffle.partitions", "2"))
        if jar := os.getenv("TZSKEW_TEST_JDBC_JAR"):
            builder = builder.config("spark.jars", jar)
        cls.spark = builder.getOrCreate()
        cls.addClassCleanup(cls.spark.stop)

    def test_distributed_results_match_python_including_bad_keys(self):
        day, later = date(2026, 11, 1), date(2026, 11, 2)
        control_keys = [(key, day) for key in ("\x1c", "\x1d", "\x1e", "\x1f", "\x1c \t\x1f", "\x1cvalid")]
        before = [("same", day), ("change", day), ("lost", day), ("dup", day), ("dup", later),
                  ("null", None), (None, day), ("\t ", later), *control_keys]
        after = [("same", day), ("change", later), ("new", later), ("dup", later),
                 ("null", None), (None, later), ("\t ", later), *control_keys]
        left = self.spark.createDataFrame(before, "`event.id` string, d date")
        right = self.spark.createDataFrame(after, "key string, business_date date")
        issues = compare_spark_dates(left, right, id_col="event.id", candidate_id="key",
                                     reference_date="d")
        self.assertCountEqual([r.asDict() for r in issues.collect()], compare_dates(before, after))
        self.assertTrue(compare_spark_dates(right.limit(0), right.limit(0), id_col="key").isEmpty())

    def test_validates_schema(self):
        source = self.spark.sql("SELECT 1 AS id, DATE '2026-11-01' AS business_date")
        for other, error in [(source.drop("id"), ValueError),
                             (source.selectExpr("cast(id as string) AS id", "business_date"), TypeError),
                             (source.selectExpr("id", "cast(business_date as timestamp) AS business_date"), TypeError)]:
            with self.assertRaises(error):
                compare_spark_dates(source, other)

    @unittest.skipUnless(os.getenv("TZSKEW_TEST_JDBC_URL"), "Provide a PostgreSQL JDBC test database")
    def test_parquet_against_postgres_and_write_affected_ids(self):
        from psycopg.conninfo import conninfo_to_dict
        params = conninfo_to_dict(os.environ["TZSKEW_DSN"])
        reference = (self.spark.read.format("jdbc").option("url", os.environ["TZSKEW_TEST_JDBC_URL"])
                     .option("user", params["user"]).option("password", params["password"])
                     .option("driver", "org.postgresql.Driver")
                     .option("query", "SELECT 'sale' AS id, DATE '2026-11-01' AS business_date").load())
        with TemporaryDirectory() as directory:
            candidate_path, issue_path = (str(Path(directory, name)) for name in ("sales", "issues"))
            self.spark.sql("SELECT 'sale' AS id, DATE '2026-11-02' AS business_date").write.parquet(candidate_path)
            issues = compare_spark_dates(reference, self.spark.read.parquet(candidate_path))
            issues.write.parquet(issue_path)
            stored = self.spark.read.parquet(issue_path)
            self.assertFalse(stored.isEmpty())
            self.assertEqual([(r.id, r.reason) for r in stored.collect()], [("sale", "date_changed")])
