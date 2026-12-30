"""Self-test of the spend ledger: the cap, fail-closed reading and the reconcile command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("yaml")

from bench.research import judge_budget as jb  # noqa: E402
from bench.research import open_judge as oj  # noqa: E402


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_the_budget_constants_state_the_plan() -> None:
    assert jb.CAP_USD == 11.0 and 0 < jb.PER_CALL_ESTIMATE_USD < jb.CAP_USD
    assert oj.CAP_USD is jb.CAP_USD and oj.BudgetRefused is jb.BudgetRefused


def test_spent_sums_the_ledger_and_an_absent_ledger_is_zero(tmp_path: Path) -> None:
    ledger = tmp_path / "l.jsonl"
    assert jb.spent(ledger) == 0.0
    ledger.write_text('{"cost": 0.5}\n{"cost": 1}\n{"cost": 0}\n')
    assert jb.spent(ledger) == 1.5


@pytest.mark.parametrize(
    "line",
    [
        '{"cost": null}',
        "{}",
        '{"cost": "1"}',
        '{"cost": true}',
        '{"cost": -0.1}',
        '{"cost": NaN}',
        '{"cost": Infinity}',
        "not json",
        "[1]",
        "",
        '"x"',
    ],
)
def test_a_ledger_line_without_a_readable_cost_refuses_everything(
    tmp_path: Path, line: str
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text('{"cost": 0.1}\n' + line + "\n")
    with pytest.raises(jb.BudgetRefused, match="line 2"):
        jb.spent(ledger)
    with pytest.raises(jb.BudgetRefused):
        jb.check_budget(ledger, 1000.0, 0.0)


UNKNOWN, KNOWN = '{"cost": null}', '{"cost": 0.1}'


def rec(line: object = 1, cost: object = 0.25, reason: object = "OAuth session expired") -> str:
    return json.dumps({"reconciles": line, "cost": cost, "reason": reason, "time": "t"})


def test_a_settled_unknown_line_no_longer_refuses_and_its_settled_cost_counts(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join([KNOWN, UNKNOWN, rec(2, 0.25)]) + "\n")
    assert jb.spent(ledger) == pytest.approx(0.35)
    ledger.write_text("\n".join([KNOWN, "not json", rec(2, 0), '{"cost": 1}']) + "\n")
    assert jb.spent(ledger) == pytest.approx(1.1)


def test_an_unrelated_later_unknown_line_still_refuses_after_an_earlier_one_was_settled(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join([UNKNOWN, rec(1), UNKNOWN]) + "\n")
    with pytest.raises(jb.BudgetRefused, match="line 3"):
        jb.spent(ledger)


@pytest.mark.parametrize(
    ("lines", "match"),
    [
        ([UNKNOWN, rec(1, None)], "line 2"),
        ([UNKNOWN, rec(1, -1)], "line 2"),
        ([UNKNOWN, rec(1, "1")], "line 2"),
        ([UNKNOWN, rec(True)], "line 2"),
        ([UNKNOWN, rec(1.0)], "line 2"),
        ([UNKNOWN, rec("1")], "line 2"),
        ([UNKNOWN, rec(2)], "line 2"),  # itself
        ([UNKNOWN, rec(3)], "line 2"),  # a later line
        ([UNKNOWN, rec(9)], "line 2"),  # a line that does not exist
        ([UNKNOWN, rec(0)], "line 2"),
        ([UNKNOWN, rec(1), rec(2)], "line 3"),  # another reconcile row
        ([KNOWN, rec(1)], "line 2"),  # a line whose cost was readable
        ([UNKNOWN, rec(1), rec(1)], "line 3"),  # the same line settled twice
        ([UNKNOWN, rec(1, reason=None)], "line 2"),
        ([UNKNOWN, rec(1, reason=3)], "line 2"),
        ([UNKNOWN, rec(1, reason="  ")], "line 2"),
        ([UNKNOWN, '{"reconciles": 1, "cost": 0.1}'], "line 2"),  # no reason key
    ],
)
def test_a_bad_reconcile_row_refuses_everything(
    tmp_path: Path, lines: list[str], match: str
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join(lines) + "\n")
    with pytest.raises(jb.BudgetRefused, match=match):
        jb.spent(ledger)
    with pytest.raises(jb.BudgetRefused):
        jb.check_budget(ledger, 1000.0, 0.0)


def reconcile(ledger: Path, line: str = "1", cost: str = "0.25", reason: str = "expired") -> int:
    argv = [
        "reconcile",
        "--line",
        line,
        "--cost",
        cost,
        "--reason",
        reason,
        "--ledger",
        str(ledger),
    ]
    return oj.main(argv)


def test_the_command_settles_one_line_with_one_appended_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(UNKNOWN + '\n{"cost": 0.5}\n')
    before = ledger.read_text()
    assert reconcile(ledger, reason="OAuth session expired") == 0
    written = rows(ledger)
    assert ledger.read_text().startswith(before) and len(written) == 3
    assert written[2]["reconciles"] == 1 and written[2]["cost"] == 0.25 and written[2]["time"]
    assert written[2]["reason"] == "OAuth session expired"
    out = capsys.readouterr().out
    assert "settled line 1" in out and "0.7500" in out
    assert jb.spent(ledger) == pytest.approx(0.75)


@pytest.mark.parametrize(
    ("lines", "kwargs"),
    [
        ([KNOWN], {}),  # a line with a known cost
        ([UNKNOWN], {"line": "2"}),  # a missing line
        ([UNKNOWN], {"line": "0"}),
        ([UNKNOWN], {"reason": "   "}),  # a blank reason
        ([UNKNOWN], {"cost": "-1"}),  # a negative cost
        ([UNKNOWN], {"cost": "nan"}),
        ([UNKNOWN, rec(1)], {"line": "2"}),  # a reconcile row
        ([UNKNOWN, rec(1)], {}),  # a line already settled
    ],
)
def test_the_command_refuses_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], lines: list[str], kwargs: dict[str, str]
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join(lines) + "\n")
    before = ledger.read_text()
    assert reconcile(ledger, **kwargs) != 0
    assert ledger.read_text() == before
    assert "REFUSED" in capsys.readouterr().err


def test_the_command_refuses_a_second_reconcile_of_the_same_line(tmp_path: Path) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(UNKNOWN + "\n")
    assert reconcile(ledger) == 0
    written = ledger.read_text()
    assert reconcile(ledger) != 0 and ledger.read_text() == written


def test_the_command_refuses_a_torn_last_line_and_leaves_the_file_as_it_was(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "l.jsonl"
    torn = b'{"cost": 0.1}\n{"cost": 0.2, "mod'
    ledger.write_bytes(torn)
    assert reconcile(ledger, line="2") == 2
    assert ledger.read_bytes() == torn
    assert "no trailing newline" in capsys.readouterr().err


def test_the_command_exits_nonzero_when_the_ledger_still_blocks_after_the_append(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join([UNKNOWN, UNKNOWN]) + "\n")
    assert reconcile(ledger, line="1") == 1
    assert len(rows(ledger)) == 3
    assert "still refused" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["[1]", '{"a": 1}', "true"])
def test_a_hand_made_row_with_an_odd_reconciles_is_a_clean_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: str
) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(UNKNOWN + '\n{"reconciles": ' + bad + ', "cost": 0.1, "reason": "x"}\n')
    before = ledger.read_text()
    assert reconcile(ledger, line="1") == 2
    assert ledger.read_text() == before
    assert "REFUSED" in capsys.readouterr().err


def test_the_command_writes_nothing_to_an_absent_ledger(tmp_path: Path) -> None:
    ledger = tmp_path / "none.jsonl"
    assert reconcile(ledger) != 0 and not ledger.exists()


def test_the_cap_counts_the_estimate_and_allows_exactly_the_cap(tmp_path: Path) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text('{"cost": 0.75}\n')
    jb.check_budget(ledger, 1.0, 0.25)  # equal to the cap: allowed
    with pytest.raises(jb.BudgetRefused, match="passes the cap"):
        jb.check_budget(ledger, 1.0, 0.26)
    with pytest.raises(jb.BudgetRefused):
        jb.check_budget(ledger, 0.7, 0.0)  # already over, whatever the estimate


def test_check_budget_returns_what_remains(tmp_path: Path) -> None:
    ledger = tmp_path / "l.jsonl"
    ledger.write_text('{"cost": 0.75}\n')
    assert jb.check_budget(ledger, 2.0, 0.25) == pytest.approx(1.25)
