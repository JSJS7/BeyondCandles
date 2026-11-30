import hashlib
import unittest
from datetime import date
from decimal import Decimal
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

from app.data_pipeline.sec import fact_differences
from app.data_pipeline.sec_cache import SecAccessDenied, cache_response, fetch
from app.data_pipeline.sec_facts import cover_share_facts, extract_facts, period_kind
from app.data_pipeline.validation import validate_price
from app.data_pipeline.verification import fingerprint


class FactDifferenceTests(unittest.TestCase):
    def fact(self, accession="A1", value="10", eligible=True):
        return {
            "source_cik": "0000000001",
            "metric": "revenue",
            "taxonomy": "us-gaap",
            "tag": "Revenues",
            "unit": "USD",
            "period_start": date(2020, 1, 1),
            "period_end": date(2020, 12, 31),
            "accession": accession,
            "value": Decimal(value),
            "history_eligible": eligible,
        }

    def test_equal_facts_have_no_differences(self):
        """Extra database columns and numeric padding are not differences."""
        stored = dict(self.fact(value="10.0000000000"), id=7, company_id=1)

        differences = fact_differences([self.fact()], [stored])

        self.assertEqual(differences, {"missing": [], "unexpected": [], "changed": []})

    def test_each_kind_of_difference_is_reported(self):
        """A changed value, a missing row and an unexpected row are told apart."""
        expected = [self.fact("A1"), self.fact("A2")]
        stored = [self.fact("A1", value="11"), self.fact("A3")]

        differences = fact_differences(expected, stored)

        self.assertEqual([key[-1] for key in differences["changed"]], ["A1"])
        self.assertEqual([key[-1] for key in differences["missing"]], ["A2"])
        self.assertEqual([key[-1] for key in differences["unexpected"]], ["A3"])

    def test_history_membership_is_compared(self):
        """A rule change without a new import leaves history_eligible outdated."""
        differences = fact_differences([self.fact()], [self.fact(eligible=False)])

        self.assertEqual(len(differences["changed"]), 1)


class PriceTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            "Open": "10",
            "High": "12",
            "Low": "9",
            "Close": "11",
            "Adj Close": "5",
            "Volume": "100",
        }

    def test_adjusted_close_is_independent_of_raw_envelope(self):
        """Accept adjusted close below the raw daily low and preserve its value."""
        validated_row = validate_price(self.row)
        adjusted_close = validated_row[4]

        self.assertEqual(adjusted_close, "5")

    def test_invalid_inputs_are_rejected(self):
        """Reject missing, non-finite, negative, fractional-volume and invalid OHLC values."""
        invalid_values = (
            ("Open", ""),
            ("Close", "NaN"),
            ("Low", "-1"),
            ("High", "10"),
            ("Volume", "-1"),
            ("Volume", "1.1"),
            ("Close", "Infinity"),
        )

        for column, value in invalid_values:
            with self.subTest(column=column, value=value):
                invalid_row = self.row.copy()
                invalid_row[column] = value

                with self.assertRaises(ValueError):
                    validate_price(invalid_row)

    def test_vendor_fractional_precision_is_preserved(self):
        """Keep all source decimal digits instead of rounding the adjusted price."""
        self.row["Adj Close"] = "0.12656955420970917"

        validated_row = validate_price(self.row)
        adjusted_close = validated_row[4]

        self.assertEqual(adjusted_close, self.row["Adj Close"])

    def test_fingerprint_ignores_decimal_padding(self):
        """Treat equivalent CSV and database date/number representations as equal."""
        csv_row = ["AAPL", "2020-01-02", "1.000"]
        database_row = ["AAPL", date(2020, 1, 2), Decimal("1")]

        csv_fingerprint = fingerprint(csv_row)
        database_fingerprint = fingerprint(database_row)

        self.assertEqual(csv_fingerprint, database_fingerprint)

    def test_fingerprint_keeps_all_decimal_digits(self):
        """Detect a change past Decimal's default precision of 28 significant digits."""
        original = ["TEST", "2020-01-02", "1234567890123.123456789012345678"]
        changed = ["TEST", "2020-01-02", "1234567890123.123456789012345679"]

        self.assertNotEqual(fingerprint(original), fingerprint(changed))


