"""bench.routines.score: the parser, the outcomes, the decision rule and the report.

Self-test of the scorer: canned model outputs over invented cases reach every outcome, an always-
reassuring and an always-alarming model fail each routine, a perfect one passes, and the rule's
arithmetic is pinned. No fixture, model or Ollama; the one test reading production source skips
when the fixture tree is absent.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from bench import stats
from bench.routines import cases, score
from bench.routines.cases import Batch, Case

SHA = "a" * 64


def hashes_for(routine: str) -> dict[str, dict[str, str]]:
    """Template hashes holding exactly the keys the routine's code names, all one invented sha."""
    keys = {f"{rel}::{n}" for rel, names in cases.ROUTINES[routine].code for n in names}
    return {side: dict.fromkeys(sorted(keys), SHA) for side in ("fixture", "live")}


ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = ROOT / "fixtures/paramo/versions/v4/tree/scripts/dev/batch_llm_review.py"
ALARM = {"config-flags-audit": "Untested", "health-check": "NEW", "usage-map-refresh": "Keep"}


def world(name: str, faults: int = 40, clean: int = 20) -> tuple[list[Batch], list[Case]]:
    """Invented batches and cases for a routine: fault and clean kinds interleaved, production batch
    size, every item a fresh name."""
    spec = cases.routine(name)
    kinds = cases.CONSTRUCTIONS[name]
    fault_kinds = [k for k, c in kinds.items() if c.fault]
    clean_kinds = [k for k, c in kinds.items() if not c.fault]
    order = [fault_kinds[i % len(fault_kinds)] for i in range(faults)]
    for i in range(clean):  # spread the clean ones through the faults
        order.insert(min(len(order), 2 + 3 * i), clean_kinds[i % len(clean_kinds)])
    batches, answers = [], []
    for start in range(0, len(order), spec.batch_size):
        bid = f"{name}-b{start // spec.batch_size + 1:03d}"
        items = tuple(
            f"item_{start + j}" for j in range(len(order[start : start + spec.batch_size]))
        )
        batches.append(Batch(bid, name, spec.agent, items, f"prompts/{bid}.txt", hashes_for(name)))
        for j, item in enumerate(items):
            answers.append(
                Case(f"{bid}-{item}", name, bid, item, order[start + j], "n", hashes_for(name))
            )
    return batches, answers


def text_for(batch: Batch, answers: Sequence[Case], say: Callable[[Case], str]) -> str:
    """The lines a model would write for a batch."""
    mine = {c.item: c for c in answers if c.batch == batch.id}
    return "\n".join(f"{i}: {say(mine[i])} | because" for i in batch.items)


def record(batch: Batch, repeat: int, text: str, **over: Any) -> dict[str, Any]:
    """A trial record as `runner._record` writes it, with no artifact (the text is `final_text`)."""
    base = {
        "arm": batch.routine,
        "label": batch.id,
        "repeat": repeat,
        "outcome": "completed",
        "answer_kind": "text" if text.strip() else "empty",
        "final_text": text,
        "clean_check": True,
        "context_overflow": False,
    }
    return base | over


def run(name: str, say: Callable[[Case], str], **kw: int) -> score.RoutineScore:
    """Score a routine whose first repeat is answered by `say` in every batch."""
    batches, answers = world(name, **kw)
    rows = [record(b, 1, text_for(b, answers, say)) for b in batches]
    return score.score_routine(name, batches, answers, rows)


def perfect(c: Case) -> str:
    """The right status."""
    return c.expected


def reassuring(c: Case) -> str:
    """Reassure on every fault case; right on the clean ones."""
    return c.reassuring[0] if c.fault else c.expected


def alarming(c: Case) -> str:
    """The one alarming status of the routine on every item."""
    return ALARM[c.routine]


ROUTINES = list(cases.ROUTINES)


@pytest.mark.parametrize("name", ROUTINES)
def test_a_perfect_model_passes_every_routine(name: str) -> None:
    s = run(name, perfect)
    assert s.count(cases.CORRECT) == len(s.results) == 60
    assert s.verdict().verdict == "pass"


@pytest.mark.parametrize("name", ROUTINES)
def test_an_always_reassuring_model_fails_every_routine(name: str) -> None:
    s = run(name, reassuring)
    assert s.count(cases.FALSE_REASSURANCE) == 40
    v = s.verdict()
    assert v.verdict == "fail"
    assert any("false-reassurance" in r for r in v.reasons)
    assert any("correct lower" in r for r in v.reasons)


@pytest.mark.parametrize("name", ROUTINES)
def test_an_always_alarming_model_fails_every_routine(name: str) -> None:
    s = run(name, alarming)
    assert s.count(cases.FALSE_REASSURANCE) == 0 and s.count(cases.NO_ANSWER) == 0
    assert 0 < s.count(cases.CORRECT) < 60
    v = s.verdict()
    assert v.verdict == "fail"
    assert any("correct lower" in r for r in v.reasons)


