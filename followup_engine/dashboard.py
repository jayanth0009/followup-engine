"""A read-only dashboard over the same database the CLI writes.

Read-only is a feature, not a limitation: the queue you look at should be the
queue the sender would act on, computed the same way, with nothing hidden
behind a second code path.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

from flask import Flask, abort, render_template, request

from . import db
from .engine import STATUS_LABELS, build_plan, last_contact
from .render import TemplateSet
from .settings import Settings, format_money


def create_app(db_path: Path | str, today: date | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB_PATH"] = str(db_path)
    app.config["TODAY"] = today or date.today()
    settings = Settings()
    templates = TemplateSet()

    def connection():
        return db.connect(app.config["DB_PATH"])

    @app.template_filter("money")
    def money(amount):
        return format_money(amount, settings.currency)

    @app.template_filter("status_label")
    def status_label(status):
        return STATUS_LABELS.get(status, status)

    @app.route("/")
    def index():
        conn = connection()
        items = build_plan(conn, app.config["TODAY"], templates, settings)
        customers = {customer.id: customer for customer in db.load_customers(conn)}
        rows = []
        for item in items:
            customer = customers[item.decision.customer_id]
            rows.append(
                {
                    "customer": customer,
                    "decision": item.decision,
                    "skip_reason": item.skip_reason,
                    "last_contact": last_contact(customer, db.last_attempt_date(conn, customer.id)),
                }
            )
        order = {"action": 0, "escalate": 1, "cooldown": 2, "no_action": 3, "suppressed": 4}
        rows.sort(key=lambda row: (order.get(row["decision"].outcome, 9), row["customer"].id))
        counts = {"action": 0, "escalate": 0, "cooldown": 0, "no_action": 0, "suppressed": 0}
        blocked = 0
        for row in rows:
            counts[row["decision"].outcome] = counts.get(row["decision"].outcome, 0) + 1
            if row["skip_reason"]:
                blocked += 1
        send_counts = db.send_counts(conn)
        return render_template(
            "dashboard.html",
            rows=rows,
            counts=counts,
            blocked=blocked,
            send_counts=send_counts,
            today=app.config["TODAY"],
            business=settings.business_name,
        )

    @app.route("/customer/<customer_id>")
    def customer(customer_id: str):
        conn = connection()
        record = db.get_customer(conn, customer_id)
        if record is None:
            abort(404)
        items = {item.decision.customer_id: item for item in build_plan(conn, app.config["TODAY"], templates, settings)}
        item = items.get(customer_id)
        return render_template(
            "customer.html",
            customer=record,
            item=item,
            contact=last_contact(record, db.last_attempt_date(conn, customer_id)),
            sends=db.sends_for_customer(conn, customer_id),
            events=db.events(conn, limit=50, customer_id=customer_id),
            today=app.config["TODAY"],
            business=settings.business_name,
        )

    @app.route("/audit")
    def audit():
        conn = connection()
        kind = request.args.get("kind") or None
        rows = db.events(conn, limit=200, kind=kind)
        kinds = sorted({row["kind"] for row in db.events(conn, limit=1000)})
        return render_template(
            "audit.html",
            events=rows,
            kinds=kinds,
            selected=kind,
            today=app.config["TODAY"],
            business=settings.business_name,
        )

    return app
