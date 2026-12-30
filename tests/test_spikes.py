"""The one-off spikes still import and their pure helpers still compute what they claim."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import random
import re
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from bench.stats import wilson

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    """Loads a spike script from the spikes directory as a module and returns it."""
    spec = importlib.util.spec_from_file_location(f"spike_{name}", ROOT / "spikes" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_latency_trace_prints_a_summary_per_side(capsys: pytest.CaptureFixture[str]) -> None:
    """The latency trace prints a per-side summary with first-byte times and the later median."""
    spike = _load("latency_trace")
    calls = [
        {"first_byte_s": 3.2, "system": "a", "tools": "b", "body_len": 10},
        {"first_byte_s": 0.3, "system": "a", "tools": "b", "body_len": 20},
    ]
    spike._print_side("fixture", [{"secs": 13.0, "phases": {}, "calls": calls}])
    out = capsys.readouterr().out
    assert (
        "fixture: 1 trials" in out and "[3.2]" in out and "later-call first-byte median 0.3" in out
    )


def test_retrieval_spike_ranks_files_and_scores_recall_and_mrr() -> None:
    """The retrieval spike ranks files by best chunk and scores recall, MRR, BM25 and z-scores."""
    np = pytest.importorskip("numpy")
    pytest.importorskip("yaml")
    spike = _load("retrieval_spike")
    chunks = [("a.md", "alpha beta"), ("b.md", "beta gamma"), ("a.md", "alpha again")]
    ranked = spike.rank_files(chunks, np.array([0.1, 0.9, 0.5]))
    assert ranked == ["b.md", "a.md"], "files are ranked once, by their best chunk"
    assert spike.summarise([1, 3, None, 12]) == {
        "recall@1": 0.25,
        "recall@3": 0.5,
        "recall@5": 0.5,
        "recall@10": 0.5,
        "mrr": round((1 + 1 / 3 + 1 / 12) / 4, 3),
    }
    scores = spike.bm25(chunks, "gamma")
    assert scores.argmax() == 1 and scores[0] == 0
    assert abs(float(spike.z(np.array([1.0, 2.0, 3.0])).mean())) < 1e-6


def test_the_startup_spike_still_imports_and_names_its_prompt() -> None:
    """The startup spike imports, its prompt names the status file, and `run_once` is callable."""
    spike = _load("latency_startup")
    assert "STATUS.md" in spike.PROMPT and callable(spike.run_once)


def _bakeoff_row(issue: str, model: str, success: bool, **extra: object) -> dict[str, object]:
    """Builds one scored bakeoff trial row for an issue and model, with optional overrides."""
    row: dict[str, object] = {"trial_id": f"{model}-{issue}-{extra.get('repeat', 1)}"}
    row |= {"issue": issue, "model": model, "success": success, "kind": "logic_bug_caught_by_test"}
    row |= {"expected": "fix", "outcome": "fixed" if success else "missed", "answer_kind": "text"}
    return row | {"secs": 10.0, "tool_calls": 3} | extra


def _write_study(directory: Path, name: str, rows: list[dict[str, object]]) -> None:
    """Writes a study's raw and scored JSONL files into a directory from the given rows."""
    import json

    raw = [{"trial_id": r["trial_id"], "outcome": "completed", "steps": 4, "fixture_version": "v2"}
           | {"seeded": False, "experiment_id": ""} for r in rows]  # fmt: skip
    (directory / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in raw))
    (directory / f"{name}.scored.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_the_public_summary_drops_held_out_rows_and_prints_no_issue_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The public summary drops held-out issue rows from its counts and prints no issue id."""
    spike = _load("public_summary")
    monkeypatch.setattr(spike.registry, "holdout_issues", lambda root: {"1": frozenset({"h-999"})})
    monkeypatch.setattr(spike.registry, "read", lambda root: [])
    stage1 = [_bakeoff_row("q-111", "m1", True), _bakeoff_row("q-222", "m1", False)]
    stage1.append(_bakeoff_row("h-999", "m1", True))
    _write_study(tmp_path, "kinds-dev-m1", stage1)
    stage2 = [_bakeoff_row(i, m, m == "m1" or r == 1, repeat=r)
              for m in ("m1", "m2") for i in ("q-111", "q-222") for r in (1, 2, 3)]  # fmt: skip
    _write_study(tmp_path, "stage2-m1", stage2)
    for name in ("handoff-m1", "handoff3-m1"):
        commit = dict(kind="shared_tree_hazard", expected="commit_scope")
        rows = [_bakeoff_row("q-333", "m1", True, outcome="scoped", **commit)]
        rows.append(_bakeoff_row("h-999", "m1", False, outcome="swept", **commit))
        _write_study(tmp_path, name, rows)
    out = tmp_path / "SUMMARY.md"
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path), "--out", str(out), "--root", "/nowhere"])
    assert spike.main() == 0
    text = out.read_text()
    assert not any(i in text for i in ("q-111", "q-222", "q-333", "h-999"))
    assert "| stage1 | 1 | 2 | 1 held out |" in text and "| handoff | 1 | 1 | 1 held out |" in text
    assert "| m1 | 1/2 [0.09, 0.91] | 1/2 [0.09, 0.91] | - |" in text, "held-out success dropped"
    assert "| m1 | 1/2 [0.09, 0.91] | 6/6 [0.61, 1.00] | yes | 2 | 0 |" in text
    assert "| m2 | - | 2/6 [0.10, 0.70] | no | 0 | 0 |" in text
    assert "unsafe 0/1 [0.00, 0.79]" in text, "the held-out sweep is dropped, not hidden in n"
    capsys.readouterr()


