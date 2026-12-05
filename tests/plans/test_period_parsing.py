"""Lifetime limits are stored as NULL; legacy "lifetime" rows must not break plan reads."""

import pytest

from identity_plan_kit.plans.domain.entities import PeriodType, parse_period


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("daily", PeriodType.DAILY),
        ("monthly", PeriodType.MONTHLY),
        (None, None),
        ("", None),
        ("lifetime", None),  # saved by the admin form before 1.4.2
    ],
)
def test_parse_period(stored, expected):
    assert parse_period(stored) is expected


def test_unknown_period_still_fails_loudly():
    with pytest.raises(ValueError):
        parse_period("weekly")


def test_admin_form_never_offers_a_literal_lifetime_value():
    from identity_plan_kit.admin.views import PlanLimitAdmin

    values = [value for value, _label in PlanLimitAdmin.form_choices["period"]]
    assert "lifetime" not in values
    assert "" in values
    (period_filter,) = PlanLimitAdmin.form_args["period"]["filters"]
    assert period_filter("") is None
    assert period_filter("daily") == "daily"