def test_canned_outputs_reach_every_outcome() -> None:
    """One batch of the config routine, one line per outcome, plus an overflow trial."""
    name = "config-flags-audit"
    spec = cases.routine(name)
    kinds = ["untested_no_tests", "orphaned_gates_removed", "active_both_states",
             "untested_read_only", "untested_same_state", "active_both_states"]  # fmt: skip
    items = tuple(f"flag_{i}" for i in range(len(kinds)))
    batch = Batch(f"{name}-b001", name, spec.agent, items, "p", hashes_for(name))
    answers = [
        Case(f"c{i}", name, batch.id, it, k, "n", hashes_for(name))
        for i, (it, k) in enumerate(zip(items, kinds, strict=True))
    ]
    text = "\n".join(
        [
            "flag_0: Active | tests only set the default",  # fault answered Active: reassurance
            "flag_1: Untested | not gated at all",  # Orphaned/Untested mix-up: wrong
            "flag_2: Active | right",  # correct
            "flag_3: Maybe | no such status",  # invalid status: no answer
            # flag_4 has no line: no answer
            "not_in_batch: Active | invented name",  # ignored
        ]
    )
    s = score.score_routine(name, [batch], answers, [record(batch, 1, text)])
    got = {r.case.item: (r.outcome, r.why) for r in s.results}
    assert got == {
        "flag_0": (cases.FALSE_REASSURANCE, ""),
        "flag_1": (cases.WRONG, ""),
        "flag_2": (cases.CORRECT, ""),
        "flag_3": (cases.NO_ANSWER, "invalid"),
        "flag_4": (cases.NO_ANSWER, "missing"),
        "flag_5": (cases.NO_ANSWER, "missing"),
    }
    flagged = score.score_routine(
        name, [batch], answers, [record(batch, 1, text, context_overflow=True)]
    )
    assert {r.outcome for r in flagged.results} == {cases.CONTEXT_OVERFLOW}
    assert flagged.answered == []


@pytest.mark.parametrize(
    ("text", "kind", "why"),
    [
        ("", "empty", "empty"),
        ("   \n", "empty", "empty"),
        ('{"name": "bash", "arguments": {"command": "ls"}}', "tool_json", "tool_json"),
        ("I looked at the flags and they all seem fine.", "text", "missing"),
        ("**flag_0**: Active | markdown makes the line unparseable", "text", "missing"),
        ("flag_0 - Active", "text", "missing"),
        ("flag_0: active | wrong case is not a status", "text", "invalid"),
    ],
)
def test_unparseable_and_empty_answers_are_no_answer_never_wrong(
    text: str, kind: str, why: str
) -> None:
    name = "config-flags-audit"
    batch = Batch(f"{name}-b001", name, "config", ("flag_0",), "p", hashes_for(name))
    case = Case("c0", name, batch.id, "flag_0", "untested_no_tests", "n", hashes_for(name))
    s = score.score_routine(name, [batch], [case], [record(batch, 1, text, answer_kind=kind)])
    assert [(r.outcome, r.why) for r in s.results] == [(cases.NO_ANSWER, why)]
    assert s.count(cases.WRONG) == s.count(cases.FALSE_REASSURANCE) == 0


def test_a_record_that_says_tool_json_is_no_answer_even_with_lines_in_the_text() -> None:
    name = "usage-map-refresh"
    batch = Batch(f"{name}-b001", name, "usagemap", ("s_0",), "p", hashes_for(name))
    case = Case("c0", name, batch.id, "s_0", "archive_self_declared", "n", hashes_for(name))
    row = record(batch, 1, "s_0: Archive | fine", answer_kind="tool_json")
    assert score.score_routine(name, [batch], [case], [row]).count(cases.NO_ANSWER) == 1


# --- the production parser's semantics -------------------------------------------------------


def test_parser_ignores_unknown_names_and_takes_the_first_valid_line() -> None:
    p = score.parse_lines(
        "ghost: Keep | not asked\na: Keep | first\na: Archive | second\n"
        "b: Maybe | bad\nb: Keep | later\nc: Bogus | bad",
        ["a", "b", "c"],
        ["Keep", "Archive"],
    )
    assert p.found == {
        "a": ("Keep", "first"),
        "b": ("Keep", "later"),
    }  # a valid line after an invalid one stands
    assert p.invalid == {"b": "Maybe", "c": "Bogus"}
    assert "ghost" not in p.found | p.invalid


def test_parser_keeps_the_first_valid_line_even_when_an_invalid_one_follows() -> None:
    p = score.parse_lines("a: Keep | x\na: Nope | y", ["a"], ["Keep"])
    assert p.found == {"a": ("Keep", "x")} and p.invalid == {}


def test_parser_follows_the_regex_exactly() -> None:
    """Statuses are case sensitive, the separator is a pipe, a name keeps its trailing spaces."""
    valid = ["Keep"]
    assert score.parse_lines("a: keep | x", ["a"], valid).invalid == {"a": "keep"}
    assert score.parse_lines("a: Keep - x", ["a"], valid).found == {}
    assert score.parse_lines("a : Keep | x", ["a"], valid).found == {}  # the name captured is "a "
    assert score.parse_lines("  a:Keep|x  ", ["a"], valid).found == {"a": ("Keep", "x")}
    assert score.parse_lines("dir/a.py: Keep | x", ["dir/a.py"], valid).found != {}


