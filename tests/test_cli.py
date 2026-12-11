"""End to end through the command line, the way the README tells you to run it."""
from __future__ import annotations

from pathlib import Path

from conftest import SAMPLE_CSV
from followup_engine.cli import main


def test_full_cycle_sends_each_followup_once(tmp_path, capsys):
    db_path = str(tmp_path / "cli.db")
    outbox = tmp_path / "outbox"

    assert main(["--db", db_path, "init-db"]) == 0
    assert main(["--db", db_path, "import", str(SAMPLE_CSV)]) == 0

    assert main(["--db", db_path, "plan", "--now", "2026-12-11"]) == 0
    plan_out = capsys.readouterr().out
    assert "8 due" in plan_out
    assert "SKIP" not in plan_out
    assert not outbox.exists()

    assert main(["--db", db_path, "run", "--now", "2026-12-11T09:00:00", "--outbox", str(outbox)]) == 0
    first = capsys.readouterr().out
    assert "sent 8" in first
    assert len(list(Path(outbox).glob("*.eml"))) == 8

    assert main(["--db", db_path, "import", str(SAMPLE_CSV)]) == 0  # sheet refresh, old dates
    assert main(["--db", db_path, "run", "--now", "2026-12-11T18:00:00", "--outbox", str(outbox)]) == 0
    second = capsys.readouterr().out
    assert "sent 0" in second
    assert "10 in cooldown" in second
    assert len(list(Path(outbox).glob("*.eml"))) == 8

    assert main(["--db", db_path, "log", "--kind", "send_sent"]) == 0
    assert "send_sent" in capsys.readouterr().out


def test_import_rejects_a_broken_csv(tmp_path, capsys):
    bad = tmp_path / "bad.csv"
    bad.write_text(
        "id,name,email,status,amount_due,last_contacted,first_class_date,onboarding_complete,licence_verified,notes\n"
        "C-1,Asha Rao,asha@example.com,nonsense,100,,,true,true,\n"
    )
    code = main(["--db", str(tmp_path / "bad.db"), "import", str(bad)])
    assert code == 1
    assert "rejected 1" in capsys.readouterr().out


def test_db_flag_works_before_or_after_the_subcommand(tmp_path):
    path = str(tmp_path / "either.db")
    assert main(["--db", path, "init-db"]) == 0
    assert main(["init-db", "--db", path]) == 0
    assert Path(path).exists()


def test_rules_command_prints_the_table(capsys):
    assert main(["rules"]) == 0
    out = capsys.readouterr().out
    assert "payment_reminder" in out
    assert "cooldown" in out
