"""Domain types.

Plain dataclasses instead of an ORM: the engine is small, and keeping the
rules pure over these values is what makes them testable without a database.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional


@dataclass(frozen=True)
class Customer:
    id: str
    name: str
    email: str
    status: str
    amount_due: Decimal = Decimal("0")
    last_contacted: Optional[date] = None
    first_class_date: Optional[date] = None
    onboarding_complete: bool = False
    licence_verified: bool = True
    notes: str = ""

    @property
    def first_name(self) -> str:
        parts = self.name.strip().split()
        return parts[0] if parts else "there"

    @property
    def amount_due_cents(self) -> int:
        return int((self.amount_due * 100).to_integral_value())

    def state_fingerprint(self) -> str:
        """The facts that change what a follow-up says.

        Everything the message depends on is in here; anything the engine
        updates itself after a send (last_contacted, notes) is deliberately
        left out, so a rerun after a crash sees the fingerprint the crashed
        run saw.
        """
        return "|".join(
            [
                self.id,
                self.status,
                str(self.amount_due_cents),
                self.first_class_date.isoformat() if self.first_class_date else "",
                "1" if self.onboarding_complete else "0",
                "1" if self.licence_verified else "0",
            ]
        )


@dataclass(frozen=True)
class Decision:
    """What the rules decided for one customer, with the reason attached."""

    customer_id: str
    action: Optional[str]
    outcome: str  # action | cooldown | no_action | suppressed
    reason: str
    template: Optional[str] = None


@dataclass(frozen=True)
class Message:
    customer_id: str
    email: str
    action: str
    dedupe_key: str
    subject: str
    body: str


@dataclass(frozen=True)
class PlanItem:
    decision: Decision
    message: Optional[Message] = None
    skip_reason: Optional[str] = None