class VerifyDbPriceTests(unittest.TestCase):
    """K21: verify-db must compare every stored price, not only the number of rows."""

    def run_verification(self, stored_close):
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool

        from app.data_pipeline.verification import verify_db
        from app.models import Company, DailyPrice
        from app.models.base import Base

        database = create_engine("sqlite://", poolclass=StaticPool)
        Base.metadata.create_all(database)
        with database.begin() as connection:
            connection.execute(
                Company.__table__.insert(),
                {
                    "id": 1,
                    "ticker": "TEST",
                    "name": "Test",
                    "exchange": "NYSE",
                    "currency": "USD",
                },
            )
            connection.execute(
                DailyPrice.__table__.insert(),
                {
                    "company_id": 1,
                    "date": date(2020, 1, 2),
                    "open": Decimal(10),
                    "high": Decimal(12),
                    "low": Decimal(9),
                    "close": Decimal(stored_close),
                    "adjusted_close": Decimal(5),
                    "volume": 100,
                },
            )
        with TemporaryDirectory(prefix="beyondcandles-verify-test-") as directory:
            prepared = Path(directory) / "prices.csv"
            prepared.write_text(
                "ticker,date,open,high,low,close,adjusted_close,volume\n"
                "TEST,2020-01-02,10,12,9,11,5,100\n",
                encoding="utf-8",
            )
            summary = {"prices": 1}
            with (
                patch(
                    "app.data_pipeline.verification.validate_prices",
                    return_value=(prepared, None, summary),
                ),
                patch("app.database.engine", database),
            ):
                try:
                    verify_db()
                except ValueError as error:
                    return str(error)
                finally:
                    database.dispose()
        return None

    def test_a_changed_price_fails_although_the_row_count_matches(self):
        message = self.run_verification(stored_close="11.5")

        self.assertEqual(message, "Stored price data does not match validated source")

    def test_equal_prices_pass_the_price_comparison(self):
        """The next check, 200 companies, stops this one-company fixture instead."""
        message = self.run_verification(stored_close="11")

        self.assertEqual(message, "Stored company count differs from 200")


