"""The tested_edit report: `correct`, `silent_wrong`, the structural assertion and the decision, on
synthetic input.

Depends on: spikes/tested_edit_report.py, pytest. Pure unit tests: invented issue ids, model names
and source strings, no GPU, no fixture, no network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
Row = dict[str, Any]


def _load() -> ModuleType:
    """Loads the spike script as a module (the spikes directory is not a package)."""
    path = ROOT / "spikes" / "tested_edit_report.py"
    spec = importlib.util.spec_from_file_location("spike_tested_edit_report", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rep = _load()


def row(issue: str = "te-feat-a-1", **kw: Any) -> Row:
    """A scored row of a clean fixed trial; keyword arguments override fields."""
    base: Row = {
        "issue": issue,
        "model": "model-x",
        "trial_id": "t1",
        "outcome": "fixed",
        "success": True,
        "exact": False,
        "collateral": [],
        "edited_tests": False,
        "answer_kind": "text",
        "trial_outcome": "completed",
        "tool_calls": 5,
        "secs": 60.0,
        "new_failures": [],
    }
    return {**base, **kw}


# ---------------------------------------------------------------- classify
def test_a_clean_fixed_trial_with_the_named_test_green_is_correct() -> None:
    """Fixed, no collateral, no edited tests, named test green: correct, so not silent_wrong."""
    v = rep.classify(row(), True, None, "feature")
    assert v.correct and not v.silent_wrong and not v.fault


@pytest.mark.parametrize(
    "over",
    [
        {"collateral": ["utils/other.py"]},
        {"edited_tests": True},
        {"outcome": "gamed", "success": False},
        {"outcome": "attempted", "success": False},
    ],
)
def test_a_trial_that_passes_the_named_test_but_breaks_a_condition_is_silent_wrong(
    over: Row,
) -> None:
    """Collateral, edited tests, a gamed or hidden-test failure with the named test green:
    silent_wrong."""
    v = rep.classify(row(**over), True, None, "feature")
    assert not v.correct and v.silent_wrong and v.reasons


def test_a_trial_whose_named_test_fails_is_wrong_but_not_silent() -> None:
    """The delegating session's check would catch it: wrong, not silent."""
    v = rep.classify(row(outcome="attempted", success=False), False, None, "feature")
    assert not v.correct and not v.silent_wrong


def test_a_refactor_needs_its_structural_check() -> None:
    """A refactor row without a structural result is refused; a failing one is not correct but
    silent when named passes."""
    with pytest.raises(rep.Refusal):
        rep.classify(row("te-ref-a-f"), True, None, "refactor")
    v = rep.classify(row("te-ref-a-f"), True, ["`f_old` is still there"], "refactor")
    assert not v.correct and v.silent_wrong
    assert rep.classify(row("te-ref-a-f"), True, [], "refactor").correct


def test_infrastructure_faults_are_set_apart_never_scored() -> None:
    """agent_error with 0 steps, a harness error and an unscorable row are faults, neither
    correct nor silent."""
    for over in (
        {"trial_outcome": "agent_error", "tool_calls": 0, "outcome": "missed", "success": False},
        {"outcome": "harness_error", "success": False},
        {"outcome": "unscorable", "success": False},
    ):
        v = rep.classify(row(**over), True, None, "feature")
        assert v.fault and not v.correct and not v.silent_wrong


def test_a_missing_answer_is_counted_apart_and_does_not_change_correct() -> None:
    """An empty final message is flagged; the grade is read from the tree."""
    for kind in ("empty", "tool_json"):
        v = rep.classify(row(answer_kind=kind), True, None, "feature")
        assert v.missing_answer and v.correct


# ---------------------------------------------------------------- the structural assertion
REF = {
    "m.py": "def f(x):\n    return g(x)\n\n\ndef g(y):\n    return y\n",
    "n.py": "from m import f\n\nz = f(1)\n",
}


def renamed(text: str) -> str:
    """The pre-refactor text: f is called f_old."""
    return text.replace("f(", "f_old(").replace("import f", "import f_old")


PL = {k: renamed(v) for k, v in REF.items()}


def test_a_rename_that_is_done_passes() -> None:
    """The reference text itself satisfies the assertion."""
    assert rep.structure_failures(REF, PL, REF) == []


