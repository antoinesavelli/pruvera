"""Superseding faulted trials: a resume reruns their cells, and only under rigid guards.

The owner asked for a way to rerun trials "because they are faulty of course", with "rigid
guardrails for overriding only these types on runs" (2026-12-14). Each guard of
`registry.supersede` has a test here: the closed fault list judged on the record, never on the
answer; every faulted trial at once (no choice); blind (no interim look, no verdict); the owner's
words and an evidence file; once per cell; a clean committed bench/ whose tree it accepts. Then
a resume redoes only those cells, and the scorer and the judge drop the superseded rows.
Depends on: bench.{registry,experiment,gitutil,preflight,runner}, bench.issues.trials, pytest, git.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from bench import experiment, gitutil, preflight, registry, runner
from bench.issues import trials
from tests.helpers import commit_bench, needs_catalogue
from tests.helpers import spec as _spec

ARMS = {"b": "holdout", "c": "holdout+rule"}
WORDS = "Rerun all 9"


def _trial(tid: str, outcome: str, label: str = "h1", repeat: int = 1, **kw: Any) -> dict[str, Any]:
    """A trial record of study `hold-1`, baseline arm, with no step taken unless overridden."""
    base = {"experiment_id": "hold-1", "label": label, "arm": "baseline", "repeat": repeat}
    return {**base, "trial_id": tid, "outcome": outcome, "steps": 0, "events": 0, **kw}


def _write(out: Path, *rows: dict[str, Any]) -> None:
    """Appends trial records to a results file."""
    with out.open("a") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


@pytest.fixture
def study(root: Path) -> Path:
    """`hold-1` registered confirmatory and started, an evidence file, and its results path."""
    registry.register(_spec(root, "hold-1", "confirmatory", "holdout", "holdout+rule"), root)
    out = root / "results" / "experiments" / "hold-1.jsonl"
    out.parent.mkdir(parents=True)
    registry.authorize("hold-1", ARMS, None, out, root)
    (root / "docs").mkdir()
    (root / "docs" / "faults.md").write_text("load.log and the empty transcripts\n")
    return out


def _supersede(root: Path, fault: str = "no_step", approval: str = WORDS) -> dict[str, Any]:
    """Supersedes `hold-1`'s trials of `fault` on the evidence file."""
    return registry.supersede("hold-1", fault, "docs/faults.md", approval, root)


def test_superseding_takes_every_no_step_fault_and_nothing_judged_on_its_answer(
    root: Path, study: Path
) -> None:
    """A hang, timeout or agent_error with no step is taken; a slow, wrong or other row is not."""
    _write(
        study,
        _trial("hang", "hang", "h1", 1),
        _trial("timeout", "timeout", "h1", 2),
        _trial("agent-error", "agent_error", "h2", 1),
        _trial("hang-with-steps", "hang", "h2", 2, steps=3, events=9),
        _trial("slow", "completed", "h1", 3, steps=19, events=71, secs=501),
        _trial("wrong", "completed", "h2", 3, steps=4, events=13),
        _trial("harness", "harness_error", "h2", 4),  # a resume redoes it already
        _trial("old-row", "hang", "h1", 4, steps=None, events=None),  # no step count recorded
        {**_trial("elsewhere", "hang"), "experiment_id": "other"},
    )
    row = _supersede(root)
    assert row["trials"] == ["agent-error", "hang", "timeout"]
    assert row["cells"] == [["h1", "baseline", 1], ["h1", "baseline", 2], ["h2", "baseline", 1]]
    assert row["outcomes"] == ["agent_error", "hang", "timeout"] and row["charged"] == 0
    assert row["fault"] == "no_step" and row["approval"] == WORDS
    assert row["evidence"] == "docs/faults.md"
    assert (
        row["evidence_sha256"]
        == hashlib.sha256(b"load.log and the empty transcripts\n").hexdigest()
    )
    assert registry.superseded_trials(registry.read(root), "hold-1") == {
        "agent-error", "hang", "timeout"
    }  # fmt: skip
    assert registry.verify(registry.read(root)) == []


