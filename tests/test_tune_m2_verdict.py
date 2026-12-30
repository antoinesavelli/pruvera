"""The M2 tuning verdict's per-issue rule (spikes/tune_m2_verdict.py), pre-declared 2026-12-15.

Issues are the unit: an issue is correct on at least 2 of 3 correct repeats, a flagged repeat is not
correct, and a failed issue is overflow, then silent_wrong, then a visible failure.
Depends on: spikes/tune_m2_verdict.py, bench.tuning.verdict, pytest.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "tune_m2_verdict", ROOT / "spikes" / "tune_m2_verdict.py"
)
assert _spec and _spec.loader
tv = importlib.util.module_from_spec(_spec)
sys.modules["tune_m2_verdict"] = tv
_spec.loader.exec_module(tv)


def rep(correct: bool = True, silent: bool = False, flagged: bool = False, s: float = 10.0,
        unjudged: bool = False) -> dict[str, Any]:  # fmt: skip
    """One repeat's facts."""
    return {"correct": correct, "silent_wrong": silent, "flagged": flagged, "unjudged": unjudged,
            "agent_s": s}  # fmt: skip


@pytest.mark.parametrize(
    ("repeats", "result"),
    [
        ([rep(), rep(), rep(False)], "correct"),
        ([rep(), rep(False), rep(False, silent=True)], "silent_wrong"),
        ([rep(), rep(False), rep(False)], "visible_failure"),
        ([rep(), rep(flagged=True), rep(False)], "overflow"),  # a flagged repeat is not correct
        ([rep(), rep(), rep(flagged=True)], "correct"),
        ([rep(False, silent=True), rep(False, flagged=True), rep()], "overflow"),
    ],
)
def test_an_issue_is_correct_on_two_of_three_and_a_failure_is_ranked(
    repeats: list[dict[str, Any]], result: str
) -> None:
    """2 of 3 correct makes the issue correct; else overflow, silent_wrong, visible failure."""
    assert tv.issue_trial("i", repeats).result == result


def test_agent_time_is_the_median_and_unjudged_only_marks_a_failed_issue() -> None:
    """The issue's time is the repeats' median; an unreadable repeat matters only if it failed."""
    t = tv.issue_trial("i", [rep(s=5), rep(s=50, unjudged=True), rep(s=7)])
    assert t.agent_s == 7 and t.result == "correct" and not t.unjudged
    assert tv.issue_trial("i", [rep(False), rep(False, unjudged=True), rep()]).unjudged


def test_the_verdict_core_promotes_only_on_a_net_gain_of_two_issues() -> None:
    """Fed through `decide` in mode M2: a net gain of 2 with no added silent_wrong promotes."""
    from bench.tuning import verdict

    base = [tv.issue_trial(f"i{k}", [rep(k > 1)] * 3) for k in range(12)]
    cand = [tv.issue_trial(f"i{k}", [rep()] * 3) for k in range(12)]
    assert verdict.decide(base, cand, "M2").decision == "promote"
    assert verdict.decide(base, base, "M2").decision == "no_promotion"