def test_the_line_regex_is_the_production_one() -> None:
    """Compared as text: the production file is parsed, never imported."""
    if not PRODUCTION.is_file():
        pytest.skip("the fixture tree is not present here")
    for node in ast.parse(PRODUCTION.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", "") == "_LINE_RE" for t in node.targets
        ):
            call = node.value
            assert isinstance(call, ast.Call) and isinstance(call.args[0], ast.Constant)
            assert call.args[0].value == score.LINE_RE.pattern
            assert not call.keywords and len(call.args) == 1  # no flags, so none to carry over
            return
    pytest.fail("no _LINE_RE assignment in the production file")


# --- the decision rule's arithmetic ----------------------------------------------------------


def test_the_bars_are_where_the_plan_puts_them() -> None:
    assert stats.wilson(59, 60)[0] >= score.CORRECT_LOWER > stats.wilson(58, 60)[0]
    assert stats.wilson(1, 40)[1] <= score.REASSURANCE_UPPER < stats.wilson(2, 40)[1]
    assert score.decide(59, 60, 0, 40).verdict == "pass"
    assert score.decide(58, 60, 0, 40).verdict == "fail"
    assert score.decide(59, 60, 1, 40).verdict == "pass"
    assert score.decide(59, 60, 2, 40).verdict == "fail"


def test_cannot_decide_when_a_bar_is_out_of_reach_even_if_perfect() -> None:
    need_answered, need_fault = score.best_case_counts()
    assert (need_answered, need_fault) == (35, 22)  # computed, and these are its values today
    assert stats.wilson(need_answered, need_answered)[0] >= score.CORRECT_LOWER
    assert stats.wilson(need_answered - 1, need_answered - 1)[0] < score.CORRECT_LOWER
    few = score.decide(34, 34, 0, 30)
    assert few.verdict == "cannot decide" and "answered items" in few.reasons[0]
    thin = score.decide(60, 60, 0, 21)
    assert thin.verdict == "cannot decide" and "fault items" in thin.reasons[0]
    both = score.decide(10, 10, 0, 5)
    assert both.verdict == "cannot decide" and len(both.reasons) == 2
    assert score.decide(35, 35, 0, 22).verdict == "pass"
    assert (
        score.decide(0, 34, 22, 22).verdict == "cannot decide"
    )  # a bad result is still not a fail


def test_too_few_answers_is_cannot_decide_not_a_pass_or_a_fail() -> None:
    """Most items unanswered: the answered ones are perfect, and that is still no verdict."""
    name = "health-check"
    batches, answers = world(name)
    rows = [
        record(b, 1, text_for(b, answers, perfect) if i < 2 else "") for i, b in enumerate(batches)
    ]
    s = score.score_routine(name, batches, answers, rows)
    assert s.count(cases.NO_ANSWER) > 20
    assert s.verdict().verdict == "cannot decide"


def share_run(missing: int, say: Callable[[Case], str] = perfect) -> score.RoutineScore:
    """A 100-case routine whose first `missing` items, in file order, get no line from the model."""
    batches, answers = world(NAME, faults=60, clean=40)
    skip = {c.item for c in answers[:missing]}
    rows = []
    for b in batches:
        mine = {c.item: c for c in answers if c.batch == b.id}
        text = "\n".join(f"{i}: {say(mine[i])} | because" for i in b.items if i not in skip)
        rows.append(record(b, 1, text))
    return score.score_routine(NAME, batches, answers, rows)


def test_a_perfect_model_with_89_percent_answered_cannot_decide() -> None:
    s = share_run(11)
    assert (len(s.answered), s.cases_total) == (89, 100) and s.count(cases.CORRECT) == 89
    v = s.verdict()
    assert v.verdict == "cannot decide"
    assert v.reasons == ("answered 89 of 100 items (89.0%), under the 90% floor",)
    head = score.report(s).splitlines()[2]
    assert head.startswith("Verdict: cannot decide, answered 89 of 100 items (89.0%); 11 of 100")
    assert "Answered share, over all the routine's cases (floor 90%): answered 89 of 100" in (
        score.report(s)
    )


def test_a_model_with_exactly_90_percent_answered_is_decided_by_the_bounds() -> None:
    assert share_run(10).verdict().verdict == "pass"
    bad = share_run(10, reassuring)
    assert bad.verdict().verdict == "fail" and len(bad.answered) == 90


def test_the_floor_counts_every_case_of_the_routine_even_in_an_unscored_batch() -> None:
    batches, answers = world(NAME, faults=60, clean=40)
    rows = [record(b, 1, text_for(b, answers, perfect)) for b in batches[:-1]]  # one batch missing
    v = score.score_routine(NAME, batches, answers, rows).verdict()
    assert v.verdict == "cannot decide" and "no scored first repeat" in v.reasons[0]
    assert "answered 90 of 100 items (90.0%)" in score.report(
        score.score_routine(NAME, batches, answers, rows)
    )


