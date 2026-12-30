"""What the upgrade service leaves behind: its ledgers, the DECISIONS row of a promotion, the cycle
report.

`results/upgrade/` (local only): `log.jsonl` (every event), `promotions.jsonl` (applying, applied,
held, reverted: the guard against a double promotion), `decided.jsonl` (each digest and mode once
decided, never tested again) and `<cycle>/REPORT.md`. A promotion appends a `docs/DECISIONS.md` row
that cites the evidence and the owner's standing approval, committed alone (`gitcommit`). No desktop
notice (owner, 2026-12-17: no desktop notifications); a failed run pages through the unit's
existing `OnFailure=` pager (Telegram and the dashboard).
Depends on: bench.{jsonl,layout}, bench.upgrade.gitcommit.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bench import layout
from bench.jsonl import read_jsonl
from bench.upgrade import gitcommit

STATE = layout.ROOT / "results" / "upgrade"
DECISIONS = "docs/DECISIONS.md"
APPROVAL = (
    '"create a service to regularly check latest models for approved ones and test and update '
    'if appropriate"'
)
ROW = re.compile(r"^\| (\d+) \|")


def append(path: Path, **row: Any) -> None:
    """One JSON line, with the time."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}) + "\n")


def rows(path: Path) -> list[dict[str, Any]]:
    return read_jsonl(path) if path.exists() else []


def decided(state: Path = STATE) -> dict[tuple[str, str], str]:
    """(digest, mode) -> 'cycle: outcome' of every candidate already decided."""
    return {
        (r["digest"], r["mode"]): f"{r['cycle']}: {r['outcome']}"
        for r in rows(state / "decided.jsonl")
    }


def promotion(state: Path, cycle: str, mode: str) -> dict[str, Any] | None:
    """The last promotions row of this cycle and mode."""
    mine = [r for r in rows(state / "promotions.jsonl") if (r["cycle"], r["mode"]) == (cycle, mode)]
    return mine[-1] if mine else None


def with_row(text: str, row: str, marker: str) -> str:
    """DECISIONS text with `row` after the last numbered row; unchanged when `marker` is in it."""
    if marker in text:
        return text
    lines = text.split("\n")
    last = max(i for i, line in enumerate(lines) if ROW.match(line))
    lines.insert(last + 1, row)
    return "\n".join(lines)


def next_id(text: str) -> int:
    return max(int(m.group(1)) for line in text.split("\n") if (m := ROW.match(line))) + 1


def decisions_row(
    n: int, day: str, mode: str, old: str, new: str, marker: str, evidence: str
) -> str:
    """The DECISIONS row of a routing change made by the service; `marker` names it uniquely."""
    return (
        f"| {n} | {day} (the upgrade service, on the owner's standing approval: {APPROVAL}) | "
        f"**{new} replaces {old} as the routed model for {mode}** ({marker}; the rule "
        "pre-declared in "
        f"`plans/MODEL_UPGRADES.md`). {evidence} | Routed only on the mode's bar plus the "
        "quality, non-inferiority or digest-refresh route (decisions 52 and 53), or on the "
        "owner's revert. "
        "| in force |"
    )


def commit_decision(root: Path, row_for: Any, marker: str, message: str) -> str:
    """Append the row (built from the next id free in both) to HEAD's and the working tree's
    DECISIONS and commit only it; '' when HEAD has it already."""
    marker = f"({marker};"  # as the row writes it: a promotion's name begins its revert's
    since = gitcommit.head(root)
    head = gitcommit.head_text(root, DECISIONS) or ""
    if marker in head:
        return ""
    path = root / DECISIONS
    before = path.read_text()
    left = [x for x in before.split("\n") if marker in x]  # an earlier try's row
    row = left[0] if left else row_for(max(next_id(head), next_id(before)))
    after = with_row(before, row, marker)
    path.write_text(after)
    try:
        return gitcommit.commit(root, {DECISIONS: with_row(head, row, marker)}, message, since)
    except gitcommit.CommitRefused:
        if path.read_text() == after:  # out again, or it would be a peer's to commit
            path.write_text(before)
        raise


def report(state: Path, cycle: str, sections: Mapping[str, str]) -> Path:
    path = state / cycle / "REPORT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"# Upgrade cycle {cycle}\n\n" + "\n\n".join(
        f"## {k}\n\n{v}" for k, v in sections.items()
    )
    path.write_text(text + "\n")
    return path
