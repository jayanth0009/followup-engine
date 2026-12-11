"""SQLite storage: schema, CSV import, and the queries the engine needs.

One file, no server, no ORM. The interesting part is the `sends` table: its
UNIQUE dedupe_key is the whole idempotency guarantee, enforced by the database
rather than by the caller remembering to check.
"""
from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Optional

from .models import Customer, Message

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    amount_due_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'INR',
    last_contacted TEXT,
    first_class_date TEXT,
    onboarding_complete INTEGER NOT NULL DEFAULT 0,
    licence_verified INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    customer_id TEXT NOT NULL,
    action_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('claimed', 'sent', 'failed', 'orphaned')),
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    sent_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    error TEXT
);

CREATE INDEX IF NOT EXISTS sends_customer_action ON sends (customer_id, action_code);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    customer_id TEXT,
    action_code TEXT,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS events_customer ON events (customer_id, ts);
"""

KNOWN_STATUSES = (
    "payment_pending",
    "tentative",
    "onboarding_in_progress",
    "onboarding_not_started",
    "scheduled",
    "cancelled",
    "do_not_contact",
)

TRUE_WORDS = {"1", "true", "yes", "y", "t"}
FALSE_WORDS = {"0", "false", "no", "n", "f", ""}


def connect(path: Path | str) -> sqlite3.Connection:
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(path: Path | str) -> sqlite3.Connection:
    conn = connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# --------------------------------------------------------------------------
# CSV import
# --------------------------------------------------------------------------

REQUIRED_COLUMNS = ("id", "name", "email", "status")

CSV_TEMPLATE = "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"


@dataclass
class ImportReport:
    inserted: int = 0
    updated: int = 0
    duplicate_rows: int = 0
    shared_emails: int = 0
    rejected: int = 0
    problems: list[str] = field(default_factory=list)


def _parse_date(value: str, field_name: str, line: int) -> Optional[date]:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"line {line}: {field_name} must be YYYY-MM-DD, got {value!r}")


def _parse_bool(value: str, field_name: str, line: int, default: bool) -> bool:
    value = (value or "").strip().lower()
    if value in TRUE_WORDS:
        return True
    if value in FALSE_WORDS:
        return default if value == "" else False
    raise ValueError(f"line {line}: {field_name} must be true/false, got {value!r}")


def _parse_amount(value: str, line: int) -> Decimal:
    value = (value or "").strip().replace(",", "")
    if not value:
        return Decimal("0")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"line {line}: amount_due must be a number, got {value!r}")
    if amount < 0:
        raise ValueError(f"line {line}: amount_due cannot be negative")
    return amount


def parse_row(row: dict, line: int) -> Customer:
    status = (row.get("status") or "").strip().lower()
    if status not in KNOWN_STATUSES:
        raise ValueError(f"line {line}: unknown status {status!r}")
    email = (row.get("email") or "").strip().lower()
    if "@" not in email:
        raise ValueError(f"line {line}: email looks wrong: {row.get('email')!r}")
    return Customer(
        id=(row.get("id") or "").strip(),
        name=(row.get("name") or "").strip(),
        email=email,
        status=status,
        amount_due=_parse_amount(row.get("amount_due", ""), line),
        last_contacted=_parse_date(row.get("last_contacted", ""), "last_contacted", line),
        first_class_date=_parse_date(row.get("first_class_date", ""), "first_class_date", line),
        onboarding_complete=_parse_bool(row.get("onboarding_complete", ""), "onboarding_complete", line, False),
        licence_verified=_parse_bool(row.get("licence_verified", ""), "licence_verified", line, True),
        notes=(row.get("notes") or "").strip(),
    )


def import_csv(conn: sqlite3.Connection, path: Path | str, now: datetime) -> ImportReport:
    """Upsert customers from a CSV.

    Duplicate ids inside one file are upserted (last row wins) and audited,
    because the real sheet does contain repeated rows. Nothing here is
    silently dropped.
    """
    report = ImportReport()
    seen_ids: dict[str, int] = {}
    email_to_ids: dict[str, set[str]] = {}
    stamp = now.isoformat(timespec="seconds")

    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in REQUIRED_COLUMNS if name not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")
        for line, row in enumerate(reader, start=2):
            try:
                customer = parse_row(row, line)
            except ValueError as exc:
                report.rejected += 1
                report.problems.append(str(exc))
                record_event(conn, stamp, "import_rejected", None, None, str(exc))
                continue
            if not customer.id:
                report.rejected += 1
                report.problems.append(f"line {line}: empty id")
                continue
            if customer.id in seen_ids:
                report.duplicate_rows += 1
                detail = f"id {customer.id} repeated on lines {seen_ids[customer.id]} and {line}; kept line {line}"
                report.problems.append(detail)
                record_event(conn, stamp, "duplicate_row", customer.id, None, detail)
            seen_ids[customer.id] = line
            email_to_ids.setdefault(customer.email, set()).add(customer.id)
            existing = conn.execute("SELECT id FROM customers WHERE id = ?", (customer.id,)).fetchone()
            _upsert_customer(conn, customer, stamp)
            if existing:
                report.updated += 1
            else:
                report.inserted += 1
        for email, ids in email_to_ids.items():
            if len(ids) > 1:
                report.shared_emails += 1
                detail = f"{email} used by {', '.join(sorted(ids))}"
                report.problems.append(f"shared email: {detail}")
                record_event(conn, stamp, "shared_email", None, None, detail)
    conn.commit()
    return report


def _upsert_customer(conn: sqlite3.Connection, customer: Customer, stamp: str) -> None:
    conn.execute(
        """
        INSERT INTO customers (id, name, email, status, amount_due_cents, currency,
                               last_contacted, first_class_date, onboarding_complete,
                               licence_verified, notes, updated_at)
        VALUES (?, ?, ?, ?, ?, 'INR', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            email = excluded.email,
            status = excluded.status,
            amount_due_cents = excluded.amount_due_cents,
            last_contacted = excluded.last_contacted,
            first_class_date = excluded.first_class_date,
            onboarding_complete = excluded.onboarding_complete,
            licence_verified = excluded.licence_verified,
            notes = excluded.notes,
            updated_at = excluded.updated_at
        """,
        (
            customer.id,
            customer.name,
            customer.email,
            customer.status,
            customer.amount_due_cents,
            customer.last_contacted.isoformat() if customer.last_contacted else None,
            customer.first_class_date.isoformat() if customer.first_class_date else None,
            int(customer.onboarding_complete),
            int(customer.licence_verified),
            customer.notes,
            stamp,
        ),
    )


def save_customer(conn: sqlite3.Connection, customer: Customer, stamp: str | None = None) -> None:
    """Insert or replace one customer. Used by the importer and by tests."""
    _upsert_customer(conn, customer, stamp or datetime.now().isoformat(timespec="seconds"))
    conn.commit()


def _row_to_customer(row: sqlite3.Row) -> Customer:
    return Customer(
        id=row["id"],
        name=row["name"],
        email=row["email"],
        status=row["status"],
        amount_due=Decimal(row["amount_due_cents"]) / 100,
        last_contacted=date.fromisoformat(row["last_contacted"]) if row["last_contacted"] else None,
        first_class_date=date.fromisoformat(row["first_class_date"]) if row["first_class_date"] else None,
        onboarding_complete=bool(row["onboarding_complete"]),
        licence_verified=bool(row["licence_verified"]),
        notes=row["notes"],
    )


def load_customers(conn: sqlite3.Connection) -> list[Customer]:
    rows = conn.execute("SELECT * FROM customers ORDER BY id").fetchall()
    return [_row_to_customer(row) for row in rows]


def get_customer(conn: sqlite3.Connection, customer_id: str) -> Optional[Customer]:
    row = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    return _row_to_customer(row) if row else None


# --------------------------------------------------------------------------
# sends
# --------------------------------------------------------------------------


def send_by_key(conn: sqlite3.Connection, dedupe_key: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM sends WHERE dedupe_key = ?", (dedupe_key,)).fetchone()


def count_attempts(conn: sqlite3.Connection, customer_id: str, action_code: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sends WHERE customer_id = ? AND action_code = ? "
        "AND status IN ('sent', 'orphaned')",
        (customer_id, action_code),
    ).fetchone()
    return int(row["n"])


# A send that was recorded as 'sent' happened; an 'orphaned' claim may have
# happened. Both consume a chase cycle, because neither may be repeated.
ATTEMPT_STATUSES = ("sent", "orphaned")


def attempt_counts_for_customer(conn: sqlite3.Connection, customer_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT action_code, COUNT(*) AS n FROM sends "
        "WHERE customer_id = ? AND status IN ('sent', 'orphaned') GROUP BY action_code",
        (customer_id,),
    ).fetchall()
    return {row["action_code"]: int(row["n"]) for row in rows}


def last_attempt_date(conn: sqlite3.Connection, customer_id: str) -> Optional[date]:
    """When we last tried to contact this customer, sent or not."""
    row = conn.execute(
        "SELECT MAX(COALESCE(sent_at, claimed_at)) AS latest FROM sends "
        "WHERE customer_id = ? AND status IN ('sent', 'orphaned')",
        (customer_id,),
    ).fetchone()
    if not row or not row["latest"]:
        return None
    return datetime.fromisoformat(row["latest"]).date()


def claim_send(conn: sqlite3.Connection, message: Message, claimed_at: str) -> bool:
    """Take ownership of a send. Returns False when it is not ours to make.

    A brand-new key is inserted as 'claimed' before anything leaves the
    process. An existing 'failed' row may be retried (the message never went
    out); 'claimed', 'sent' and 'orphaned' rows are final.
    """
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO sends (dedupe_key, customer_id, action_code, status, subject, body, claimed_at)
                VALUES (?, ?, ?, 'claimed', ?, ?, ?)
                """,
                (message.dedupe_key, message.customer_id, message.action, message.subject, message.body, claimed_at),
            )
        return True
    except sqlite3.IntegrityError:
        row = send_by_key(conn, message.dedupe_key)
        if row is not None and row["status"] == "failed":
            with conn:
                conn.execute(
                    "UPDATE sends SET status = 'claimed', claimed_at = ?, attempts = attempts + 1, error = NULL "
                    "WHERE dedupe_key = ? AND status = 'failed'",
                    (claimed_at, message.dedupe_key),
                )
            return True
        return False


