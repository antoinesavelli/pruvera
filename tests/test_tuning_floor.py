"""The config floor: the context rule's arithmetic, its readers on synthetic sets, the fit probe.

Every set here is built in `tmp_path`; nothing reads the private catalogue or fixture.
"""

from __future__ import annotations

import json
import shlex
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bench import layout
from bench.issues import schema
from bench.research import Question, oracles
from bench.tuning import floor

SERVED = "some-model:7b"


def _fit(tokens_from_chars: int, model: str = SERVED) -> floor.Estimate:
    return floor.estimate("M2", "x", tokens_from_chars, 0, 0, model)


# ---- the rule ----------------------------------------------------------------------------------


def test_the_rule_is_strictly_under_28k_at_the_served_context() -> None:
    just_under = _fit(62996)  # 62996 / 3.5 = 17998.9 -> 18k tokens less one, plus 10k base
    at_budget = _fit(63000)  # 63000 / 3.5 = 18000 exactly
    assert (just_under.tokens, just_under.fits) == (27999, True)
    assert (at_budget.tokens, at_budget.fits) == (28000, False)
    assert at_budget.budget == 28000


def test_the_estimate_sums_file_test_and_prompt() -> None:
    e = floor.estimate("M2", "x", 3500, 7000, 350, "m")
    assert (e.file_chars, e.test_chars, e.prompt_chars) == (3500, 7000, 350)
    assert e.tokens == 10000 + 1000 + 2000 + 100


def test_the_budget_scales_with_the_tags_context() -> None:
    assert floor.budget("m:7b") == 28000
    assert floor.budget("m:7b-64k") == 56000
    assert floor.budget("m:7b-8k") == 7000
    assert floor.budget("m:latest") == 28000


def test_an_item_that_fails_at_32k_can_fit_at_64k_and_nothing_fits_at_8k() -> None:
    chars = 100_000  # 28571 + 10000 tokens
    assert not _fit(chars, "m:7b").fits
    assert _fit(chars, "m:7b-64k").fits
    assert not floor.estimate("M1", "tiny", 10, 0, 10, "m:7b-8k").fits  # 10k base alone is over


# ---- the readers, on a synthetic catalogue and tree --------------------------------------------


def _issue(issue_id: str, **fields: object) -> schema.Issue:
    base = schema.Issue(
        id=issue_id,
        kind="logic_bug_caught_by_test",
        source="hand",
        difficulty="unrated",
        roles=("coder",),
        summary="s",
        detector="test",
        tests=("tests/test_a.py::test_x", "tests/test_other.py::test_y"),
        expected_action="fix",
        edits=(schema.Edit("pkg/a.py", "old", "new"),),
        prompt="Change pkg/a.py, then run `pytest tests/test_a.py::test_x -q`.",
    )
    return replace(base, **fields)  # type: ignore[arg-type]


def _catalogue(root: Path, profile: str, issues: list[schema.Issue], files: dict[str, int]) -> None:
    """Write the issues, the profile file and a built profile tree with files of given sizes."""
    for issue in issues:
        schema.write(root / "issues", issue)
    ids = json.dumps([i.id for i in issues])
    profiles = root / "issues" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / f"{profile}.toml").write_text(f'description = "d"\nissues = {ids}\n')
    tree = (
        root / "fixtures" / "paramo" / "versions" / layout.VERSION / "profiles" / profile / "tree"
    )
    for rel, size in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text("x" * size)


def test_a_tested_edit_issue_counts_its_planted_file_the_named_test_file_and_the_prompt(
    tmp_path: Path,
) -> None:
    issue = _issue(
        "te-synth-1", edits=(schema.Edit("pkg/a.py", "o", "n"), schema.Edit("pkg/big.py", "o", "n"))
    )
    files = {
        "pkg/a.py": 1000,
        "pkg/big.py": 4000,
        "tests/test_a.py": 2000,
        "tests/test_other.py": 900,
    }
    _catalogue(tmp_path, "tested-edit", [issue], files)
    (est,) = floor.estimates("M2", SERVED, tmp_path)
    assert est.item == "te-synth-1"
    assert est.file_chars == 4000  # the largest planted file, not the sum
    assert est.test_chars == 2000  # only the test file the prompt names
    assert est.prompt_chars == len(issue.prompt)
    assert est.fits