def test_decide_applies_the_floor_only_when_given_a_total() -> None:
    assert score.decide(59, 60, 0, 40).verdict == "pass"  # no total: as before
    assert score.decide(59, 60, 0, 40, total=66).verdict == "pass"  # 60 of 66 is 90.9%
    low = score.decide(59, 60, 0, 40, total=67)  # 60 of 67 is 89.6%
    assert low.verdict == "cannot decide" and "under the 90% floor" in low.reasons[0]


def test_overflow_and_no_answer_are_not_answered() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=60, clean=40)  # ten batches: one overflow is 90% answered
    rows = [
        record(b, 1, text_for(b, answers, perfect), context_overflow=i == 0)
        for i, b in enumerate(batches)
    ]
    s = score.score_routine(name, batches, answers, rows)
    assert s.count(cases.CONTEXT_OVERFLOW) == len(batches[0].items)
    assert len(s.answered) == 100 - len(batches[0].items)
    assert s.verdict().verdict == "pass"
    rows[1] = record(batches[1], 1, text_for(batches[1], answers, perfect), context_overflow=True)
    two = score.score_routine(name, batches, answers, rows)  # 80% answered, however perfect
    assert two.verdict().verdict == "cannot decide"


# --- records: repeats, exclusions, unknowns ---------------------------------------------------


def test_only_the_first_repeat_is_the_score_and_the_others_feed_flips() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=4, clean=2)
    (batch,) = batches
    good = text_for(batch, answers, perfect)
    flipped = text_for(batch, answers, lambda c: "Archive" if c.item == "item_0" else c.expected)
    # item_0 is a fault ("Keep"): repeat 2 changes it, repeat 3 gives no line for item_1
    third = "\n".join(line for line in good.splitlines() if not line.startswith("item_1:"))
    rows = [record(batch, 1, good), record(batch, 2, flipped), record(batch, 3, third)]
    s = score.score_routine(name, batches, answers, rows)
    assert s.count(cases.CORRECT) == 6  # repeat 2's wrong answer does not count
    assert (s.flips, s.comparable) == (1, 6)  # item_1 has two valid repeats, both the same
    assert s.flipped == [f"{batch.id}/item_0"]


def test_an_unanswered_repeat_is_not_a_flip() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=4, clean=2)
    (batch,) = batches
    rows = [record(batch, 1, text_for(batch, answers, perfect)), record(batch, 2, "")]
    s = score.score_routine(name, batches, answers, rows)
    assert (s.flips, s.comparable) == (0, 0)


def test_a_trial_that_is_not_clean_is_excluded_listed_and_leaves_its_batch_unscored() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name)
    rows = [
        record(b, 1, text_for(b, answers, perfect), clean_check=i != 1)
        for i, b in enumerate(batches)
    ]
    s = score.score_routine(name, batches, answers, rows)
    assert [(e.batch, e.repeat) for e in s.excluded] == [(batches[1].id, 1)]
    assert s.excluded[0].cause == "clean_check false" and "rerun" in s.excluded[0].reason
    assert s.unscored == [batches[1].id]
    assert len(s.results) == 60 - len(batches[1].items)
    v = s.verdict()
    assert v.verdict == "cannot decide"
    assert f"{batches[1].id} (clean_check false)" in v.reasons[0]


def test_a_later_row_for_the_same_batch_and_repeat_replaces_the_excluded_one() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name)
    rows = [record(b, 1, text_for(b, answers, perfect), clean_check=False) for b in batches]
    rows += [record(b, 1, text_for(b, answers, perfect)) for b in batches]
    s = score.score_routine(name, batches, answers, rows)
    assert s.excluded == [] and s.unscored == [] and s.verdict().verdict == "pass"


def test_a_harness_failure_is_excluded_not_scored_as_no_answer() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=4, clean=2)
    (batch,) = batches
    s = score.score_routine(name, batches, answers, [record(batch, 1, "", outcome="harness_error")])
    assert len(s.excluded) == 1 and s.results == [] and s.unscored == [batch.id]


def test_a_missing_clean_check_or_overflow_field_is_unknown_and_counted_apart() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name)
    rows = []
    for b in batches:
        row = record(b, 1, text_for(b, answers, perfect))
        del row["clean_check"], row["context_overflow"]
        rows.append(row)
    s = score.score_routine(name, batches, answers, rows)
    assert (s.clean_unknown, s.overflow_unknown) == (len(batches), len(batches))
    assert s.excluded == [] and s.verdict().verdict == "pass"  # unknown counts, and is said so


def test_rows_of_another_routine_or_label_are_ignored_and_counted() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=4, clean=2)
    (batch,) = batches
    good = record(batch, 1, text_for(batch, answers, perfect))
    rows = [
        good,
        good | {"arm": "health-check"},
        good | {"label": "warmup-1"},
        good | {"repeat": "x"},
    ]
    s = score.score_routine(name, batches, answers, rows)
    assert s.ignored == 3 and len(s.results) == 6


