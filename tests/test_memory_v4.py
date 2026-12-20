"""memory v4 recall: temporal index (absolute + relative-to-as_of periods), low-content filter, version switch.

Imported by CI as a unittest module. Running the file directly does the same checks.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
from app import memory_recall as rc


def _dates(periods):
    return [(a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")) for a, b in periods]


class MemoryV4Tests(unittest.TestCase):
    def test_day_en(self):
        self.assertEqual(
            _dates(rc.query_periods("What was James doing on March 16, 2022?")),
            [("2022-03-15", "2022-03-30")],
        )

    def test_day_en_dmy(self):
        self.assertEqual(
            _dates(rc.query_periods("What happened on 7 May 2023?")),
            [("2023-05-06", "2023-05-21")],
        )

    def test_month_en(self):
        self.assertEqual(
            _dates(rc.query_periods("Which hobby did Dave pick up in October 2023?"))[0][0],
            "2023-10-01",
        )

    def test_day_ru(self):
        self.assertEqual(
            _dates(rc.query_periods("Что было 16 марта 2023?")),
            [("2023-03-15", "2023-03-30")],
        )

    def test_month_ru(self):
        self.assertEqual(_dates(rc.query_periods("что я делал в мае 2024"))[0][0], "2024-05-01")

    def test_year(self):
        self.assertEqual(
            _dates(rc.query_periods("What did he do in 2022?")),
            [("2022-01-01", "2022-12-31")],
        )

    def test_no_date(self):
        self.assertEqual(rc.query_periods("How many cats does she have?"), [])

    def test_two_weeks_ago(self):
        now = "2023-05-30 10:00"
        self.assertEqual(
            _dates(rc.query_periods("What did I do two weeks ago?", now)),
            [("2023-05-13", "2023-05-19")],
        )

    def test_last_week(self):
        now = "2023-05-30 10:00"
        self.assertEqual(
            _dates(rc.query_periods("What did I buy last week?", now)),
            [("2023-05-21", "2023-05-30")],
        )

    def test_ru_last_week(self):
        now = "2023-05-30 10:00"
        self.assertEqual(
            _dates(rc.query_periods("что я делал на прошлой неделе", now)),
            [("2023-05-21", "2023-05-30")],
        )

    def test_yesterday(self):
        now = "2023-05-30 10:00"
        self.assertEqual(
            _dates(rc.query_periods("What did I do yesterday?", now)),
            [("2023-05-28", "2023-05-30")],
        )

    def test_absolute_wins_over_relative(self):
        now = "2023-05-30 10:00"
        self.assertEqual(
            _dates(rc.query_periods("On March 3, 2023, what did I do a week ago?", now))[0][0],
            "2023-03-02",
        )

    def test_low_content(self):
        self.assertTrue(rc.low_content("Q: Caroline: Glad it helped ya, Melanie!\nA:", ["Caroline", "Melanie"]))

    def test_real_content_kept(self):
        self.assertFalse(
            rc.low_content(
                "Q: Caroline: I signed up for a pottery class yesterday at the center.\nA: Mel: nice",
                ["Caroline"],
            )
        )

    def test_recall_versions(self):
        class R:
            def __init__(self, recall=None):
                self.recall = recall

        self.assertEqual(rc.version(R("v3")), 3)
        self.assertEqual(rc.version(R("v4")), 4)
        self.assertIs(rc.enabled(R("basic")), False)
        self.assertIn(rc.version(R(None)), (3, 4))


def check(name, cond):
    """Old script helper. The suite now uses unittest, and this name stays so history can find it."""
    if not cond:
        raise AssertionError(name)


class R:
    """Old request stub. MemoryV4Tests uses its own stub with the same fields."""
    def __init__(self, recall=None):
        self.recall = recall


if __name__ == "__main__":
    unittest.main()
