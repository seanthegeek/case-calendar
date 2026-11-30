"""Tests for case_calendar/deadline_dates.py: reading a deadline's court-local
due date when the stored value is out of the range Python dates can hold.
(The filing-date check and the due-date tie are tested in test_summary.py.)"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest


class TestDueLocalDateOutOfRange:
    def test_year_1_and_year_9999_read_as_no_date(self):
        from case_calendar.deadline_dates import due_local_date

        assert (
            due_local_date(
                {
                    "due_at_utc": "0001-01-01T00:00:00+00:00",
                    "timezone": "America/New_York",
                }
            )
            is None
        )
        assert (
            due_local_date(
                {"due_at_utc": "9999-12-31T23:59:59+00:00", "timezone": "Asia/Tokyo"}
            )
            is None
        )
        assert (
            due_local_date(
                {
                    "due_at_utc": "2026-11-18T21:00:00+00:00",
                    "timezone": "America/New_York",
                }
            )
            == "2026-11-18"
        )


class TestStoredTimezone:
    """One rule for every unreadable stored timezone: it resolves to UTC."""

    @pytest.mark.parametrize(
        "value",
        [
            b"America/New_York",  # a BLOB from a hand-edited row
            5,  # a number
            "America/" + "x" * 300,  # too long for a file name: OSError
            "Mars/Olympus_Mons",  # unknown: ZoneInfoNotFoundError
            "",  # empty
            None,
            "../etc/passwd",  # not a valid key: ValueError
        ],
        ids=["blob", "int", "over-long", "unknown", "empty", "null", "path"],
    )
    def test_unreadable_value_resolves_to_utc(self, value):
        from case_calendar.deadline_dates import stored_timezone

        assert stored_timezone(value) == ZoneInfo("UTC")

    def test_a_real_name_resolves(self):
        from case_calendar.deadline_dates import stored_timezone

        assert stored_timezone("America/New_York") == ZoneInfo("America/New_York")

    @pytest.mark.parametrize(
        "value", [b"America/New_York", 5, "America/" + "x" * 300, "Mars/X", ""]
    )
    def test_due_date_with_unreadable_timezone_is_read_in_utc(self, value):
        # 2026-11-19T03:00Z is 11-18 in New York but 11-19 in UTC.
        from case_calendar.deadline_dates import due_local_date

        assert (
            due_local_date(
                {"due_at_utc": "2026-11-19T03:00:00+00:00", "timezone": value}
            )
            == "2026-11-19"
        )