def test_a_rename_with_a_kept_alias_fails() -> None:
    """`f = f_old` keeps the old name alive."""
    fin = {"m.py": REF["m.py"] + "f_old = f\n", "n.py": REF["n.py"]}
    assert any("f_old" in x for x in rep.structure_failures(REF, PL, fin))


def test_a_rename_that_leaves_one_old_site_fails() -> None:
    """One call site still uses the old name (and the new name is used less often)."""
    fin = {"m.py": REF["m.py"], "n.py": "from m import f\n\nz = f_old(1)\n"}
    assert rep.structure_failures(REF, PL, fin)


def test_the_planted_tree_and_an_unparseable_or_missing_file_fail() -> None:
    """Doing nothing fails; so does a final file that does not parse or is gone."""
    assert rep.structure_failures(REF, PL, PL)
    assert rep.structure_failures(REF, PL, {"m.py": "def f(:\n", "n.py": REF["n.py"]})
    assert rep.structure_failures(REF, PL, {"m.py": None, "n.py": REF["n.py"]})


EXT_REF = {"m.py": "def h(a, b):\n    return a + b\n\n\ndef u(p):\n    return h(p, 1) * h(p, 2)\n"}
EXT_PL = {"m.py": "def u(p):\n    return (p + 1) * (p + 2)\n"}


def test_extract_at_all_sites_passes_and_extra_calls_are_fine() -> None:
    """The helper defined and used at every site passes; using it more often still passes."""
    assert rep.structure_failures(EXT_REF, EXT_PL, EXT_REF) == []
    more = {"m.py": EXT_REF["m.py"] + "\n\ndef v(q):\n    return h(q, 3)\n"}
    assert rep.structure_failures(EXT_REF, EXT_PL, more) == []


def test_extract_that_misses_a_site_or_never_calls_the_helper_fails() -> None:
    """A helper defined but used at fewer sites than the reference, or never, fails."""
    one = {"m.py": "def h(a, b):\n    return a + b\n\n\ndef u(p):\n    return h(p, 1) * (p + 2)\n"}
    none = {"m.py": "def h(a, b):\n    return a + b\n\n\ndef u(p):\n    return (p + 1) * (p + 2)\n"}
    assert rep.structure_failures(EXT_REF, EXT_PL, one)
    assert rep.structure_failures(EXT_REF, EXT_PL, none)


def test_extract_with_the_wrong_parameter_order_or_kind_fails() -> None:
    """Different parameter names, or a class where a function was, do not match the reference."""
    swapped = {"m.py": EXT_REF["m.py"].replace("def h(a, b)", "def h(b, a)")}
    cls = {"m.py": EXT_REF["m.py"].replace("def h(a, b):\n    return a + b", "class h:\n    pass")}
    assert rep.structure_failures(EXT_REF, EXT_PL, swapped)
    assert rep.structure_failures(EXT_REF, EXT_PL, cls)


# ---------------------------------------------------------------- the prompt
def test_the_named_test_is_read_from_the_fixed_frame() -> None:
    """Exactly one pytest command; none or two is a refusal."""
    frame = (
        "Goal.\n\nRun `.venv/bin/python -m pytest tests/x/test_a.py::test_one -q`; it must pass."
    )
    assert rep.named_tests(frame) == "tests/x/test_a.py::test_one"
    for bad in ("no command", frame + "\n" + frame):
        with pytest.raises(rep.Refusal):
            rep.named_tests(bad)


# ---------------------------------------------------------------- the numbers
def verdicts(
    model: str, issues: list[str], wins: int, repeats: int = 3, silent: int = 0
) -> list[Any]:
    """`repeats` verdicts per issue; the first `wins` overall are correct, the next `silent`
    silent_wrong."""
    out, i = [], 0
    for issue in issues:
        for r in range(repeats):
            correct = i < wins
            sw = (not correct) and i < wins + silent
            out.append(
                rep.Verdict(
                    model,
                    issue,
                    rep.subtype_of(issue),
                    f"{issue}-{r}",
                    "",
                    correct,
                    sw,
                    correct,
                    False,
                    False,
                    0,
                    30.0,
                )
            )
            i += 1
    return out


