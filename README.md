# Follow-up engine

Decide who needs a follow-up, render it, send it once, and prove it in an audit log.

47 tests, all passing. Python 3.10+, SQLite, Flask for the read-only dashboard, no external services.

![Queue dashboard](docs/dashboard.png)

## The problem

A customer-operations person owns a sheet of a few hundred customers. Every morning they work out
who needs a payment reminder, who has not finished onboarding, whose class cannot start because a
licence is missing, and who just finished their first class. Each one is a separate email. The
messages are near-identical, so the failure mode is not "wrong words", it is **the same person
getting the same email twice**: a re-run after a crash, two people working the sheet, a duplicated
row, a stale refresh of the CSV.

A spreadsheet plus copy-paste gets you most of the way there and then double-sends silently. This
tool does the same job with the duplicate-send problem designed out, and with every decision
written down.

## What it does

- Imports a CSV of customers (upsert by id, duplicate rows audited, bad rows rejected with a reason).
- Runs a small table of rules to decide one action per customer, with the reason recorded.
- Renders the message from a template file, filling the merge fields from the customer's row.
- Claims each message in SQLite before sending it, so a rerun, a crash, or two concurrent runs
  cannot produce a second copy.
- Sends to an outbox directory as `.eml` files (no SMTP, nothing can leave the machine).
- Logs every decision, claim, send, skip, failure and orphan to an append-only audit table.
- Serves a read-only dashboard over the same database, computing the queue with the same code path.

## How it works

```
CSV ──► import ──► customers ──► rules ──► decision (action | cooldown | escalate | no action)
                                              │
                                    templates │ render
                                              ▼
                                     dedupe key ──► claim row (UNIQUE) ──► sender ──► outbox/*.eml
                                              │                                   │
                                              └────────────► audit events ◄───────┘
                                                                  │
                                                          read-only dashboard
```

| Module | Job |
| --- | --- |
| `followup_engine/rules.py` | The rule table: code, priority, cooldown, max sends, pure predicate |
| `followup_engine/engine.py` | Decide, build the plan, claim and execute, sweep orphans |
| `followup_engine/db.py` | Schema, CSV import, the `sends` table that enforces uniqueness |
| `followup_engine/render.py` | Loads `<rule>.txt` templates, splits the subject line, fills merge fields |
| `followup_engine/sender.py` | The only seam where a message could leave the process |
| `followup_engine/cli.py` | `init-db`, `import`, `plan`, `run`, `log`, `rules`, `serve` |
| `followup_engine/dashboard.py` | Flask app, three read-only pages |

## The rules

Rules are data, not branches. Each is a frozen dataclass with a pure predicate over
`(customer, today)`, so the whole table can be tested without a database or a clock.

```
$ followup rules
priority code                  cooldown  reason
10       payment_reminder      3         booking held with money still outstanding
20       licence_missing       2         class starts within 10 days and no LMV licence is on file
30       onboarding_nudge      5         onboarding incomplete, so no class can be scheduled
40       first_class_followup  14        first class has happened, balance and next slot are still open
```

The first matching rule wins. A customer who owes money *and* is missing a licence hears about the
money first, because that is the order the money matters in. `cancelled` and `do_not_contact` are
suppressed before any rule is consulted.

## Never twice: how the guarantee is enforced

Three separate mechanisms, because they answer three different questions.

**1. A claim row exists before the message does.** `execute` inserts a row with
`status = 'claimed'` and a `UNIQUE dedupe_key` in its own committed transaction. Only if that insert
succeeds does it call the sender. Two processes racing, or a rerun after a crash, collide on the
index and the loser stops. The unique index is the lock; there is no "check then send" window.

**2. The dedupe key is derived from the customer's state, not from the clock.**

```
dedupe_key = sha256(customer_id | status | amount_due | first_class_date | onboarding | licence
                    | action_code | chase_number)
```

The state part means a customer whose balance changed gets a genuinely new message. The
`chase_number` counts attempts already recorded in the database, so it only moves forward when a
send was actually recorded. A crashed run reads the same `chase_number` next time and computes the
same key, which is already taken, so it cannot re-send.

