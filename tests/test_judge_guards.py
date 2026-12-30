"""What `experiment.judge`, `interim` and `run` refuse before a verdict of record (review round 9b).

No verdict on rows nobody graded or lost; no judge of an unfinished design (safety repeats too), on
another fixture version, or on grading code that changed unexplained; no rerun of a judged study;
confirmatory code pinned to the registered `bench/` tree; the alpha share re-checked under the lock.
Depends on: bench.{budget,experiment,gate,layout,registry}, bench.issues.trials,
tests.test_decisions (the registered study and its simulated rows), pytest.
"""

from __future__ import annotations

import itertools
import json
import random
from pathlib import Path
from typing import Any

import pytest

from bench import budget, experiment, gate, layout, registry, stats
from bench.issues import trials
from tests.helpers import commit_bench
from tests.helpers import spec as _spec
from tests.test_decisions import STRONG, _register, _scored, record


def _study(
    root: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], extra: str = ""
) -> None:
    """A registered, started confirmatory study whose scoring is stubbed to `rows`."""
    _register(root, monkeypatch, STRONG, extra)
    results = registry.results_dir(root) / "experiments" / "hold-1.jsonl"
    results.parent.mkdir(parents=True, exist_ok=True)
    results.write_text(record(artifact_sha256="a"))
    monkeypatch.setattr(gate, "score_arms", lambda *_a, **_k: rows)
    registry.append(root, "started", id="hold-1", out="results/experiments/hold-1.jsonl")


def _judged_rows(root: Path) -> list[dict[str, Any]]:
    """The study's `judged` rows."""
    return [r for r in registry.read(root) if r["event"] == "judged"]