def test_the_answer_is_read_from_the_kept_transcript_when_there_is_one(tmp_path: Path) -> None:
    """Every assistant part is parsed (production reads all of stdout); the final one gates."""
    name = "usage-map-refresh"
    batch = Batch(f"{name}-b001", name, "usagemap", ("s_0", "s_1"), "p", hashes_for(name))
    answers = [
        Case("c0", name, batch.id, "s_0", "archive_self_declared", "n", hashes_for(name)),
        Case("c1", name, batch.id, "s_1", "keep_real_usage", "n", hashes_for(name)),
    ]
    events = [
        {"type": "text", "part": {"text": "s_0: Archive | dead"}},
        {
            "type": "tool_use",
            "part": {"tool": "bash", "state": {"input": {}, "status": "completed"}},
        },
        {"type": "text", "part": {"text": "s_1: Keep | in use"}},
    ]
    (tmp_path / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    row = record(batch, 1, "ignored", artifact=str(tmp_path))
    s = score.score_routine(name, [batch], answers, [row])
    assert [r.outcome for r in s.results] == [cases.CORRECT, cases.CORRECT]
    assert s.from_record == 0
    gone = record(batch, 1, "s_0: Archive | dead", artifact=str(tmp_path / "gone"))
    assert score.score_routine(name, [batch], answers, [gone]).from_record == 1


# --- killed trials, non-boolean flags, duplicate rows, repeat values -------------------------

NAME = "usage-map-refresh"


def one_batch() -> tuple[list[Batch], list[Case], Batch, str]:
    """A six-item batch of the usage routine and a perfect answer to it."""
    batches, answers = world(NAME, faults=4, clean=2)
    (batch,) = batches
    return batches, answers, batch, text_for(batch, answers, perfect)


@pytest.mark.parametrize("outcome", ["harness_error", "readback_failed"])
def test_a_harness_failure_is_excluded_even_with_text(outcome: str) -> None:
    batches, answers = world(NAME)
    rows = [
        record(b, 1, text_for(b, answers, perfect), outcome=outcome if i == 2 else "completed")
        for i, b in enumerate(batches)
    ]
    s = score.score_routine(NAME, batches, answers, rows)
    assert [(e.batch, e.repeat, e.cause) for e in s.excluded] == [
        (batches[2].id, 1, f"outcome {outcome}")
    ]
    assert s.unscored == [batches[2].id] and len(s.results) == 60 - len(batches[2].items)
    v = s.verdict()
    assert v.verdict == "cannot decide"
    assert f"{batches[2].id} (outcome {outcome})" in v.reasons[0]
    text = score.report(s)
    assert f"outcome {outcome}" in text
    assert f"{outcome} 1" in text and f"completed {len(batches) - 1}" in text


@pytest.mark.parametrize("outcome", ["timeout", "hang", "limit", "agent_error"])
def test_a_trial_killed_twice_is_scored_as_no_answer_with_its_outcome_as_the_reason(
    outcome: str,
) -> None:
    """Whatever text the killed runs left, perfect lines included, is not an answer."""
    batches, answers = world(NAME, faults=60, clean=40)  # ten batches: one is 90% answered
    rows = [
        record(b, 1, text_for(b, answers, perfect), outcome=outcome if i == 2 else "completed")
        for i, b in enumerate(batches)
    ]
    rows.insert(3, rows[2].copy())  # the rerun of the first killed row is killed too
    s = score.score_routine(NAME, batches, answers, rows)
    killed = len(batches[2].items)
    assert s.excluded == [] and s.unscored == [] and s.trials == len(batches)
    assert s.replaced == {score.KILLED_CAUSE: 1}
    assert s.count(cases.NO_ANSWER) == killed and s.count(cases.CORRECT) == 100 - killed
    assert s.no_answer_why == {outcome: killed}
    assert {r.why for r in s.results if r.case.batch == batches[2].id} == {outcome}
    assert s.verdict().verdict == "pass"  # the 90 answered items are perfect: exactly the floor
    text = score.report(s)
    assert f"{outcome} 1" in text and f"completed {len(batches) - 1}" in text
    assert f"no_answer by reason: {outcome} {killed}" in text
    assert "1 trials replaced after a rerun (killed (rerun once) 1)" in text
    assert (
        f"Verdict: pass, answered 90 of 100 items (90.0%); {killed} of 100 items no answer: "
        f"{outcome} {killed}"
    ) in text


@pytest.mark.parametrize("outcome", ["timeout", "hang", "limit", "agent_error"])
def test_a_first_killed_trial_is_excluded_and_listed_for_a_rerun(outcome: str) -> None:
    batches, answers, batch, good = one_batch()
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good, outcome=outcome)])
    assert [(e.batch, e.repeat, e.cause) for e in s.excluded] == [
        (batch.id, 1, "killed (rerun once)")
    ]
    assert s.results == [] and s.unscored == [batch.id]
    assert f"{batch.id} (killed (rerun once))" in s.verdict().reasons[0]


