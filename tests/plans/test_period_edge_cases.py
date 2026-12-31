"""Tests for plan period edge cases.

Tests cover:
- Leap year handling
- Month boundary transitions
- Timezone considerations
- End of month calculations
- Year boundary transitions

CRITICAL: These tests ensure usage period calculations
are correct across all date edge cases.
"""

from calendar import monthrange
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from identity_plan_kit.plans.cache.serializers import dict_to_user_plan, user_plan_to_dict
from identity_plan_kit.plans.domain.entities import PeriodType, UserPlan
from identity_plan_kit.plans.repositories.usage_repo import (
    DEFAULT_LIFETIME_END_YEAR,
    DEFAULT_LIFETIME_START_YEAR,
    UsageRepository,
    period_range,
)

# A plan that started on the 1st has calendar months.
FIRST = date(2000, 1, 1)


class MockSession:
    """Mock session for testing period calculation."""

    pass


class TestDailyPeriodCalculation:
    """Test daily period boundary calculations."""

    def test_daily_period_is_single_day(self):
        """Daily period starts and ends on same day."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 6, 15)

            start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

            assert start == date(2024, 6, 15)
            assert end == date(2024, 6, 15)

    def test_daily_period_on_leap_day(self):
        """Daily period works on Feb 29."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 2, 29)

            start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

            assert start == date(2024, 2, 29)
            assert end == date(2024, 2, 29)

    def test_daily_period_on_december_31(self):
        """Daily period works on Dec 31."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 12, 31)

            start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

            assert start == date(2024, 12, 31)
            assert end == date(2024, 12, 31)

    def test_daily_period_on_january_1(self):
        """Daily period works on Jan 1."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2025, 1, 1)

            start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

            assert start == date(2025, 1, 1)
            assert end == date(2025, 1, 1)


class TestMonthlyPeriodCalculation:
    """Test monthly period boundary calculations."""

    def test_monthly_period_full_month(self):
        """Monthly period covers full month."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 6, 15)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 6, 1)
            assert end == date(2024, 6, 30)

    def test_monthly_period_31_day_month(self):
        """Monthly period in 31-day month."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 7, 15)  # July

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 7, 1)
            assert end == date(2024, 7, 31)

    def test_monthly_period_30_day_month(self):
        """Monthly period in 30-day month."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 4, 15)  # April

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 4, 1)
            assert end == date(2024, 4, 30)

    def test_monthly_period_february_non_leap(self):
        """Monthly period in February (non-leap year)."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2023, 2, 15)  # 2023 is not a leap year

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2023, 2, 1)
            assert end == date(2023, 2, 28)

    def test_monthly_period_february_leap_year(self):
        """Monthly period in February (leap year)."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 2, 15)  # 2024 is a leap year

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 2, 1)
            assert end == date(2024, 2, 29)

    def test_monthly_period_on_first_day(self):
        """Monthly period when today is first of month."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 3, 1)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 3, 1)
            assert end == date(2024, 3, 31)

    def test_monthly_period_on_last_day(self):
        """Monthly period when today is last of month."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 3, 31)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 3, 1)
            assert end == date(2024, 3, 31)


class TestLeapYearHandling:
    """Test leap year edge cases."""

    @pytest.mark.parametrize("year,is_leap", [
        (2020, True),   # Divisible by 4
        (2024, True),   # Divisible by 4
        (2000, True),   # Divisible by 400
        (2100, False),  # Divisible by 100 but not 400
        (2023, False),  # Not divisible by 4
        (1900, False),  # Divisible by 100 but not 400
    ])
    def test_leap_year_detection(self, year, is_leap):
        """Verify leap year is detected correctly."""
        # Using calendar.monthrange to check February days
        _, feb_days = monthrange(year, 2)

        if is_leap:
            assert feb_days == 29
        else:
            assert feb_days == 28

    def test_february_29_monthly_period(self):
        """Monthly period includes Feb 29 in leap year."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 2, 29)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 2, 1)
            assert end == date(2024, 2, 29)

    def test_year_2100_not_leap(self):
        """Year 2100 is correctly identified as non-leap."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2100, 2, 15)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            # Feb 2100 has 28 days (not a leap year)
            assert end == date(2100, 2, 28)


class TestLifetimePeriodCalculation:
    """Test lifetime period calculations."""

    def test_lifetime_period_constants(self):
        """Lifetime period uses correct constant bounds."""
        assert DEFAULT_LIFETIME_START_YEAR == 2000
        assert DEFAULT_LIFETIME_END_YEAR == 2100

    def test_lifetime_period_is_static(self):
        """Lifetime period doesn't change with current date."""
        repo = UsageRepository(MockSession())

        # Lifetime period should always return the same static dates
        # regardless of current date (no mocking needed)
        start, end = repo._get_period_range(None, FIRST)  # None = lifetime

        assert start == date(2000, 1, 1)
        assert end == date(2100, 12, 31)

    def test_lifetime_period_with_period_type_none(self):
        """Period type None returns lifetime period."""
        repo = UsageRepository(MockSession())

        start, end = repo._get_period_range(None, FIRST)

        assert start == date(DEFAULT_LIFETIME_START_YEAR, 1, 1)
        assert end == date(DEFAULT_LIFETIME_END_YEAR, 12, 31)


