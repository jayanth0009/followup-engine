"""The rules table: who gets what, and in which order."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from conftest import TODAY
from followup_engine.engine import decide, template_context
from followup_engine.models import Customer
from followup_engine.render import TemplateSet
from followup_engine.rules import RULES, rule_table
from followup_engine.settings import Settings


def customer(**overrides) -> Customer:
    values = dict(
        id="C-0001",
        name="Test Customer",
        email="test@example.com",
        status="payment_pending",
        amount_due=Decimal("4500"),
        onboarding_complete=True,
        licence_verified=True,
    )
    values.update(overrides)
    return Customer(**values)


def outcome(cust: Customer, last_contacted: date | None = None):
    decision = decide(cust, TODAY, last_contacted)
    return decision.outcome, decision.action


def test_payment_reminder_fires_when_money_is_outstanding():
    assert outcome(customer(status="payment_pending", amount_due=Decimal("4500"))) == (
        "action",
        "payment_reminder",
    )
    assert outcome(customer(status="tentative", amount_due=Decimal("2000"))) == (
        "action",
        "payment_reminder",
    )


def test_paid_up_customer_gets_no_payment_reminder():
    assert outcome(customer(status="payment_pending", amount_due=Decimal("0"))) == (
        "no_action",
        None,
    )


def test_licence_reminder_only_inside_the_ten_day_window():
    soon = customer(
        status="scheduled",
        amount_due=Decimal("0"),
        first_class_date=TODAY + timedelta(days=5),
        licence_verified=False,
    )
    far = customer(
        status="scheduled",
        amount_due=Decimal("0"),
        first_class_date=TODAY + timedelta(days=11),
        licence_verified=False,
    )
    assert outcome(soon) == ("action", "licence_missing")
    assert outcome(far) == ("no_action", None)


def test_licence_reminder_skipped_when_licence_is_verified():
    verified = customer(
        status="scheduled",
        amount_due=Decimal("0"),
        first_class_date=TODAY + timedelta(days=3),
        licence_verified=True,
    )
    assert outcome(verified) == ("no_action", None)


def test_onboarding_nudge_fires_only_while_onboarding_is_open():
    open_case = customer(status="onboarding_in_progress", amount_due=Decimal("0"), onboarding_complete=False)
    done_case = customer(status="onboarding_in_progress", amount_due=Decimal("0"), onboarding_complete=True)
    assert outcome(open_case) == ("action", "onboarding_nudge")
    assert outcome(done_case) == ("no_action", None)


def test_first_class_followup_fires_after_the_class():
    past = customer(
        status="scheduled",
        amount_due=Decimal("3250"),
        first_class_date=TODAY - timedelta(days=9),
    )
    assert outcome(past) == ("action", "first_class_followup")


def test_payment_outranks_the_licence_reminder():
    """A customer who owes money and is missing a licence hears about money first."""
    both = customer(
        status="payment_pending",
        amount_due=Decimal("5000"),
        first_class_date=TODAY + timedelta(days=3),
        licence_verified=False,
    )
    assert outcome(both) == ("action", "payment_reminder")


@pytest.mark.parametrize("status", ["cancelled", "do_not_contact"])
def test_suppressed_statuses_never_get_a_followup(status):
    assert outcome(customer(status=status, amount_due=Decimal("9000"))) == ("suppressed", None)


def test_cooldown_blocks_a_repeat_within_the_window():
    recently = customer(status="payment_pending", amount_due=Decimal("4500"))
    assert outcome(recently, last_contacted=TODAY - timedelta(days=2))[0] == "cooldown"


def test_cooldown_releases_exactly_on_the_boundary():
    on_boundary = customer(status="payment_pending", amount_due=Decimal("4500"))
    assert outcome(on_boundary, last_contacted=TODAY - timedelta(days=3)) == (
        "action",
        "payment_reminder",
    )


def test_rule_codes_and_priorities_are_unique_and_ordered():
    codes = [rule.code for rule in RULES]
    priorities = [rule.priority for rule in rule_table()]
    assert len(codes) == len(set(codes))
    assert priorities == sorted(priorities)


def test_every_rule_has_a_template_that_renders():
    templates = TemplateSet()
    available = set(templates.names())
    settings = Settings()
    sample = customer(
        status="scheduled",
        amount_due=Decimal("1500"),
        first_class_date=TODAY + timedelta(days=4),
        licence_verified=False,
        onboarding_complete=False,
    )
    for rule in RULES:
        assert rule.template in available, f"{rule.code} points at a missing template"
        rendered = templates.render(
            rule.template, template_context(sample, settings, TODAY, TODAY - timedelta(days=10))
        )
        assert rendered.subject
        assert "{{" not in rendered.body and "}}" not in rendered.body
        assert rendered.body.rstrip().endswith("Team")