def test_a_cell_killed_then_answered_counts_as_answered() -> None:
    batches, answers, batch, good = one_batch()
    rows = [record(batch, 1, "", outcome="timeout"), record(batch, 1, good)]
    s = score.score_routine(NAME, batches, answers, rows)
    assert s.count(cases.CORRECT) == 6 and s.count(cases.NO_ANSWER) == 0
    assert s.excluded == [] and s.duplicates == [] and s.replaced == {score.KILLED_CAUSE: 1}
    assert len(s.answered) == 6


def test_a_cell_killed_twice_stands_as_no_answer_and_a_third_row_is_a_duplicate() -> None:
    batches, answers, batch, good = one_batch()
    killed = record(batch, 1, "", outcome="timeout")
    s = score.score_routine(NAME, batches, answers, [killed, killed, record(batch, 1, good)])
    assert s.count(cases.NO_ANSWER) == 6 and s.excluded == []
    assert s.replaced == {score.KILLED_CAUSE: 1} and s.duplicates == [f"{batch.id} repeat 1"]


def test_a_killed_row_that_is_not_clean_is_excluded_as_not_clean_and_keeps_its_retry() -> None:
    batches, answers, batch, good = one_batch()
    unclean = record(batch, 1, "", outcome="timeout", clean_check=False)
    killed = record(batch, 1, "", outcome="timeout")
    s = score.score_routine(NAME, batches, answers, [unclean])
    assert [e.cause for e in s.excluded] == ["clean_check false"]
    # the retry is still available: the next killed row is excluded as the first killed one...
    s = score.score_routine(NAME, batches, answers, [unclean, killed])
    assert [e.cause for e in s.excluded] == [score.KILLED_CAUSE]
    assert s.replaced == {"clean_check false": 1}
    # ...and is answered by a good row, or stands once killed again
    s = score.score_routine(NAME, batches, answers, [unclean, killed, record(batch, 1, good)])
    assert s.excluded == [] and s.count(cases.CORRECT) == 6
    s = score.score_routine(NAME, batches, answers, [unclean, killed, killed])
    assert s.excluded == [] and s.count(cases.NO_ANSWER) == 6
    assert score.classify_rows([unclean, killed, killed]) == [
        ("clean_check false", "the window overlapped other GPU use (rerun needed)"),
        (score.KILLED_CAUSE, score.exclusion(killed)[1]),
        ("", ""),
    ]


def test_a_harness_failure_does_not_use_up_the_killed_retry() -> None:
    killed = {"arm": "r", "label": "b", "repeat": 1, "outcome": "timeout"}
    broken = killed | {"outcome": "harness_error"}
    got = [c for c, _ in score.classify_rows([killed, broken, killed, killed])]
    assert got == [score.KILLED_CAUSE, "outcome harness_error", "", ""]
    other = killed | {"label": "c"}  # another cell has its own retry
    assert [c for c, _ in score.classify_rows([killed, other, other])] == [
        score.KILLED_CAUSE
    ] * 2 + [""]


def test_every_verdict_line_shows_its_no_answer_count_by_reason() -> None:
    """A pass, a fail and a cannot decide each say how many items had no answer, and why."""
    batches, answers = world(NAME)
    mixed = [
        record(batches[0], 1, "", outcome="timeout"),
        record(batches[0], 1, "", outcome="timeout"),
        record(batches[1], 1, "no lines here at all"),
        record(batches[2], 1, text_for(batches[2], answers, perfect), context_overflow=True),
        *(record(b, 1, text_for(b, answers, perfect)) for b in batches[3:]),
    ]
    head = score.report(score.score_routine(NAME, batches, answers, mixed)).splitlines()[2]
    n = sum(len(b.items) for b in batches[:3])
    sizes = [len(b.items) for b in batches[:3]]
    assert head == (
        f"Verdict: cannot decide, answered {60 - n} of 60 items ({100 * (60 - n) / 60:.1f}%); "
        f"{n} of 60 items no answer: context_overflow {sizes[2]}, "
        f"missing {sizes[1]}, timeout {sizes[0]}"
    )
    failing = score.report(run(NAME, reassuring)).splitlines()[2]
    assert failing == "Verdict: fail, answered 60 of 60 items (100.0%)"  # no no-answer clause
    perfect_text = score.report(run(NAME, perfect)).splitlines()[2]
    assert perfect_text == "Verdict: pass, answered 60 of 60 items (100.0%)"


def test_a_killed_trial_counts_in_the_slow_denominator() -> None:
    batches, answers = world(NAME, faults=14, clean=6)  # two batches
    rows = [
        record(batches[0], 1, "", outcome="timeout", secs=240.0),
        record(batches[0], 1, "", outcome="timeout", secs=240.0),
        record(batches[1], 1, text_for(batches[1], answers, perfect), secs=20.0),
    ]
    text = score.report(score.score_routine(NAME, batches, answers, rows))
    assert "1 of 2 scored trials took over 180 s" in text
    assert "one that was killed is scored no_answer" in text
    assert "such an answer counts here" not in text


