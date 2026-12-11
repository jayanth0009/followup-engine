"""Command line entry point: init-db, import, plan, run, log, rules, serve."""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, time
from pathlib import Path

from . import db
from .engine import build_plan, execute, sweep_orphans
from .render import TemplateSet
from .rules import rule_table
from .sender import OutboxSender

DEFAULT_DB = "data/followup.db"


def _parse_now(value: str) -> tuple[date, datetime]:
    """Accept a date or a full timestamp so runs are reproducible."""
    if len(value) == 10:
        today = date.fromisoformat(value)
        return today, datetime.combine(today, time(9, 0))
    moment = datetime.fromisoformat(value)
    return moment.date(), moment


def _summary(items) -> str:
    counts = {"action": 0, "escalate": 0, "cooldown": 0, "no_action": 0, "suppressed": 0}
    skipped = 0
    for item in items:
        counts[item.decision.outcome] = counts.get(item.decision.outcome, 0) + 1
        if item.skip_reason:
            skipped += 1
    return (
        f"{len(items)} customers | {counts['action']} due, {skipped} already sent, "
        f"{counts['escalate']} need a call, {counts['cooldown']} in cooldown, "
        f"{counts['no_action']} nothing due, {counts['suppressed']} suppressed"
    )


def cmd_init(args) -> int:
    db.init_db(args.db)
    print(f"initialised {args.db}")
    return 0


def cmd_import(args) -> int:
    conn = db.init_db(args.db)
    report = db.import_csv(conn, args.csv, datetime.now())
    print(f"imported {args.csv}")
    print(f"  inserted {report.inserted}, updated {report.updated}")
    print(f"  duplicate rows {report.duplicate_rows}, shared emails {report.shared_emails}, rejected {report.rejected}")
    for problem in report.problems:
        print(f"  note: {problem}")
    return 0 if report.rejected == 0 else 1


def cmd_plan(args) -> int:
    today, _ = _parse_now(args.now)
    conn = db.init_db(args.db)
    items = build_plan(conn, today, TemplateSet(), None)
    print(f"plan for {today.isoformat()} (dry run, nothing is written)")
    print(_summary(items))
    print()
    for item in items:
        decision = item.decision
        if item.message is None:
            print(f"- {decision.customer_id:<10} {decision.outcome:<11} {decision.reason}")
            continue
        flag = "SKIP" if item.skip_reason else "SEND"
        print(f"- {decision.customer_id:<10} {flag:<11} {decision.action}: {decision.reason}")
        if item.skip_reason:
            print(f"    blocked: {item.skip_reason}")
        print(f"    to: {item.message.email}")
        print(f"    subject: {item.message.subject}")
        for line in item.message.body.strip().splitlines():
            print(f"    | {line}")
        print()
    return 0


def cmd_run(args) -> int:
    today, now = _parse_now(args.now)
    conn = db.init_db(args.db)
    orphans = sweep_orphans(conn, now, args.orphan_after_minutes)
    items = build_plan(conn, today, TemplateSet(), None)
    sender = OutboxSender(args.outbox)
    report = execute(conn, items, sender, today, now)
    print(_summary(items))
    print(
        f"run at {now.isoformat(timespec='seconds')}: sent {report.sent}, "
        f"skipped {report.skipped}, failed {report.failed}, orphaned {orphans}"
    )
    print(f"outbox: {Path(args.outbox).resolve()}")
    for message in report.messages:
        print(f"  sent {message.customer_id} {message.action} -> {message.email}")
    return 0


def cmd_log(args) -> int:
    conn = db.init_db(args.db)
    rows = db.events(conn, limit=args.limit, customer_id=args.customer, kind=args.kind)
    if not rows:
        print("no events")
        return 0
    for row in rows:
        who = row["customer_id"] or "-"
        print(f"{row['ts']}  {row['kind']:<15} {who:<10} {row['detail']}")
    return 0


def cmd_rules(args) -> int:
    print(f"{'priority':<9}{'code':<22}{'cooldown':<10}reason")
    for rule in rule_table():
        print(f"{rule.priority:<9}{rule.code:<22}{rule.cooldown_days:<10}{rule.reason}")
    return 0


def cmd_serve(args) -> int:
    from .dashboard import create_app

    today = date.fromisoformat(args.today) if args.today else date.today()
    app = create_app(args.db, today)
    print(f"dashboard on http://127.0.0.1:{args.port} (db {args.db}, decisions as of {today})")
    app.run(host=args.host, port=args.port, debug=False)
    return 0


def _add_db_option(parser: argparse.ArgumentParser) -> None:
    """--db works before or after the subcommand, as the README shows."""
    parser.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help=f"SQLite file (default {DEFAULT_DB})",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="followup", description="Customer follow-up engine")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite file (default {DEFAULT_DB})")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create the database").set_defaults(func=cmd_init)

    p_import = sub.add_parser("import", help="upsert customers from a CSV")
    p_import.add_argument("csv")
    p_import.set_defaults(func=cmd_import)

    p_plan = sub.add_parser("plan", help="show every decision and rendered message, write nothing")
    p_plan.add_argument("--now", default=date.today().isoformat(), help="date or timestamp to decide as of")
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser("run", help="claim and send the messages that are due")
    p_run.add_argument("--now", default=date.today().isoformat(), help="date or timestamp to run as of")
    p_run.add_argument("--outbox", default="outbox", help="directory for .eml files")
    p_run.add_argument("--orphan-after-minutes", type=int, default=30)
    p_run.set_defaults(func=cmd_run)

    p_log = sub.add_parser("log", help="read the audit log")
    p_log.add_argument("--limit", type=int, default=40)
    p_log.add_argument("--customer")
    p_log.add_argument("--kind")
    p_log.set_defaults(func=cmd_log)

    sub.add_parser("rules", help="print the rule table").set_defaults(func=cmd_rules)

    p_serve = sub.add_parser("serve", help="run the read-only dashboard")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=5000)
    p_serve.add_argument("--today", help="decide as of this date (default: today)")
    p_serve.set_defaults(func=cmd_serve)

    for subparser in sub.choices.values():
        _add_db_option(subparser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.db = getattr(args, "db", DEFAULT_DB)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