def mark_sent(conn: sqlite3.Connection, dedupe_key: str, sent_at: str) -> None:
    with conn:
        conn.execute(
            "UPDATE sends SET status = 'sent', sent_at = ? WHERE dedupe_key = ? AND status = 'claimed'",
            (sent_at, dedupe_key),
        )


def mark_failed(conn: sqlite3.Connection, dedupe_key: str, error: str) -> None:
    with conn:
        conn.execute(
            "UPDATE sends SET status = 'failed', error = ? WHERE dedupe_key = ? AND status = 'claimed'",
            (error, dedupe_key),
        )


def orphan_claims(conn: sqlite3.Connection, cutoff: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sends WHERE status = 'claimed' AND claimed_at <= ? ORDER BY claimed_at",
        (cutoff,),
    ).fetchall()


def mark_orphaned(conn: sqlite3.Connection, dedupe_key: str, detail: str) -> None:
    with conn:
        conn.execute(
            "UPDATE sends SET status = 'orphaned', error = ? WHERE dedupe_key = ? AND status = 'claimed'",
            (detail, dedupe_key),
        )


def sends_for_customer(conn: sqlite3.Connection, customer_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sends WHERE customer_id = ? ORDER BY claimed_at DESC, id DESC",
        (customer_id,),
    ).fetchall()


def send_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM sends GROUP BY status").fetchall()
    return {row["status"]: int(row["n"]) for row in rows}


def touch_last_contacted(conn: sqlite3.Connection, customer_id: str, day: date) -> None:
    with conn:
        conn.execute("UPDATE customers SET last_contacted = ? WHERE id = ?", (day.isoformat(), customer_id))


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------


def record_event(
    conn: sqlite3.Connection,
    ts: str,
    kind: str,
    customer_id: Optional[str] = None,
    action_code: Optional[str] = None,
    detail: str = "",
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO events (ts, kind, customer_id, action_code, detail) VALUES (?, ?, ?, ?, ?)",
            (ts, kind, customer_id, action_code, detail),
        )


def events(
    conn: sqlite3.Connection,
    limit: int = 50,
    customer_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> list[sqlite3.Row]:
    query = "SELECT * FROM events"
    clauses = []
    params: list = []
    if customer_id:
        clauses.append("customer_id = ?")
        params.append(customer_id)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return conn.execute(query, params).fetchall()