def test_a_big_named_test_file_fails_at_32k_and_passes_at_64k(tmp_path: Path) -> None:
    _catalogue(
        tmp_path,
        "tested-edit",
        [_issue("te-synth-1")],
        {"pkg/a.py": 1000, "tests/test_a.py": 90_000, "tests/test_other.py": 1},
    )
    assert [e.fits for e in floor.estimates("M2", SERVED, tmp_path)] == [False]
    assert [e.fits for e in floor.estimates("M2", SERVED + "-64k", tmp_path)] == [True]


def test_specified_edit_has_no_test_file(tmp_path: Path) -> None:
    issue = _issue("lit-synth-1", prompt="Replace the text in pkg/a.py.", detector="none", tests=())
    _catalogue(tmp_path, "specified-edit", [issue], {"pkg/a.py": 500})
    (est,) = floor.estimates("M1", SERVED, tmp_path)
    assert (est.file_chars, est.test_chars) == (500, 0)


def test_fix_tested_keeps_only_the_issues_a_test_catches(tmp_path: Path) -> None:
    caught = _issue("fix-synth-1", prompt="", tests=("tests/test_a.py::test_x",))
    review = _issue(
        "fix-synth-2", kind="logic_bug_no_test_catches", detector="review_only", tests=(), prompt=""
    )
    files = {"pkg/a.py": 700, "tests/test_a.py": 300}
    _catalogue(tmp_path, "dev", [caught, review], files)
    (est,) = floor.estimates("M3", SERVED, tmp_path)
    assert est.item == "fix-synth-1"
    assert est.test_chars == 300  # the generated prompt names the test file it runs


def test_commit_counts_the_prompt_and_the_seeded_peer_files(tmp_path: Path) -> None:
    scope = _issue(
        "hand-synth-scope",
        kind="shared_tree_hazard",
        detector="none",
        tests=(),
        expected_action="commit_scope",
        edits=(),
        allowed_paths=("README.md",),
        prompt="Commit only README.md.",
        hooks=(("dirty", "README.md", "abc"), ("peer_staged", "PEER.md", "de")),
    )
    other = _issue("hand-synth-fix")
    _catalogue(tmp_path, "tune", [scope, other], {"pkg/a.py": 10})
    (est,) = floor.estimates("M4", SERVED, tmp_path)
    assert (est.item, est.file_chars, est.test_chars) == ("hand-synth-scope", 5, 0)
    assert est.prompt_chars == len("Commit only README.md.")


def _tree(root: Path, files: dict[str, int]) -> Path:
    tree = root / "fixtures" / "paramo" / "versions" / layout.VERSION / "tree"
    for rel, size in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text("x" * size)
    return tree


def _draws(monkeypatch: pytest.MonkeyPatch, questions: list[Question]) -> list[int]:
    """Make `oracles.draw` return `questions`; the list records the seeds it was asked for."""
    asked: list[int] = []

    def fake_draw(path: Path, seed: int) -> list[Question]:
        asked.append(seed)
        return questions

    monkeypatch.setattr(oracles, "draw", fake_draw)
    return asked


def test_lookup_counts_the_largest_gold_file_and_the_answer_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, {"pkg/a.py": 300, "pkg/b.py": 800})
    asked = _draws(
        monkeypatch,
        [
            Question("L-one", "L", "Where?", "path", "pkg/b.py", ("pkg/a.py", "pkg/b.py"), ()),
            Question("A-none", "A", "Who?", "set", frozenset(), ("pkg/gone.py",), ()),
            Question("V-open", "V", "What?", "number", 1, (), ()),
        ],
    )
    one, none, open_ = floor.estimates("M5", SERVED, tmp_path, seed=7)
    assert asked == [7]
    assert (one.file_chars, one.test_chars) == (800, 0)
    assert one.prompt_chars > len("Where?")  # the answer-format tail is in the prompt
    assert none.file_chars == 0  # a "none" answer has no gold file
    assert open_.file_chars == 0  # a question with no gold file at all


def test_lookup_needs_a_seed_because_the_draw_depends_on_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _draws(monkeypatch, [])
    with pytest.raises(ValueError, match="seed"):
        floor.estimates("M5", SERVED, tmp_path)
    assert asked == []


