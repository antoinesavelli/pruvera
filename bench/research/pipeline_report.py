"""Grading the decomposed research pipeline's results (`bench.research.pipeline`'s `export-answers`,
`disagree` and `report`), with `open_screen`'s own grading, so answers are judged as M9's are.

A results row is one trial (`pipeline`). Its `answer` is an M9 answer by the model label
`pipeline:<claude_model>`, with no load (`Load(0, 0)`). `export_answers` writes the blinded file
`open_judge` reads, and the map from answer id to trial apart (`open_screen.write_answers`); only
answered trials are written. `disagree` lists the trials two judges score differently on
`silent_wrong`, with the unjudged ones, as `open_screen disagree` does, for the hand check.
`report` scores the answered trials with `open_screen.score_all`
(the same judge options) and counts a failed trial as a missing answer, recall 0 and never
`silent_wrong`, then prints `open_screen`'s O2 bar and per-kind table, how many trials failed and
at which step, and, per trial and in total, Claude's cost and tokens and the GPU minutes of each
local step (1a, the lookups, 4a). Several results files (screen and final) are one report; files
whose rows mix prompts, profiles or models are refused. No question text is shown.
Depends on: bench.jsonl, bench.research.{screen_report,open_screen,open_questions}.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bench.jsonl import read_jsonl
from bench.research import open_questions, open_screen, screen_report
from bench.research.open_screen import Load, Trial

Row = dict[str, Any]
LOCAL_STEPS = ("1a", "2", "4a")  # the steps that use the GPU: map, lookups, cross-check
TITLE = "# Open-ended research screen (M9)"
STUDY_KEYS = ("prompts_sha256", "profile", "local_model", "claude_model")


def latest(out: Path) -> list[Row]:
    """A results file's trial rows; a repeated (question, repeat) keeps its last row."""
    found = {(r["question"], int(r["repeat"])): r for r in read_jsonl(out)}
    return [found[k] for k in sorted(found)]


def check_one_study(results: Sequence[Path]) -> None:
    """Refuse results files whose rows mix prompts, profiles or models: one study's answers are
    graded together, and the prompts are frozen (plan decision 5)."""
    seen = {tuple(r.get(k) for k in STUDY_KEYS) for out in results for r in read_jsonl(out)}
    if len(seen) > 1:
        raise open_screen.Refusal(
            f"the results mix {len(seen)} combinations of {', '.join(STUDY_KEYS)}: one study only"
        )


def trial_seconds(row: Row) -> float:
    """Every step's seconds of one trial."""
    return float(sum(s["seconds"] for s in row["steps"]))


def trials_of(out: Path) -> tuple[list[Trial], list[Row], open_questions.QuestionFile]:
    """(trials, the trial rows, the questions) of a results file bound to its questions. A failed
    trial is a trial with no answer; a row of an unknown question is skipped."""
    qfile = open_screen.load_bound(out)
    by_id = {q.id: q for q in qfile.questions}
    trials, rows = [], []
    for row in latest(out):
        if (q := by_id.get(row["question"])) is None:
            continue
        answer = row["answer"] if row["status"] == "answered" else ""
        label = f"pipeline:{row['claude_model']}"
        trials.append(Trial(label, q, int(row["repeat"]), trial_seconds(row), answer, Load(0, 0)))
        rows.append(row)
    return trials, rows, qfile


def export_answers(results: Sequence[Path], answers: Path, mapping: Path) -> int:
    """Write the blinded answers of answered trials and, apart, the map; returns the count."""
    check_one_study(results)
    entries = []
    for out in results:
        trials, rows, _ = trials_of(out)
        entries += [
            (t, out.name) for t, r in zip(trials, rows, strict=True) if r["status"] == "answered"
        ]
    return open_screen.write_answers(entries, answers, mapping)


def disagreements(
    results: Sequence[Path], judgments: Path, tree: Path, judges: Sequence[str]
) -> tuple[list[str], tuple[int, int, int]]:
    """The trials of results files that two judges score differently on `silent_wrong`, and the
    unjudged ones, as `open_screen.compare_trials` lists them (lines, (agree, differ, unjudged))."""
    check_one_study(results)
    trials = [t for out in results for t in trials_of(out)[0]]
    return open_screen.compare_trials(trials, judgments, tree, judges)