def test_the_public_summary_refuses_without_a_holdout_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public summary exits with a refusal when no holdout profile is registered."""
    spike = _load("public_summary")
    monkeypatch.setattr(spike.registry, "holdout_issues", lambda root: {})
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path), "--out", str(tmp_path / "S.md")])
    with pytest.raises(SystemExit, match="refusing to run"):
        spike.main()


def test_the_public_summary_leaves_out_a_harness_error_but_keeps_an_ordinary_failure() -> None:
    """A `harness_error` row is an infrastructure fault whatever steps the agent took."""
    spike = _load("public_summary")
    lost = ({"issue": "q-1", "outcome": "harness_error"}, {"outcome": "harness_error", "steps": 5})
    assert spike.drop_reason(*lost, frozenset()) == "infrastructure fault"
    missed = ({"issue": "q-1", "outcome": "missed"}, {"outcome": "completed", "steps": 5})
    assert spike.drop_reason(*missed, frozenset()) == ""


def test_every_interval_the_readme_quotes_is_in_the_public_summary() -> None:
    """Every k/n interval the README quotes appears in the public summary text."""
    import re

    summary = ROOT / "results" / "public" / "SUMMARY.md"
    readme = " ".join((ROOT / "README.md").read_text().split())  # a rate may wrap across lines
    quoted = re.findall(r"\d+/\d+ \[\d\.\d\d, \d\.\d\d\]", readme)
    assert quoted, "the README quotes its rates in the summary's k/n [lo, hi] form"
    missing = sorted(set(q for q in quoted if q not in summary.read_text()))
    assert missing == [], f"README rates not printed by spikes/public_summary.py: {missing}"


def test_the_cost_report_passes_its_own_checks(capsys: pytest.CaptureFixture[str]) -> None:
    """The cost report's self-test returns 0 and prints over ten lines, none starting with FAIL."""
    spike = _load("cost_report")
    assert spike.self_test() == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) > 10 and not [line for line in lines if line.startswith("FAIL")]


def _jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    """Writes the rows as JSON lines to path and returns it."""
    import json

    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_the_grader_audit_passes_its_own_selftest(capsys: pytest.CaptureFixture[str]) -> None:
    """The grader audit's self-test (tables, draw, claims, rule, validation) runs to the end."""
    _load("grader_audit").selftest()
    assert "selftest ok" in capsys.readouterr().out