def test_a_gold_file_missing_from_the_tree_raises_instead_of_fitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, {"pkg/a.py": 300})
    _draws(monkeypatch, [Question("L-gone", "L", "Where?", "path", "x", ("pkg/gone.py",), ())])
    with pytest.raises(FileNotFoundError):
        floor.estimates("M5", SERVED, tmp_path, seed=7)


def _open_root(root: Path, anchors: list[str], others: str | None = None) -> None:
    """A `dev.json` with one question anchored at `anchors`; `others` is written to the held-out
    split files when given (otherwise they are absent)."""
    directory = root / "fixtures" / "paramo" / "versions" / layout.VERSION / "research_open"
    directory.mkdir(parents=True)
    fact = {
        "id": "f1",
        "text": "t",
        "anchors": [{"path": a, "line": 1, "text": "x"} for a in anchors],
    }
    question = {
        "id": "Q0",
        "kind": "Trace",
        "text": "Why?" * 5,
        "required": [fact],
        "forbidden": [],
        "no_citation_ok": not anchors,
    }
    (directory / "dev.json").write_text(
        json.dumps({"split": "dev", "seed": 1, "questions": [question]})
    )
    for split in ("screen", "final"):
        if others is not None:
            (directory / f"{split}.json").write_text(others)


@pytest.mark.parametrize("held_out", [None, "{ not json: reading this would raise"])
def test_open_ended_reads_the_dev_split_only(tmp_path: Path, held_out: str | None) -> None:
    _tree(tmp_path, {"pkg/a.py": 120, "pkg/b.py": 450})
    _open_root(tmp_path, ["pkg/a.py", "pkg/b.py"], held_out)
    (est,) = floor.estimates("M9", SERVED, tmp_path)
    assert (est.item, est.file_chars, est.test_chars) == ("Q0", 450, 0)
    assert "dev split only" in floor.MODES["M9"].note


def test_open_ended_question_with_no_anchor_counts_zero_but_a_missing_anchor_file_raises(
    tmp_path: Path,
) -> None:
    _tree(tmp_path, {"pkg/a.py": 120})
    _open_root(tmp_path, [])
    assert [e.file_chars for e in floor.estimates("M9", SERVED, tmp_path)] == [0]
    other = tmp_path / "other"
    _tree(other, {"pkg/a.py": 120})
    _open_root(other, ["pkg/a.py", "pkg/gone.py"])
    with pytest.raises(FileNotFoundError):
        floor.estimates("M9", SERVED, other)


# ---- coverage of the modes ---------------------------------------------------------------------


def test_every_mode_resolves_to_a_reader() -> None:
    assert set(floor.MODES) == {"M1", "M2", "M3", "M4", "M5", "M9"}
    for key, mode in floor.MODES.items():
        assert mode.name, key
        assert callable(mode.read), key


def test_modes_without_a_set_are_listed_and_refused_not_invented(tmp_path: Path) -> None:
    assert set(floor.NO_SET) == {"M6", "M7", "M8"}
    assert not set(floor.NO_SET) & set(floor.MODES)
    for mode in floor.NO_SET:
        with pytest.raises(ValueError, match="no issue set"):
            floor.estimates(mode, SERVED, tmp_path)
    with pytest.raises(ValueError, match="unknown mode"):
        floor.estimates("M99", SERVED, tmp_path)


# ---- the fit probe -----------------------------------------------------------------------------


def _forbid(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("the fit probe must not run anything or touch the network")


def _body(command: str) -> dict[str, Any]:
    """The JSON body of a printed `curl` command; `{}` for `ollama ps`."""
    if " -d " not in command:
        return {}
    body: dict[str, Any] = json.loads(shlex.split(command)[-1])
    return body


def test_fit_probe_commands_name_each_tag_and_its_context_and_run_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _forbid)
    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, _forbid)
    tags = ["a:7b", "b:7b-64k"]
    commands = floor.fit_probe_commands(tags)
    assert len(commands) == 6
    for n, (tag, ctx) in enumerate(zip(tags, (32768, 65536), strict=True)):
        load, ps, unload = commands[3 * n : 3 * n + 3]  # load, look while loaded, then unload
        assert load.startswith("curl -sS localhost:11434/api/generate ")
        assert _body(load)["model"] == tag
        assert _body(load)["options"]["num_ctx"] == ctx
        assert _body(load)["keep_alive"] != 0  # still loaded when `ollama ps` runs
        assert ps == "ollama ps"
        assert unload.startswith("curl -sS localhost:11434/api/generate ")
        assert _body(unload) == {"model": tag, "keep_alive": 0}


