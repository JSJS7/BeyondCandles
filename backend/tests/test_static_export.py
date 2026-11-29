"""Export of the public site's data: which files, how they are written and compared (K24)."""

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from app.data_pipeline.static_export import (
    DATES_PATH,
    MANIFEST_NAME,
    compare_export,
    json_differences,
    last_sessions_of_months,
    planned_files,
    stale_fingerprints,
    write_export,
)

TICKERS = ["AAPL", "BRK-B"]
# 29 Mar 2018 is the last session of March: 30 Mar was Good Friday, 31 Mar a Saturday.
SESSIONS = [date(2018, 3, 28), date(2018, 3, 29), date(2018, 4, 2), date(2018, 4, 30)]
RATIOS = ["pe", "roe"]
PROVENANCE = {"price_fingerprint": "p1", "metric_history_fingerprint": "h1"}


class FakeResponse:
    def __init__(self, status_code, content):
        self.status_code = status_code
        self.content = content


class FakeClient:
    """Answers every API address of the plan with a small JSON document naming it."""

    def __init__(self, changed=None, failing=None):
        self.changed = changed or {}
        self.failing = failing

    def get(self, address):
        if address == self.failing:
            return FakeResponse(500, b"{}")
        document = self.changed.get(address, {"address": address, "value": 1})
        return FakeResponse(200, json.dumps(document).encode("utf-8"))


def files():
    return planned_files(TICKERS, SESSIONS, RATIOS)


class PlannedFilesTests(unittest.TestCase):
    def test_every_answer_the_frontend_reads_has_one_file(self):
        """1 list + 3 files per company + 1 per session + the session list + 1 + 1 per ratio."""
        paths = [path for path, _ in files()]

        self.assertEqual(len(paths), 1 + 3 * 2 + 4 + 1 + 1 + 2)
        self.assertIn("stocks/BRK-B/financials.json", paths)
        self.assertIn("screener/2018-03-29.json", paths)
        self.assertIn("backtest/roe.json", paths)
        self.assertEqual(len(paths), len(set(paths)))

    def test_files_map_to_the_api_addresses(self):
        """Each file is the answer of one address; the session list has none."""
        addresses = dict(files())

        self.assertEqual(
            addresses["stocks/AAPL/ratios.json"], "/stocks/AAPL/ratios/annual"
        )
        self.assertEqual(
            addresses["screener/2018-04-02.json"], "/screener?date=2018-04-02"
        )
        self.assertIsNone(addresses[DATES_PATH])

    def test_quick_check_takes_the_last_session_of_each_month(self):
        """A holiday at the month end moves the compared day to the session before it."""
        self.assertEqual(
            last_sessions_of_months(SESSIONS), {date(2018, 3, 29), date(2018, 4, 30)}
        )


class WriteExportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.target = Path(self.directory.name) / "data"

    def tearDown(self):
        self.directory.cleanup()

    def test_writes_the_api_answers_byte_for_byte_with_a_manifest(self):
        """Every file holds the answer's bytes; the manifest lists its SHA-256 and size."""
        manifest = write_export(
            FakeClient(), files(), SESSIONS, PROVENANCE, self.target
        )

        prices = (self.target / "stocks/AAPL/prices.json").read_bytes()
        self.assertEqual(
            json.loads(prices), {"address": "/stocks/AAPL/prices", "value": 1}
        )
        self.assertEqual(
            manifest["files"]["stocks/AAPL/prices.json"]["bytes"], len(prices)
        )
        self.assertEqual(manifest["price_fingerprint"], "p1")
        saved = json.loads((self.target / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(saved["files"], manifest["files"])

    def test_session_list_names_every_screener_file(self):
        """The frontend reads the days from this list, so each day must have its file."""
        write_export(FakeClient(), files(), SESSIONS, PROVENANCE, self.target)

        days = json.loads((self.target / DATES_PATH).read_bytes())
        self.assertEqual(days, ["2018-03-28", "2018-03-29", "2018-04-02", "2018-04-30"])
        for day in days:
            self.assertTrue((self.target / f"screener/{day}.json").exists())

    def test_new_export_replaces_the_old_one_whole(self):
        """A file the new export does not write disappears with the old export, and no
        other directory is made beside it (N180: nothing outside the ignored one)."""
        write_export(FakeClient(), files(), SESSIONS, PROVENANCE, self.target)
        (self.target / "stocks/OLD/prices.json").parent.mkdir(parents=True)
        (self.target / "stocks/OLD/prices.json").write_bytes(b"[]")

        write_export(FakeClient(), files(), SESSIONS, PROVENANCE, self.target)

        self.assertFalse((self.target / "stocks/OLD").exists())
        self.assertEqual([path.name for path in self.target.parent.iterdir()], ["data"])

    def test_interrupted_export_has_no_manifest_so_a_check_refuses_it(self):
        """An error midway leaves files without a manifest; --check, which every deploy
        needs, then says there is no export instead of comparing a half of one."""
        write_export(FakeClient(), files(), SESSIONS, PROVENANCE, self.target)

        with self.assertRaises(ValueError):
            write_export(
                FakeClient(failing="/backtest"),
                files(),
                SESSIONS,
                PROVENANCE,
                self.target,
            )

        self.assertFalse((self.target / MANIFEST_NAME).exists())
        with self.assertRaises(ValueError):
            compare_export(FakeClient(), files(), SESSIONS, self.target)


class CompareExportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.target = Path(self.directory.name) / "data"
        write_export(FakeClient(), files(), SESSIONS, PROVENANCE, self.target)

    def tearDown(self):
        self.directory.cleanup()

    def test_same_answers_are_unchanged(self):
        """A second run over the same data finds nothing to report."""
        result = compare_export(FakeClient(), files(), SESSIONS, self.target)

        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["skipped_screener_days"], 2)

    def test_changed_value_is_named_with_its_json_path(self):
        """The report says which file and which field changed, like the screener grid."""
        changed = {"/stocks/AAPL/ratios/annual": {"address": "x", "value": 2}}

        result = compare_export(
            FakeClient(changed=changed), files(), SESSIONS, self.target
        )

        self.assertEqual(result["status"], "changed")
        difference = result["differences"][0]
        self.assertEqual(difference["file"], "stocks/AAPL/ratios.json")
        self.assertEqual(difference["paths"], ["$.address", "$.value"])

    def test_quick_check_skips_a_day_inside_a_month_and_full_check_finds_it(self):
        """28 Mar 2018 is not a month's last session: only --all compares it."""
        changed = {"/screener?date=2018-03-28": {"rows": []}}
        client = FakeClient(changed=changed)

        quick = compare_export(client, files(), SESSIONS, self.target)
        full = compare_export(client, files(), SESSIONS, self.target, compare_all=True)

        self.assertEqual(quick["status"], "unchanged")
        self.assertEqual(full["differences"][0]["file"], "screener/2018-03-28.json")

    def test_file_no_longer_exported_is_reported(self):
        """A company or day dropped from the plan is a difference, not a silent leftover."""
        fewer = planned_files(["AAPL"], SESSIONS, RATIOS)

        result = compare_export(FakeClient(), fewer, SESSIONS, self.target)

        dropped = [item["file"] for item in result["differences"]]
        self.assertIn("stocks/BRK-B/prices.json", dropped)

    def test_compare_without_an_export_says_so(self):
        """--check needs an export to compare with."""
        with self.assertRaises(ValueError):
            compare_export(
                FakeClient(), files(), SESSIONS, self.target.with_name("none")
            )


class JsonDifferenceTests(unittest.TestCase):
    def test_paths_lead_from_the_root_to_each_changed_value(self):
        """Nested objects and lists give one path per changed leaf."""
        saved = {"rows": [{"ticker": "AAPL", "pe": "30"}], "date": "2020-01-02"}
        current = {"rows": [{"ticker": "AAPL", "pe": "31"}], "date": "2020-01-02"}

        self.assertEqual(json_differences(saved, current), ["$.rows[0].pe"])

    def test_list_of_another_length_is_one_difference(self):
        """A company more or less is reported once, not as every shifted row."""
        self.assertEqual(json_differences([1, 2], [1, 2, 3]), ["$ (length 2 → 3)"])


class StaleFingerprintTests(unittest.TestCase):
    def test_manifest_of_the_same_database_is_current(self):
        """The fingerprints the export recorded are those of the database now."""
        verification = {"price_fingerprint": "p1", "metric_history_fingerprint": "h1"}

        self.assertEqual(stale_fingerprints(PROVENANCE, verification), [])

    def test_changed_prices_make_the_manifest_stale_even_with_the_same_files(self):
        """A change the files do not hold, such as volume, still changes the fingerprint."""
        verification = {"price_fingerprint": "p2", "metric_history_fingerprint": "h1"}

        self.assertEqual(
            stale_fingerprints(PROVENANCE, verification), ["$.price_fingerprint"]
        )


if __name__ == "__main__":
    unittest.main()