**3. The cooldown is a different promise.** The dedupe key stops duplicates; the cooldown stops
nagging. `last contact` is the later of the sheet's `last_contacted` and the engine's own last
attempt, so re-importing a stale CSV cannot make a customer due again the same day.

What that adds up to:

| Situation | Result |
| --- | --- |
| Same run repeated | 0 sent, decisions recorded as cooldown or already-claimed |
| CSV re-imported with old dates | 0 sent: the engine's own send still counts as contact |
| Duplicate row in the CSV | One customer, one message, a `duplicate_row` audit event |
| Two runs at once | One wins the claim, the other records `skip_duplicate` |
| Crash after claiming, before sending | Claim is parked as `orphaned`, never retried automatically |
| Crash after sending, before recording | Same: `orphaned`, never retried, so the customer cannot get it twice |
| Transport failure | Row goes to `failed` and is retried on the next run: the message provably never left |
| State changes (balance, dates) | New key, new message, after the cooldown |
| Three reminders, no change | Stops emailing, flags the customer for a phone call |

The honest trade is at-most-once: when the engine cannot tell whether a message went out, it assumes
it did and asks a human to look. A missed reminder is recoverable, a duplicate is not.

## Decisions that mattered

1. **Idempotency in the database, not in the application.** A `UNIQUE dedupe_key` plus
   insert-before-send. Rejected: an `if already_sent(...)` check, which has a race between the check
   and the send and fails exactly when a process dies in that window.
2. **Rules as a table of small objects.** Each has a code, priority, cooldown, max sends, reason and
   a pure predicate. Rejected: a chain of `if` statements (untestable in isolation, invisible in
   review) and a YAML rules DSL (no type checking, a second parser to debug).
3. **The rendered subject and body are stored on the claim row.** The audit log can show what was
   actually sent, not what the template would render today.
4. **Cooldown and dedupe kept apart.** One is about pacing, the other about correctness. Merging them
   means tuning the nag interval accidentally weakens the duplicate guarantee.
5. **Orphans are surfaced, not retried.** A claim with no outcome means "unknown", and retrying an
   unknown is how you send twice. `followup log` and the dashboard both count them.
6. **Failed sends are retried.** The opposite of an orphan: the sender raised, so nothing was
   delivered. Same key, `attempts + 1`.
7. **Dry run writes nothing at all.** `followup plan` opens the database read-only in spirit: no
   claims, no events, no outbox directory. A dry run you cannot trust is worse than none.
8. **Escalation instead of infinite nagging.** After `max_sends` reminders with no change in state,
   the rule stops and the customer is flagged for a call. Rejected: a global cap (different rules
   deserve different patience) and nagging forever (that is how a business gets reported as spam).
9. **Templates with `StrictUndefined`.** A missing merge field raises instead of sending "Hi ,".
10. **Time is injected.** `--now` accepts a date or a timestamp and everything downstream uses it, so
    runs are reproducible and tests do not sleep.
11. **One write path.** The dashboard cannot send anything. Two ways to send means two places to
    forget the claim.
12. **SQLite, no ORM, no queue.** Three tables and a unique index. Rejected: Celery/Redis (a cron
    run is enough; concurrency is already handled by the index) and Alembic (one schema, no
    migrations yet).

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

followup init-db --db data/followup.db
followup import samples/customers.csv --db data/followup.db
followup plan --db data/followup.db --now 2026-12-11     # dry run, writes nothing
followup run  --db data/followup.db --now 2026-12-11T09:00:00 --outbox outbox
followup log  --db data/followup.db --limit 20
followup serve --db data/followup.db --today 2026-12-11  # http://127.0.0.1:5000
```

Real output from the sample data:

```
$ followup import samples/customers.csv
imported samples/customers.csv
  inserted 15, updated 0
  duplicate rows 1, shared emails 1, rejected 0
  note: id C-1013 repeated on lines 14 and 15; kept line 15
  note: shared email: asha.rao@example.com used by C-1001, C-1014