class TestYearBoundaryTransitions:
    """Test year boundary transitions."""

    def test_monthly_december_to_january(self):
        """Monthly period transitions correctly at year boundary."""
        repo = UsageRepository(MockSession())

        # December
        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 12, 31)
            dec_start, dec_end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

        # January (next year)
        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2025, 1, 1)
            jan_start, jan_end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

        # December should be complete month in 2024
        assert dec_start == date(2024, 12, 1)
        assert dec_end == date(2024, 12, 31)

        # January should be complete month in 2025
        assert jan_start == date(2025, 1, 1)
        assert jan_end == date(2025, 1, 31)

        # Periods should not overlap
        assert dec_end < jan_start

    def test_daily_december_31_to_january_1(self):
        """Daily period transitions correctly at year boundary."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 12, 31)
            dec_start, dec_end = repo._get_period_range(PeriodType.DAILY, FIRST)

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2025, 1, 1)
            jan_start, jan_end = repo._get_period_range(PeriodType.DAILY, FIRST)

        assert dec_start == dec_end == date(2024, 12, 31)
        assert jan_start == jan_end == date(2025, 1, 1)


class TestMonthBoundaryTransitions:
    """Test month boundary transitions."""

    @pytest.mark.parametrize("month,next_month_days", [
        (1, 28),   # Jan -> Feb (non-leap)
        (2, 31),   # Feb -> Mar
        (3, 30),   # Mar -> Apr
        (4, 31),   # Apr -> May
        (5, 30),   # May -> Jun
        (6, 31),   # Jun -> Jul
        (7, 31),   # Jul -> Aug
        (8, 30),   # Aug -> Sep
        (9, 31),   # Sep -> Oct
        (10, 30),  # Oct -> Nov
        (11, 31),  # Nov -> Dec
        (12, 31),  # Dec -> Jan
    ])
    def test_month_transitions(self, month, next_month_days):
        """Each month transitions correctly to the next."""
        repo = UsageRepository(MockSession())

        # Non-leap year for consistent Feb days
        year = 2023
        if month == 1:  # Jan->Feb
            next_month_days = 28  # 2023 is not a leap year

        # Get period for last day of current month
        _, last_day = monthrange(year, month)

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(year, month, last_day)
            current_start, current_end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

        # Get period for first day of next month
        if month == 12:
            next_year, next_month = year + 1, 1
        else:
            next_year, next_month = year, month + 1

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(next_year, next_month, 1)
            next_start, next_end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

        # Verify no gap between months
        assert current_end + timedelta(days=1) == next_start


class TestPeriodTypeHandling:
    """Test PeriodType enum handling."""

    def test_daily_period_type(self):
        """PeriodType.DAILY is handled correctly."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 6, 15)

            start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

            assert start == end  # Same day

    def test_monthly_period_type(self):
        """PeriodType.MONTHLY is handled correctly."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2024, 6, 15)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2024, 6, 1)
            assert end == date(2024, 6, 30)

    def test_none_period_type(self):
        """None period type is handled as lifetime."""
        repo = UsageRepository(MockSession())

        start, end = repo._get_period_range(None, FIRST)

        assert start.year == DEFAULT_LIFETIME_START_YEAR
        assert end.year == DEFAULT_LIFETIME_END_YEAR


class TestEdgeCaseDates:
    """Test edge case dates."""

    def test_century_boundary(self):
        """Period calculation works at century boundary."""
        repo = UsageRepository(MockSession())

        # Dec 31, 2099
        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2099, 12, 31)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2099, 12, 1)
            assert end == date(2099, 12, 31)

    def test_minimum_valid_date(self):
        """Period calculation works with early dates."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2000, 1, 1)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert start == date(2000, 1, 1)
            assert end == date(2000, 1, 31)

    def test_february_28_non_leap(self):
        """Feb 28 in non-leap year is last day."""
        repo = UsageRepository(MockSession())

        with patch("identity_plan_kit.plans.repositories.usage_repo.datetime") as mock_dt:
            mock_dt.now.return_value.date.return_value = date(2023, 2, 28)

            start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

            assert end == date(2023, 2, 28)