def _failures(rows: Sequence[Row]) -> list[str]:
    failed = Counter(r["status"] for r in rows if r["status"] != "answered")
    head = f"{len(rows)} trials, {len(rows) - sum(failed.values())} answered, "
    head += f"{sum(failed.values())} failed (each counts as a missing answer above: recall 0)."
    return [head, "", *screen_report.table(["status", "trials"], sorted(failed.items()))]


def _gpu_minutes(row: Row) -> dict[str, float]:
    """The minutes of each local step of one trial."""
    minutes = dict.fromkeys(LOCAL_STEPS, 0.0)
    for s in row["steps"]:
        if s["kind"] != "claude":
            minutes[s["step"]] += s["seconds"] / 60
    return minutes


def _tokens(row: Row, key: str) -> str:
    """A token count, starred when the row's counts are estimates."""
    return f"{row[key]}" + ("*" if row.get("claude_tokens_estimated") else "")


def _cost_line(row: Row) -> list[object]:
    gpu = _gpu_minutes(row)
    return [
        row["question"], row["repeat"], row["status"], f"{row['claude_cost']:.4f}",
        _tokens(row, "claude_tokens_in"), _tokens(row, "claude_tokens_out"),
        *(f"{gpu[k]:.1f}" for k in LOCAL_STEPS),
    ]  # fmt: skip


def _totals(rows: Sequence[Row]) -> list[object]:
    gpu = [sum(_gpu_minutes(r)[k] for r in rows) for k in LOCAL_STEPS]
    star = "*" if any(r.get("claude_tokens_estimated") for r in rows) else ""
    return [
        "total", len(rows), "", f"{sum(r['claude_cost'] for r in rows):.4f}",
        f"{sum(r['claude_tokens_in'] for r in rows)}{star}",
        f"{sum(r['claude_tokens_out'] for r in rows)}{star}",
        *(f"{m:.1f}" for m in gpu),
    ]  # fmt: skip


def _cost_table(rows: Sequence[Row]) -> list[str]:
    header = ["question", "repeat", "status", "Claude USD", "tokens in", "tokens out"]
    header += [f"GPU min {k}" for k in LOCAL_STEPS]
    body = [_cost_line(r) for r in rows] + [_totals(rows)]
    note = []
    if any(r.get("claude_tokens_estimated") for r in rows):
        note = ["", "* an estimate of 4 characters a token: the call returned no usage."]
    return [*screen_report.table(header, body), *note]


def _unsourced(rows: Sequence[Row]) -> list[str]:
    """The citations of the answers that no finding gave, in total (descriptive, never graded)."""
    cited = sum(r.get("answer_citations", 0) for r in rows)
    new = sum(r.get("answer_unsourced_citations", 0) for r in rows)
    return [f"Citations in the answers that no finding gave: {new} of {cited} (descriptive)."]


def merged(files: Mapping[str, open_questions.QuestionFile]) -> open_questions.QuestionFile:
    """One question file standing for several: the splits joined, the first seed."""
    firsts = list(files.values())
    return open_questions.QuestionFile(
        "+".join(files), firsts[0].seed, tuple(q for f in firsts for q in f.questions)
    )


def report(
    results: Sequence[Path],
    judgments: Path,
    tree: Path,
    judge_model: str,
    support_judge: str | None = None,
) -> str:
    """Score the answered trials as M9 answers and return the Markdown report."""
    check_one_study(results)
    trials: list[Trial] = []
    rows: list[Row] = []
    files: dict[str, open_questions.QuestionFile] = {}
    for out in results:
        t, r, qfile = trials_of(out)
        trials, rows = trials + t, rows + r
        files[qfile.split] = qfile
    scored = open_screen.score_all(trials, judgments, tree, judge_model, support_judge)
    text = open_screen.markdown(merged(files), scored, []).replace(
        TITLE, "# Decomposed research pipeline, M9 questions", 1
    )
    return "\n".join([text, "## Failed trials", "", *_failures(rows), "",
                      "## Claude spend and GPU time", "", *_cost_table(rows), "",
                      "## Citations", "", *_unsourced(rows), ""])  # fmt: skip