$ followup plan --now 2026-12-11
15 customers | 8 due, 0 already sent, 0 need a call, 2 in cooldown, 3 nothing due, 2 suppressed

$ followup run --now 2026-12-11T09:00:00
15 customers | 8 due, 0 already sent, 0 need a call, 2 in cooldown, 3 nothing due, 2 suppressed
run at 2026-12-11T09:00:00: sent 8, skipped 0, failed 0, orphaned 0
outbox: /home/you/followup-engine/outbox   # absolute path of --outbox
  sent C-1001 payment_reminder -> asha.rao@example.com
  sent C-1003 onboarding_nudge -> meera.nair@example.com
  ...

$ followup import samples/customers.csv     # the sheet is refreshed with its old dates
$ followup run --now 2026-12-11T18:00:00    # same day, nothing new goes out
15 customers | 0 due, 0 already sent, 0 need a call, 10 in cooldown, 3 nothing due, 2 suppressed
run at 2026-12-11T18:00:00: sent 0, skipped 0, failed 0, orphaned 0
```

The audit log answers "why did this customer not get an email":

```
$ followup log --limit 3
2026-12-11T18:00:00  decision  C-1010  cooldown: payment_reminder is due, but the last contact was 2 day(s) ago and the cooldown is 3
2026-12-11T18:00:00  decision  C-1011  no_action: no rule matched, nothing is due
2026-12-11T18:00:00  decision  C-1012  no_action: no rule matched, nothing is due
```

![Audit log](docs/audit.png)

## Tests

```
$ pytest
47 passed in 1.27s
```

What they cover, by file:

| File | Covers |
| --- | --- |
| `tests/test_rules.py` | Every rule's condition and boundary, priority order, suppression, cooldown boundary, that every rule's template exists and renders with no unfilled fields |
| `tests/test_idempotency.py` | Rerun sends nothing; stale CSV refresh reopens nothing; duplicate sheet rows produce one message; crash after send is never repeated; crash before send is never retried; transport failure is retried with `attempts = 2`; five threads racing for one claim, exactly one wins; state change earns a new follow-up; nagging stops after `max_sends` |
| `tests/test_import.py` | Upsert, duplicate rows, email normalisation, unknown status and bad dates rejected with a reason, missing columns fail loudly |
| `tests/test_plan.py` | A dry run writes no rows, no events and no outbox; the sample outcome is 8 / 2 / 3 / 2; merge fields are filled; an open claim is flagged |
| `tests/test_dashboard.py` | Queue, customer and audit pages render; unknown customer 404s; GETs change nothing |
| `tests/test_cli.py` | The full cycle through the CLI exactly as the README runs it, including the second run sending nothing |

## What it does not do

- **No real email.** There is no SMTP sender in the box. Adding one is ~20 lines against the
  `Sender` protocol, and doing it should be a decision, not a default.
- **No inbound.** Bounces, replies and unsubscribes are not read back, so a dead address stays dead
  until someone notices. That is the next thing I would build.
- **No scheduling.** Run it from cron. It is safe to run every hour, and safe to run twice.
- **Single-writer SQLite.** Fine for a few hundred customers on one box; not for several app servers.
- **No per-customer language or timezone.** Dates are dates, copy is one language.
- **No partial payments or attachments.** The message says what is owed, it cannot take the money.
- **Escalation is a flag, not a ticket.** It prints and logs; nothing opens a task in a helpdesk.
- **The dashboard has no authentication.** It binds to localhost and only reads.

## Where it came from

The shape comes from a real operations job: one person, a spreadsheet of a few hundred customers,
and a daily round of separate emails about payments, onboarding, licences and class dates. The
rules, the statuses, the cooldowns and the escalation all match how that work actually ran. The
code, the data and the business in this repo are not that employer's: names are invented,
addresses are `example.com`, and every customer in `samples/customers.csv` is synthetic.

The interesting part of the original job was never the wording of the emails. It was remembering
what had already been sent, to whom, and why, without ever sending the same thing twice.