class TestPeriodDurationConsistency:
    """Test period duration consistency."""

    def test_daily_period_always_one_day(self):
        """Daily period is always exactly one day."""
        repo = UsageRepository(MockSession())

        for month in range(1, 13):
            with patch(
                "identity_plan_kit.plans.repositories.usage_repo.datetime"
            ) as mock_dt:
                mock_dt.now.return_value.date.return_value = date(2024, month, 15)

                start, end = repo._get_period_range(PeriodType.DAILY, FIRST)

                duration = (end - start).days + 1
                assert duration == 1

    def test_monthly_period_matches_month_length(self):
        """Monthly period matches actual month length."""
        repo = UsageRepository(MockSession())

        for month in range(1, 13):
            with patch(
                "identity_plan_kit.plans.repositories.usage_repo.datetime"
            ) as mock_dt:
                mock_dt.now.return_value.date.return_value = date(2024, month, 15)

                start, end = repo._get_period_range(PeriodType.MONTHLY, FIRST)

                duration = (end - start).days + 1
                expected_days, _ = monthrange(2024, month)
                # monthrange returns (weekday, days_in_month)
                _, expected_days = monthrange(2024, month)
                assert duration == expected_days

    def test_lifetime_period_consistent(self):
        """Lifetime period is always the same duration."""
        repo = UsageRepository(MockSession())

        # Calculate expected duration
        lifetime_start = date(DEFAULT_LIFETIME_START_YEAR, 1, 1)
        lifetime_end = date(DEFAULT_LIFETIME_END_YEAR, 12, 31)
        expected_duration = (lifetime_end - lifetime_start).days + 1

        # Lifetime period doesn't depend on current date
        start, end = repo._get_period_range(None, FIRST)

        duration = (end - start).days + 1
        assert duration == expected_duration


class TestAnchoredMonthlyPeriod:
    """A monthly period starts on the plan's start day."""

    @pytest.mark.parametrize(
        ("anchor", "day", "expected"),
        [
            # the day before the reset and the reset day
            (date(2030, 1, 15), date(2030, 3, 14), (date(2030, 2, 15), date(2030, 3, 14))),
            (date(2030, 1, 15), date(2030, 3, 15), (date(2030, 3, 15), date(2030, 4, 14))),
            # the start day itself
            (date(2030, 1, 15), date(2030, 1, 15), (date(2030, 1, 15), date(2030, 2, 14))),
            # 28: every month has it
            (date(2030, 1, 28), date(2030, 2, 27), (date(2030, 1, 28), date(2030, 2, 27))),
            (date(2030, 1, 28), date(2030, 2, 28), (date(2030, 2, 28), date(2030, 3, 27))),
            # 29: clamped to Feb 28 except in leap years
            (date(2030, 1, 29), date(2030, 2, 27), (date(2030, 1, 29), date(2030, 2, 27))),
            (date(2030, 1, 29), date(2030, 2, 28), (date(2030, 2, 28), date(2030, 3, 28))),
            (date(2030, 1, 29), date(2032, 2, 28), (date(2032, 1, 29), date(2032, 2, 28))),
            (date(2030, 1, 29), date(2032, 2, 29), (date(2032, 2, 29), date(2032, 3, 28))),
            # 30 and 31: clamped, then back to the anchor day (no drift)
            (date(2030, 1, 30), date(2030, 2, 28), (date(2030, 2, 28), date(2030, 3, 29))),
            (date(2030, 1, 30), date(2030, 3, 30), (date(2030, 3, 30), date(2030, 4, 29))),
            (date(2030, 1, 31), date(2030, 2, 27), (date(2030, 1, 31), date(2030, 2, 27))),
            (date(2030, 1, 31), date(2030, 2, 28), (date(2030, 2, 28), date(2030, 3, 30))),
            (date(2030, 1, 31), date(2030, 3, 31), (date(2030, 3, 31), date(2030, 4, 29))),
            (date(2030, 1, 31), date(2030, 4, 30), (date(2030, 4, 30), date(2030, 5, 30))),
            (date(2030, 1, 31), date(2032, 2, 29), (date(2032, 2, 29), date(2032, 3, 30))),
            # across the year
            (date(2030, 1, 31), date(2030, 12, 31), (date(2030, 12, 31), date(2031, 1, 30))),
            (date(2030, 5, 15), date(2031, 1, 14), (date(2030, 12, 15), date(2031, 1, 14))),
            (date(2030, 5, 15), date(2031, 1, 15), (date(2031, 1, 15), date(2031, 2, 14))),
        ],
    )
    def test_window(self, anchor, day, expected):
        assert period_range(PeriodType.MONTHLY, on=day, anchor=anchor) == expected

    @pytest.mark.parametrize("anchor_day", [1, 28, 29, 30, 31])
    def test_windows_leave_no_gap_or_overlap(self, anchor_day):
        anchor = date(2031, 1, anchor_day)
        day = anchor
        _, end = period_range(PeriodType.MONTHLY, on=day, anchor=anchor)
        while day < date(2033, 4, 1):
            day += timedelta(days=1)
            start, next_end = period_range(PeriodType.MONTHLY, on=day, anchor=anchor)
            assert start <= day <= next_end
            if next_end != end:
                assert start == end + timedelta(days=1) == day
                end = next_end

    def test_without_an_anchor_it_is_the_calendar_month(self):
        assert period_range(PeriodType.MONTHLY, on=date(2032, 2, 15)) == (
            date(2032, 2, 1),
            date(2032, 2, 29),
        )

    def test_the_anchor_leaves_daily_and_lifetime_alone(self):
        day = date(2030, 6, 15)
        anchor = date(2030, 1, 31)
        assert period_range(PeriodType.DAILY, on=day, anchor=anchor) == (day, day)
        assert period_range(None, on=day, anchor=anchor) == period_range(None, on=day)