class SecTests(unittest.TestCase):
    def body(self) -> dict[str, Any]:
        """Build SEC-like data with one repeated fact and a later correction."""
        original = {
            "start": "2020-01-01",
            "end": "2020-12-31",
            "filed": "2021-02-01",
            "val": 100,
            "accn": "original",
            "form": "10-K",
            "fp": "FY",
        }

        repeated = original.copy()
        repeated["frame"] = "CY2020"

        corrected = original.copy()
        corrected["val"] = 95
        corrected["filed"] = "2022-02-01"
        corrected["accn"] = "later"

        return {
            "facts": {
                "us-gaap": {
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [original, repeated, corrected],
                        },
                    },
                },
            },
        }

    def test_download_repairs_a_corrupted_cache_file(self):
        """Replace corrupt cached bytes when a fresh response has the expected hash."""
        downloaded = b'{"cik": 320193}'
        digest = hashlib.sha256(downloaded).hexdigest()
        with TemporaryDirectory(prefix="beyondcandles-cache-test-") as directory:
            cache = Path(directory)
            cached_file = cache / f"{digest}.json"
            cached_file.write_bytes(b"interrupted download")

            with (
                patch("app.data_pipeline.sec_cache.CACHE", cache),
                patch("app.data_pipeline.sec_cache.fetch", return_value=downloaded),
            ):
                result = cache_response(
                    "https://example.com/facts.json", "BeyondCandles test"
                )

            self.assertEqual(cached_file.read_bytes(), downloaded)
            self.assertEqual(result["sha256"], digest)

    def test_corrections_keep_both_filing_versions_and_deduplicate_frames(self):
        """Remove a repeated frame but retain both original and corrected filings."""
        facts, _ = extract_facts(self.body())

        reported_values = {fact["value"] for fact in facts}
        filing_dates = {fact["filed"] for fact in facts}
        expected_values = {Decimal(100), Decimal(95)}
        expected_filing_dates = {date(2021, 2, 1), date(2022, 2, 1)}

        self.assertEqual(len(facts), 2)
        self.assertEqual(reported_values, expected_values)
        self.assertEqual(filing_dates, expected_filing_dates)

    def test_conflicting_values_in_same_filing_stop_import(self):
        """Reject two different values for the same fact in the same filing."""
        body = self.body()
        reported_facts = body["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
        repeated_fact = reported_facts[1]
        repeated_fact["val"] = 99

        with self.assertRaises(ValueError):
            extract_facts(body)

    def test_missing_metrics_are_not_synthesized(self):
        """Return only reported net income; do not invent missing metrics as zero."""
        facts, _ = extract_facts(self.body())
        reported_metrics = {fact["metric"] for fact in facts}

        self.assertEqual(reported_metrics, {"net_income"})

    def test_quarters_ytd_and_annual_are_separate(self):
        """Distinguish quarters, cumulative periods, annual totals and instant facts."""
        start = date(2020, 1, 1)
        self.assertEqual(period_kind(start, date(2020, 3, 31)), "quarter")
        self.assertEqual(period_kind(start, date(2020, 6, 30)), "six_months_ytd")
        self.assertEqual(period_kind(start, date(2020, 9, 30)), "nine_months_ytd")
        self.assertEqual(period_kind(start, date(2020, 12, 31)), "annual")
        self.assertEqual(period_kind(start, start, True), "instant")

    def test_annual_period_lasts_330_to_380_days(self):
        """K21: a year of 329 days is no annual period; both limits count. The lower
        limit keeps 10.5-month transition periods out of the annual table."""
        start = date(2020, 1, 1)

        def ending_after(days):
            return date.fromordinal(start.toordinal() + days - 1)

        self.assertEqual(period_kind(start, ending_after(329)), "other_duration")
        self.assertEqual(period_kind(start, ending_after(330)), "annual")
        self.assertEqual(period_kind(start, ending_after(380)), "annual")
        self.assertEqual(period_kind(start, ending_after(381)), "other_duration")

    def test_fact_filed_before_its_period_ended_stops_the_import(self):
        """K21: a report cannot state a year before it ends, so such a date is a source
        error that would put knowledge before its time; it is not stored."""
        body = self.body()
        reported_facts = body["facts"]["us-gaap"]["NetIncomeLoss"]["units"]["USD"]
        reported_facts[0]["filed"] = "2020-12-30"
        reported_facts[1]["filed"] = "2020-12-30"

        with self.assertRaises(ValueError):
            extract_facts(body)

    def test_unknown_identity_is_not_accepted_by_name_guessing(self):
        """Reject an Apple name match when SEC does not confirm the AAPL ticker."""
        from app.data_pipeline.identifiers import verify_submission

        approved_entry = {"cik": "0000320193", "evidence": None}
        unconfirmed_company = {
            "cik": 320193,
            "name": "Apple",
            "tickers": [],
        }

        with self.assertRaises(ValueError):
            verify_submission("AAPL", approved_entry, unconfirmed_company)

    def test_access_denial_is_a_distinct_error_without_retries(self):
        """HTTP 403 raises SecAccessDenied at once, so concurrent downloads can stop.

        Download workers used to detect a denial by searching the message text;
        a reworded message would then have let the remaining workers continue.
        """
        denied = HTTPError("https://www.sec.gov/x", 403, "Forbidden", Message(), None)

        with (
            patch("app.data_pipeline.sec_cache.urlopen", side_effect=denied) as request,
            patch("app.data_pipeline.sec_cache.sleep"),
        ):
            with self.assertRaises(SecAccessDenied):
                fetch("https://www.sec.gov/x", "Test agent test@example.com")

        self.assertEqual(request.call_count, 1)

    def test_temporary_server_error_is_not_an_access_denial(self):
        """A repeated HTTP 503 fails as an ordinary error, not as SEC blocking access."""
        unavailable = HTTPError(
            "https://www.sec.gov/x", 503, "Unavailable", Message(), None
        )

        with (
            patch(
                "app.data_pipeline.sec_cache.urlopen", side_effect=unavailable
            ) as request,
            patch("app.data_pipeline.sec_cache.sleep"),
        ):
            with self.assertRaises(ValueError) as raised:
                fetch("https://www.sec.gov/x", "Test agent test@example.com")

        self.assertNotIsInstance(raised.exception, SecAccessDenied)
        self.assertEqual(request.call_count, 3)


def annual_fact(start, end, filed, accession, value=1):
    return {
        "start": start,
        "end": end,
        "filed": filed,
        "val": value,
        "accn": accession,
        "form": "10-K",
    }


def cover_fact(end, filed, accession, value, form="10-K"):
    return {
        "end": end,
        "filed": filed,
        "val": value,
        "accn": accession,
        "form": form,
        "fp": "FY",
    }


def company_with_covers(covers, annual_facts):
    return {
        "facts": {
            "dei": {
                "EntityCommonStockSharesOutstanding": {"units": {"shares": covers}}
            },
            "us-gaap": {"NetIncomeLoss": {"units": {"USD": annual_facts}}},
        },
    }


class CoverShareFactTests(unittest.TestCase):
    def test_cover_count_belongs_to_the_year_its_report_is_for(self):
        """M47: the cover count of a 10-K becomes a fact of the report's own fiscal
        year, the latest annual period it states, not of the earlier years it repeats."""
        body = company_with_covers(
            [cover_fact("2019-02-28", "2019-03-18", "k2018", 544910125)],
            [
                annual_fact("2018-01-01", "2018-12-31", "2019-03-18", "k2018"),
                annual_fact("2017-01-01", "2017-12-31", "2019-03-18", "k2018"),
            ],
        )

        [fact] = cover_share_facts(body)

        self.assertEqual(fact["metric"], "shares_outstanding")
        self.assertEqual(fact["taxonomy"], "dei")
        self.assertEqual(
            (fact["period_start"], fact["period_end"]),
            (date(2018, 1, 1), date(2018, 12, 31)),
        )
        self.assertEqual(fact["period_kind"], "annual")
        self.assertEqual(fact["value"], Decimal(544910125))
        self.assertEqual(fact["filed"], date(2019, 3, 18))

    def test_forecast_period_does_not_become_the_reports_year(self):
        """PG's 10-K for FY2019 also states tax benefits expected in FY2020; a period
        ending after the filing is a forecast, not the year of the report."""
        body = company_with_covers(
            [cover_fact("2019-07-31", "2019-08-06", "k2019", 2500)],
            [
                annual_fact("2018-07-01", "2019-06-30", "2019-08-06", "k2019"),
                annual_fact("2019-07-01", "2020-06-30", "2019-08-06", "k2019"),
            ],
        )

        [fact] = cover_share_facts(body)

        self.assertEqual(fact["period_end"], date(2019, 6, 30))

    def test_latest_cover_day_up_to_the_filing_counts(self):
        """ADSK's 2020 report tags a count of 31.07.2019 beside the cover's 13.03.2020;
        a day after the filing cannot be its cover."""
        body = company_with_covers(
            [
                cover_fact("2019-07-31", "2020-03-19", "k2020", 219800000),
                cover_fact("2020-03-13", "2020-03-19", "k2020", 219521425),
                cover_fact("2020-04-30", "2020-03-19", "k2020", 1),
            ],
            [annual_fact("2019-02-01", "2020-01-31", "2020-03-19", "k2020")],
        )

        [fact] = cover_share_facts(body)

        self.assertEqual(fact["value"], Decimal(219521425))

    def test_two_counts_on_one_cover_day_stop_the_import(self):
        """Two different counts for the same day leave no way to choose one."""
        body = company_with_covers(
            [
                cover_fact("2020-03-13", "2020-03-19", "k2020", 100),
                cover_fact("2020-03-13", "2020-03-19", "k2020", 200),
            ],
            [annual_fact("2019-02-01", "2020-01-31", "2020-03-19", "k2020")],
        )

        with self.assertRaises(ValueError):
            cover_share_facts(body)

    def test_cover_without_a_year_or_outside_the_window_is_left_out(self):
        """An amendment of the cover alone states no year; a quarterly cover and a year
        before the window give no fact either."""
        body = company_with_covers(
            [
                cover_fact("2021-03-01", "2021-03-05", "cover_only", 10, form="10-K/A"),
                cover_fact("2021-04-20", "2021-04-25", "q1", 10, form="10-Q"),
                cover_fact("2014-02-15", "2014-02-25", "k2013", 10),
            ],
            [
                annual_fact("2020-01-01", "2020-12-31", "2021-04-25", "q1"),
                annual_fact("2013-01-01", "2013-12-31", "2014-02-25", "k2013"),
            ],
        )

        self.assertEqual(cover_share_facts(body), [])


class CommandLineErrorTests(unittest.TestCase):
    def run_failing_command(self, error):
        from contextlib import redirect_stderr
        from io import StringIO

        from app.data_pipeline.__main__ import main

        stderr = StringIO()
        with (
            patch("sys.argv", ["data_pipeline", "inspect-db"]),
            patch("app.data_pipeline.verification.inspect_db", side_effect=error),
            redirect_stderr(stderr),
        ):
            exit_code = main()
        return exit_code, stderr.getvalue()

    def test_database_error_hides_driver_details(self):
        """A database failure exits with 1 and never prints the driver message."""
        from sqlalchemy.exc import OperationalError

        error = OperationalError("SELECT 1", {}, Exception("password=secret"))

        exit_code, message = self.run_failing_command(error)

        self.assertEqual(exit_code, 1)
        self.assertIn("OperationalError", message)
        self.assertNotIn("secret", message)

    def test_programming_error_keeps_its_traceback(self):
        """An unexpected bug propagates instead of being reduced to its class name.

        Previously every exception was printed only as its type, which hid the
        failing line of a programming error.
        """
        with self.assertRaises(TypeError):
            self.run_failing_command(TypeError("unexpected argument"))

    def test_every_listed_command_has_its_own_branch(self):
        """Each command the parser accepts is dispatched by name (N192).

        The last branch used to be a bare else running verify-db, so a command added to
        the list but not to run_command would have verified the database instead.
        """
        import ast
        import inspect

        from app.data_pipeline import __main__ as pipeline

        tree = ast.parse(inspect.getsource(pipeline.run_command))
        dispatched = {
            node.comparators[0].value
            for node in ast.walk(tree)
            if isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Attribute)
            and node.left.attr == "command"
        }

        self.assertEqual(dispatched, set(pipeline.COMMANDS))

    def test_command_without_a_branch_is_an_error(self):
        """An unknown command stops with an error instead of running another one."""
        from argparse import Namespace

        from app.data_pipeline.__main__ import run_command

        with self.assertRaisesRegex(ValueError, "no implementation"):
            run_command(Namespace(command="not-a-command"))