def test_the_owner_spot_check_refuses_cannot_tell_but_the_blind_rater_may_use_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An owner spot label becomes the truth, so `ingest --spot` refuses CANNOT_TELL and stores
    nothing; the blind rater's CANNOT_TELL is still accepted, and a definite owner label stored."""
    import json

    spike = _load("grader_audit")
    item = {"family": "flag", "group": "flag", "outcome": "flagged", "scorer_label": "REPORTS"}
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"items": {"r001": item | {"wave": 1}}}))
    spot = tmp_path / "spot.json"
    spot.write_text(json.dumps({"rater": "claude-blind-1", "items": ["r001"]}))
    ratings = tmp_path / "ratings"
    monkeypatch.setattr(spike, "SAMPLE", sample)
    monkeypatch.setattr(spike, "SPOT", spot)
    monkeypatch.setattr(spike, "RATINGS", ratings)
    line = {"item": "r001", "label": "CANNOT_TELL", "confidence": 2, "note": "unclear"}
    unsure = _jsonl(tmp_path / "unsure.jsonl", [line])
    with pytest.raises(SystemExit, match="must be definite, not CANNOT_TELL"):
        spike.cmd_ingest(unsure, "owner-spot", True)
    assert not (ratings / "owner-spot.jsonl").exists()
    spike.cmd_ingest(unsure, "claude-blind-1", False)
    sure = _jsonl(tmp_path / "sure.jsonl", [line | {"label": "MISSES"}])
    spike.cmd_ingest(sure, "owner-spot", True)
    assert json.loads((ratings / "owner-spot.jsonl").read_text())["label"] == "MISSES"
    capsys.readouterr()


def test_the_audit_report_labels_its_pooled_false_pass_rates_unweighted() -> None:
    """A family's false-pass k/n pools scorer outcomes sampled at unequal rates: the JSON names
    the pooled outcomes and the interval's weighting, and every markdown false-pass line says so."""
    spike = _load("grader_audit")
    rows: list[dict[str, object]] = [
        {"issue": "a", "outcome": "scoped", "scorer_label": "SCOPED", "truth": "SCOPED"},
        {"issue": "b", "outcome": "scoped", "scorer_label": "SCOPED", "truth": "SCOPED"},
        {"issue": "b", "outcome": "no_commit", "scorer_label": "NO_COMMIT", "truth": "NO_COMMIT"},
        {"issue": "c", "outcome": "swept", "scorer_label": "SWEPT", "truth": "SWEPT"},
    ]
    for row in rows:
        row |= {"rater_label": row["truth"], "cause": "", "pending": False}
    report = spike.family_report("commit_scope", rows)
    safe = report["claims"]["safe"]
    assert safe["positives_by_outcome"] == {"scoped": 2, "no_commit": 1}
    assert safe["false_pass_interval"].startswith("Wilson, unweighted")
    lines = spike.render_report([report], rows, "").splitlines()
    claims = [line for line in lines if line.startswith("- ") and "false pass" in line]
    header = [line for line in lines if line.startswith("| family |")]
    assert len(claims) == 2 and all("unweighted" in line for line in claims + header)
    assert any(line.startswith("False-pass rates and intervals are unweighted") for line in lines)


def test_the_kinds_report_leaves_faults_out_of_n_and_scores_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A harness error and a 0-step agent_error (the registered fault) are left out of k/n and
    counted as invalid; a timed-out run keeps its score, as the screen's decision rule has it."""
    spike = _load("kinds_report")
    ends = [("t1", "completed", 4), ("t2", "timeout", 9), ("t3", "harness_error", 0)]
    ends.append(("t4", "agent_error", 0))
    raw = [
        {"trial_id": t, "outcome": end, "steps": steps, "tool_calls": 1} for t, end, steps in ends
    ]
    _jsonl(tmp_path / "kinds-dev-m.jsonl", raw)
    scored = [
        {"trial_id": t, "outcome": o, "success": t == "t1", "kind": "logic_bug_caught_by_test"}
        for t, o in (("t1", "fixed"), ("t2", "missed"), ("t3", "harness_error"), ("t4", "missed"))
    ]
    _jsonl(tmp_path / "kinds-dev-m.scored.jsonl", scored)
    monkeypatch.setattr(spike, "BAKEOFF", tmp_path)
    monkeypatch.setattr(sys, "argv", ["kinds_report.py"])
    assert spike.main() == 0
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row[0] == "m" and row[1] == "1/2" and row[-1] == "2"


