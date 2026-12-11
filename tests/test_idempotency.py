"""The promise: a customer never receives the same follow-up twice."""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import SAMPLE_CSV, TODAY
from followup_engine import db
from followup_engine.models import Customer
from followup_engine.engine import build_plan, dedupe_key, execute, sweep_orphans
from followup_engine.sender import OutboxSender, RecordingSender
from followup_engine.settings import Settings

NOW = datetime(2026, 12, 11, 9, 0)


def run_once(conn, sender, templates, settings, now=NOW, today=TODAY):
    orphans = sweep_orphans(conn, now)
    items = build_plan(conn, today, templates, settings)
    report = execute(conn, items, sender, today, now)
    return report, orphans, items


class CrashAfterSend(RecordingSender):
    """Records the message, then dies the way a killed process would."""

    def send(self, message):
        super().send(message)
        raise KeyboardInterrupt


class CrashBeforeSend(RecordingSender):
    def send(self, message):
        raise KeyboardInterrupt


@pytest.fixture
def seeded(conn, templates, settings):
    db.import_csv(conn, SAMPLE_CSV, NOW)
    return conn


def test_second_run_sends_nothing(seeded, templates, settings):
    """The plain case: the cooldown already stops a same-day rerun."""
    sender = RecordingSender()
    first, _, _ = run_once(seeded, sender, templates, settings)
    assert first.sent == 8
    second, _, _ = run_once(seeded, sender, templates, settings, now=NOW + timedelta(hours=2))
    assert second.sent == 0
    assert len(sender.sent) == 8


def test_stale_sheet_refresh_cannot_reopen_a_sent_followup(seeded, templates, settings):
    """The sheet is re-imported with its old last_contacted dates. The engine
    still counts its own sends as contact, so nothing reopens."""
    sender = RecordingSender()
    run_once(seeded, sender, templates, settings)
    db.import_csv(seeded, SAMPLE_CSV, NOW)
    second, _, items = run_once(seeded, sender, templates, settings, now=NOW + timedelta(hours=2))
    assert second.sent == 0
    assert len(sender.sent) == 8
    assert [item for item in items if item.message] == []


def test_claim_is_unique_per_message(seeded):
    from followup_engine.models import Message

    message = Message("C-1001", "asha.rao@example.com", "payment_reminder", "k" * 64, "s", "b")
    stamp = NOW.isoformat(timespec="seconds")
    assert db.claim_send(seeded, message, stamp) is True
    assert db.claim_send(seeded, message, stamp) is False


def test_plan_refuses_a_message_that_is_already_claimed(seeded, templates, settings):
    """A crashed run leaves a claim behind; the next plan must not re-offer it."""
    items = build_plan(seeded, TODAY, templates, settings)
    first = next(item for item in items if item.message)
    assert db.claim_send(seeded, first.message, NOW.isoformat(timespec="seconds"))
    replanned = {item.decision.customer_id: item for item in build_plan(seeded, TODAY, templates, settings)}
    assert replanned[first.decision.customer_id].skip_reason.startswith("already claimed")


def test_duplicate_sheet_rows_produce_one_message(seeded, templates, settings):
    sender = RecordingSender()
    run_once(seeded, sender, templates, settings)
    tanvi = [message for message in sender.sent if message.customer_id == "C-1013"]
    assert len(tanvi) == 1


def test_crash_after_send_is_never_repeated(seeded, templates, settings):
    sender = CrashAfterSend()
    with pytest.raises(KeyboardInterrupt):
        run_once(seeded, sender, templates, settings)
    assert len(sender.sent) == 1
    claimed = db.send_counts(seeded)
    assert claimed.get("claimed") == 1

    # A later run parks the interrupted claim and never re-sends that message.
    retry = RecordingSender()
    report, orphans, _ = run_once(seeded, retry, templates, settings, now=NOW + timedelta(hours=2))
    assert orphans == 1
    assert [m for m in retry.sent if m.customer_id == "C-1001"] == []
    assert len(retry.sent) == 7  # everyone else was untouched by the crash
    assert db.send_counts(seeded).get("orphaned") == 1
    kinds = [row["kind"] for row in db.events(seeded, limit=200)]
    assert "send_orphaned" in kinds

    # Once the cooldown has passed, the next chase is a normal new cycle.
    later = TODAY + timedelta(days=5)
    third = RecordingSender()
    run_once(seeded, third, templates, settings, now=NOW + timedelta(days=5), today=later)
    chases = [m for m in third.sent if m.customer_id == "C-1001"]
    assert len(chases) == 1
    assert chases[0].dedupe_key != sender.sent[0].dedupe_key


def test_crash_before_send_does_not_resend_either(seeded, templates, settings):
    sender = CrashBeforeSend()
    with pytest.raises(KeyboardInterrupt):
        run_once(seeded, sender, templates, settings)
    assert sender.sent == []
    retry = RecordingSender()
    report, orphans, _ = run_once(seeded, retry, templates, settings, now=NOW + timedelta(hours=2))
    assert orphans == 1
    assert [m for m in retry.sent if m.customer_id == "C-1001"] == []
    assert len(retry.sent) == 7