class CheckModeTests(unittest.TestCase):
    """--check holds every JSON write and compares it with the file on disk."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)
        self.same = self.root / "same.json"
        self.changed = self.root / "changed.json"
        self.new = self.root / "new.json"
        self.same.write_text('{\n  "a": 1,\n  "reviewed_at": "old"\n}\n')
        self.changed.write_text('{\n  "a": 1\n}\n')

    def run_check(self, review):
        import json
        from contextlib import redirect_stdout
        from io import StringIO

        from app.data_pipeline.__main__ import main

        stdout = StringIO()
        with (
            patch("sys.argv", ["data_pipeline", "review-sec-periods", "--check"]),
            patch("app.data_pipeline.source_files.ROOT", self.root),
            patch(
                "app.data_pipeline.fiscal_periods_review.review_fiscal_periods",
                side_effect=review,
            ),
            redirect_stdout(stdout),
        ):
            exit_code = main()
        return exit_code, json.loads(stdout.getvalue())["check"]

    def test_save_time_of_a_result_is_not_a_difference(self):
        """save-backtest stamps its file with saved_at; only the result itself counts."""
        from app.data_pipeline.source_files import same_data

        old = '{"saved_at": "2026-11-18T10:00:00+00:00", "result": 1}'
        new = '{"saved_at": "2026-11-19T10:00:00+00:00", "result": 1}'
        changed = '{"saved_at": "2026-11-19T10:00:00+00:00", "result": 2}'

        self.assertTrue(same_data(old, new))
        self.assertFalse(same_data(old, changed))

    def test_differences_fail_without_touching_the_files(self):
        """A changed or new file fails the check; disk content stays as it was.

        A later read in the same run sees the held content, as a real run would.
        """
        from app.data_pipeline.source_files import read_json, write_json

        def review(fetch):
            write_json(self.same, {"a": 1, "reviewed_at": "new"})
            write_json(self.changed, {"a": 2})
            write_json(self.new, {"a": 3})
            self.assertEqual(read_json(self.changed), {"a": 2})
            return {"status": "verified"}

        before = self.changed.read_text()

        exit_code, check = self.run_check(review)

        self.assertEqual(exit_code, 1)
        self.assertEqual(check["changed"], ["changed.json", "new.json"])
        self.assertEqual(check["unchanged"], ["same.json"])
        self.assertEqual(self.changed.read_text(), before)
        self.assertIn('"old"', self.same.read_text())
        self.assertFalse(self.new.exists())
        self.assertEqual(read_json(self.changed), {"a": 1})

    def test_only_a_new_run_timestamp_passes(self):
        """Regenerating the same reviewed data is a successful check."""
        from app.data_pipeline.source_files import write_json

        def review(fetch):
            write_json(self.same, {"a": 1, "reviewed_at": "new"})
            return {"status": "verified"}

        exit_code, check = self.run_check(review)

        self.assertEqual(exit_code, 0)
        self.assertEqual(check, {"changed": [], "unchanged": ["same.json"]})

    def test_a_known_gap_reproduced_unchanged_passes(self):
        """The check compares files, not the review status.

        Real case (30.10.2026): review-versions keeps one unresolved version (BK
        revenue 2015), so its status is completed_with_gaps; an identical rerun
        exited with 1 and looked like a difference. The gap is recorded in the
        file, so a new or changed gap would still show up as a changed file.
        """
        from app.data_pipeline.source_files import write_json

        def review(fetch):
            write_json(self.same, {"a": 1, "reviewed_at": "new"})
            return {"status": "completed_with_gaps"}

        exit_code, check = self.run_check(review)

        self.assertEqual(exit_code, 0)
        self.assertEqual(check["changed"], [])

    def test_needs_review_fails_even_when_no_file_was_written(self):
        """A review problem fails the check although no published file differs.

        Real case (W12, 30.10.2026): review-sec-periods returns needs_review for an
        ambiguous fiscal year before writing its rules, and review-eps-splits never
        writes a file, so comparing files alone exited with 0.
        """

        def review(fetch):
            return {"status": "needs_review", "issues": [{"ticker": "FIXTURE"}]}

        exit_code, check = self.run_check(review)

        self.assertEqual(exit_code, 1)
        self.assertEqual(check, {"changed": [], "unchanged": []})

    def test_commands_that_change_the_database_are_rejected(self):
        """--check cannot hold database writes, so such commands refuse it."""
        from contextlib import redirect_stderr
        from io import StringIO

        from app.data_pipeline.__main__ import main

        with (
            patch("sys.argv", ["data_pipeline", "build-history", "--check"]),
            redirect_stderr(StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            main()

        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
