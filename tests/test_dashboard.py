"""The dashboard renders the same queue the sender would act on."""
from __future__ import annotations

from datetime import datetime

import pytest

from conftest import SAMPLE_CSV, TODAY
from followup_engine import db
from followup_engine.dashboard import create_app
from followup_engine.engine import build_plan, execute
from followup_engine.render import TemplateSet
from followup_engine.sender import RecordingSender
from followup_engine.settings import Settings


@pytest.fixture
def app(tmp_path):
    path = tmp_path / "dash.db"
    conn = db.init_db(path)
    db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    return create_app(path, TODAY), path


def test_queue_page_lists_customers_and_counts(app):
    response = app[0].test_client().get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Asha Rao" in body
    assert "due now" in body
    assert "payment_reminder" in body
    assert "Pooja Desai" in body


def test_customer_page_shows_the_rendered_message(app):
    response = app[0].test_client().get("/customer/C-1001")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "still pending" in body
    assert "dedupe key" in body


def test_customer_page_404s_for_unknown_ids(app):
    assert app[0].test_client().get("/customer/C-9999").status_code == 404


def test_audit_page_shows_sends_and_filters(app):
    conn = db.connect(app[1])
    execute(
        conn,
        build_plan(conn, TODAY, TemplateSet(), Settings()),
        RecordingSender(),
        TODAY,
        datetime(2026, 12, 11, 9, 0),
    )
    client = app[0].test_client()
    body = client.get("/audit").get_data(as_text=True)
    assert "send_sent" in body
    filtered = client.get("/audit?kind=send_sent").get_data(as_text=True)
    assert "send_sent" in filtered
    assert "<code>duplicate_row</code>" not in filtered


def test_pages_are_read_only(app):
    client = app[0].test_client()
    conn = db.connect(app[1])
    before = len(db.events(conn, limit=1000))
    for _ in range(3):
        client.get("/")
        client.get("/customer/C-1001")
        client.get("/audit")
    assert len(db.events(conn, limit=1000)) == before