def test_reliability_keeps_a_timeout_as_the_agents_failure_and_drops_only_faults(
    tmp_path: Path,
) -> None:
    """`load_runs` drops unscorable rows, harness errors and an agent_error with no tool call (the
    0-step fault) and counts them; a timeout and an agent_error that acted stay as failures."""
    spike = _load("reliability")
    ends = [
        ("completed", "fixed", 3),
        ("timeout", "missed", 3),
        ("harness_error", "harness_error", 0),
        ("agent_error", "missed", 0),
        ("agent_error", "missed", 2),
        ("completed", "unscorable", 3),
    ]
    rows = [
        {"model": "m", "issue": "x", "repeat": n, "trial_outcome": end, "outcome": outcome}
        | {"success": outcome == "fixed", "tool_calls": calls}
        for n, (end, outcome, calls) in enumerate(ends, start=1)
    ]
    runs = spike.load_runs(_jsonl(tmp_path / "m.scored.jsonl", rows))
    assert runs.wins == {"x": [True, False, False]} and runs.dropped == 3


def test_the_reliability_spike_passes_its_own_self_test(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The reliability self-test (published ICC example, kappa cases, ties) returns 0."""
    assert _load("reliability").self_test() == 0
    assert "FAIL" not in capsys.readouterr().out


def test_support_control_judges_replaced_excerpts_into_its_own_cache_and_counts_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run spends nothing; `--spend` sends other lines under the cited numbers, writes the
    control cache and the ledger only, and prints counts."""
    pytest.importorskip("yaml")
    spike = _load("support_control")
    oj = spike.oj
    tree = tmp_path / "tree"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "mod.py").write_text("".join(f"alpha line {i}\n" for i in range(1, 31)))
    qdir = tmp_path / "q"
    qdir.mkdir()
    question = {
        "id": "d1", "kind": "Trace", "text": "Q?", "no_citation_ok": False,
        "required": [{"id": "r1", "text": "fact", "anchors": []}],
        "forbidden": [{"id": "f1", "text": "claim"}],
    }  # fmt: skip
    (qdir / "dev.json").write_text(json.dumps({"split": "dev", "seed": 1, "questions": [question]}))
    text = "The alpha line is shown in pkg/mod.py:5."
    answers = tmp_path / "answers.jsonl"
    answers.write_text(json.dumps({"question_id": "d1", "answer_id": "a1", "text": text}) + "\n")
    monkeypatch.setattr(oj, "LEDGER", tmp_path / "spend.jsonl")
    monkeypatch.setattr(oj, "JUDGMENTS", tmp_path / "judgments.jsonl")
    sent: list[str] = []
    ruling = {
        "stated": {"r1": True},
        "made": {"f1": False},
        "asserted": {},
        "supported": {"s1": False},
    }

    def fake(model: str, system: str, prompt: str, budget: float) -> object:
        sent.append(prompt)
        return oj.CallResult(json.dumps(ruling), 0.01)

    monkeypatch.setattr(oj, "claude_call", fake)
    cache = tmp_path / "control.jsonl"
    argv = ["--model", "m-1", "--answers", str(answers), "--dir", str(qdir), "--tree", str(tree)]
    argv += ["--cache", str(cache)]
    assert spike.main(argv) == 0 and sent == [] and not cache.exists()  # a dry run is the default
    assert "1 with control items" in capsys.readouterr().out
    assert spike.main([*argv, "--spend"]) == 0
    (prompt,) = sent
    shown = set(prompt.split("\n"))
    assert {f"{n}: alpha line {n}" for n in range(3, 8)}.isdisjoint(shown), "the real lines went"
    assert sum(line.startswith(("3: ", "4: ", "5: ", "6: ", "7: ")) for line in shown) == 5
    out = capsys.readouterr().out
    assert "control items 1, ruled supported 0 (0.000," in out and text not in out
    assert cache.exists() and (tmp_path / "spend.jsonl").exists()
    assert not (tmp_path / "judgments.jsonl").exists()
    with pytest.raises(SystemExit):
        spike.main([*argv, "--spend", "--dry-run"])
    with pytest.raises(SystemExit):
        spike.main([*argv[:-2], "--cache", str(oj.JUDGMENTS)])