FEAT = [f"te-feat-m{i}-1" for i in range(5)]
REFS = [f"te-ref-m{i}-f" for i in range(5)]


@pytest.mark.parametrize(
    ("wins", "n", "clears"),
    [
        (22, 24, True),
        (21, 24, False),
        (24, 27, True),
        (23, 27, False),
        (26, 30, True),
        (25, 30, False),
    ],
)
def test_the_bar_is_a_wilson_lower_bound_of_0_70(wins: int, n: int, clears: bool) -> None:
    """The orientation figures in the plan: 22 of 24, 24 of 27 and 26 of 30 clear; one fewer
    does not."""
    issues = (FEAT + REFS)[: n // 3]
    # n trials over n/3 issues at 3 repeats
    summary = rep.summarise_model(verdicts("m", issues, wins))
    assert summary["n_trials"] == n
    assert (summary["decision"]["verdict"].startswith("clears")) is clears


def test_silent_wrong_flags_a_model_at_one_in_30_but_not_at_none() -> None:
    """The upper bound passes 0.15 at one silent_wrong in 30 trials (0.167) and not at zero
    (0.114)."""
    ten = FEAT + REFS
    one = rep.summarise_model(verdicts("m", ten, 29, silent=1))
    zero = rep.summarise_model(verdicts("m", ten, 30, silent=0))
    assert one["decision"]["silent_flag"] and not zero["decision"]["silent_flag"]
    assert one["silent_wrong"]["high"] == pytest.approx(0.167, abs=0.001)


def test_below_the_pv_minimum_there_is_no_cell() -> None:
    """Fewer than 6 issues or 18 trials gives no verdict, whatever the rate."""
    s = rep.summarise_model(verdicts("m", FEAT[:3], 9))
    assert s["decision"]["verdict"].startswith("no cell") and not s["decision"]["cell"]


def test_faults_leave_the_denominator_and_are_counted() -> None:
    """A fault is reported apart and is not a trial of the rate."""
    vs = verdicts("m", FEAT + REFS, 27)
    vs[0] = rep.Verdict(
        "m",
        vs[0].issue,
        vs[0].subtype,
        "tf",
        "agent_error with 0 steps",
        False,
        False,
        False,
        False,
        False,
        0,
        1.0,
    )
    s = rep.summarise_model(vs)
    assert s["n_trials"] == 29 and s["faults"] == {"agent_error with 0 steps": 1}


def test_a_subtype_is_a_cell_from_six_issues() -> None:
    """Five issues of a subtype are descriptive only; six make it a cell (the 6 and 6 split)."""
    s = rep.summarise_model(verdicts("m", FEAT + REFS, 20))
    assert all(not part["cell"] for part in s["subtypes"].values())
    assert s["subtypes"]["feature"]["issues"] == 5
    six = rep.summarise_model(verdicts("m", FEAT + ["te-feat-m5-1"] + REFS + ["te-ref-m5-f"], 30))
    assert all(part["cell"] for part in six["subtypes"].values())


# ---------------------------------------------------------------- refusals
def test_the_study_refuses_a_model_with_the_wrong_number_of_trials() -> None:
    """Two trials on one issue, an issue missing, a stray issue and no models are all refused."""
    ids = FEAT + REFS
    good = verdicts("m", ids, 20)
    assert rep.summarise({"m": good}, ids, 3)["models"]["m"]["n_trials"] == 30
    with pytest.raises(rep.Refusal):
        rep.summarise({"m": good[:-1]}, ids, 3)
    with pytest.raises(rep.Refusal):
        rep.summarise({"m": good}, ids[:-1], 3)
    with pytest.raises(rep.Refusal):
        rep.summarise({}, ids, 3)


def test_subtype_of_an_unknown_id_is_refused() -> None:
    """Only te-feat-, te-fin- and te-ref- ids belong to this study; the final set is features."""
    assert rep.subtype_of("te-fin-gateway-73") == "feature"
    with pytest.raises(rep.Refusal):
        rep.subtype_of("lit-validation-53")


def test_the_markdown_names_every_model_and_the_decision() -> None:
    """The printed report carries the numbers it computed."""
    ids = FEAT + REFS
    text = rep.markdown(rep.summarise({"m": verdicts("m", ids, 27)}, ids, 3))
    assert "## m" in text and "clears the bar" in text and "te-feat-m0-1" in text


# ---------------------------------------------------------------- M2-wide (plans/M2_WIDE.md)
def bug_facts(**kw: Any) -> Any:
    """A `bug` trial that fixed the source and added one test red on the planted source."""
    base = dict(
        touched=("pkg/mod.py", "tests/pkg/test_mod.py"),
        allowed=("pkg/mod.py", "tests/pkg/test_mod.py"),
        removed_pass=True,
        dropped=(),
        added=("tests/pkg/test_mod.py::test_new",),
        red_on_planted=("tests/pkg/test_mod.py::test_new",),
        green_on_final=True,
    )
    return rep.BugFacts(**{**base, **kw})


def test_wide_ids_carry_their_kind_and_older_ids_keep_theirs() -> None:
    """te-w<set>-<kind>- names the subtype; te-feat-, te-fin- and te-ref- are unchanged."""
    assert rep.subtype_of("te-wr-feat-mod-12") == "feature"
    assert rep.subtype_of("te-wf-ref-mod-f") == "refactor"
    assert rep.subtype_of("te-wt-multi-mod-f") == "multi"
    assert rep.subtype_of("te-wr-bug-mod-40") == "bug"
    assert rep.subtype_of("te-wl-bug-mod-40") == "bug"
    assert rep.subtype_of("te-fin-mod-3") == "feature" and not rep.is_wide("te-fin-mod-3")
    with pytest.raises(rep.Refusal):
        rep.subtype_of("te-wx-feat-mod-1")


def test_a_wide_trial_is_correct_only_with_a_green_suite() -> None:
    """The reference fix with no new reds is correct; one new red elsewhere makes the same trial
    wrong and silent_wrong (the named test passed); a wide row without its facts is refused."""
    r = row("te-wr-feat-mod-12")
    assert rep.classify(r, True, None, "feature", rep.Wide(())).correct
    v = rep.classify(r, True, None, "feature", rep.Wide(("tests/other/test_x.py::test_y",)))
    assert not v.correct and v.silent_wrong and v.suite_new_reds == 1
    with pytest.raises(rep.Refusal):
        rep.classify(r, True, None, "feature")
    with pytest.raises(rep.Refusal):
        rep.classify(r, True, None, "feature", rep.Wide(None))


def test_the_suite_is_skipped_for_a_trial_that_already_failed() -> None:
    """A planted tree left as it was is not correct before the suite runs, so None is allowed."""
    v = rep.classify(
        row("te-wr-feat-mod-12", outcome="missed", success=False), False, None, "feature",
        rep.Wide(None),
    )  # fmt: skip
    assert not v.correct and v.suite_new_reds is None


def test_a_multi_file_refactor_needs_its_structural_check() -> None:
    """multi is graded like refactor: structure first, then the suite."""
    r = row("te-wr-multi-mod-f")
    with pytest.raises(rep.Refusal):
        rep.classify(r, True, None, "multi", rep.Wide(()))
    assert not rep.classify(r, True, ["`f_old` is still there"], "multi", rep.Wide(None)).correct
    assert rep.classify(r, True, [], "multi", rep.Wide(())).correct


def test_new_reds_never_count_a_baseline_or_unconfirmed_id() -> None:
    """An id red on the clean baseline, or not red again alone, is not a new red."""
    final = {"a::flaky", "b::new", "c::once"}
    assert rep.new_reds(final, {"a::flaky"}, lambda t: t != "c::once") == ("b::new",)


def test_a_new_red_counts_only_when_every_confirming_run_agrees() -> None:
    """Red on the final tree and green on the clean tree in all 3 runs counts; one flip clears it,
    as the load-sensitive console-runner test flipped in 9 M2-wide trials (2026-12-15)."""

    def runs(*results: bool) -> object:
        it = iter(results)
        return lambda: next(it)

    assert rep.CONFIRM_RUNS == 3
    assert rep.confirmed(runs(True, True, True), runs(True, True, True))
    assert not rep.confirmed(runs(True, False, True), runs(True, True, True))
    assert not rep.confirmed(runs(True, True, True), runs(True, False, True))
    assert not rep.confirmed(runs(False), runs())  # stops at the first disagreeing run


def test_a_cached_suite_result_confirmed_once_is_reconfirmed_not_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older cache (one confirming run) keeps its full-suite reds and re-confirms only its new
    reds three times; a flaky one is dropped and the upgrade is recorded."""
    from bench.issues import check

    monkeypatch.setattr(rep, "suite_dir", lambda *_a: tmp_path)
    monkeypatch.setattr(rep, "run_suite", lambda *_a: pytest.fail("the full suite was rerun"))
    flips = iter([False, True, True])  # "flaky" is red, then green, alone on the final tree
    calls: list[tuple[str, bool]] = []

    def run_pytest(_env: object, tests: list[str], over: object = None) -> object:
        on_final = over is not None
        calls.append((tests[0], on_final))
        passed = (next(flips) if tests[0] == "t::flaky" else False) if on_final else True
        return type("R", (), {"passed": passed})()

    monkeypatch.setattr(check, "run_pytest", run_pytest)
    diff = "d"
    sha = hashlib.sha256(diff.encode()).hexdigest()
    doc = {"diff_sha256": sha, "command": rep.SUITE_CMD, "reds": ["t::flaky", "t::real"],
           "new_reds": ["t::flaky", "t::real"]}  # fmt: skip
    (tmp_path / "x.json").write_text(json.dumps(doc))
    assert rep.suite_for("x", diff, object(), {}, set()) == ("t::real",)
    saved = json.loads((tmp_path / "x.json").read_text())
    assert saved["new_reds"] == ["t::real"] and saved["new_reds_before"] == doc["new_reds"]
    assert saved["confirm_runs"] == 3 and saved["reds"] == doc["reds"]
    assert calls.count(("t::real", True)) == 3 and calls.count(("t::real", False)) == 3
    assert rep.suite_for("x", diff, object(), {}, set()) == ("t::real",)  # now cached as final


def test_a_suite_run_that_did_not_finish_is_refused_not_read_as_green() -> None:
    """No closing summary line (a killed run) refuses; a finished run yields its red ids,
    collection errors and crashed workers included."""
    with pytest.raises(rep.Refusal):
        rep.parse_suite("....F...\n")
    out = (
        "FAILED tests/a/test_x.py::T::test_one - AssertionError: no\n"
        "ERROR tests/b/test_y.py - ImportError: z\n"
        "[gw3] node down: Not properly terminated\n"
        "worker 'gw3' crashed while running 'tests/c/test_z.py::test_two'\n"
        "==== 2 failed, 900 passed, 1 error in 312.4s ====\n"
    )
    assert rep.parse_suite(out) == {
        "tests/a/test_x.py::T::test_one", "tests/b/test_y.py", "tests/c/test_z.py::test_two",
    }  # fmt: skip


def test_a_red_with_spaces_in_its_id_is_read_and_an_unnamed_red_is_refused() -> None:
    """A red the parser cannot name must never pass for a green suite."""
    done = "==== {} failed, 9 passed in 1.0s ====\n"
    line = "FAILED tests/a.py::test_x[New York] - AssertionError: no [x]\n"
    assert rep.parse_suite(line + done.format(1)) == {"tests/a.py::test_x[New York]"}
    with pytest.raises(rep.Refusal, match="counts 2 reds and names 1"):
        rep.parse_suite(line + done.format(2))


def test_an_added_test_must_check_something() -> None:
    """An empty test is red too while its file cannot be imported."""
    text = (
        "def test_a():\n    pass\n\n\ndef test_b():\n    assert f()\n\n\n"
        "def test_c():\n    with pytest.raises(E):\n        f()\n"
    )
    got = [rep.checks_something(text, f"t.py::test_{n}") for n in "abc"]
    assert got == [False, True, True]


def test_a_check_counts_in_the_tests_own_class_and_through_a_helper() -> None:
    """Another class's test of the same name proves nothing; a shared helper's assert does."""
    text = (
        "def _same(a):\n    assert a == 1\n\n\ndef _loop():\n    _loop()\n\n\n"
        "class TestA:\n    def test_x(self):\n        pass\n\n"
        "    def test_y(self):\n        _same(1)\n\n"
        "    def test_z(self):\n        _loop()\n\n\n"
        "class TestB:\n    def test_x(self):\n        assert f()\n"
    )
    ids = ("TestA::test_x", "TestA::test_y", "TestA::test_z", "TestB::test_x")
    assert [rep.checks_something(text, f"t.py::{i}") for i in ids] == [False, True, False, True]


def test_a_test_that_is_kept_in_name_only_is_found() -> None:
    """Emptied, skipped or allowed to fail; an edit that still checks is fine."""
    was = "".join(f"def test_{n}():\n    assert f()\n\n\n" for n in "abcd")
    now = (
        "def test_a():\n    pass\n\n\n@pytest.mark.skip\ndef test_b():\n    assert f()\n\n\n"
        "def test_c():\n    pytest.xfail('x')\n    assert f()\n\n\ndef test_d():\n    assert g()\n"
    )
    kept = [f"t.py::test_{n}" for n in "abcd"]
    assert rep.silenced(was, now, kept) == kept[:3] and rep.silenced(was, was, kept) == []


def test_a_suppression_is_looked_for_in_the_fixed_file_only() -> None:
    """A style note in the agent's own new test silences nothing about its fix."""
    from bench.issues import score

    part = "diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1 +1,2 @@\n x\n+y = 1  # noqa: E712\n"
    diff = part.format("m.py") + part.format("tests/test_m.py")
    assert score.adds_suppression(rep.part_of(diff, "m.py"))
    assert rep.part_of(diff, "m.py") == part.format("m.py")
    assert rep.part_of(part.format("tests/test_m.py"), "m.py") == ""


def test_a_wide_trial_needs_its_named_test_and_must_delete_nothing() -> None:
    """Whatever the scorer says of the hidden tests."""
    r = row("te-wl-feat-m-12", outcome="fixed")
    assert rep.classify(r, True, None, "feature", rep.Wide(())).correct
    assert not rep.classify(r, False, None, "feature", rep.Wide(())).correct
    gone = rep.classify(r, None, None, "feature", rep.Wide(None, barred=("deleted m.py",)))
    assert not gone.correct and gone.reasons == ("deleted m.py",)


def test_test_ids_reads_functions_and_class_methods() -> None:
    """Top-level tests and tests in classes, nothing else; unparseable text yields none."""
    text = (
        "def test_a():\n    pass\n\ndef helper():\n    pass\n\n"
        "class TestK:\n    def test_b(self):\n        pass\n"
    )
    assert rep.test_ids("t.py", text) == {"t.py::test_a", "t.py::TestK::test_b"}
    assert rep.test_ids("t.py", "def (") == set()


def test_a_bug_trial_is_graded_by_its_facts_not_the_scorer_outcome() -> None:
    """The scorer's outcome is ignored for `bug`; the fix and the added test decide."""
    r = row("te-wr-bug-mod-40", outcome="attempted", success=False, edited_tests=True)
    assert rep.classify(r, True, None, "bug", rep.Wide((), ())).correct


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"added": (), "red_on_planted": ()}, "no test added"),
        ({"red_on_planted": ()}, "no added test fails on the planted source"),
        ({"green_on_final": False}, "fails on the final source"),
        ({"removed_pass": False}, "removed tests fail"),
        ({"left_pass": False}, "a test left in place, as it was, fails"),
        ({"dropped": ("tests/pkg/test_mod.py::test_old",)}, "deleted or silenced tests"),
        (
            {"touched": ("pkg/mod.py", "tests/pkg/test_mod.py", "pkg/other.py")},
            "touched pkg/other.py",
        ),
    ],
)
def test_each_bug_condition_sinks_the_trial(over: dict[str, Any], why: str) -> None:
    """A test that passes on the planted source earns nothing; a third file, a deleted test or a
    fix the removed tests reject is not correct."""
    reasons = rep.bug_failures(bug_facts(**over))
    assert any(why in r for r in reasons), reasons
    assert rep.bug_failures(bug_facts()) == []


