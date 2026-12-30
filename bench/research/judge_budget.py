"""The paid judge's spend ledger: the cap, the fail-closed check and the reconcile command.

Split out of `open_judge` (which calls it) so the money rules live in one module of their own.

* **Budget, fail closed.** Every call appends `{model, question, answer_hash, cost, time}` to the
  ledger. An exclusive file lock (`<ledger>.lock`) is held across reading the ledger, the check, the
  call and the append, so concurrent callers cannot overrun. The call is refused (`BudgetRefused`)
  if the total plus `PER_CALL_ESTIMATE_USD` would pass `CAP_USD`. A ledger row whose cost is missing
  or not a non-negative number, or a ledger line that does not parse, refuses every later call,
  since spend is then unknown; so does the call that produced such a row, whose output is dropped.
  A cost of 0 is accepted, except from a CLI error reply, where it means the cost is unknown; an
  error reply with a cost records that cost. A line whose cost is unknown is settled only by an
  appended reconcile row, `{reconciles: <line number>, cost, reason, time}`, written by the
  `reconcile` command; the ledger is never edited, and any other doubt still refuses.
* **Reconcile.** `python3 -m bench.research.open_judge reconcile --line N --cost C --reason TEXT
  [--ledger PATH]` settles ledger line N, which must be a non-reconcile line with an unreadable cost
  that no reconcile row settles yet, at cost C (readable, `reason` not blank). It appends one row,
  refuses and writes nothing otherwise, and prints the new total. The command stays on the
  `open_judge` CLI; `reconcile` here is its body.
Depends on: nothing in bench (standard library only).
"""

from __future__ import annotations

import fcntl
import json
import math
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CAP_USD = 11.0  # plan O4 set $10; decision 55 (owner, 2026-12-18) raises it for the M5 fd judging
PER_CALL_ESTIMATE_USD = 0.25  # a call is refused unless spend plus this stays within the cap


class BudgetRefused(RuntimeError):
    """The spend cap would be passed, or spend is unknown: no further call may be made."""


def cost_of(value: object) -> float | None:
    """A cost as a float, or None unless it is a finite number of at least zero."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _read_rows(ledger: Path) -> list[dict[str, Any] | None]:
    """The ledger's lines, one per line: the object, or None for a line that is not one."""
    rows: list[dict[str, Any] | None] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        rows.append(row if isinstance(row, dict) else None)
    return rows


def _unknown_cost(row: dict[str, Any] | None) -> bool:
    return row is None or cost_of(row.get("cost")) is None


def _target_problem(
    rows: Sequence[dict[str, Any] | None], number: int, target: object, settled: set[int]
) -> str | None:
    """Why a reconcile row at line `number` may not settle `target`, or None when it may."""
    if isinstance(target, bool) or not isinstance(target, int):
        return f"has reconciles {target!r}, not a line number"
    if not 1 <= target < number:
        return f"reconciles line {target}, which is not an earlier line"
    earlier = rows[target - 1]
    if earlier is not None and "reconciles" in earlier:
        return f"reconciles line {target}, which is itself a reconcile row"
    if not _unknown_cost(earlier):
        return f"reconciles line {target}, whose cost is readable"
    if target in settled:
        return f"reconciles line {target}, which another reconcile row already settles"
    return None


def _check_reconcile(
    rows: Sequence[dict[str, Any] | None], number: int, row: Mapping[str, Any], settled: set[int]
) -> float:
    """The settled cost of the reconcile row at line `number`, or `BudgetRefused`.

    It must name an earlier line that is not a reconcile row, whose cost is unreadable and which
    no other reconcile row settles; it needs a readable cost and a reason. `spent` and the
    `reconcile` command both use this, so the rule is written once.
    """
    cost, reason = cost_of(row.get("cost")), row.get("reason")
    problem = _target_problem(rows, number, row.get("reconciles"), settled)
    if problem is None and cost is None:
        problem = "has no readable cost"
    if problem is None and (not isinstance(reason, str) or not reason.strip()):
        problem = "has no reason"
    if problem is not None or cost is None:
        raise BudgetRefused(f"ledger line {number} (a reconcile row) {problem}")
    return cost


def _settlements(rows: Sequence[dict[str, Any] | None]) -> tuple[float, set[int]]:
    """The settled cost of every reconcile row and the lines they settle; refuses a bad row."""
    total, settled = 0.0, set[int]()
    for number, row in enumerate(rows, 1):
        if row is not None and "reconciles" in row:
            total += _check_reconcile(rows, number, row, settled)
            settled.add(row["reconciles"])
    return total, settled


def spent(ledger: Path) -> float:
    """The ledger's total; `BudgetRefused` when a line or cost is unreadable (spend unknown).

    A line whose cost is unreadable stands until a later reconcile row (`reconcile`) settles it
    at a stated cost, which then counts in the total.
    """
    if not ledger.exists():
        return 0.0
    rows = _read_rows(ledger)
    total, settled = _settlements(rows)
    for number, row in enumerate(rows, 1):
        if row is not None and "reconciles" in row:
            continue
        cost = None if row is None else cost_of(row.get("cost"))
        if cost is not None:
            total += cost
        elif number not in settled:
            raise BudgetRefused(f"ledger line {number} has no readable cost: spend is unknown")
    return total


def check_budget(ledger: Path, cap: float, estimate: float) -> float:
    """What remains of the cap; `BudgetRefused` unless the total plus the estimate fits it."""
    total = spent(ledger)
    if total + estimate > cap:
        raise BudgetRefused(
            f"spend {total:.4f} plus estimate {estimate:.4f} passes the cap {cap:.2f}"
        )
    return cap - total


@contextmanager
def locked(ledger: Path) -> Iterator[None]:
    """An exclusive lock on `<ledger>.lock`, held by one caller at a time, threads included."""
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.with_name(ledger.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # closing the file releases the lock


def append_row(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, sort_keys=True) + "\n")
        out.flush()


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def reconcile(ledger: Path, line: int, cost: float, reason: str) -> int:
    """Append a reconcile row for one unknown-cost line; nothing is written when it is refused."""
    with locked(ledger):
        data = ledger.read_bytes() if ledger.exists() else b""
        rows = _read_rows(ledger) if data else []
        row = {"reconciles": line, "cost": cost, "reason": reason, "time": utc_now()}
        try:
            if not data.endswith(b"\n") and data:
                raise BudgetRefused("the ledger's last line has no trailing newline (torn write)")
            _check_reconcile(rows, len(rows) + 1, row, _settlements(rows)[1])
        except BudgetRefused as err:
            print(f"REFUSED: {err}", file=sys.stderr)
            return 2
        append_row(ledger, row)
    print(f"settled line {line} at {cost} USD: {reason}")
    try:
        print(f"all spend {spent(ledger):.4f} of {CAP_USD}")
    except BudgetRefused as err:
        print(f"still refused: {err}", file=sys.stderr)
        return 1
    return 0