def test_transport_failure_is_retried_on_the_next_run(seeded, templates, settings):
    flaky = RecordingSender()
    flaky.fail_on_call = 1
    first, _, _ = run_once(seeded, flaky, templates, settings)
    assert first.failed == 1
    assert first.sent == 7

    second, _, _ = run_once(seeded, flaky, templates, settings, now=NOW + timedelta(minutes=10))
    assert second.sent == 1
    assert second.failed == 0
    row = seeded.execute("SELECT * FROM sends WHERE status = 'sent' AND attempts = 2").fetchone()
    assert row is not None


def test_two_workers_racing_for_one_claim(seeded):
    from followup_engine.models import Message

    key = dedupe_key(db.load_customers(seeded)[0], "payment_reminder", 1)
    message = Message("C-1001", "asha.rao@example.com", "payment_reminder", key, "s", "b")
    results: list[bool] = []
    lock = threading.Lock()
    db_file = seeded.execute("PRAGMA database_list").fetchone()["file"]

    def worker():
        conn = db.connect(db_file)
        try:
            ok = db.claim_send(conn, message, NOW.isoformat(timespec="seconds"))
        finally:
            conn.close()
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1


def test_changed_state_earns_a_new_followup(seeded, templates, settings):
    sender = RecordingSender()
    run_once(seeded, sender, templates, settings)
    first_keys = {message.customer_id: message.dedupe_key for message in sender.sent}

    customer = db.get_customer(seeded, "C-1001")
    db.save_customer(
        seeded,
        Customer(
            id=customer.id,
            name=customer.name,
            email=customer.email,
            status=customer.status,
            amount_due=Decimal("3000"),
            last_contacted=customer.last_contacted,
            first_class_date=customer.first_class_date,
            onboarding_complete=customer.onboarding_complete,
            licence_verified=customer.licence_verified,
            notes=customer.notes,
        ),
    )
    later = TODAY + timedelta(days=4)
    report, _, _ = run_once(seeded, sender, templates, settings, now=NOW + timedelta(days=4), today=later)
    resent = [m for m in sender.sent if m.customer_id == "C-1001"]
    assert len(resent) == 2
    assert resent[0].dedupe_key != resent[1].dedupe_key
    assert first_keys["C-1001"] == resent[0].dedupe_key


def test_a_rerun_on_the_same_day_cannot_chase_twice(seeded, templates, settings):
    sender = RecordingSender()
    run_once(seeded, sender, templates, settings)
    db.import_csv(seeded, SAMPLE_CSV, NOW)
    run_once(seeded, sender, templates, settings, now=NOW + timedelta(hours=6))
    assert len([m for m in sender.sent if m.customer_id == "C-1001"]) == 1


def test_a_later_chase_is_a_new_cycle_with_a_new_key(seeded, templates, settings):
    """Chasing again after the cooldown is a deliberate new cycle, not a rerun."""
    sender = RecordingSender()
    run_once(seeded, sender, templates, settings)
    run_once(seeded, sender, templates, settings, now=NOW + timedelta(days=10), today=TODAY + timedelta(days=10))
    chases = [m for m in sender.sent if m.customer_id == "C-1001"]
    assert len(chases) == 2
    assert chases[0].dedupe_key != chases[1].dedupe_key


def test_nagging_stops_after_max_sends(seeded, templates, settings):
    sender = RecordingSender()
    for offset in (0, 5, 10, 15):
        run_once(
            seeded,
            sender,
            templates,
            settings,
            now=NOW + timedelta(days=offset),
            today=TODAY + timedelta(days=offset),
        )
    chases = [m for m in sender.sent if m.customer_id == "C-1001"]
    assert len(chases) == 3
    items = {
        item.decision.customer_id: item
        for item in build_plan(seeded, TODAY + timedelta(days=20), templates, settings)
    }
    assert items["C-1001"].decision.outcome == "escalate"
    assert items["C-1001"].message is None


def test_orphan_sweep_leaves_fresh_claims_alone(seeded, templates, settings):
    sender = CrashBeforeSend()
    with pytest.raises(KeyboardInterrupt):
        run_once(seeded, sender, templates, settings)
    assert sweep_orphans(seeded, NOW + timedelta(minutes=5), after_minutes=30) == 0
    assert db.send_counts(seeded).get("claimed") == 1


def test_outbox_files_are_unique_per_message(tmp_path):
    sender = OutboxSender(tmp_path / "out")
    from followup_engine.models import Message

    message = Message("C-1", "a@example.com", "payment_reminder", "k" * 64, "Subject", "Body")
    sender.send(message)
    sender.send(message)
    assert len(list((tmp_path / "out").glob("*.eml"))) == 1
