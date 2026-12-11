"""Business settings used by the templates.

Kept apart from the rules so the copy can change without touching logic, and
so tests can point at a fake business without editing files.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Settings:
    business_name: str = "Northgate Driving Academy"
    support_email: str = "support@northgate.example"
    webapp_url: str = "https://app.northgate.example/login"
    course_fee: Decimal = Decimal("6500")
    currency: str = "INR"


CURRENCY_SYMBOLS = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3"}


def format_money(amount: Decimal, currency: str = "INR") -> str:
    symbol = CURRENCY_SYMBOLS.get(currency, currency + " ")
    whole = int(amount)
    text = f"{whole:,}"
    if amount != whole:
        text = f"{amount:,.2f}"
    return f"{symbol}{text}"