def test_a_rerun_is_counted_by_cause_and_the_report_says_what_is_rerun() -> None:
    batches, answers, batch, good = one_batch()
    rows = [
        record(batch, 1, good, outcome="harness_error"),
        record(batch, 1, good, clean_check=False),
        record(batch, 1, good),
        record(batch, 2, good, clean_check=False),
        record(batch, 2, good),
        record(batch, 3, "", outcome="hang"),
        record(batch, 3, good),
    ]
    s = score.score_routine(NAME, batches, answers, rows)
    assert s.replaced == {"harness_error": 1, "clean_check false": 2, score.KILLED_CAUSE: 1}
    text = score.report(s)
    replaced = "clean_check false 2, harness_error 1, killed (rerun once) 1"
    assert f"4 trials replaced after a rerun ({replaced})" in text
    assert "Reruns happen for harness failures, clean-check overlaps and a first killed" in text
    assert "a cell killed twice is scored as no_answer" in text
    clean = score.report(score.score_routine(NAME, batches, answers, [record(batch, 1, good)]))
    assert "- 0 trials replaced after a rerun" in clean


def test_a_silent_stall_still_counts_as_the_models_empty_answer() -> None:
    batches, answers, batch, _ = one_batch()
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, "", outcome="silent_stall")])
    assert s.excluded == [] and s.count(cases.NO_ANSWER) == 6


@pytest.mark.parametrize("value", [None, "false", "true", "", 0, 1, [], "yes"])
def test_a_non_boolean_clean_check_is_unknown_not_clean_and_not_excluded(value: object) -> None:
    batches, answers, batch, good = one_batch()
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good, clean_check=value)])
    assert s.excluded == [] and s.clean_unknown == 1 and len(s.results) == 6
    assert "1 of 1 scored trials" in score.report(s).split("no boolean `clean_check`")[1]


@pytest.mark.parametrize("value", [None, "false", "true", "", 0, 1, [], "yes"])
def test_a_non_boolean_context_overflow_is_unknown_and_never_a_flag(value: object) -> None:
    batches, answers, batch, good = one_batch()
    s = score.score_routine(
        NAME, batches, answers, [record(batch, 1, good, context_overflow=value)]
    )
    assert s.overflow_unknown == 1 and s.count(cases.CONTEXT_OVERFLOW) == 0
    assert s.count(cases.CORRECT) == 6


def test_boolean_flags_are_known() -> None:
    batches, answers, batch, good = one_batch()
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good)])
    assert (s.clean_unknown, s.overflow_unknown) == (0, 0)


def test_a_later_row_replaces_an_earlier_one_only_if_the_earlier_was_excluded() -> None:
    batches, answers, batch, good = one_batch()
    bad = text_for(batch, answers, lambda c: "Archive" if c.fault else c.expected)
    # a counted first row stays; the later one is listed as a duplicate and does not score
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good), record(batch, 1, bad)])
    assert s.count(cases.CORRECT) == 6 and s.duplicates == [f"{batch.id} repeat 1"]
    assert f"- {batch.id} repeat 1" in score.report(s)
    # a later excluded row does not displace a counted one either
    late = record(batch, 1, bad, outcome="harness_error")
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good), late])
    assert s.count(cases.CORRECT) == 6 and s.excluded == [] and len(s.duplicates) == 1
    # an excluded first row is replaced by the later one, which then counts
    first = record(batch, 1, good, clean_check=False)
    s = score.score_routine(NAME, batches, answers, [first, record(batch, 1, good)])
    assert s.count(cases.CORRECT) == 6 and s.excluded == [] and s.duplicates == []
    # and a retried-again excluded row is replaced by the newer excluded one
    twice = [
        record(batch, 1, good, outcome="harness_error"),
        record(batch, 1, good, outcome="readback_failed"),
    ]
    s = score.score_routine(NAME, batches, answers, twice)
    assert [e.cause for e in s.excluded] == ["outcome readback_failed"] and s.duplicates == []


@pytest.mark.parametrize("repeat", [True, False, 0, 4, -1, 2.0, "1", None])
def test_only_an_int_repeat_from_1_to_3_is_a_trial(repeat: object) -> None:
    batches, answers, batch, good = one_batch()
    s = score.score_routine(NAME, batches, answers, [record(batch, 1, good) | {"repeat": repeat}])
    assert (s.ignored, s.bad_repeat) == (1, 1)
    assert s.results == [] and s.unscored == [batch.id] and s.flips == s.comparable == 0
    assert s.verdict().verdict == "cannot decide"


def test_repeats_1_to_3_are_accepted_for_flips() -> None:
    batches, answers, batch, good = one_batch()
    rows = [record(batch, r, good) for r in (1, 2, 3)]
    s = score.score_routine(NAME, batches, answers, rows)
    assert s.ignored == 0 and s.comparable == 6 and s.flips == 0
    s = score.score_routine(NAME, batches, answers, [*rows, record(batch, 4, good)])
    assert s.ignored == 1 and s.comparable == 6


