"""Tests for case_calendar/deadline_dates.py: reading a deadline's court-local
due date when the stored value is out of the range Python dates can hold.
(The filing-date check and the due-date tie are tested in test_summary.py.)"""

from __future__ import annotations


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


class TestDueLocalDateUnreadableTimezone:
    def test_over_long_timezone_reads_as_no_date(self):
        from case_calendar.deadline_dates import due_local_date

        assert (
            due_local_date(
                {
                    "due_at_utc": "2026-11-18T21:00:00+00:00",
                    "timezone": "America/" + "x" * 300,
                }
            )
            is None
        )
