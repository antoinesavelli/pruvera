"""Promotion verdict: synthetic trials reach every outcome of the rule; the M5 loader refuses what
it cannot judge (synthetic rows only)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from bench.research import Question, screen
from bench.tuning import verdict
from bench.tuning.overflow import OverflowFlag
from bench.tuning.verdict import Trial, VerdictRefused, decide

ARM = "m-64k"


def _arm(
    n: int = 30, over: dict[int, str] | None = None, t: float | dict[int, float] = 10.0
) -> list[Trial]:
    """n issues, all correct unless `over` says otherwise; `t` is every agent time or by index."""
    over = over or {}
    times = t if isinstance(t, dict) else {}
    return [
        Trial(f"q{i}", over.get(i, "correct"), times.get(i, 10.0 if isinstance(t, dict) else t))
        for i in range(n)
    ]


def _bad(*indexes: int, result: str = "visible_failure") -> dict[int, str]:
    return {i: result for i in indexes}


# ---- the rule -----------------------------------------------------------------------------------


def test_an_added_silent_wrong_rejects_however_good_the_rest() -> None:
    base = _arm(over=_bad(1, 2, 3))
    cand = _arm(t=1.0, over=_bad(0, result="silent_wrong"))  # net +3 and ten times faster
    v = decide(base, cand, "M5")
    assert v.decision == "reject_silent_wrong"
    assert v.routes == () and v.added == ("q0",)


def test_a_removed_silent_wrong_elsewhere_does_not_offset_an_added_one() -> None:
    base = _arm(over=_bad(1, result="silent_wrong"))
    cand = _arm(over=_bad(0, result="silent_wrong"))
    v = decide(base, cand, "M5")
    assert v.decision == "reject_silent_wrong"
    assert (v.added, v.removed) == (("q0",), ("q1",))


def test_a_silent_wrong_in_both_arms_is_not_added() -> None:
    both = _bad(0, result="silent_wrong")
    v = decide(_arm(over=both), _arm(over=both), "M5")
    assert v.added == () and v.decision == "no_promotion"


def test_one_net_loss_too_many_rejects_generated_modes_even_when_much_faster() -> None:
    v = decide(_arm(), _arm(t=1.0, over=_bad(0, 1)), "M5")
    assert (v.net, v.decision) == (-2, "reject_quality")
    assert v.efficiency_ratio > 1.10  # fast, and still rejected


def test_one_net_loss_is_within_the_generated_limit() -> None:
    v = decide(_arm(), _arm(over=_bad(0)), "M9")
    assert (v.net, v.decision) == (-1, "no_promotion")


def test_one_net_loss_rejects_an_authored_mode_even_when_much_faster() -> None:
    v = decide(_arm(12), _arm(12, t=1.0, over=_bad(0)), "M1")
    assert (v.net, v.decision) == (-1, "reject_quality")
    assert decide(_arm(12), _arm(12), "M1").decision == "no_promotion"  # no net loss is allowed


def test_the_net_counts_issues_not_trials_per_arm_totals() -> None:
    base = _arm(over=_bad(0, 1))
    cand = _arm(over=_bad(2, 3))  # same totals, two gained and two lost
    assert decide(base, cand, "M5").net == 0


def test_efficiency_route_alone() -> None:
    v = decide(_arm(), _arm(t=9.0), "M5")
    assert (v.decision, v.routes) == ("promote", ("efficiency",))


def test_a_faster_median_without_faster_cases_is_no_efficiency_win() -> None:
    """An unchanged model run twice won in this shape: the two arms' medians fall on different
    issues, so the ratio is 1.5 while the typical issue is no faster (review round 10, U8)."""
    base = _arm(12, t={i: (10.0 if i < 5 else 30.0) for i in range(12)})
    cand = _arm(12, t={i: (10.0 if i < 5 else 20.0 if i < 7 else 30.0) for i in range(12)})
    v = decide(base, cand, "M4")
    assert v.efficiency_ratio >= 1.10 and v.time_ratio == 1.0 and v.faster == 2
    assert (v.decision, v.routes) == ("no_promotion", ())


def test_a_faster_median_case_must_be_faster_on_clearly_most_cases() -> None:
    """9 of 12 faster issues come by chance 7% of the time, 10 of 12 only 2%."""
    for wins, routes in ((9, ()), (10, ("efficiency",))):
        cand = _arm(12, t={i: (5.0 if i < wins else 10.5) for i in range(12)})
        v = decide(_arm(12), cand, "M4")
        assert v.efficiency_ratio == pytest.approx(2.0) and v.time_ratio == 0.5
        assert (v.faster, v.routes) == (wins, routes)
        assert f"faster on {wins} of 12" in verdict.report(v)


def test_the_median_case_must_be_ten_percent_faster_too() -> None:
    """Faster on every issue, but by 2% on the typical one, while the arm medians are 20% apart."""
    base = _arm(12, t={i: (10.0 if i < 5 else 12.0 if i < 7 else 13.0) for i in range(12)})
    cand = _arm(12, t={i: (9.8 if i < 5 else 9.9 if i < 7 else 12.75) for i in range(12)})
    v = decide(base, cand, "M4")
    assert v.efficiency_ratio >= 1.10 and v.faster == 12 and 1 / v.time_ratio < 1.10
    assert v.routes == ()


def test_quality_route_alone() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(), "M5")  # net +2, equal time, efficiency 1.07
    assert (v.decision, v.routes) == ("promote", ("quality",))


def test_both_routes_can_apply() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(t=8.0), "M5")
    assert (v.decision, v.routes) == ("promote", ("efficiency", "quality"))


def test_a_net_gain_of_one_promotes_nothing() -> None:
    v = decide(_arm(over=_bad(0)), _arm(), "M5")
    assert (v.net, v.decision, v.routes) == (1, "no_promotion", ())


def test_the_quality_route_allows_exactly_ten_percent_slower() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(t=11.0), "M5")
    assert v.time_ratio == 1.1
    assert (v.decision, v.routes) == ("promote", ("quality",))


def test_the_quality_route_is_blocked_just_over_ten_percent_slower() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(t=11.01), "M5")
    assert (v.decision, v.routes) == ("no_promotion", ())


def test_the_efficiency_route_needs_exactly_the_ratio() -> None:
    base, at, under = _arm(t=11.0), _arm(t=10.0), _arm(t=10.01)
    assert decide(base, at, "M5").efficiency_ratio == 1.1
    assert decide(base, at, "M5").routes == ("efficiency",)
    assert decide(base, under, "M5").routes == ()


def test_the_time_ratio_is_the_median_of_the_paired_ratios() -> None:
    cand = _arm(t={0: 30.0, 1: 30.0, 2: 30.0})  # three slow issues: the median stays 1.0
    assert decide(_arm(), cand, "M5").time_ratio == 1.0


def test_efficiency_with_a_zero_baseline_passes_and_with_both_zero_is_zero() -> None:
    dead = _arm(over={i: "visible_failure" for i in range(30)})
    assert decide(dead, _arm(), "M5").efficiency_ratio == float("inf")
    assert decide(dead, dead, "M5").efficiency_ratio == 0.0


def test_an_overflow_result_is_not_correct() -> None:
    v = decide(_arm(), _arm(over=_bad(0, result="overflow")), "M5")
    assert (v.candidate.correct, v.candidate.overflow, v.net) == (29, 1, -1)
    assert decide(_arm(), _arm(over=_bad(0, 1, result="overflow")), "M5").decision == (
        "reject_quality"
    )


def test_an_overflow_is_not_a_silent_wrong() -> None:
    assert decide(_arm(), _arm(over=_bad(0, result="overflow")), "M5").added == ()


def test_changed_outcomes_are_listed() -> None:
    base = _arm(over={0: "visible_failure"})
    cand = _arm(over={1: "silent_wrong"})
    v = decide(base, cand, "M5")
    assert v.changed == (("q0", "visible_failure", "correct"), ("q1", "correct", "silent_wrong"))


def test_an_unpaired_issue_is_listed_and_never_scored() -> None:
    base = [*_arm(), Trial("only-base", "silent_wrong", 5.0)]
    cand = [*_arm(), Trial("only-cand", "silent_wrong", 5.0)]
    v = decide(base, cand, "M5")
    assert v.unpaired == (("only-base", "baseline"), ("only-cand", "candidate"))
    assert (v.issues, v.added, v.removed, v.decision) == (30, (), (), "no_promotion")
    assert v.baseline.n == v.candidate.n == 30


def test_a_would_be_promotion_with_lost_trials_is_inconclusive() -> None:
    base = _arm(35, t=10.0)
    cand = _arm(30, t=9.0)
    lost = [("candidate", f"q{i}", "timeout") for i in range(30, 35)]
    v = decide(base, cand, "M5", lost)
    assert (v.decision, v.routes, v.lost) == ("inconclusive", ("efficiency",), 5)
    assert "Decision: inconclusive by efficiency" in verdict.report(v)
    assert "5 issues have a lost trial" in verdict.report(v)
    assert decide(base, cand, "M5").decision == "inconclusive"  # unpaired alone is a lost trial


def test_excluded_and_unpaired_issues_are_one_lost_trial_each() -> None:
    lost = [("candidate", "q0", "timeout"), ("baseline", "q0", "timeout")]
    assert decide(_arm(t=9.0), _arm(t=9.0), "M5", lost).lost == 1


def test_lost_trials_never_reject_and_never_clear() -> None:
    lost = [("candidate", "q9", "timeout")]
    rejected = decide(_arm(), _arm(t=1.0, over=_bad(0, 1)), "M5", lost)
    silent = decide(_arm(), _arm(over=_bad(0, result="silent_wrong")), "M5", lost)
    nothing = decide(_arm(), _arm(), "M5", lost)
    assert (rejected.decision, silent.decision, nothing.decision) == (
        "reject_quality",
        "reject_silent_wrong",
        "no_promotion",
    )
    assert decide(_arm(), _arm(), "M5").lost == 0


def test_a_silent_wrong_rejection_still_reports_the_failed_quality_rule() -> None:
    v = decide(_arm(), _arm(over=_bad(0, 1, 2, result="silent_wrong")), "M5")
    assert (v.decision, v.quality_ok, v.net) == ("reject_silent_wrong", False, -3)
    text = verdict.report(v)
    assert "Decision: reject_silent_wrong" in text
    assert "Quality rule: fails, net -3" in text
    assert decide(_arm(), _arm(over=_bad(0, result="silent_wrong")), "M5").quality_ok


def test_a_flagged_wrong_answer_is_still_a_silent_wrong() -> None:
    cand = [Trial("q0", "silent_wrong", 10.0, flagged=True), *_arm()[1:]]
    assert decide(_arm(), cand, "M5").decision == "reject_silent_wrong"


def test_a_real_exact_ratio_of_1_10_passes_despite_float_error() -> None:
    base, cand = _arm(35, t=3.19), _arm(35, t=2.90)
    v = decide(base, cand, "M5")
    assert v.efficiency_ratio < 1.10  # the float really falls short of 1.10
    assert (v.decision, v.routes) == ("promote", ("efficiency",))
    slow = decide(_arm(35, over=_bad(0, 1), t=1.009), _arm(35, t=1.1099), "M5")
    assert slow.time_ratio > 1.10  # and the time ratio really lands above it
    assert slow.routes == ("quality",)


def test_ratios_print_with_four_decimals() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(t=11.004), "M5")
    assert "median paired time ratio 1.1004" in verdict.report(v)
    assert v.decision == "no_promotion"


def test_the_time_ratio_is_the_median_of_the_paired_ratios_not_a_ratio_of_medians() -> None:
    groups = [(11, 4.0, 4.8), (10, 10.0, 1.0), (10, 1.0, 3.0)]  # (issues, baseline s, candidate s)
    times = [(b, c) for count, b, c in groups for _ in range(count)]
    base = [Trial(f"q{i}", "correct", b) for i, (b, _) in enumerate(times)]
    cand = [Trial(f"q{i}", "correct", c) for i, (_, c) in enumerate(times)]
    cand[0] = Trial("q0", "correct", 4.8)
    for i in (0, 1):
        base[i] = Trial(f"q{i}", "visible_failure", base[i].agent_s)  # net +2
    v = decide(base, cand, "M5")
    assert v.time_ratio == pytest.approx(1.2)  # a ratio of medians would be 3.0 / 4.0
    assert "quality" not in v.routes


def test_the_efficiency_median_covers_every_paired_trial_failures_included() -> None:
    base = [
        Trial(f"q{i}", "correct" if i < 15 else "visible_failure", 10.0 if i < 15 else 0.5)
        for i in range(30)
    ]
    v = decide(base, _arm(t=10.0), "M5")
    assert v.efficiency_ratio == pytest.approx(30 * 5.25 / (15 * 10.0))  # not 30 * 10 / (15 * 10)
    assert v.decision == "no_promotion"


def test_exactly_one_lost_trial_keeps_a_would_be_promotion_from_clearing() -> None:
    v = decide(_arm(31, t=10.0), _arm(30, t=9.0), "M5")
    assert (v.lost, v.decision) == (1, "inconclusive")


def test_a_net_loss_of_one_still_promotes_by_efficiency_when_faster() -> None:
    v = decide(_arm(), _arm(over=_bad(0), t=5.0), "M5")
    assert (v.net, v.quality_ok) == (-1, True)
    assert (v.decision, v.routes) == ("promote", ("efficiency",))


def test_no_route_applies_when_the_quality_rule_fails_however_fast() -> None:
    v = decide(_arm(), _arm(over=_bad(0, 1), t=1.0), "M5")
    assert (v.net, v.routes, v.decision) == (-2, (), "reject_quality")
    assert v.efficiency_ratio > 1.10


@pytest.mark.parametrize(
    ("mode", "need", "limit", "weak"),
    [
        ("M1", 12, 0, True),
        ("M2", 12, 0, True),
        ("M3", 12, 0, True),
        ("M4", 12, 0, True),
        ("M5", 30, 1, False),
        ("M9", 30, 1, False),
    ],
)
def test_each_mode_follows_the_plans_table(mode: str, need: int, limit: int, weak: bool) -> None:
    with pytest.raises(VerdictRefused, match=f"{need - 1} paired"):
        decide(_arm(need - 1), _arm(need - 1), mode)
    ok = decide(_arm(need), _arm(need), mode)
    assert (ok.weak, ok.max_loss) == (weak, limit)
    assert decide(_arm(need), _arm(need, over=_bad(*range(limit))), mode).quality_ok
    assert not decide(_arm(need), _arm(need, over=_bad(*range(limit + 1))), mode).quality_ok


# ---- what it refuses ----------------------------------------------------------------------------


def test_too_few_paired_issues_raise_at_29_of_30_and_11_of_12() -> None:
    with pytest.raises(VerdictRefused, match="29 paired"):
        decide(_arm(29), _arm(29), "M5")
    assert decide(_arm(30), _arm(30), "M9").issues == 30
    with pytest.raises(VerdictRefused, match="11 paired"):
        decide(_arm(11), _arm(11), "M3")
    assert decide(_arm(12), _arm(12), "M4").issues == 12


def test_issues_in_only_one_arm_do_not_count_toward_the_minimum() -> None:
    with pytest.raises(VerdictRefused, match="29 paired"):
        decide(_arm(30), _arm(29), "M5")


def test_authored_modes_are_weak_and_generated_ones_are_not() -> None:
    assert decide(_arm(12), _arm(12), "M2").weak
    assert not decide(_arm(30), _arm(30), "M5").weak


def test_an_unknown_mode_is_refused() -> None:
    with pytest.raises(VerdictRefused, match="unknown mode"):
        decide(_arm(), _arm(), "M6")


def test_a_duplicate_issue_in_an_arm_is_refused() -> None:
    with pytest.raises(VerdictRefused, match="baseline: issue q0 appears twice"):
        decide([*_arm(), Trial("q0", "correct", 1.0)], _arm(), "M5")
    with pytest.raises(VerdictRefused, match="candidate: issue q0 appears twice"):
        decide(_arm(), [*_arm(), Trial("q0", "correct", 1.0)], "M5")


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_a_non_positive_agent_time_is_refused(bad: float) -> None:
    with pytest.raises(VerdictRefused, match="agent time"):
        decide(_arm(t={3: bad}), _arm(), "M5")
    with pytest.raises(VerdictRefused, match="agent time"):
        decide(_arm(), _arm(t={3: bad}), "M5")


def test_a_result_outside_the_four_is_refused() -> None:
    with pytest.raises(VerdictRefused, match="wrong"):
        decide(_arm(), _arm(over=_bad(0, result="wrong")), "M5")


def test_the_report_says_a_promotion_waits_on_a_person_and_lists_changes() -> None:
    v = decide(_arm(over=_bad(0, 1)), _arm(), "M5")
    text = verdict.report(v, ["memory line"])
    assert "Decision: promote by quality" in text
    assert "waits on a person checking every changed outcome" in text
    assert "q0: visible_failure -> correct" in text and "memory line" in text
    assert "Memory: reported per config, never scored." in text
    rejected = verdict.report(decide(_arm(), _arm(over=_bad(0, 1)), "M5"))
    assert "waits on a person" not in rejected


# ---- the M5 loader ------------------------------------------------------------------------------

IDS = [f"L-{i}" for i in range(30)]


def _questions(ids: Sequence[str] = IDS, key: str = "x") -> dict[str, Any]:
    return screen.encode(
        1, [Question(i, "L", f"text {i}", "text", key, ("a.py",), ("y",)) for i in ids]
    )


def _write(
    tmp: Path, name: str, rows: Sequence[dict[str, Any]], questions: dict[str, Any] | None = None
) -> Path:
    """A results file of `rows` (label, repeat, grade, agent, ...) and its questions file."""
    path = tmp / name
    out = []
    for r in rows:
        phases = {"agent": r["agent"]} if "agent" in r else {}
        out.append(
            {
                "arm": r.get("arm", ARM),
                "experiment_id": r.get("experiment_id", "exp-1"),
                "label": r["label"],
                "repeat": r.get("repeat", 1),
                "outcome": r.get("outcome", "completed"),
                "grade": r.get("grade", "correct"),
                "phases": phases,
                "artifact": str(tmp / "art" / f"{path.stem}-{r['label']}"),
                "gpu": "100% GPU",
            }
        )
    path.write_text("".join(json.dumps(r) + "\n" for r in out))
    screen.questions_path(path).write_text(json.dumps(questions or _questions()))
    path.with_name(path.name + ".sizes.json").write_text(json.dumps({ARM: 123}))
    return path


def _all(grade: str = "correct", agent: float = 10.0, **extra: Any) -> list[dict[str, Any]]:
    return [{"label": i, "grade": grade, "agent": agent, **extra} for i in IDS]


@pytest.fixture(autouse=True)
def stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, set[str]]:
    """Grading from each row's `grade`; clean check passing; flags by artifact name."""
    marks: dict[str, set[str]] = {"flag": set(), "unjudged": set()}

    def grade_rows(
        results: Path, questions: Sequence[Question]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        latest = {
            (r["arm"], r["label"], r["repeat"]): r
            for r in map(json.loads, results.read_text().splitlines())
        }
        graded, excluded = [], []
        for r in latest.values():
            if r["label"] not in {q.id for q in questions}:
                continue
            base = {"model": r["arm"], "question": r["label"], "repeat": r["repeat"]}
            if r["outcome"] != "completed":
                excluded.append({**base, "reason": r["outcome"]})
            else:
                graded.append({**base, "outcome": r["grade"]})
        return graded, excluded

    def flag(artifact: Path, model: str) -> OverflowFlag:
        if artifact.name in marks["unjudged"]:
            raise ValueError("cannot pair")
        return OverflowFlag(artifact.name in marks["flag"], "")

    monkeypatch.setattr(verdict.screen_report, "grade_rows", grade_rows)
    monkeypatch.setattr(verdict.overflow, "flag", flag)
    monkeypatch.setattr(verdict.clean, "saved_unclean", lambda results: set())
    return marks


def test_unequal_question_files_are_refused(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.jsonl", _all())
    b = _write(tmp_path, "b.jsonl", _all(), _questions(key="other"))
    with pytest.raises(VerdictRefused, match="question files differ"):
        verdict.compare_m5(a, b)
    c = _write(tmp_path, "c.jsonl", _all(), _questions(IDS[:-1] + ["L-new"]))
    with pytest.raises(VerdictRefused, match="question files differ"):
        verdict.compare_m5(a, c)


def test_equal_question_files_compare_even_in_another_order_and_seed(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.jsonl", _all())
    other = {**_questions(IDS[::-1]), "seed": 2}
    b = _write(tmp_path, "b.jsonl", _all(), other)
    v = verdict.compare_m5(a, b)
    assert (v.issues, v.decision) == (30, "no_promotion")


def test_a_missing_question_file_is_refused(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.jsonl", _all())
    screen.questions_path(a).unlink()
    with pytest.raises(VerdictRefused, match="no readable questions file"):
        verdict.load_m5(a)


def test_no_saved_clean_check_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # the real saved_unclean, which finds no .clean.json
    a = _write(tmp_path, "a.jsonl", _all())
    with pytest.raises(VerdictRefused, match="no saved clean check"):
        verdict.load_m5(a)


def test_an_unclean_cell_of_the_repeat_is_refused_and_names_the_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        verdict.clean, "saved_unclean", lambda r: {(ARM, "L-3", 1), (ARM, "L-4", 2)}
    )
    a = _write(tmp_path, "a.jsonl", _all())
    with pytest.raises(VerdictRefused, match=f"rerun: {ARM} L-3 #1$"):
        verdict.load_m5(a, 1)
    monkeypatch.setattr(verdict.clean, "saved_unclean", lambda r: {(ARM, "L-4", 2)})
    assert len(verdict.load_m5(a, 1)[0]) == 30  # an unclean cell of another repeat is not ours


def test_a_clean_rerun_is_accepted_with_its_latest_row(tmp_path: Path) -> None:
    rows = [{"label": "L-0", "grade": "wrong", "agent": 99.0}, *_all(agent=5.0)]
    trials, _ = verdict.load_m5(_write(tmp_path, "a.jsonl", rows))
    first = next(t for t in trials if t.issue == "L-0")
    assert (first.result, first.agent_s) == ("correct", 5.0)
    assert len(trials) == 30


def test_the_repeat_filter_uses_only_that_repeat(tmp_path: Path) -> None:
    rows = [*_all(agent=4.0), *({**r, "repeat": 2, "agent": 7.0} for r in _all("wrong"))]
    path = _write(tmp_path, "a.jsonl", rows)
    one, _ = verdict.load_m5(path, 1)
    two, _ = verdict.load_m5(path, 2)
    assert {(t.result, t.agent_s) for t in one} == {("correct", 4.0)}
    assert {(t.result, t.agent_s) for t in two} == {("silent_wrong", 7.0)}


def test_warmups_are_not_trials(tmp_path: Path) -> None:
    rows = [{"label": "warmup-1", "repeat": 0, "agent": 3.0}, *_all()]
    assert len(verdict.load_m5(_write(tmp_path, "a.jsonl", rows))[0]) == 30


def test_m5_grades_map_to_the_four_results(tmp_path: Path) -> None:
    grades = ["correct", "wrong", "no_answer", "no_answer_line"]
    rows = [{"label": f"L-{i}", "grade": g, "agent": 1.0} for i, g in enumerate(grades)]
    trials, _ = verdict.load_m5(_write(tmp_path, "a.jsonl", rows))
    assert [t.result for t in trials] == [
        "correct",
        "silent_wrong",
        "visible_failure",
        "visible_failure",
    ]


def test_an_unknown_grade_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, "a.jsonl", [{"label": "L-0", "grade": "silent_wrong", "agent": 1.0}])
    with pytest.raises(VerdictRefused, match="graded 'silent_wrong'"):
        verdict.load_m5(path)


def test_a_graded_row_with_no_agent_time_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, "a.jsonl", [{"label": "L-0"}])
    with pytest.raises(VerdictRefused, match="no phases.agent"):
        verdict.load_m5(path)


def test_a_flagged_correct_trial_becomes_overflow(
    tmp_path: Path, stubs: dict[str, set[str]]
) -> None:
    stubs["flag"] |= {"a-L-0", "a-L-1", "a-L-2"}
    rows = [
        {"label": "L-0", "grade": "correct", "agent": 1.0},
        {"label": "L-1", "grade": "wrong", "agent": 1.0},
        {"label": "L-2", "grade": "no_answer", "agent": 1.0},
        {"label": "L-3", "grade": "correct", "agent": 1.0},
    ]
    trials, _ = verdict.load_m5(_write(tmp_path, "a.jsonl", rows))
    got = [(t.issue, t.result, t.flagged) for t in trials]
    assert sorted(got) == [
        ("L-0", "overflow", True),
        ("L-1", "silent_wrong", True),
        ("L-2", "visible_failure", True),
        ("L-3", "correct", False),
    ]


def test_an_unjudgeable_non_correct_trial_is_listed_and_a_correct_one_refused(
    tmp_path: Path, stubs: dict[str, set[str]]
) -> None:
    stubs["unjudged"].add("a-L-1")
    rows = [
        {"label": "L-0", "grade": "correct", "agent": 1.0},
        {"label": "L-1", "grade": "no_answer", "agent": 1.0},
    ]
    trials, _ = verdict.load_m5(_write(tmp_path, "a.jsonl", rows))
    assert [(t.issue, t.result, t.unjudged) for t in trials] == [
        ("L-0", "correct", False),
        ("L-1", "visible_failure", True),
    ]
    stubs["unjudged"].add("a-L-0")
    with pytest.raises(VerdictRefused, match="L-0: correct but unjudgeable"):
        verdict.load_m5(_write(tmp_path, "a.jsonl", rows))


def test_excluded_rows_are_returned_for_the_repeat_and_never_scored(tmp_path: Path) -> None:
    rows = [
        *_all(),
        {"label": "L-0", "repeat": 2, "outcome": "timeout"},
        {"label": "L-1", "repeat": 1, "outcome": "timeout", "agent": 1.0},  # the latest of L-1 #1
    ]
    trials, excluded = verdict.load_m5(_write(tmp_path, "a.jsonl", rows), 1)
    assert [(r["question"], r["reason"]) for r in excluded] == [("L-1", "timeout")]
    assert len(trials) == 29
    assert len(verdict.load_m5(_write(tmp_path, "b.jsonl", rows), 2)[1]) == 1


def test_compare_m5_counts_a_flagged_correct_trial_as_not_correct(
    tmp_path: Path, stubs: dict[str, set[str]]
) -> None:
    stubs["flag"] |= {"b-L-0", "b-L-1"}  # the candidate's two correct answers overflowed
    base = _write(tmp_path, "a.jsonl", _all())
    cand = _write(tmp_path, "b.jsonl", _all())
    v = verdict.compare_m5(base, cand)
    assert (v.decision, v.net, v.candidate.overflow, v.candidate.flagged) == (
        "reject_quality",
        -2,
        2,
        2,
    )


def test_compare_m5_lists_excluded_and_unpaired_rows_without_scoring_them(tmp_path: Path) -> None:
    both = _questions([*IDS, "L-30"])
    base = _write(tmp_path, "a.jsonl", [*_all(), {"label": "L-30", "agent": 1.0}], both)
    cand = _write(tmp_path, "b.jsonl", [*_all(), {"label": "L-30", "outcome": "timeout"}], both)
    v = verdict.compare_m5(base, cand)
    assert v.issues == 30 and v.unpaired == (("L-30", "baseline"),)
    assert v.excluded == (("candidate", "L-30", "timeout"),)


def test_compare_m5_reads_each_arms_own_repeat(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.jsonl", [*_all("wrong"), *({**r, "repeat": 2} for r in _all())])
    b = _write(tmp_path, "b.jsonl", _all())
    v = verdict.compare_m5(a, b, baseline_repeat=2, candidate_repeat=1)
    assert (v.net, v.decision) == (0, "no_promotion")
    v = verdict.compare_m5(a, b)  # repeat 1 of a is all wrong, repeat 1 of b all correct
    assert (v.net, v.decision, len(v.removed)) == (30, "promote", 30)


def test_a_used_row_with_no_experiment_id_is_refused(tmp_path: Path) -> None:
    rows = [*_all()[:-1], {"label": "L-29", "agent": 1.0, "experiment_id": ""}]
    with pytest.raises(VerdictRefused, match="L-29 has no experiment_id"):
        verdict.load_m5(_write(tmp_path, "a.jsonl", rows))


def test_a_file_with_two_arms_in_the_repeat_is_refused_even_if_one_is_all_excluded(
    tmp_path: Path,
) -> None:
    other = {"label": "L-0", "arm": "other-tag", "outcome": "timeout"}
    with pytest.raises(VerdictRefused, match="more than one arm"):
        verdict.load_m5(_write(tmp_path, "a.jsonl", [*_all(), other]))
    two = [*_all(), {"label": "L-0", "arm": "other-tag", "agent": 2.0}]
    with pytest.raises(VerdictRefused, match="more than one arm"):
        verdict.load_m5(_write(tmp_path, "b.jsonl", two))


def test_another_repeats_arm_does_not_count(tmp_path: Path) -> None:
    rows = [*_all(), {"label": "L-0", "repeat": 2, "arm": "other-tag", "agent": 2.0}]
    assert len(verdict.load_m5(_write(tmp_path, "a.jsonl", rows), 1)[0]) == 30


def test_the_same_file_and_repeat_on_both_sides_is_refused_but_another_repeat_is_not(
    tmp_path: Path,
) -> None:
    a = _write(tmp_path, "a.jsonl", [*_all(), *({**r, "repeat": 2} for r in _all())])
    with pytest.raises(VerdictRefused, match="same file and repeat"):
        verdict.compare_m5(a, a)
    with pytest.raises(VerdictRefused, match="same file and repeat"):
        verdict.compare_m5(a, tmp_path / "." / "a.jsonl", 2, 2)
    assert verdict.compare_m5(a, a, 1, 2).issues == 30


def test_the_report_names_the_repeat_each_arm_used(tmp_path: Path) -> None:
    rows = [
        *_all("wrong"),
        *({**r, "repeat": 2} for r in _all()),
        *({**r, "repeat": 3} for r in _all()),
    ]
    a = _write(tmp_path, "a.jsonl", rows)
    b = _write(tmp_path, "b.jsonl", [*_all(), *({**r, "repeat": 2} for r in _all())])
    first, other = verdict.compare_m5(a, b, 1, 1), verdict.compare_m5(a, b, 3, 2)
    assert "baseline a.jsonl: repeat 1;" in verdict.report(first)
    assert "candidate b.jsonl: repeat 1;" in verdict.report(first)
    assert "baseline a.jsonl: repeat 3;" in verdict.report(other)
    assert "candidate b.jsonl: repeat 2;" in verdict.report(other)
    assert first.decision != other.decision


def test_a_drawn_question_with_no_row_in_either_arm_is_lost_and_stops_a_promotion(
    tmp_path: Path,
) -> None:
    ids = [*IDS, *(f"L-x{i}" for i in range(5))]
    questions = _questions(ids)
    base = _write(tmp_path, "a.jsonl", _all(agent=10.0), questions)
    cand = _write(tmp_path, "b.jsonl", _all(agent=9.0), questions)
    v = verdict.compare_m5(base, cand)
    assert (v.issues, v.lost, v.decision) == (30, 5, "inconclusive")
    assert ("baseline", "L-x0", "never ran") in v.excluded
    assert ("candidate", "L-x4", "never ran") in v.excluded
    assert "candidate L-x0: never ran" in verdict.report(v)


def test_the_report_names_each_arms_experiment_and_model_tag(tmp_path: Path) -> None:
    a = _write(tmp_path, "a.jsonl", _all(experiment_id="exp-base"))
    b = _write(tmp_path, "b.jsonl", _all(arm="m-8k", experiment_id="exp-cand"))
    text = verdict.report(verdict.compare_m5(a, b))
    assert "baseline a.jsonl: repeat 1; experiment exp-base; model m-64k" in text
    assert "candidate b.jsonl: repeat 1; experiment exp-cand; model m-8k" in text


# ---- the command line ---------------------------------------------------------------------------


def test_main_prints_the_verdict_with_memory_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = _write(tmp_path, "a.jsonl", _all("wrong"))
    b = _write(tmp_path, "b.jsonl", _all())
    argv = ["--mode", "M5", "--baseline", str(a), "--candidate", str(b)]
    assert verdict.main(argv) == 0
    out = capsys.readouterr().out
    assert "Decision: promote by quality\n" in out  # all right against all wrong, at equal speed
    assert "silent_wrong 30; visible failures 0" in out
    assert "correct 30/30 (Wilson" in out
    assert "gpu column {'100% GPU': 30}; disk bytes {'m-64k': 123}" in out


def test_main_exits_two_on_a_refusal_and_for_a_mode_with_no_loader(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    a = _write(tmp_path, "a.jsonl", _all())
    b = _write(tmp_path, "b.jsonl", _all(), _questions(key="other"))
    assert verdict.main(["--mode", "M5", "--baseline", str(a), "--candidate", str(b)]) == 2
    assert "question files differ" in capsys.readouterr().err
    assert verdict.main(["--mode", "M1", "--baseline", str(a), "--candidate", str(a)]) == 2
    assert "no loader yet" in capsys.readouterr().err
