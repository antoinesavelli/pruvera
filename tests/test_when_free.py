"""`bench.when_free`: a command that uses the models runs only when no trial needs the card.

Depends on: bench.{preflight,when_free}, pytest.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from bench import preflight, when_free

BUSY = [preflight.Problem("bench_running", "pid 7: bench.experiment is running")]


def _touch(path: Path) -> list[str]:
    """A command that leaves a file and exits 3."""
    return [sys.executable, "-c", f"open({str(path)!r}, 'w').close(); raise SystemExit(3)"]


def _run(tmp_path: Path, **over: object) -> tuple[int, bool]:
    """The status of a run with a one-minute wait on a fake clock, and whether the command ran."""
    now = [0.0]
    settings: dict[str, object] = {
        "problems": lambda: [],
        "agents": lambda: [],
        "clock": lambda: now[0],
        "sleep": lambda s: now.__setitem__(0, now[0] + s),
    } | over
    out = tmp_path / "ran"
    status = when_free.run(_touch(out), tmp_path / "lock", 60, **settings)  # type: ignore[arg-type]
    return status, out.exists()


def test_a_clear_card_runs_the_command_and_returns_its_status(tmp_path: Path) -> None:
    assert _run(tmp_path) == (3, True)


def test_it_waits_for_the_card(tmp_path: Path) -> None:
    left = [BUSY, BUSY, []]
    assert _run(tmp_path, problems=lambda: left.pop(0)) == (3, True)
    assert left == []


def test_a_card_that_stays_busy_runs_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, problems=lambda: BUSY) == (when_free.BUSY, False)
    assert "bench.experiment is running" in capsys.readouterr().err


def test_a_study_that_starts_after_the_first_look_stops_it(tmp_path: Path) -> None:
    assert _run(tmp_path, agents=lambda: BUSY) == (when_free.BUSY, False)
    with preflight.session_lock(tmp_path / "lock"):
        assert _run(tmp_path) == (when_free.BUSY, False)


def test_no_study_can_start_while_the_command_runs(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    probe = (
        "import sys; from pathlib import Path; from bench import preflight\n"
        "try:\n    preflight.session_lock(Path(sys.argv[1])).__enter__()\n"
        "except preflight.PreflightError: sys.exit(9)"
    )
    command = [sys.executable, "-c", probe, str(lock)]
    assert when_free.run(command, lock, 0, problems=lambda: [], agents=lambda: []) == 9