class TestPaidThrough:
    """A monthly period opens only if it starts before ``paid_through``."""

    @pytest.mark.parametrize(
        ("day", "anchor", "paid_through", "expected"),
        [
            # the plan's last day, and grace days after it
            ("2030-03-09", "2030-02-09", "2030-03-09", ("2030-02-09", "2030-03-08")),
            ("2030-05-20", "2030-02-09", "2030-03-09", ("2030-02-09", "2030-03-08")),
            # paid one day into the next month: it opens
            ("2030-03-09", "2030-02-09", "2030-03-10", ("2030-03-09", "2030-04-08")),
            # the first month exists even for a one-day plan
            ("2030-02-09", "2030-02-09", "2030-02-09", ("2030-02-09", "2030-03-08")),
            # month-end anchor: the exact earlier window, no drift
            ("2030-02-28", "2030-01-31", "2030-02-28", ("2030-01-31", "2030-02-27")),
            ("2030-04-02", "2030-01-31", "2030-03-31", ("2030-02-28", "2030-03-30")),
        ],
    )
    def test_no_window_opens_on_or_after_it(
        self, day: str, anchor: str, paid_through: str, expected: tuple[str, str]
    ) -> None:
        window = period_range(
            PeriodType.MONTHLY,
            on=date.fromisoformat(day),
            anchor=date.fromisoformat(anchor),
            paid_through=date.fromisoformat(paid_through),
        )
        assert window == tuple(date.fromisoformat(value) for value in expected)

    def test_daily_and_lifetime_ignore_it(self) -> None:
        day, past = date(2030, 3, 10), date(2030, 1, 1)
        for period in (PeriodType.DAILY, None):
            assert period_range(period, on=day, anchor=past, paid_through=past) == period_range(
                period, on=day
            )


def test_a_cached_user_plan_keeps_paid_until_and_older_entries_are_misses() -> None:
    plan = UserPlan(
        id=uuid4(),
        user_id=uuid4(),
        plan_id=uuid4(),
        plan_code="pro",
        started_at=date(2030, 1, 1),
        ends_at=date(2030, 2, 5),
        paid_until=date(2030, 2, 1),
    )
    for stored in (plan, replace(plan, paid_until=None)):
        assert dict_to_user_plan(user_plan_to_dict(stored)) == stored
    entry = user_plan_to_dict(plan)
    del entry["paid_until"]  # written by the previous version
    with pytest.raises(KeyError):
        dict_to_user_plan(entry)