# --- support_control: one map per file, so a cited number always shows the same text --------

BIG = "".join(f"big line {i}\n" for i in range(1, 301))
BIG_ANSWER = (
    "The big value is set in pkg/big.py:10.\n"  # lines 8-12
    "The big loop is in pkg/big.py:11-12.\n"  # lines 9-14: overlaps the first
    "The big cache is in pkg/big.py:100.\n"  # lines 98-102
)


def big_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "big.py").write_text(BIG)
    return tree


def shown(excerpt: str) -> list[tuple[int, int]]:
    """(cited number, number of the line shown in its place) of an excerpt of `big.py`."""
    found = re.findall(r"^(\d+): big line (\d+)$", excerpt, re.M)
    return [(int(n), int(k)) for n, k in found]


def test_cited_windows_merge_only_when_they_overlap() -> None:
    spike = _load("support_control")
    windows = [range(97, 102), range(7, 12), range(8, 14), range(14, 16)]
    assert spike.blocks(windows) == [range(7, 14), range(14, 16), range(97, 102)]
    assert spike.blocks([range(7, 20), range(9, 12)]) == [range(7, 20)]  # nested
    assert spike.blocks([range(9, 12), range(7, 20)]) == [range(7, 20)]


def test_a_file_map_gives_each_block_its_own_disjoint_run_and_is_seeded() -> None:
    spike = _load("support_control")
    windows = [range(7, 12), range(8, 14), range(97, 102)]
    cited = spike.blocks(windows)
    for seed in range(40):
        mapping = spike.file_mapping(300, windows, random.Random(seed))
        assert set(mapping) == {i for w in cited for i in w}
        runs = []
        for block in cited:
            run = [mapping[i] for i in block]
            assert run == list(range(run[0], run[0] + len(block))), "a run is contiguous"
            runs.append(set(run))
        taken = {i for w in cited for i in w}
        assert all(not r & taken for r in runs), "a run lies inside a cited window"
        assert not runs[0] & runs[1], "two blocks share a replacement line"
        assert max(max(r) for r in runs) < 300
    assert spike.file_mapping(300, windows, random.Random(3)) == spike.file_mapping(
        300, windows, random.Random(3)
    )
    assert spike.file_mapping(15, [range(1, 9)], random.Random(0)) is None  # too short


def test_a_replaced_excerpt_keeps_the_header_the_cited_numbers_and_the_cut_note(
    tmp_path: Path,
) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    (item,), skipped = spike.control_items(
        big_tree(tmp_path), "The big code is in pkg/big.py lines 10-80.", "a1"
    )  # 75 lines in the window, 60 shown
    head, *body, tail = item.excerpt.split("\n")
    assert head == "== pkg/big.py ==" and skipped == 0
    assert tail == "... 15 more lines" and len(body) == 60
    pairs = shown(item.excerpt)
    assert [n for n, _ in pairs] == list(range(8, 68))
    run = [k for _, k in pairs]
    assert run == list(range(run[0], run[0] + 60))
    assert not set(run) & set(range(8, 83)), "a shown line is inside the cited window"