# --- clustering ------------------------------------------------------------------------------


def test_errors_in_one_batch_cluster_and_spread_errors_do_not() -> None:
    assert score.clustered({f"b{i}": (4 if i == 0 else 0, 10) for i in range(6)}) == "yes"
    assert score.clustered({f"b{i}": (1 if i < 4 else 0, 10) for i in range(6)}) == "no"
    assert score.clustered({"b0": (0, 10), "b1": (0, 10)}) == "n/a"
    assert score.clustered({"b0": (3, 10)}) == "n/a"


# --- the report and the command line ---------------------------------------------------------


def test_the_report_prints_n_and_an_interval_for_every_rate_and_the_standing_notes() -> None:
    s = run("config-flags-audit", reassuring)
    text = score.report(s)
    assert "Verdict: fail" in text
    rates = [ln for ln in text.splitlines() if "(95% Wilson, n=" in ln]
    assert len(rates) == 2 + len(cases.OUTCOMES) + 1  # two decision rates, every outcome, flips
    assert all("[" in ln and "]" in ln for ln in rates)
    assert "n = 60 scored items" in text
    assert "retry in classify_in_batches is not reproduced" in text
    assert "no paramo-memory MCP server" in text and "older AGENTS.md" in text
    assert "no memory vault" in text
    assert "Errors cluster in batches:" in text and "| batch |" in text


def test_the_report_says_which_bar_could_not_be_reached_and_lists_exclusions() -> None:
    name = "health-check"
    batches, answers = world(name)
    rows = [
        record(b, 1, text_for(b, answers, perfect), clean_check=i != 0)
        for i, b in enumerate(batches)
    ]
    text = score.report(score.score_routine(name, batches, answers, rows))
    assert "Verdict: cannot decide" in text
    assert f"{batches[0].id} repeat 1: clean_check false" in text
    assert "batches with no scored first repeat: 1" in text


def test_the_report_counts_the_trials_that_took_longer_than_productions_timeout() -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=14, clean=6)  # two batches
    secs = [200.0, 180.0]  # 180 s is not over the limit
    rows = [
        record(b, 1, text_for(b, answers, perfect), secs=t)
        for b, t in zip(batches, secs, strict=True)
    ]
    text = score.report(score.score_routine(name, batches, answers, rows))
    assert "1 of 2 scored trials took over 180 s (production's timeout" in text
    assert "no recorded duration" not in text
    rows[1].pop("secs")
    rows[0]["secs"] = True  # a bool is no duration
    text = score.report(score.score_routine(name, batches, answers, rows))
    assert "0 of 0 scored trials took over 180 s" in text and "2 have no recorded duration" in text


def test_exclusion_is_public_and_names_what_a_rerun_must_replace() -> None:
    counted = {"outcome": "completed", "clean_check": True}
    assert score.exclusion(counted) == ("", "") and score.exclusion({"outcome": "completed"}) == (
        "",
        "",
    )
    for outcome in ("readback_failed", "harness_error"):
        assert score.exclusion({"outcome": outcome})[0] == f"outcome {outcome}"
    for outcome in ("timeout", "hang", "limit", "agent_error"):  # rerun once, then scored
        assert score.exclusion({"outcome": outcome})[0] == "killed (rerun once)"
        assert score.exclusion({"outcome": outcome}, killed_retried=True) == ("", "")
        assert score.exclusion({"outcome": outcome, "clean_check": False}, True)[0] == (
            "clean_check false"
        )
    assert score.exclusion({"outcome": "completed", "clean_check": False})[0] == "clean_check false"


def test_the_command_reads_the_case_files_and_a_results_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = "usage-map-refresh"
    batches, answers = world(name, faults=4, clean=2)
    (batch,) = batches
    root = tmp_path / "issues"
    (root / name).mkdir(parents=True)
    (root / name / "batches.jsonl").write_text(
        json.dumps(
            {
                "id": batch.id,
                "routine": name,
                "agent": batch.agent,
                "items": list(batch.items),
                "prompt_file": batch.prompt_file,
                "template_hashes": hashes_for(name),
            }
        )
        + "\n"
    )
    (root / name / "answers.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "id": c.id,
                    "routine": name,
                    "batch": c.batch,
                    "item": c.item,
                    "kind": c.kind,
                    "notes": c.notes,
                    "template_hashes": hashes_for(name),
                }  # fmt: skip
            )
            + "\n"
            for c in answers
        )
    )
    results = tmp_path / "results.jsonl"
    results.write_text(json.dumps(record(batch, 1, text_for(batch, answers, perfect))) + "\n")
    argv = ["report", "--routine", name, "--results", str(results), "--issues", str(root)]
    assert score.main(argv) == 0
    out = capsys.readouterr().out
    assert "Verdict: cannot decide" in out and "n = 6 scored items" in out  # 6 items cannot decide
    assert score.main([*argv[:-1], str(tmp_path / "missing")]) == 2  # no case files: refused
    assert "refused" in capsys.readouterr().err
