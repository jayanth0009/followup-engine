"""The follow-up rules, as data.

A rule is a small immutable object: a stable code, a priority, the template it
uses, a cooldown in days, a reason a human can read, and a pure predicate over
(customer, today). Nothing here touches the database, the clock or a mail
server, so the whole table can be exercised in tests without fixtures.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable, Optional, Sequence

from .models import Customer

Predicate = Callable[[Customer, date], bool]

PAYMENT_STATUSES = frozenset({"payment_pending", "tentative"})
ONBOARDING_STATUSES = frozenset({"onboarding_in_progress", "onboarding_not_started"})
SUPPRESSED_STATUSES = frozenset({"cancelled", "do_not_contact"})


@dataclass(frozen=True)
class Rule:
    code: str
    priority: int
    template: str
    cooldown_days: int
    reason: str
    predicate: Predicate
    # After this many reminders with no change in the customer's state, stop
    # emailing and put the customer in front of a person instead.
    max_sends: int = 3


def _payment_outstanding(customer: Customer, today: date) -> bool:
    return customer.status in PAYMENT_STATUSES and customer.amount_due > 0


def _licence_missing(customer: Customer, today: date) -> bool:
    if customer.first_class_date is None or customer.licence_verified:
        return False
    days_to_class = (customer.first_class_date - today).days
    return 0 <= days_to_class <= 10


def _onboarding_open(customer: Customer, today: date) -> bool:
    return customer.status in ONBOARDING_STATUSES and not customer.onboarding_complete


def _first_class_happened(customer: Customer, today: date) -> bool:
    return (
        customer.status == "scheduled"
        and customer.first_class_date is not None
        and customer.first_class_date < today
    )


# Highest priority first. The first rule whose predicate matches decides the
# action; a lower-priority rule never overrides it.
RULES: tuple[Rule, ...] = (
    Rule(
        code="payment_reminder",
        priority=10,
        template="payment_reminder",
        cooldown_days=3,
        reason="booking held with money still outstanding",
        predicate=_payment_outstanding,
    ),
    Rule(
        code="licence_missing",
        priority=20,
        template="licence_missing",
        cooldown_days=2,
        reason="class starts within 10 days and no LMV licence is on file",
        predicate=_licence_missing,
    ),
    Rule(
        code="onboarding_nudge",
        priority=30,
        template="onboarding_nudge",
        cooldown_days=5,
        reason="onboarding incomplete, so no class can be scheduled",
        predicate=_onboarding_open,
    ),
    Rule(
        code="first_class_followup",
        priority=40,
        template="first_class_followup",
        cooldown_days=14,
        reason="first class has happened, balance and next slot are still open",
        predicate=_first_class_happened,
    ),
)


def find_rule(code: str) -> Optional[Rule]:
    for rule in RULES:
        if rule.code == code:
            return rule
    return None


def is_suppressed(customer: Customer) -> bool:
    return customer.status in SUPPRESSED_STATUSES


def rule_table() -> Sequence[Rule]:
    return tuple(sorted(RULES, key=lambda rule: rule.priority))
