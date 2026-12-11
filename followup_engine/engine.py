"""Deciding what to send, and sending it at most once.

Three steps, kept separate on purpose:

1. `decide` turns one customer into one decision. Pure, no database.
2. `build_plan` renders every decision into a message and works out its
   dedupe key. Read-only: it never writes.
3. `execute` claims each message in the database, then sends it. The claim
   happens first, so a crash can lose a reminder but can never repeat one.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from . import db
from .models import Customer, Decision, Message, PlanItem
from .render import TemplateSet
from .rules import RULES, is_suppressed
from .settings import Settings, format_money

STATUS_LABELS = {
    "payment_pending": "waiting on payment",
    "tentative": "tentative slot, waiting on payment",
    "onboarding_in_progress": "in progress",
    "onboarding_not_started": "not started",
    "scheduled": "scheduled",
    "cancelled": "cancelled",
    "do_not_contact": "do not contact",
}


@dataclass
class RunReport:
    decisions: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    orphans: int = 0
    messages: list[Message] = field(default_factory=list)


def last_contact(customer: Customer, last_sent: Optional[date]) -> Optional[date]:
    """Whichever is later: what the sheet says, or what we last sent.

    Both count as contact. Trusting only the sheet would let a reminder go out
    twice in a week whenever the sheet is stale, which it usually is.
    """
    candidates = [day for day in (customer.last_contacted, last_sent) if day is not None]
    return max(candidates) if candidates else None


def decide(
    customer: Customer,
    today: date,
    last_contacted: Optional[date],
    sent_counts: Optional[dict[str, int]] = None,
) -> Decision:
    """Pick one action for one customer.

    `sent_counts` is how many messages of each action this customer has
    already received, so a rule can stop after its max_sends and hand over to
    a human instead of emailing forever.
    """
    sent_counts = sent_counts or {}
    if is_suppressed(customer):
        return Decision(
            customer_id=customer.id,
            action=None,
            outcome="suppressed",
            reason=f"status is {customer.status}",
        )
    for rule in RULES:
        if not rule.predicate(customer, today):
            continue
        if last_contacted is not None:
            waited = (today - last_contacted).days
            if waited < rule.cooldown_days:
                return Decision(
                    customer_id=customer.id,
                    action=rule.code,
                    outcome="cooldown",
                    reason=(
                        f"{rule.code} is due, but the last contact was {waited} day(s) ago "
                        f"and the cooldown is {rule.cooldown_days}"
                    ),
                    template=rule.template,
                )
        chases = sent_counts.get(rule.code, 0)
        if chases >= rule.max_sends:
            return Decision(
                customer_id=customer.id,
                action=rule.code,
                outcome="escalate",
                reason=(
                    f"{rule.code} still due after {chases} reminders; "
                    "stop emailing and put this customer in front of a person"
                ),
                template=rule.template,
            )
        return Decision(
            customer_id=customer.id,
            action=rule.code,
            outcome="action",
            reason=rule.reason,
            template=rule.template,
        )
    return Decision(
        customer_id=customer.id,
        action=None,
        outcome="no_action",
        reason="no rule matched, nothing is due",
    )


def dedupe_key(customer: Customer, action_code: str, seq: int) -> str:
    raw = f"{customer.state_fingerprint()}|{action_code}|{seq}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def template_context(
    customer: Customer,
    settings: Settings,
    today: date,
    last_contacted: Optional[date],
) -> dict:
    return {
        "customer": customer,
        "name": customer.name,
        "first_name": customer.first_name,
        "status": customer.status,
        "status_text": STATUS_LABELS.get(customer.status, customer.status),
        "amount_due": format_money(customer.amount_due, settings.currency),
        "course_fee": format_money(settings.course_fee, settings.currency),
        "first_class_date": (
            customer.first_class_date.strftime("%d %b %Y") if customer.first_class_date else ""
        ),
        "business_name": settings.business_name,
        "support_email": settings.support_email,
        "webapp_url": settings.webapp_url,
        "days_since_contact": (today - last_contacted).days if last_contacted else None,
        "today": today.isoformat(),
    }


def build_plan(
    conn: sqlite3.Connection,
    today: date,
    templates: Optional[TemplateSet] = None,
    settings: Optional[Settings] = None,
) -> list[PlanItem]:
    """Read-only: decide, render, and work out which sends are already done."""
    templates = templates or TemplateSet()
    settings = settings or Settings()
    items: list[PlanItem] = []
    for customer in db.load_customers(conn):
        contact = last_contact(customer, db.last_attempt_date(conn, customer.id))
        decision = decide(customer, today, contact, db.attempt_counts_for_customer(conn, customer.id))
        if decision.outcome != "action":
            items.append(PlanItem(decision=decision))
            continue
        seq = db.count_attempts(conn, customer.id, decision.action) + 1
        key = dedupe_key(customer, decision.action, seq)
        rendered = templates.render(
            decision.template, template_context(customer, settings, today, contact)
        )
        message = Message(
            customer_id=customer.id,
            email=customer.email,
            action=decision.action,
            dedupe_key=key,
            subject=rendered.subject,
            body=rendered.body,
        )
        existing = db.send_by_key(conn, key)
        skip_reason = None
        if existing is not None and existing["status"] in ("claimed", "sent", "orphaned"):
            skip_reason = f"already {existing['status']} at {existing['claimed_at']}"
        items.append(PlanItem(decision=decision, message=message, skip_reason=skip_reason))
    return items


def execute(
    conn: sqlite3.Connection,
    items: list[PlanItem],
    sender,
    today: date,
    now: datetime,
) -> RunReport:
    report = RunReport()
    stamp = now.isoformat(timespec="seconds")
    for item in items:
        decision = item.decision
        report.decisions += 1
        if item.message is None:
            db.record_event(
                conn, stamp, "decision", decision.customer_id, decision.action,
                f"{decision.outcome}: {decision.reason}",
            )
            continue
        if item.skip_reason:
            db.record_event(
                conn, stamp, "skip_duplicate", decision.customer_id, decision.action,
                item.skip_reason,
            )
            report.skipped += 1
            continue
        if not db.claim_send(conn, item.message, stamp):
            db.record_event(
                conn, stamp, "skip_duplicate", decision.customer_id, decision.action,
                "dedupe key already claimed by another run",
            )
            report.skipped += 1
            continue
        db.record_event(
            conn, stamp, "send_claimed", decision.customer_id, decision.action,
            f"key {item.message.dedupe_key[:12]}",
        )
        try:
            sender.send(item.message)
        except Exception as exc:  # transport problems are retried next run
            db.mark_failed(conn, item.message.dedupe_key, str(exc))
            db.record_event(
                conn, stamp, "send_failed", decision.customer_id, decision.action, str(exc)
            )
            report.failed += 1
            continue
        db.mark_sent(conn, item.message.dedupe_key, stamp)
        db.touch_last_contacted(conn, item.message.customer_id, today)
        db.record_event(
            conn, stamp, "send_sent", decision.customer_id, decision.action,
            item.message.subject,
        )
        report.messages.append(item.message)
        report.sent += 1
    return report


def sweep_orphans(conn: sqlite3.Connection, now: datetime, after_minutes: int = 30) -> int:
    """Close claims that were taken but never confirmed.

    A claim with no result means the process died between taking ownership and
    recording the outcome. The message may or may not have gone out, so it is
    never retried automatically: it is parked as 'orphaned' for a human to
    check. That is the at-most-once promise, made explicit.
    """
    cutoff = (now - timedelta(minutes=after_minutes)).isoformat(timespec="seconds")
    rows = db.orphan_claims(conn, cutoff)
    for row in rows:
        detail = f"claim taken at {row['claimed_at']}, no outcome recorded"
        db.mark_orphaned(conn, row["dedupe_key"], detail)
        db.record_event(
            conn, now.isoformat(timespec="seconds"), "send_orphaned",
            row["customer_id"], row["action_code"], detail,
        )
    return len(rows)
