"""Planning is read-only, and it says exactly what a run would do."""
from __future__ import annotations

from datetime import datetime

from conftest import SAMPLE_CSV, TODAY
from followup_engine import db
from followup_engine.engine import build_plan
from followup_engine.sender import RecordingSender
from followup_engine.engine import execute


def plan(conn, templates, settings):
    return build_plan(conn, TODAY, templates, settings)


def test_plan_writes_nothing(conn, templates, settings, tmp_path):
    db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    events_before = len(db.events(conn, limit=1000))
    items = plan(conn, templates, settings)
    assert items
    assert db.send_counts(conn) == {}
    assert len(db.events(conn, limit=1000)) == events_before
    assert not (tmp_path / "outbox").exists()


def test_plan_matches_the_documented_sample_outcome(conn, templates, settings):
    db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    items = plan(conn, templates, settings)
    outcomes = [item.decision.outcome for item in items]
    assert len(items) == 15
    assert outcomes.count("action") == 8
    assert outcomes.count("cooldown") == 2
    assert outcomes.count("no_action") == 3
    assert outcomes.count("suppressed") == 2


def test_rendered_message_has_the_merge_fields_filled(conn, templates, settings):
    db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    items = {item.decision.customer_id: item for item in plan(conn, templates, settings)}
    message = items["C-1001"].message
    assert message is not None
    assert "\u20b94,500" in message.subject
    assert "Hi Asha," in message.body
    assert "asha.rao@example.com" == message.email
    assert "{{" not in message.body


def test_plan_flags_messages_that_are_already_claimed(conn, templates, settings):
    from followup_engine import db as database

    db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    first = next(item for item in plan(conn, templates, settings) if item.message)
    database.claim_send(conn, first.message, "2026-12-11T09:00:00")
    items = plan(conn, templates, settings)
    flagged = [item for item in items if item.skip_reason]
    assert len(flagged) == 1
    assert "already claimed" in flagged[0].skip_reason