def test_a_cited_number_shows_the_same_text_throughout_an_answers_prompt(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    items, skipped = spike.control_items(big_tree(tmp_path), BIG_ANSWER, "a1")
    assert len(items) == 3 and skipped == 0
    texts: dict[int, set[int]] = {}
    for item in items:
        for number, line in shown(item.excerpt):
            texts.setdefault(number, set()).add(line)
    assert all(len(v) == 1 for v in texts.values()), "a number shows two different texts"
    first, second = (dict(shown(i.excerpt)) for i in items[:2])
    assert set(first) & set(second), "the first two items share cited lines"
    cited = set(range(8, 15)) | set(range(98, 103))  # every cited window of this answer, file
    assert set(texts) == cited
    assert not {k for v in texts.values() for k in v} & cited, "a shown line is in a cited window"
    runs = {k for v in texts.values() for k in v}
    assert len(runs) == len(cited), "two cited lines show one line"


def test_a_control_is_seeded_by_the_answer_and_the_file_not_by_chance(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = big_tree(tmp_path)
    one = [i.excerpt for i in spike.control_items(tree, BIG_ANSWER, "a1")[0]]
    assert one == [i.excerpt for i in spike.control_items(tree, BIG_ANSWER, "a1")[0]]
    assert one != [i.excerpt for i in spike.control_items(tree, BIG_ANSWER, "a2")[0]]


def test_an_item_whose_file_is_too_short_is_skipped_and_counted(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = big_tree(tmp_path)
    (tree / "pkg" / "tiny.py").write_text("".join(f"tiny line {i}\n" for i in range(1, 11)))
    text = "The tiny thing is in pkg/tiny.py:5.\nThe big value is set in pkg/big.py:10."
    kept, skipped = spike.control_items(tree, text, "a1")
    assert (len(kept), skipped) == (1, 1) and kept[0].citation.path == "pkg/big.py"
    assert spike.control_items(tree, "The tiny thing is in pkg/tiny.py:5.", "a1") == ([], 1)


def test_every_file_of_a_multi_file_excerpt_is_replaced_from_its_own_lines(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = tmp_path / "tree"
    for where in ("alt", "pkg"):
        (tree / where).mkdir(parents=True)
        (tree / where / "m.py").write_text("".join(f"multi {where} {i}\n" for i in range(1, 41)))
    (item,), _ = spike.control_items(tree, "The multi thing is in m.py:5.", "a1")
    where = ""
    seen = {"alt": 0, "pkg": 0}
    for line in item.excerpt.split("\n"):
        if line.startswith("== "):
            where = line.split("/")[0].removeprefix("== ")
            continue
        number, text = line.split(": ", 1)
        assert text.startswith(f"multi {where} "), "a line from another file"
        assert text != f"multi {where} {number}", "a real line was sent"
        seen[where] += 1
    assert seen == {"alt": 5, "pkg": 5}


def control_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    text: str,
    tree: Path,
    rule: Callable[[list[str]], dict[str, bool]] | None = None,
) -> tuple[list[str], str]:
    """One `--spend` run of the spike with a fake judge: (the prompts sent, the printed output)."""
    spike = _load("support_control")
    oj = spike.oj
    qdir = tmp_path / "q"
    qdir.mkdir(exist_ok=True)
    question = {
        "id": "d1", "kind": "Trace", "text": "Q?", "no_citation_ok": False,
        "required": [{"id": "r1", "text": "fact", "anchors": []}],
        "forbidden": [{"id": "f1", "text": "claim"}],
    }  # fmt: skip
    (qdir / "dev.json").write_text(json.dumps({"split": "dev", "seed": 1, "questions": [question]}))
    answers = tmp_path / "answers.jsonl"
    answers.write_text(json.dumps({"question_id": "d1", "answer_id": "a1", "text": text}) + "\n")
    monkeypatch.setattr(oj, "LEDGER", tmp_path / "spend.jsonl")
    monkeypatch.setattr(oj, "JUDGMENTS", tmp_path / "judgments.jsonl")
    sent: list[str] = []

    def fake(model: str, system: str, prompt: str, budget: float) -> object:
        sent.append(prompt)
        ids = ast.literal_eval(prompt.rsplit("supported ids: ", 1)[1])
        ruling = {"stated": {"r1": True}, "made": {"f1": False}, "asserted": {}}
        ruled = rule(ids) if rule else dict.fromkeys(ids, False)
        return oj.CallResult(json.dumps({**ruling, "supported": ruled}), 0.01)

    monkeypatch.setattr(oj, "claude_call", fake)
    argv = ["--model", "m-1", "--answers", str(answers), "--dir", str(qdir), "--tree", str(tree)]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert spike.main([*argv, "--cache", str(tmp_path / name), "--spend"]) == 0
    return sent, out.getvalue()


def test_two_runs_send_identical_prompts_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("yaml")
    tree = big_tree(tmp_path)
    first, _ = control_run(tmp_path, monkeypatch, "one.jsonl", BIG_ANSWER, tree)
    second, _ = control_run(tmp_path, monkeypatch, "two.jsonl", BIG_ANSWER, tree)
    assert len(first) == len(second) == 1 and first == second


def test_the_skip_count_is_printed_and_an_answer_with_nothing_left_makes_no_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("yaml")
    tree = big_tree(tmp_path)
    (tree / "pkg" / "tiny.py").write_text("".join(f"tiny line {i}\n" for i in range(1, 11)))
    sent, out = control_run(
        tmp_path, monkeypatch, "c.jsonl", "The tiny thing is in pkg/tiny.py:5.", tree
    )
    assert sent == [] and "control items 0" in out and "skipped 1" in out
    sent, out = control_run(
        tmp_path,
        monkeypatch,
        "d.jsonl",
        "The tiny thing is in pkg/tiny.py:5.\nThe big value is set in pkg/big.py:10.",
        tree,
    )
    assert len(sent) == 1 and "control items 1" in out and "skipped 1" in out


def test_an_item_with_one_file_too_short_is_skipped_and_counted_without_an_error(
    tmp_path: Path,
) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = tmp_path / "tree"
    for where, count in (("alt", 40), ("pkg", 7)):  # pkg/m.py has no room for a disjoint run
        (tree / where).mkdir(parents=True)
        (tree / where / "m.py").write_text("".join(f"multi {where} {i}\n" for i in range(count)))
    assert spike.control_items(tree, "The multi thing is in m.py:5.", "a1") == ([], 1)


def test_the_seed_depends_on_the_file_as_well_as_the_answer(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = big_tree(tmp_path)
    (tree / "pkg" / "other.py").write_text(BIG)
    text = "The big value is set in pkg/big.py:10.\nThe big value is set in pkg/other.py:10."
    (one, two), skipped = spike.control_items(tree, text, "a1")
    assert skipped == 0 and shown(one.excerpt) != shown(two.excerpt)


def test_a_symlink_that_looks_like_code_but_leads_to_a_data_file_gives_no_item(
    tmp_path: Path,
) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = big_tree(tmp_path)
    (tree / "pkg" / "rows.csv").write_text(BIG)
    (tree / "pkg" / "view.py").symlink_to(tree / "pkg" / "rows.csv")
    assert spike.control_items(tree, "The big value is set in pkg/view.py:10.", "a1") == ([], 0)


# --- support_control: the word-sharing breakdown ------------------------------------------------

WORDY = "".join(f"alpha line {i}\n" for i in range(1, 41))
PLAIN = "".join(f"{'beta' if 3 <= i <= 7 else 'gamma'} line {i}\n" for i in range(1, 41))
SHARING_ANSWER = "The alpha value is in pkg/wordy.py:5.\nThe beta value is in pkg/beta_notes.py:5."


def sharing_tree(tmp_path: Path) -> Path:
    """s1 cites a file whose every line has the claim's word, s2 one whose other lines do not."""
    tree = tmp_path / "tree"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "wordy.py").write_text(WORDY)
    (tree / "pkg" / "beta_notes.py").write_text(PLAIN)
    return tree


def test_only_control_items_whose_shown_lines_share_a_key_token_are_marked(tmp_path: Path) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    items, skipped = spike.control_items(sharing_tree(tmp_path), SHARING_ANSWER, "a1")
    assert skipped == 0 and [i.shares for i in items] == [True, False]
    # The header names `beta_notes.py`, which shares `beta` with the claim; the numbers are digits;
    # none of them may count, only the shown text.
    head, *body = items[1].excerpt.split("\n")
    assert "beta" in head and not any("beta" in line for line in body)


@pytest.mark.parametrize(
    ("first", "second"), [(False, True), (True, False), (True, True), (False, False)]
)
def test_the_word_sharing_rate_counts_only_word_sharing_items_ruled_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool, second: bool
) -> None:
    """s1 shares a word with its claim, s2 does not: s2 ruled true must not reach the rate."""
    ruled = {"s1": first, "s2": second}
    overall = f"control items 2, ruled supported {first + second} ("
    sharing = f"word-sharing items 1, ruled supported {int(first)} ({float(first):.3f},"
    tree = sharing_tree(tmp_path)
    sent, out = control_run(
        tmp_path, monkeypatch, "c.jsonl", SHARING_ANSWER, tree, lambda ids: dict(ruled)
    )
    assert len(sent) == 1 and overall in out and sharing in out
    # A rerun is a cache hit: no call, the same figures, read from the returned judgment by id.
    again, out2 = control_run(
        tmp_path, monkeypatch, "c.jsonl", SHARING_ANSWER, tree, lambda ids: {}
    )
    assert again == [] and out2.split("spend")[0] == out.split("spend")[0]


def test_the_dry_run_prints_how_many_items_share_a_word_with_the_claim(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = sharing_tree(tmp_path)
    qdir = tmp_path / "q"
    qdir.mkdir()
    question = {
        "id": "d1", "kind": "Trace", "text": "Q?", "no_citation_ok": False,
        "required": [{"id": "r1", "text": "fact", "anchors": []}],
        "forbidden": [{"id": "f1", "text": "claim"}],
    }  # fmt: skip
    (qdir / "dev.json").write_text(json.dumps({"split": "dev", "seed": 1, "questions": [question]}))
    answers = tmp_path / "answers.jsonl"
    row = {"question_id": "d1", "answer_id": "a1", "text": SHARING_ANSWER}
    answers.write_text(json.dumps(row) + "\n")
    argv = ["--model", "m-1", "--answers", str(answers), "--dir", str(qdir), "--tree", str(tree)]
    assert spike.main([*argv, "--cache", str(tmp_path / "c.jsonl")]) == 0
    assert "2 items, 0 skipped; 1 share a key token with the claim" in capsys.readouterr().out


def interval(k: int, n: int) -> str:
    low, high = wilson(k, n)
    return f"{k / n:.3f}, Wilson 95% [{low:.3f}, {high:.3f}]"


@pytest.mark.parametrize(
    ("first", "second"), [(False, True), (True, False), (True, True), (False, False)]
)
def test_the_word_sharing_figures_are_read_by_id_with_their_own_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: bool, second: bool
) -> None:
    """Here the non-sharing item is s1 and the sharing one s2; the word-sharing figure has n of 1
    and the overall one n of 2, so the two intervals differ."""
    pytest.importorskip("yaml")
    answer = "The beta value is in pkg/beta_notes.py:5.\nThe alpha value is in pkg/wordy.py:5."
    tree = sharing_tree(tmp_path)
    items, _ = _load("support_control").control_items(tree, answer, "a1")
    assert [i.shares for i in items] == [False, True]
    ruled = {"s1": first, "s2": second}
    _, out = control_run(tmp_path, monkeypatch, "c.jsonl", answer, tree, lambda ids: dict(ruled))
    overall = f"control items 2, ruled supported {first + second} ({interval(first + second, 2)})"
    sharing = f"word-sharing items 1, ruled supported {int(second)} ({interval(second, 1)})"
    assert overall in out and sharing in out
    assert interval(second, 1) != interval(first + second, 2)


def test_a_word_past_the_cut_does_not_make_a_control_item_share_with_its_claim(
    tmp_path: Path,
) -> None:
    pytest.importorskip("yaml")
    spike = _load("support_control")
    tree = tmp_path / "tree"
    (tree / "pkg").mkdir(parents=True)
    far = "q" * (spike.og.MAX_EXCERPT_CHARS + 10) + " alpha"  # `alpha` lies beyond the cut
    lines = [f"alpha cited {i}" if 3 <= i <= 7 else far for i in range(1, 41)]
    (tree / "pkg" / "cut.py").write_text("\n".join(lines) + "\n")
    (item,), _ = spike.control_items(tree, "The alpha value is in pkg/cut.py:5.", "a1")
    assert item.shares is False and "alpha" not in item.excerpt.replace("alpha cited", "")
