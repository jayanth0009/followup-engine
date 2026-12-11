"""Shared fixtures: a fresh database per test and a builder for customers."""
from __future__ import annotations

import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from followup_engine import db
from followup_engine.models import Customer
from followup_engine.render import TemplateSet
from followup_engine.settings import Settings

TODAY = date(2026, 12, 11)
SAMPLE_CSV = Path(__file__).resolve().parents[1] / "samples" / "customers.csv"


@pytest.fixture
def conn(tmp_path):
    return db.init_db(tmp_path / "followup.db")


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
def templates():
    return TemplateSet()


@pytest.fixture
def customer_factory(conn):
    def make(**overrides) -> Customer:
        values = dict(
            id="C-0001",
            name="Test Customer",
            email="test.customer@example.com",
            status="payment_pending",
            amount_due=Decimal("4500"),
            last_contacted=None,
            first_class_date=None,
            onboarding_complete=True,
            licence_verified=True,
            notes="",
        )
        values.update(overrides)
        customer = Customer(**values)
        db.save_customer(conn, customer, stamp="2026-12-01T09:00:00")
        return customer

    return make