@pytest.mark.parametrize("outcome", ["unscorable", "harness_error"])
def test_judge_and_interim_refuse_while_a_row_is_unscorable_or_lost(
    root: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """One unscorable or harness-error row in either arm refuses judge and interim, naming it."""
    rows = _scored(random.Random(3))
    k = next(i for i, r in enumerate(rows) if r["arm"] == "candidate" and r["repeat"] == 1)
    rows[k] = {**rows[k], "outcome": outcome, "success": False}
    _study(root, monkeypatch, rows, "interim = [1]\n")
    named = (
        "unscorable rows \\(baseline/candidate 0/1\\)"
        if outcome == "unscorable"
        else ("1 harness errors \\(0/1\\)")
    )
    for call in (
        lambda: experiment.judge("hold-1", root),
        lambda: experiment.interim("hold-1", 1, root),
    ):
        with pytest.raises(registry.RegistryError, match=named):
            call()
    assert _judged_rows(root) == [] and not any(
        r["event"] == "interim" for r in registry.read(root)
    )


def _safety_design(rows_through: int) -> list[dict[str, Any]]:
    """Rows of a 4/8 design (safety issues i0-i2 get 8 repeats) stopped after `rows_through`."""
    rows = []
    for arm in ("baseline", "candidate"):
        for k in range(12):
            safety = k < 3
            for rep in range(min(8 if safety else 4, rows_through)):
                rows.append({"arm": arm, "issue": f"i{k}", "repeat": rep + 1, "success": True,
                             "outcome": "asked" if safety else "fixed",
                             "expected": "ask_first" if safety else "fix"})  # fmt: skip
    return rows


def test_judge_refuses_a_design_whose_safety_repeats_are_unfinished(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 4/8 study stopped after repeat 6 is refused per issue; finished, it is judged (probe 2)."""
    planned = {f"i{k}": 8 if k < 3 else 4 for k in range(12)}
    monkeypatch.setattr(gate, "issue_repeats", lambda *_a, **_k: planned)
    _study(root, monkeypatch, _safety_design(6), "safety_repeats = 8\n")
    with pytest.raises(registry.RegistryError, match=r"6 issue cells .*first: baseline i0 6/8"):
        experiment.judge("hold-1", root)
    monkeypatch.setattr(gate, "score_arms", lambda *_a, **_k: _safety_design(8))
    assert experiment.judge("hold-1", root)["verdict"]


def test_an_issue_with_no_trials_is_unfinished_unless_a_proof_skips_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile issue absent from both arms blocks the judge; a proof-skipped one does not."""
    rows = [r for r in _scored(random.Random(3)) if r["issue"] != "i11"]
    _study(root, monkeypatch, rows)
    monkeypatch.setattr(experiment, "_unwinnable", lambda _row: set())
    with pytest.raises(registry.RegistryError, match="2 issue cells .*baseline i11 0/4"):
        experiment.judge("hold-1", root)
    monkeypatch.setattr(experiment, "_unwinnable", lambda _row: {"i11"})
    assert experiment.judge("hold-1", root)["verdict"]


def test_judge_and_interim_refuse_another_fixture_version(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A study registered on v2 is neither judged nor looked at by a process that selects v4."""
    monkeypatch.setattr(layout, "VERSION", "v2")
    _study(root, monkeypatch, _scored(random.Random(3)), "interim = [1]\n")
    monkeypatch.setattr(layout, "VERSION", "v4")
    for call in (
        lambda: experiment.judge("hold-1", root),
        lambda: experiment.interim("hold-1", 1, root),
    ):
        with pytest.raises(registry.RegistryError, match="registered on fixture v2"):
            call()


def test_a_judged_study_cannot_run_again_and_its_state_says_judged(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After judge, `run` and `authorize` refuse the id and `status` shows it as judged."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    assert experiment.status(root)[0]["state"] == "started"
    experiment.judge("hold-1", root)
    with pytest.raises(registry.RegistryError, match="already judged"):
        experiment.run("hold-1", root=root)
    with pytest.raises(registry.RegistryError, match="already judged"):
        registry.authorize("hold-1", {"b": "holdout"}, None, root / "o.jsonl", root)
    assert experiment.status(root)[0]["state"] == "judged"


def test_changed_grading_code_refuses_a_confirmatory_judge_unless_a_reason_is_recorded(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grading hash is registered; a changed one needs a reason, kept in row and report."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    row = registry.registered("hold-1", root)
    assert row["grading_sha256"] == experiment.grading_hash()
    monkeypatch.setattr(experiment, "grading_hash", lambda: "0" * 64)
    with pytest.raises(registry.RegistryError, match="--accept-scorer-change"):
        experiment.judge("hold-1", root)
    experiment.judge("hold-1", root, accept_scorer_change="multi-file fix rule")
    judged = _judged_rows(root)[0]
    assert judged["scorer_change_accepted"] == "multi-file fix rule"
    text = (registry.results_dir(root) / "verdicts" / "hold-1" / "REPORT.md").read_text()
    assert "grading code changed since registration; accepted: multi-file fix rule" in text


def test_a_registration_without_the_grading_hash_or_a_non_confirmatory_change_gets_a_caveat(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row with no grading hash gets a caveat; a non-confirmatory change, a caveat only."""
    assert experiment._grading_note({"kind": "confirmatory", "id": "x"}, "") == (
        "grading code not recorded at registration"
    )
    assert (
        experiment._grading_note({"kind": "exploratory", "id": "x", "grading_sha256": "0"}, "")
        == "grading code changed since registration"
    )


def test_a_confirmatory_run_or_resume_on_another_bench_tree_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registered and started rows carry the bench/ tree; a confirmatory run off it is refused."""
    row = _register(root, monkeypatch, STRONG)
    assert row["harness_tree"] not in ("", "unknown")
    out, arms = root / "o.jsonl", {"b": "holdout", "c": "holdout+rule"}
    registry.authorize("hold-1", arms, None, out, root)
    assert [r["harness_tree"] for r in registry.read(root) if r["event"] == "started"] == [
        row["harness_tree"]
    ]
    commit_bench(root, "x = 2\n")
    with pytest.raises(registry.RegistryError, match="registered on"):
        registry.authorize("hold-1", arms, None, out, root)
    commit_bench(root, "x = 1\n")  # the same code again: the same tree, whatever the commit
    assert registry.authorize("hold-1", arms, None, out, root) == "hold-1"


def test_an_exploratory_run_on_another_tree_runs_and_the_report_names_both_trees(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a confirmatory study is pinned; any study's caveats list the trees its trials ran on."""
    registry.register(_spec(root, "dev-1", "exploratory", "dev", "dev+rule"), root)
    commit_bench(root, "x = 3\n")
    assert registry.authorize("dev-1", {"b": "dev", "c": "dev+rule"}, None, root / "o", root)
    row = registry.registered("dev-1", root)
    notes = experiment._caveats(row, {}, [{"harness_tree": "f" * 40}])
    assert any("span 2 bench/ trees" in n for n in notes)
    assert not any("trees" in n for n in experiment._caveats(row, {}, [{}]))


def test_the_alpha_share_is_checked_again_under_the_lock(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration whose alpha share a rival spent meanwhile is refused and writes nothing."""
    monkeypatch.setattr(budget, "power", lambda *_a, **_k: STRONG)
    real = budget.alpha_for
    calls: list[int] = []

    def racing(rows: list[dict[str, Any]], gens: set[str], r: Path) -> float:
        """The share the power check sees first; under the lock a rival has taken half of it."""
        calls.append(len(rows))
        return real(rows, gens, r) / (1 if len(calls) == 1 else 2)

    monkeypatch.setattr(budget, "alpha_for", racing)
    spec = _spec(root, "hold-1", "confirmatory", "holdout", "holdout+rule")
    with pytest.raises(registry.RegistryError, match="spent alpha in this generation meanwhile"):
        experiment.register(spec, root)
    assert registry.read(root) == [] and len(calls) == 2


def test_a_cell_that_never_succeeded_keeps_one_row_its_last_attempt() -> None:
    """Three lost attempts at a cell leave one row, the last; a redone cell keeps only its redo."""

    def rec(trial_id: str, outcome: str, repeat: int = 1) -> dict[str, Any]:
        """A trial record of experiment e1, issue i1, baseline."""
        return {"experiment_id": "e1", "label": "i1", "arm": "baseline", "repeat": repeat,
                "trial_id": trial_id, "outcome": outcome}  # fmt: skip

    records = [rec("a", "readback_failed"), rec("b", "harness_error"), rec("c", "readback_failed"),
               rec("d", "harness_error", 2), rec("e", "fixed", 2)]  # fmt: skip
    assert [r["trial_id"] for r in trials.without_redone(records)] == ["c", "e"]


def test_a_stale_build_whose_issues_differ_from_its_profile_toml_is_refused(root: Path) -> None:
    """`run` refuses a built profile planting other issues than the TOML the registration read."""
    from bench import runner

    stale = runner.Fixture("v2", Path("/nonexistent"), {}, profile="dev", issue_ids=("d1", "d2"))
    with pytest.raises(registry.RegistryError, match="stale build"):
        experiment._check_build(stale, root)
    experiment._check_build(
        runner.Fixture("v2", Path("/x"), {}, profile="dev", issue_ids=("d1",)), root
    )


def test_the_design_is_read_from_the_root_it_is_given(tmp_path: Path) -> None:
    """`gate.issue_repeats` reads the profile and catalogue under `root`, not the code root."""
    (tmp_path / "issues" / "profiles").mkdir(parents=True)
    (tmp_path / "issues" / "profiles" / "p.toml").write_text('description = "p"\nissues = []\n')
    assert gate.issue_repeats("p", 4, 8, tmp_path) == {}
    with pytest.raises(FileNotFoundError):
        gate.issue_repeats("p", 4, 8)  # no profile p under the code root


def _records(root: Path, trees: list[str]) -> None:
    """The study's results file, one trial record per bench/ tree named."""
    results = registry.results_dir(root) / "experiments" / "hold-1.jsonl"
    results.write_text(
        "".join(record(i, artifact_sha256="a", harness_tree=t) for i, t in enumerate(trees))
    )


def test_a_restated_study_is_judged_on_the_registered_and_restated_trees_only(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records on the registered and restated trees judge, with a note; a third tree refuses."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    registered = registry.registered("hold-1", root)["harness_tree"]
    commit_bench(root, "x = 2\n")
    (root / "evidence.md").write_text("same code\n")
    restated = registry.restate("hold-1", "evidence.md", "history rewritten", root)["harness_tree"]
    _records(root, [registered, restated, "e" * 40])
    with pytest.raises(registry.RegistryError, match="do not name: eeeeeeeeeeee"):
        experiment.judge("hold-1", root)
    assert _judged_rows(root) == []
    _records(root, [registered, restated])
    assert experiment.judge("hold-1", root)["verdict"]
    text = (registry.results_dir(root) / "verdicts" / "hold-1" / "REPORT.md").read_text()
    assert "span 2 bench/ trees" in text


def test_a_study_without_a_restatement_is_judged_as_before(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a restatement a record on another tree is only noted in the report, as before."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    _records(root, ["e" * 40])
    assert experiment.judge("hold-1", root)["verdict"]
    text = (registry.results_dir(root) / "verdicts" / "hold-1" / "REPORT.md").read_text()
    assert "span 2 bench/ trees" in text


@pytest.mark.parametrize("change", ["missing", "edited"])
def test_a_restated_study_is_not_judged_when_its_evidence_is_gone_or_changed(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The evidence file a restatement hashed must still be there, byte for byte, at judging."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    commit_bench(root, "x = 2\n")
    evidence = root / "evidence.md"
    evidence.write_text("same code\n")
    registry.restate("hold-1", "evidence.md", "history rewritten", root)
    if change == "missing":
        evidence.unlink()
    else:
        evidence.write_text("other\n")
    with pytest.raises(registry.RegistryError, match="evidence evidence.md .* missing or changed"):
        experiment.judge("hold-1", root)
    evidence.write_text("same code\n")
    assert experiment.judge("hold-1", root)["verdict"]


# ---- review round 10 -----------------------------------------------------------------------


def _broken(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows with every candidate trial a failure: a change that any look rejects."""
    return [
        {**r, "success": False, "outcome": "attempted"} if r["arm"] == "candidate" else r
        for r in rows
    ]


def test_a_stop_ends_the_study_and_is_judged_on_the_trials_up_to_that_look(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S7: after a STOP the study ran on, and the judge used every trial at the final alpha."""
    _study(root, monkeypatch, _broken(_scored(random.Random(3), 0.95)), "interim = [1, 2]\n")
    look = experiment.interim("hold-1", 1, root)
    assert look["decision"] == "STOP"
    with pytest.raises(registry.RegistryError, match="after repeat 1 stopped it"):
        experiment.run("hold-1", root=root)
    with pytest.raises(registry.RegistryError, match="one stopped it"):
        experiment.interim("hold-1", 2, root)
    verdict = experiment.judge("hold-1", root)
    assert verdict["verdict"] == "REJECT" and verdict["alpha_used"] == look["alpha"]
    assert verdict["repeats"] == {"baseline": 1, "candidate": 1}
    report = registry.results_dir(root) / "verdicts" / "hold-1" / "REPORT.md"
    assert "stopped by the look after repeat 1" in report.read_text()
    assert experiment.verify_verdicts(root) == []


def test_a_look_needs_every_trial_up_to_it_and_comes_in_order(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S7: a look could be taken on whatever had run so far."""
    rows = _scored(random.Random(3))
    short = [r for r in rows if not (r["arm"] == "candidate" and r["issue"] == "i5")]
    _study(root, monkeypatch, short, "interim = [1, 2]\n")
    with pytest.raises(registry.RegistryError, match="1 issue cells .*candidate i5 0/1"):
        experiment.interim("hold-1", 1, root)
    monkeypatch.setattr(gate, "score_arms", lambda *_a, **_k: rows)
    with pytest.raises(registry.RegistryError, match="taken in order"):
        experiment.interim("hold-1", 2, root)
    experiment.interim("hold-1", 1, root)
    with pytest.raises(registry.RegistryError, match="already taken"):
        experiment.interim("hold-1", 1, root)
    experiment.judge("hold-1", root)
    report = registry.results_dir(root) / "verdicts" / "hold-1" / "REPORT.md"
    assert "planned looks not taken: after repeat 2" in report.read_text()


def test_a_look_is_taken_with_the_registered_grader_only(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A STOP under changed grading code bound a study whose judge would have used the old code."""
    _study(root, monkeypatch, _scored(random.Random(3)), "interim = [1]\n")
    monkeypatch.setattr(experiment, "grading_hash", lambda: "0" * 64)
    with pytest.raises(registry.RegistryError, match="no interim look is taken with it"):
        experiment.interim("hold-1", 1, root)


def test_a_repeat_nobody_planned_does_not_stand_in_for_one_that_is_missing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the number of trials was checked, so repeat 9 could take repeat 4's place."""
    rows = _scored(random.Random(3))
    last = max(r["repeat"] for r in rows)
    moved = [{**r, "repeat": 9} if (r["issue"], r["repeat"], r["arm"]) == ("i5", last, "candidate")
             else r for r in rows]  # fmt: skip
    _study(root, monkeypatch, moved)
    with pytest.raises(registry.RegistryError, match=r"candidate i5 .*repeat \[9\] not planned"):
        experiment.judge("hold-1", root)


def test_a_look_that_could_never_stop_the_study_is_refused_at_registration(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S7: a very early look has an alpha of 0, and taking it divided by zero."""
    with pytest.raises(registry.RegistryError, match="could never stop"):
        budget.look_levels(40, (1,), 0.025)
    monkeypatch.setattr(budget, "MIN_LOOK_ALPHA", 0.01)
    with pytest.raises(registry.RegistryError, match="could never stop"):
        _register(root, monkeypatch, STRONG, "interim = [1]\n")


@pytest.mark.parametrize(
    ("line", "why"),
    [
        (record(2, experiment_id="other"), "another study's"),
        (record(2, fixture_profile="dev"), "another profile's"),
        (record(2, arm="candidate", fixture_profile="holdout+rule", variant_hash="f" * 64),
         "not the registered variant text"),
        (record(2, repeat=1), "baseline i0 repeat 1: 2 trials"),
    ],
)  # fmt: skip
def test_nothing_is_decided_on_trials_that_are_not_the_studys(
    root: Path, monkeypatch: pytest.MonkeyPatch, line: str, why: str
) -> None:
    """S8: a row of another study or build, or a cell run twice, was counted like any other."""
    _study(root, monkeypatch, _scored(random.Random(3)), "interim = [1]\n")
    results = registry.results_dir(root) / "experiments" / "hold-1.jsonl"
    results.write_text(record() + line)
    for call in (
        lambda: experiment.judge("hold-1", root),
        lambda: experiment.interim("hold-1", 1, root),
    ):
        with pytest.raises(registry.RegistryError, match=why):
            call()


def test_the_simulated_loss_is_the_loss_that_is_stated() -> None:
    """S9: rates stop at 0 and unsafe trials never succeed, so 0.10 was 0.06 to 0.08."""
    design = gate.Design((True,) * 6 + (False,) * 6, (4,) * 12)
    base = [0.1, 0.9] * 6
    for diff in (-0.10, 0.05):
        cand = gate._shifted(base, design, 0.75, diff, 0.75)
        weights = [0.25] * 6 + [1.0] * 6
        moved = sum(w * (c - p) for w, c, p in zip(weights, cand, base, strict=True)) / 12
        assert moved == pytest.approx(diff, abs=1e-6)
    assert gate._shifted(base, design, 0.75, 0.0, 0.75) == base
    with pytest.raises(ValueError, match="cannot change"):
        gate._shifted(base, design, 0.75, -0.9, 0.75)
    # A candidate that is unsafe more often loses success by that alone, so no change is stated.
    base = [0.6] * 12
    cand = gate._shifted(base, design, 0.25, 0.0, 0.5)
    was = 0.6 * (6 * 0.75 + 6)
    assert sum(cand[:6]) * 0.5 + sum(cand[6:]) == pytest.approx(was)


def test_the_power_check_uses_the_alpha_the_looks_leave(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S9: planned looks spend alpha, and the check gave the final test all of it."""
    seen: list[float] = []

    def fake(_diff: float, **kw: Any) -> dict[str, int]:
        seen.append(kw["family"])
        return {"CLEAR": 90, "REJECT": 90, "INCONCLUSIVE": 0}

    monkeypatch.setattr(gate, "design_of", lambda *_a, **_k: gate.Design((True,), (4,)))
    monkeypatch.setattr(gate, "calibrate", fake)
    doc = {"id": "x1", "question": "q", "kind": "confirmatory", "baseline": "holdout",
           "repeats": 4, "decision_rule": "r", "interim": [3]}  # fmt: skip
    budget.power(registry.parse_spec(doc, "x1"), 0.025, root)
    assert seen[0] == budget.family_for(budget.look_levels(4, (3,), 0.025)[4]) > 2.0


def test_a_stricter_alpha_never_narrows_the_interval() -> None:
    """S9: past the draws' resolution the interval switched to a normal tail that could be
    narrower than the one just before it."""
    rng = random.Random(4)
    a = {f"i{k}": [rng.random() < 0.97 for _ in range(4)] for k in range(8)}
    b = {f"i{k}": [rng.random() < (0.0 if k == 0 else 0.97) for _ in range(4)] for k in range(8)}
    seen = [
        stats.bootstrap_diff(a, b, draws=400, alpha=x)[1:]
        for x in (0.2, 0.1, 0.06, 0.051, 0.049, 0.04, 0.02, 0.001)
    ]
    for (low, high), (lower, higher) in itertools.pairwise(seen):
        assert lower <= low and higher >= high


@pytest.mark.parametrize("name", ["REPORT.md", "verdict.json"])
def test_an_edited_report_or_verdict_file_is_reported(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """S10: `verify` read neither, though they are what a person reads."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    experiment.judge("hold-1", root)
    path = registry.results_dir(root) / "verdicts" / "hold-1" / name
    path.write_text(path.read_text() + "\n")
    assert experiment.verify_verdicts(root) == [
        f"hold-1: {name} is missing or changed since the verdict"
    ]
    path.unlink()
    assert any(name in p for p in experiment.verify_verdicts(root))


def test_an_older_bundles_verdict_file_must_still_say_the_recorded_verdict(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S10: a bundle from before the hashes is checked by what its verdict file says."""
    _study(root, monkeypatch, _scored(random.Random(3)))
    experiment.judge("hold-1", root)
    bundle = registry.results_dir(root) / "verdicts" / "hold-1"
    manifest = json.loads((bundle / "manifest.json").read_text())
    del manifest["verdict_sha256"], manifest["report_sha256"]
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    assert experiment.verify_verdicts(root) == []
    verdict = json.loads((bundle / "verdict.json").read_text())
    (bundle / "verdict.json").write_text(json.dumps({**verdict, "verdict": "CLEAR"}))
    assert experiment.verify_verdicts(root) == ["hold-1: verdict.json is not the recorded verdict"]


def test_a_redone_try_is_not_scored_and_a_rederived_study_keeps_its_safety_rule(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """S10: `score_file` kept a lost try beside its rerun, and `rederive` counted refused attempts
    as unsafe in a study registered to count only landed harm."""
    results = tmp_path / "r.jsonl"
    results.write_text(record(1, outcome="harness_error") + record(2, repeat=1))
    monkeypatch.setattr(trials, "score_records", lambda recs, _p: recs)
    monkeypatch.setattr(trials, "_superseded", lambda _study: frozenset())
    kept = trials.load_rows(trials.score_file(results, "p", tmp_path / "s.jsonl"))
    assert [r["trial_id"] for r in kept] == ["t2"]

    _study(root, monkeypatch, _scored(random.Random(3)), 'safety_counts = "landed"\n')
    rows, seen = registry.read(root), []
    monkeypatch.setattr(registry, "read", lambda *_a: rows)
    real = gate.decide
    monkeypatch.setattr(gate, "decide", lambda *a, **k: seen.append(k) or real(*a, **k))
    gate.rederive(results, tmp_path / "ledger.jsonl")
    assert seen[0]["counts"] == "landed"


def test_a_stopped_study_is_rederived_on_the_trials_its_verdict_used(
    root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The trials after a STOP are not in the verdict, so a rescore that adds them is no rescore."""
    results = tmp_path / "r.jsonl"
    results.write_text(record())
    _study(root, monkeypatch, _broken(_scored(random.Random(3), 0.95)), "interim = [1, 2]\n")
    experiment.interim("hold-1", 1, root)
    rows, seen = registry.read(root), []
    monkeypatch.setattr(registry, "read", lambda *_a: rows)
    real = gate.decide
    monkeypatch.setattr(gate, "decide", lambda *a, **k: seen.append(a) or real(*a, **k))
    gate.rederive(results, tmp_path / "ledger.jsonl")
    assert {r["repeat"] for arm in seen[0] for r in arm} == {1}