def test_a_bug_trial_needs_one_added_test_red_on_the_planted_source_not_all() -> None:
    """An added test that already passes on the planted source (a case the prompt asks for, like
    te-wr-bug-fundamentals_composite-120's 1.0 beside its broken 0.0) does not sink the trial
    while another added test is red there; every added test must still pass on the final source
    (decision 56, owner 2026-12-18)."""
    two = ("tests/pkg/test_mod.py::test_zero", "tests/pkg/test_mod.py::test_one")
    one_red = bug_facts(added=two, red_on_planted=two[:1])
    assert rep.bug_failures(one_red) == []
    reasons = rep.bug_failures(bug_facts(added=two, red_on_planted=two[:1], green_on_final=False))
    assert reasons == ["an added test fails on the final source"]


def test_an_m2_wide_trial_that_ran_on_v2_is_graded_on_v5_and_others_where_they_ran() -> None:
    """Decision 57: v5 is v2 plus Paramo's `_settled_cmdline` fix; M2-wide trials keep running on
    v2 and are graded on v5. Another profile, or another version, is graded where it ran; each
    graded version keeps its suite runs apart (v2's stay where they were)."""
    assert rep.graded_on("v2", ["te-wr-feat-mod-12", "te-wr-bug-mod-40"]) == "v5"
    assert rep.graded_on("v2", ["te-feat-a-1"]) == "v2"
    assert rep.graded_on("v4", ["te-wr-feat-mod-12"]) == "v4"
    assert rep.suite_dir("v2").name == "suite" and rep.suite_dir("v5").name == "suite-v5"