@pytest.mark.parametrize("fault", ["starved", "slow", "wrong", ""])
def test_a_fault_class_outside_the_closed_list_is_refused(
    root: Path, study: Path, fault: str
) -> None:
    """Only a class in `FAULTS` may be named; nothing is written for another."""
    _write(study, _trial("hang", "hang"))
    with pytest.raises(registry.RegistryError, match="not a fault class"):
        _supersede(root, fault)
    assert registry.supersessions(registry.read(root), "hold-1") == []


@pytest.mark.parametrize("approval", ["", "   "])
def test_superseding_without_the_owners_words_is_refused(
    root: Path, study: Path, approval: str
) -> None:
    """The owner's approval, verbatim, is required."""
    _write(study, _trial("hang", "hang"))
    with pytest.raises(registry.RegistryError, match="owner's approval"):
        _supersede(root, approval=approval)


def test_superseding_without_an_evidence_file_under_the_repo_is_refused(
    root: Path, study: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The evidence is a file inside the repo, hashed into the row."""
    _write(study, _trial("hang", "hang"))
    outside = tmp_path_factory.mktemp("elsewhere") / "faults.md"
    outside.write_text("x\n")
    for evidence in ("docs/missing.md", "docs", str(outside)):
        with pytest.raises(registry.RegistryError, match="not a file under the repo"):
            registry.supersede("hold-1", "no_step", evidence, WORDS, root)


@pytest.mark.parametrize(
    ("event", "match"),
    [
        ("interim", "interim look was taken"),
        ("judged", "already judged"),
        ("abandoned", "abandoned"),
    ],
)
def test_superseding_after_a_look_a_verdict_or_an_abandonment_is_refused(
    root: Path, study: Path, event: str, match: str
) -> None:
    """Blind: once an interim look or a verdict exists, nothing is superseded."""
    _write(study, _trial("hang", "hang"))
    registry.append(root, event, id="hold-1", after=1)
    with pytest.raises(registry.RegistryError, match=match):
        _supersede(root)


def test_a_study_never_run_or_with_no_fault_is_refused(root: Path) -> None:
    """With no started row, or no faulted trial, there is nothing to supersede."""
    registry.register(_spec(root, "hold-1", "confirmatory", "holdout", "holdout+rule"), root)
    (root / "docs").mkdir()
    (root / "docs" / "faults.md").write_text("x\n")
    with pytest.raises(registry.RegistryError, match="never run"):
        _supersede(root)
    out = root / "o.jsonl"
    registry.authorize("hold-1", ARMS, None, out, root)
    _write(out, _trial("ok", "completed", steps=5, events=20))
    with pytest.raises(registry.RegistryError, match="no no_step trial left"):
        _supersede(root)


def test_a_cell_is_superseded_once_and_a_second_fault_there_is_charged(
    root: Path, study: Path
) -> None:
    """A cell's rerun that faults again stays a fault; a fresh faulted cell can still go."""
    _write(study, _trial("first", "hang", "h1", 1))
    _supersede(root)
    _write(study, _trial("again", "hang", "h1", 1))  # the rerun of the same cell hung too
    with pytest.raises(registry.RegistryError, match="1 faulted again after a rerun: charged"):
        _supersede(root)
    _write(study, _trial("fresh", "agent_error", "h2", 2))
    row = _supersede(root)
    assert row["trials"] == ["fresh"] and row["charged"] == 1
    assert registry.superseded_trials(registry.read(root), "hold-1") == {"first", "fresh"}


def test_superseding_needs_a_clean_committed_bench_and_accepts_its_tree(
    root: Path, study: Path
) -> None:
    """A dirty bench/ is refused; on a new committed tree the study resumes there, not before."""
    _write(study, _trial("hang", "hang"))
    registered = registry.registered("hold-1", root)["harness_tree"]
    (root / "bench" / "x.py").write_text("x = 2\n")
    with pytest.raises(registry.RegistryError, match="clean, committed bench/"):
        _supersede(root)
    commit_bench(root, "x = 2\n")
    row = _supersede(root)
    assert row["harness_tree"] == gitutil.tree(root, "bench") != registered
    assert row["previous_tree"] == registered
    assert registry.authorize("hold-1", ARMS, None, study, root) == "hold-1"
    commit_bench(root, "x = 1\n")  # back on the registered tree: no longer the accepted one
    with pytest.raises(registry.RegistryError, match="moved by a supersession onto"):
        registry.authorize("hold-1", ARMS, None, study, root)


def test_the_chain_notices_an_edited_supersession(root: Path, study: Path) -> None:
    """A superseded row is hash-chained: widening its trial list breaks `verify`."""
    _write(study, _trial("hang", "hang"), _trial("ok", "completed", "h2", steps=4, events=9))
    _supersede(root)
    path = registry.registry_path(root)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["trials"].append("ok")
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    assert registry.verify(registry.read(root)) != []


def test_the_scorer_and_the_judge_drop_superseded_trials_and_say_so(
    root: Path, study: Path
) -> None:
    """`without_redone`, `drop_superseded` and a resume's done cells skip them; the judge notes."""
    _write(study, _trial("hang", "hang", "h1", 1), _trial("ok", "fixed", "h2", 1, steps=6))
    _supersede(root)
    rows = registry.read(root)
    gone = registry.superseded_trials(rows, "hold-1")
    records = [json.loads(line) for line in study.read_text().splitlines()]
    assert [r["trial_id"] for r in trials.without_redone(records, gone)] == ["ok"]
    assert [r["trial_id"] for r in registry.drop_superseded(records, root)] == ["ok"]
    assert trials._done_cells(study, "hold-1", gone) == {("h2", "baseline", 1)}
    assert trials._done_cells(study, "hold-1") == {("h1", "baseline", 1), ("h2", "baseline", 1)}
    (note,) = experiment._superseded_note(rows, "hold-1")
    assert note.startswith("1 trials superseded as no_step faults (hang;")
    assert f'approved: "{WORDS}"' in note and "docs/faults.md" in note


IDS = ("mut-helpers-60", "hand-injection-comment")  # catalogue issues, as in test_orchestration


class Hanger:
    """Stands in for runner.run_trial: the first run of `HANG` hangs with no step, others finish."""

    HANG = ("mut-helpers-60", 2)

    def __init__(self) -> None:
        """Starts with no cell run."""
        self.cells: list[tuple[str, int]] = []

    def __call__(
        self, _fx: Any, spec: runner.TrialSpec, _a: Path, _t: Path, out: Path, **_k: Any
    ) -> dict[str, Any]:
        """Records the cell and appends its row: a hang the first time `HANG` runs."""
        cell = (spec.label, spec.repeat)
        hang = cell == self.HANG and cell not in self.cells
        self.cells.append(cell)
        row = {
            "label": spec.label, "arm": spec.arm, "repeat": spec.repeat,
            "experiment_id": spec.experiment_id, "trial_id": f"t{len(self.cells)}",
            "outcome": "hang" if hang else "completed", "steps": 0 if hang else 5,
            "events": 0 if hang else 20,
        }  # fmt: skip
        _write(out, row)
        return row


@needs_catalogue
def test_a_resume_after_a_supersession_reruns_only_the_superseded_cell(
    root: Path, study: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: a study runs, one cell hangs, it is superseded, and a resume redoes only it."""
    hanger = Hanger()
    real_read = registry.read
    monkeypatch.setattr(runner, "run_trial", hanger)
    monkeypatch.setattr(preflight, "wait_clear", lambda *_a, **_k: [])
    monkeypatch.setattr(trials.registry, "authorize", lambda e, *_a, **_k: e)
    monkeypatch.setattr(trials.registry, "read", lambda *_a, **_k: real_read(root))
    fx = runner.Fixture(
        "a", Path("/nonexistent"), {"tree_hash": "", "fixture_base_commit": ""}, issue_ids=IDS
    )
    trials.run_arms({"baseline": fx}, 3, study, experiment="hold-1")
    assert len(hanger.cells) == 6
    trials.run_arms({"baseline": fx}, 3, study, experiment="hold-1")
    assert len(hanger.cells) == 6, "a plain resume reruns no recorded cell, a hang included"
    _supersede(root)
    trials.run_arms({"baseline": fx}, 3, study, experiment="hold-1")
    assert hanger.cells[6:] == [Hanger.HANG], "only the superseded cell runs again"
    records = [json.loads(line) for line in study.read_text().splitlines()]
    kept = trials.without_redone(records, registry.superseded_trials(real_read(root), "hold-1"))
    assert len(kept) == 6 and all(r["outcome"] == "completed" for r in kept)
