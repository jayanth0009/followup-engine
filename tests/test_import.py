"""CSV import: duplicates, bad rows, and normalisation."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from conftest import SAMPLE_CSV
from followup_engine import db


def test_sample_csv_imports_cleanly(conn):
    report = db.import_csv(conn, SAMPLE_CSV, datetime(2026, 12, 11, 9, 0))
    assert report.rejected == 0
    assert report.inserted == 15
    assert report.duplicate_rows == 1
    assert report.shared_emails == 1
    assert len(db.load_customers(conn)) == 15


def test_duplicate_row_is_upserted_not_duplicated(conn, tmp_path):
    csv_path = tmp_path / "dupes.csv"
    csv_path.write_text(
        "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"
        "C-1,Asha Rao,ASHA@example.com,payment_pending,4500,,,true,true,first\n"
        "C-1,Asha Rao,asha@example.com,payment_pending,3500,,,true,true,second\n"
    )
    report = db.import_csv(conn, csv_path, datetime(2026, 12, 11, 9, 0))
    customers = db.load_customers(conn)
    assert len(customers) == 1
    assert customers[0].amount_due == 3500  # last row wins
    assert report.duplicate_rows == 1
    kinds = [row["kind"] for row in db.events(conn, limit=50)]
    assert "duplicate_row" in kinds


def test_emails_are_normalised(conn, tmp_path):
    csv_path = tmp_path / "case.csv"
    csv_path.write_text(
        "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"
        "C-1,Asha Rao,  ASHA.RAO@Example.COM ,payment_pending,100,,,true,true,\n"
    )
    db.import_csv(conn, csv_path, datetime(2026, 12, 11, 9, 0))
    assert db.load_customers(conn)[0].email == "asha.rao@example.com"


def test_unknown_status_is_rejected_with_a_reason(conn, tmp_path):
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(
        "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"
        "C-1,Asha Rao,asha@example.com,weird_status,100,,,true,true,\n"
    )
    report = db.import_csv(conn, csv_path, datetime(2026, 12, 11, 9, 0))
    assert report.rejected == 1
    assert "unknown status" in report.problems[0]
    assert db.load_customers(conn) == []


def test_bad_date_is_rejected(conn, tmp_path):
    csv_path = tmp_path / "baddate.csv"
    csv_path.write_text(
        "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"
        "C-1,Asha Rao,asha@example.com,payment_pending,100,05/12/2026,,true,true,\n"
    )
    report = db.import_csv(conn, csv_path, datetime(2026, 12, 11, 9, 0))
    assert report.rejected == 1
    assert "YYYY-MM-DD" in report.problems[0]


def test_missing_columns_fail_loudly(conn, tmp_path):
    csv_path = tmp_path / "thin.csv"
    csv_path.write_text("id,name\nC-1,Asha\n")
    with pytest.raises(ValueError):
        db.import_csv(conn, csv_path, datetime(2026, 12, 11, 9, 0))