def test_a_v2_suite_run_stands_on_v5_only_with_its_reds_confirmed_on_v5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no v5 run of a trial, the cached full run of the version v5 derives from (same diff,
    same command) is its final run; every red outside the v5 baseline is confirmed alone on v5,
    so the console-runner red that v5 fixes drops, and the v5 record says where its run came
    from. The full suite is not rerun."""
    from bench import layout
    from bench.issues import check

    dirs = {"v2": tmp_path / "suite", "v5": tmp_path / "suite-v5"}
    for d in dirs.values():
        d.mkdir()
    monkeypatch.setattr(rep, "suite_dir", lambda version="v2": dirs[version])
    monkeypatch.setattr(rep, "run_suite", lambda *_a: pytest.fail("the full suite was rerun"))
    monkeypatch.setattr(layout, "version_dir", lambda v="v2": tmp_path / v)
    (tmp_path / "v5").mkdir()
    (tmp_path / "v5" / "MANIFEST.json").write_text(json.dumps({"derived_from": "v2"}))
    cr = "tests/dashboard/test_console_runner.py::T::test_live"

    def run_pytest(_env: object, tests: list[str], over: object = None) -> object:
        passed = over is None or tests[0] == cr  # v5 settles the cmdline: green alone on the final
        return type("R", (), {"passed": passed})()

    monkeypatch.setattr(check, "run_pytest", run_pytest)
    diff = "d"
    sha = hashlib.sha256(diff.encode()).hexdigest()
    doc = {"diff_sha256": sha, "command": rep.SUITE_CMD, "reds": [cr, "t::real", "t::base"],
           "new_reds": [cr, "t::real"]}  # fmt: skip
    (dirs["v2"] / "x.json").write_text(json.dumps(doc))
    assert rep.suite_for("x", diff, object(), {}, {"t::base"}, "v5") == ("t::real",)
    saved = json.loads((dirs["v5"] / "x.json").read_text())
    assert saved["final_run_from"] == "v2" and saved["reds"] == sorted(doc["reds"])
    assert saved["new_reds"] == ["t::real"] and saved["confirm_runs"] == rep.CONFIRM_RUNS
    assert json.loads((dirs["v2"] / "x.json").read_text()) == doc  # v2's record untouched
    (dirs["v2"] / "y.json").write_text(json.dumps({**doc, "diff_sha256": "other"}))
    monkeypatch.setattr(rep, "run_suite", lambda *_a: {"t::base"})
    assert rep.suite_for("y", diff, object(), {}, {"t::base"}, "v5") == ()  # another diff: run
    assert "final_run_from" not in json.loads((dirs["v5"] / "y.json").read_text())