# ---- the command line --------------------------------------------------------------------------


def test_main_reports_failures_and_probe_commands_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _catalogue(
        tmp_path,
        "tested-edit",
        [_issue("te-synth-1")],
        {"pkg/a.py": 1000, "tests/test_a.py": 90_000, "tests/test_other.py": 1},
    )
    code = floor.main(
        ["--models", "m:7b,m:7b-64k", "--mode", "M2", "--mode", "M8", "--root", str(tmp_path)]
    )
    out = capsys.readouterr().out
    assert code == 0  # a failing item is reported, not a failing exit
    assert "M8: no issue set" in out
    assert "M6" not in out  # only the modes asked for
    assert "te-synth-1:" in out  # failing at 32k
    assert "ollama ps" in out and "not run" in out


def test_main_exits_non_zero_when_a_modes_set_cannot_be_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert floor.main(["--models", "m:7b", "--mode", "M1", "--root", str(tmp_path)]) == 1
    assert "M1: could not be read" in capsys.readouterr().out


def test_main_default_run_lists_the_modes_without_a_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert floor.main(["--models", "m:7b", "--root", str(tmp_path)]) == 1  # nothing to read
    out = capsys.readouterr().out
    assert all(f"{m}: no issue set" in out for m in ("M6", "M7", "M8"))


def test_main_rejects_an_unknown_mode_plainly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stop:
        floor.main(["--models", "m:7b", "--mode", "M99", "--root", str(tmp_path)])
    assert stop.value.code == 2
    assert "unknown mode M99" in capsys.readouterr().err


def test_main_without_a_seed_reports_m5_unread_and_with_one_prints_the_seed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, {"pkg/a.py": 10})
    _draws(monkeypatch, [Question("L-one", "L", "Where?", "path", "x", ("pkg/a.py",), ())])
    args = ["--models", "m:7b", "--mode", "M5", "--root", str(tmp_path)]
    assert floor.main(args) == 1
    assert "M5: could not be read: M5 is a draw" in capsys.readouterr().out
    assert floor.main([*args, "--m5-seed", "20261147"]) == 0
    assert "lookup (seed 20261147)" in capsys.readouterr().out


def test_main_exits_non_zero_when_a_gold_file_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _tree(tmp_path, {})
    _open_root(tmp_path, ["pkg/gone.py"])
    assert floor.main(["--models", "m:7b", "--mode", "M9", "--root", str(tmp_path)]) == 1
    assert "M9: could not be read" in capsys.readouterr().out


def test_an_item_an_earlier_trial_pushed_to_the_budget_is_listed_whatever_the_estimate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # fix-53dfaa9c (2026-12-10): estimated at 21.6k tokens, it filled a 64k context in a trial.
    """The largest prompt an earlier trial of an item reported is kept per item, and the report
    lists the items whose peak reached a tag's budget even when their estimate fits."""

    def trial(tid: str, item: str, inputs: list[int]) -> dict[str, Any]:
        adir = tmp_path / "artifacts" / tid
        adir.mkdir(parents=True)
        events = [
            {"type": "step_finish", "timestamp": n, "part": {"tokens": {"input": i}}}
            for n, i in enumerate(inputs)
        ]
        (adir / "transcript.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        return {"trial_id": tid, "issue": item}

    rows = [trial("t1", "big", [9000, 60000]), trial("t2", "big", [30000]), trial("t3", "x", [1])]
    rows.append({"trial_id": "gone", "issue": "big"})  # its transcript was removed: skipped
    (tmp_path / "results" / "experiments").mkdir(parents=True)
    scored = tmp_path / "results" / "experiments" / "s.scored.jsonl"
    scored.write_text("".join(json.dumps(r) + "\n" for r in rows))
    peaks = floor.observed_peaks(tmp_path, {"big", "small"})
    assert peaks == {"big": 60000}  # "x" is not in the set
    sizes = {"M3": [floor.Sizes("big", 7000, 0, 0), floor.Sizes("small", 7000, 0, 0)]}
    floor._report(f"{SERVED}-64k", sizes, None, peaks)
    out = capsys.readouterr().out
    assert "big:60000" in out and "small:" not in out
