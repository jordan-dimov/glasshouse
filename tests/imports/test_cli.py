"""The CLI seam: argument wiring, the report on stdout, exit codes by
contract (0 = file processed whatever the per-row outcomes; 1 = the file
itself refused or an operational failure)."""

import re
from pathlib import Path

import pytest

from glasshouse import cli
from tests.imports.test_trades import HEADER, MIXED, RECEIPTS, new_deliveries
from tests.support import fake_binary


def test_import_trades_prints_the_report_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    new_deliveries(monkeypatch)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(fake_binary(tmp_path, RECEIPTS)))
    csv_file = tmp_path / "trades.csv"
    csv_file.write_text(MIXED)

    code = cli.main(
        [
            "import-trades",
            str(csv_file),
            "--org",
            "acme-energy",
            "--actor",
            "alice",
            "--database-url",
            "postgres:///x",
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "5 processed: 1 committed, 1 rejected, 3 quarantined" in out
    assert "line 2: tr-1" in out


def test_a_batch_that_stops_prints_the_report_then_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An operational failure by contract (exit 1), but the report still
    # reaches stdout first: it is the only place the rows that may have
    # committed are named, and the operator reads the ledger for exactly
    # those before re-running the file.
    first_receipt = RECEIPTS.splitlines(keepends=True)[0]
    killed = fake_binary(tmp_path, first_receipt, stderr="Killed", exit_code=137)
    new_deliveries(monkeypatch)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(killed))
    csv_file = tmp_path / "trades.csv"
    csv_file.write_text(MIXED)

    code = cli.main(
        [
            "import-trades",
            str(csv_file),
            "--org",
            "acme-energy",
            "--actor",
            "alice",
            "--database-url",
            "postgres:///x",
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "5 processed: 1 committed, 3 quarantined, 1 unknown" in captured.out
    assert "unknown       line 6: in flight when the batch stopped" in captured.out
    assert "error: batch incomplete" in captured.err


def test_a_file_that_breaks_the_contract_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(fake_binary(tmp_path, RECEIPTS)))
    csv_file = tmp_path / "trades.csv"
    csv_file.write_text(HEADER.replace("price", "cost") + "\n")

    code = cli.main(
        ["import-trades", str(csv_file), "--org", "o", "--actor", "a", "--database-url", "x"]
    )

    assert code == 1
    assert "missing: price" in capsys.readouterr().err


def test_a_missing_file_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["import-trades", str(tmp_path / "nope.csv"), "--org", "o", "--actor", "a"])
    assert code == 1
    assert "error:" in capsys.readouterr().err


def test_a_refused_setting_is_a_clean_exit_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Misconfiguration is an operational failure like any other: one
    # `cli.command_failed` event, `error: ...` on stderr, exit 1. It used
    # to escape as a raw ValidationError traceback from the logging setup
    # before any command ran - which also meant the offline forensic
    # commands could be blocked by a variable they never read.
    # No --database-url: the command reads its database from settings,
    # and settings refuse an environment they do not know.
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "staging")
    code = cli.main(["verify"])
    assert code == 1
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("words", "said"),
    [
        (["checkpoint", "--wait", "5"], "needs --covering"),
        (["checkpoint", "--covering", "t-1", "--wait", "-1"], "greater than or equal to 0"),
        (["prove-totals", "out", "--tree-size", "-1"], "greater than or equal to 0"),
        (["propose-mandate", "--side", "hold"], "'buy', 'sell', 'both'"),
    ],
)
def test_a_value_no_command_could_use_is_a_usage_error(
    words: list[str], said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # Refused while reading the command line (exit 2), before the ledger
    # or a database is asked: `--wait` alone used to end in a traceback.
    assert cli.main([*words, "--database-url", "postgres:///x"]) == 2
    # In colour on GitHub, and boxed and wrapped everywhere: read the words.
    shown = re.sub(r"\x1b\[[\d;]*m", "", capsys.readouterr().err).replace("│", " ")
    assert said in " ".join(shown.split())
