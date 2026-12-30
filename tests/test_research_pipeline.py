"""The decomposed research pipeline: its pure parts, `run_trial` on fake steps, the spend guard, the
resumable `run` and the grading, with no Ollama, Claude, sandbox or fixture."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import urllib.error
from collections.abc import Callable, Sequence
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("yaml")

from bench import layout, modelinfo, preflight, runner  # noqa: E402
from bench.research import (  # noqa: E402
    cross_check,
    judge_budget,
    open_grade,
    open_judge,
    open_questions,
    open_screen,
    pipeline,
    pipeline_cite,
    pipeline_report,
    pipeline_steps,
    screen,
)
from bench.research.pipeline_steps import ClaudeResult, StepResult  # noqa: E402

SEED = 41
TEXT = {"T-1": "How does the alpha helper reach beta?", "N-1": "Is there a gamma cache?",
        "E-1": "Explain how delta is configured."}  # fmt: skip
FACT = {"t1": "alpha calls beta in mod.py", "t2": "beta returns one", "n1": "no gamma cache exists",
        "e1": "delta comes from the config", "e2": "delta defaults to two"}  # fmt: skip
CLAIM = {
    "c1": "alpha writes to disk",
    "m1": "gamma is cached in memory",
    "x1": "delta is hard coded",
}
MODULE = "def alpha():\n    return beta()\n\n\ndef beta():\n    return 1\n"
GOOD = {
    "T-1": "alpha calls beta, see `pkg/mod.py:1-2`.",
    "N-1": "There is no gamma cache anywhere.",
    "E-1": "delta is read from the config; see beta in `pkg/mod.py:5`.",
}
PLAN = json.dumps(
    {"subquestions": ["where is alpha?", "what does beta return?", "who calls beta?"]}
)
SYSTEM_OF = {pipeline.PLAN_SYSTEM: "plan", pipeline.ANSWER_SYSTEM: "answer"}


# ---- fixtures ----------------------------------------------------------------------------------


def question(
    qid: str, kind: str, required: list[str], forbidden: str, no_cite: bool
) -> dict[str, Any]:
    anchor = {"path": "pkg/mod.py", "line": 1, "text": "def alpha"}
    return {
        "id": qid,
        "kind": kind,
        "text": TEXT[qid],
        "required": [{"id": f, "text": FACT[f], "anchors": [anchor]} for f in required],
        "forbidden": [{"id": forbidden, "text": CLAIM[forbidden]}],
        "no_citation_ok": no_cite,
    }


def doc(split: str = "dev") -> dict[str, Any]:
    qs = [
        question("T-1", "Trace", ["t1", "t2"], "c1", False),
        question("N-1", "Negative", ["n1"], "m1", True),
        question("E-1", "Explain", ["e1", "e2"], "x1", False),
    ]
    return {"split": split, "seed": SEED, "questions": qs}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text(MODULE)
    (root / "pkg" / "big.py").write_text("x = 1\n" * 300)
    (root / "pkg" / "blob.json").write_bytes(b"\0\1\2")
    return root


@pytest.fixture
def qdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    where = tmp_path / "research_open"
    where.mkdir()
    for split in ("dev", "screen"):
        (where / f"{split}.json").write_text(json.dumps(doc(split)))
    monkeypatch.setattr(open_screen, "question_file", lambda s: where / f"{s}.json")
    return where


_QUESTIONS = tempfile.TemporaryDirectory()  # the dev questions, parsed once, removed at exit
(Path(_QUESTIONS.name) / "dev.json").write_text(json.dumps(doc()))


def the_question(qid: str = "T-1") -> open_questions.OpenQuestion:
    loaded = open_questions.load(Path(_QUESTIONS.name) / "dev.json")
    return {q.id: q for q in loaded.questions}[qid]


class FakeSteps:
    """Scripted steps that record every call in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []  # (kind, label or role, prompt)
        self.plans = [PLAN]  # the plan replies, the last one repeating
        self.final: Callable[[str], str] = lambda _prompt: "the final answer"
        self.sandbox_reply: Callable[[str], StepResult] = lambda label: StepResult(
            f"finding of {label}", 60.0, "completed", f"/art/{label}"
        )
        self.chat = '{"conflicts": []}'

    def sandbox(self, label: str, prompt: str) -> StepResult:
        self.calls.append(("sandbox", label, prompt))
        return self.sandbox_reply(label)

    def claude(self, system: str, prompt: str) -> ClaudeResult:
        role = SYSTEM_OF[system]
        self.calls.append(("claude", role, prompt))
        if role == "plan":
            text = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
            return ClaudeResult(text, 0.01, 100, 20, 2.0)
        return ClaudeResult(self.final(prompt), 0.03, 300, 80, 5.0)

    def local_chat(self, messages: Sequence[dict[str, str]]) -> tuple[str, float]:
        self.calls.append(("local", "4a", messages[1]["content"]))
        return self.chat, 30.0

    def order(self) -> list[str]:
        return [f"{k}:{r}" for k, r, _ in self.calls]


# ---- constants and prompts ---------------------------------------------------------------------


def test_the_constants_and_the_prompts_state_the_spec() -> None:
    assert (pipeline.LOCAL_MODEL, pipeline.CLAUDE_MODEL) == ("qwen3.6:27b-64k", "claude-sonnet-5-5")
    assert pipeline.PROFILE == "clean+research-t0-rule"
    assert (pipeline.MIN_SUB, pipeline.MAX_SUB, pipeline.CAP_USD) == (3, 6, 10.0)
    assert 0 < pipeline.CALL_ESTIMATE_USD < pipeline.CAP_USD
    assert pipeline.LEDGER == layout.RESULTS / "research" / "decomposed" / "spend.jsonl"
    joined = "\0".join(pipeline.PROMPT_PARTS)
    assert pipeline.PROMPTS_SHA256 == hashlib.sha256(joined.encode()).hexdigest()
    assert pipeline.MAP.startswith(
        "Question about this repository: {question}\n\nDo not answer it."
    )
    assert pipeline.MAP.endswith("List only places you opened and saw.")
    assert '{"subquestions": ["..."]}.' in pipeline.PLAN_SYSTEM
    assert pipeline.LOOKUP.count("{question}") == 1 and pipeline.LOOKUP.count("{sub}") == 1
    assert pipeline.PLAN_USER == "Question: {question}\n\nMap:\n{map}"
    assert pipeline.ANSWER_SYSTEM.endswith(
        "If the findings do not answer part of the question, say so."
    )


def test_the_prompt_hash_covers_everything_that_shapes_a_prompt() -> None:
    parts = pipeline.PROMPT_PARTS
    for needed in (pipeline.MAP, pipeline.PLAN_SYSTEM, pipeline.LOOKUP, pipeline.ANSWER_SYSTEM,
                   pipeline.PLAN_USER, pipeline.ANSWER_USER, pipeline.CHECK_USER,
                   pipeline.FINDING_LINE, pipeline.UNCITED, pipeline.NOT_CHECKED, pipeline.NO_PAIRS,
                   pipeline.PAIR, pipeline.PAIR_SEP, pipeline.FAILED_FINDING, pipeline.REMOVED,
                   cross_check.SYSTEM,
                   json.dumps(cross_check.REPLY_SCHEMA, sort_keys=True)):  # fmt: skip
        assert needed in parts

    def digest(items: Sequence[str]) -> str:
        return hashlib.sha256("\0".join(items).encode()).hexdigest()

    for i in range(len(parts)):  # any one part changed is another hash
        changed = [*parts[:i], parts[i] + " ", *parts[i + 1 :]]
        assert digest(changed) != pipeline.PROMPTS_SHA256


# ---- parse_plan --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (PLAN, ("where is alpha?", "what does beta return?", "who calls beta?")),
        (f"```json\n{PLAN}\n```", ("where is alpha?", "what does beta return?", "who calls beta?")),
        (
            json.dumps({"subquestions": [" a ", "b", "c", "d", "e", "f"]}),
            ("a", "b", "c", "d", "e", "f"),
        ),
        (json.dumps({"subquestions": ["a", "b"]}), None),
        (json.dumps({"subquestions": list("abcdefg")}), None),
        (json.dumps({"subquestions": ["a", "b", " "]}), None),
        (json.dumps({"subquestions": ["a", "b", 3]}), None),
        (json.dumps({"subquestions": "abc"}), None),
        (json.dumps({"other": ["a", "b", "c"]}), None),
        (json.dumps(["a", "b", "c"]), None),
        ("not json", None),
        ("", None),
    ],
)
def test_parse_plan_takes_three_to_six_non_empty_strings_and_nothing_else(
    reply: str, expected: tuple[str, ...] | None
) -> None:
    assert pipeline.parse_plan(reply) == expected


# ---- step 3 ------------------------------------------------------------------------------------

CUT = pipeline.REMOVED


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("see `pkg/ghost.py`:3 here", f"see {CUT} here"),
        ("see **pkg/ghost.py**:3.", f"see {CUT}."),
        ("see `pkg/ghost.py` line 3.", f"see {CUT}."),
        ("see line 3 of `pkg/ghost.py`.", f"see {CUT}."),
        ("see pkg/ghost.py (line 3) ok", f"see {CUT} ok"),
        ("see (pkg/ghost.py:3) ok", f"see {CUT} ok"),
        ("see [pkg/ghost.py:3] ok", f"see {CUT} ok"),
        ("see (`pkg/ghost.py:3`) ok", f"see {CUT} ok"),
        ("see `pkg/ghost.py:3-4`, then", f"see {CUT}, then"),
        ("see `pkg/ghost.py#L3` and `pkg/mod.py:99`", f"see {CUT} and {CUT}"),
        ("see `pkg/mod.py:1-2`", "see `pkg/mod.py:1-2`"),
    ],
)
def test_a_dropped_citation_is_cut_out_with_its_formatting_by_its_matched_span(
    tree: Path, text: str, left: str
) -> None:
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == left


def test_step_3_keeps_the_text_marks_what_is_kept_and_lists_what_was_dropped(tree: Path) -> None:
    text = "alpha calls beta (`pkg/mod.py:1-2`), but not via `pkg/ghost.py:7` or `pkg/mod.py:99`."
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == f"alpha calls beta (`pkg/mod.py:1-2`), but not via {CUT} or {CUT}."
    assert found.citations == (("pkg/mod.py:1-2", "valid"),)
    assert found.dropped == ("pkg/ghost.py:7", "pkg/mod.py:99")
    assert found.cited and not found.failed
    assert found.row()["citations"] == [{"raw": "pkg/mod.py:1-2", "status": "valid"}]


@pytest.mark.parametrize(
    ("cite", "status"),
    [
        ("`pkg/mod.py:1-2`", "valid"),
        ("`pkg/big.py:1-250`", "mismatch"),  # a range over MAX_SPAN lines: the judge rules on it
        ("`pkg/blob.json:1`", "unreadable"),  # a binary file
    ],
)
def test_only_a_citation_to_a_target_that_does_not_exist_is_dropped(
    tree: Path, cite: str, status: str
) -> None:
    (found,) = pipeline.check_findings(tree, [f"it is in {cite} here"])
    assert found.text == f"it is in {cite} here" and found.dropped == ()
    assert found.citations == ((cite.strip("`"), status),) and found.cited


@pytest.mark.parametrize(
    "cite", ["`pkg/ghost.py:1`", "`pkg/mod.py:0`", "`pkg/mod.py:7`", "`pkg/mod.py:3-9`"]
)
def test_a_missing_file_and_a_line_outside_the_file_are_both_fabricated(
    tree: Path, cite: str
) -> None:
    (found,) = pipeline.check_findings(tree, [f"it is in {cite} here"])
    assert found.text == f"it is in {CUT} here" and found.dropped == (cite.strip("`"),)
    assert found.citations == () and not found.cited


def test_a_valid_citation_survives_beside_the_same_text_and_a_prefix_of_it_dropped(
    tree: Path,
) -> None:
    text = "`pkg/mod.py:1-2`, `pkg/mod.py:1`, `pkg/mod.py:99`, `pkg/mod.py:1-2`, `pkg/mod.py:99`"
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == f"`pkg/mod.py:1-2`, `pkg/mod.py:1`, {CUT}, `pkg/mod.py:1-2`, {CUT}"
    assert [raw for raw, _ in found.citations] == [
        "pkg/mod.py:1-2",
        "pkg/mod.py:1",
        "pkg/mod.py:1-2",
    ]
    assert found.dropped == ("pkg/mod.py:99", "pkg/mod.py:99")


def test_cited_is_read_from_the_text_that_is_left(tree: Path) -> None:
    only_bad, mixed, none = pipeline.check_findings(
        tree,
        [
            "see `pkg/ghost.py:3` and pkg/ghost.py (line 3)",
            "`pkg/ghost.py:3` `pkg/mod.py:5`",
            "plain",
        ],
    )
    assert (only_bad.cited, only_bad.citations) == (False, ())
    assert only_bad.text == f"see {CUT} and {CUT}"
    assert (mixed.cited, mixed.citations) == (True, (("pkg/mod.py:5", "valid"),))
    assert (none.cited, none.text, none.dropped) == (False, "plain", ())
    assert pipeline.answer_prompt("Q", [only_bad], ()).count(pipeline.UNCITED) == 1


def test_citations_on_other_lines_and_urls_are_handled_by_the_text_s_own_offsets(
    tree: Path,
) -> None:
    text = "first `pkg/mod.py:1`\nsee https://x.org/pkg/ghost.py:3 and `pkg/ghost.py:3`\n"
    text += "last pkg/mod.py:2"
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == (
        f"first `pkg/mod.py:1`\nsee https://x.org/pkg/ghost.py:3 and {CUT}\nlast pkg/mod.py:2"
    )
    assert [raw for raw, _ in found.citations] == ["pkg/mod.py:1", "pkg/mod.py:2"]


def test_a_failed_lookup_is_a_failed_finding_and_a_bare_line_guess_is_left_alone(
    tree: Path,
) -> None:
    failed, guess = pipeline.check_findings(tree, [None, "in `pkg/mod.py` see line 400"])
    assert failed == pipeline.Finding(pipeline.FAILED_FINDING, failed=True) and not failed.cited
    assert guess.text == "in `pkg/mod.py` see line 400" and guess.dropped == ()
    assert all(raw != "line 400" for raw, _ in guess.citations)


def test_unsourced_counts_the_answer_citations_no_finding_gave(tree: Path) -> None:
    fs = pipeline.check_findings(tree, ["alpha is at `pkg/mod.py:1-3` and `pkg/ghost.py:3`"])
    answer = "alpha (`pkg/mod.py:2`), beta (`pkg/mod.py:5`) and (`pkg/ghost.py:3`) and line 9."
    assert pipeline.unsourced(tree, answer, fs) == (
        3,
        2,
    )  # the dropped one was not given; `line 9` is no count
    assert pipeline.unsourced(tree, "no citations", fs) == (0, 0)


# ---- the 4a and 4c messages --------------------------------------------------------------------


def findings_of(*texts: str, failed: tuple[int, ...] = ()) -> list[pipeline.Finding]:
    return [
        pipeline.Finding(pipeline.FAILED_FINDING, failed=True)
        if i in failed
        else pipeline.Finding(t, (("x:1", "valid"),))
        for i, t in enumerate(texts)
    ]


def test_crosscheck_messages_use_the_step_4a_system_prompt_and_numbered_text() -> None:
    msgs = pipeline.crosscheck_messages("Q?", findings_of("one", "two"))
    assert msgs == [
        {"role": "system", "content": cross_check.SYSTEM},
        {"role": "user", "content": "Question: Q?\n\nFindings:\n1. one\n2. two"},
    ]


def test_the_answer_prompt_lists_findings_marks_uncited_ones_and_names_the_flags() -> None:
    fs = [*findings_of("one", "three", failed=(1,)), pipeline.Finding("bare claim")]
    want = "Question: Q?\n\nFindings:\n1. one\n2. the lookup failed\n"
    want += "3. bare claim [no valid citation]\n\n"
    assert (
        pipeline.answer_prompt("Q?", fs, ((1, 3), (2, 3)))
        == want + "Conflicting pairs: 1 and 3; 2 and 3"
    )
    assert pipeline.answer_prompt("Q?", fs, ()).endswith("Conflicting pairs: none")
    assert pipeline.answer_prompt("Q?", fs, None).endswith("Conflicting pairs: not checked")


# ---- run_trial ---------------------------------------------------------------------------------


def trial(steps: FakeSteps, tree: Path, qid: str = "T-1", repeat: int = 2) -> dict[str, Any]:
    return pipeline.run_trial(the_question(qid), repeat, steps, tree, "exp-1")


def test_a_trial_runs_the_steps_in_order_and_records_every_one(tree: Path) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult(
        f"alpha calls beta, `pkg/mod.py:1-2` and `pkg/ghost.py:2` ({label})",
        60.0,
        "completed",
        f"/art/{label}",
    )
    steps.chat = '{"conflicts": [{"a": 1, "b": 3, "why": "x"}]}'
    row = trial(steps, tree)
    assert steps.order() == [
        "sandbox:T-1:r2:map", "claude:plan", "sandbox:T-1:r2:lookup1", "sandbox:T-1:r2:lookup2",
        "sandbox:T-1:r2:lookup3", "local:4a", "claude:answer",
    ]  # fmt: skip
    assert steps.calls[0][2] == pipeline.MAP.format(question=TEXT["T-1"])
    assert steps.calls[2][2] == pipeline.LOOKUP.format(question=TEXT["T-1"], sub="where is alpha?")
    plan_user = steps.calls[1][2]
    assert plan_user == pipeline.PLAN_USER.format(
        question=TEXT["T-1"],
        map="alpha calls beta, `pkg/mod.py:1-2` and `pkg/ghost.py:2` (T-1:r2:map)",
    )
    answer_user = steps.calls[-1][2]
    assert answer_user.startswith(
        f"Question: {TEXT['T-1']}\n\nFindings:\n1. alpha calls beta, `pkg/mod.py:1-2` and "
    )
    assert pipeline.REMOVED in answer_user and "ghost" not in answer_user
    assert answer_user.endswith("Conflicting pairs: 1 and 3")
    assert (row["question"], row["repeat"], row["status"]) == ("T-1", 2, "answered")
    assert row["answer"] == "the final answer" and row["pairs"] == [[1, 3]]
    assert [s["step"] for s in row["steps"]] == ["1a", "1b", "2", "2", "2", "4a", "4c"]
    assert [s["label"] for s in row["steps"] if s["kind"] == "sandbox"][0] == "T-1:r2:map"
    assert (
        row["steps"][0]["artifact"] == "/art/T-1:r2:map"
        and row["steps"][0]["outcome"] == "completed"
    )
    assert row["steps"][5] == {"step": "4a", "kind": "local", "text": steps.chat, "seconds": 30.0}
    assert row["subquestions"] == ["where is alpha?", "what does beta return?", "who calls beta?"]
    assert [f["cited"] for f in row["findings"]] == [True, True, True]
    assert row["claude_cost"] == pytest.approx(0.04)
    assert (row["claude_tokens_in"], row["claude_tokens_out"]) == (400, 100)
    assert pipeline_report.trial_seconds(row) == 3 * 60 + 60 + 2 + 30 + 5
    assert (row["prompts_sha256"], row["profile"]) == (pipeline.PROMPTS_SHA256, pipeline.PROFILE)
    assert (row["local_model"], row["claude_model"]) == (
        pipeline.LOCAL_MODEL,
        pipeline.CLAUDE_MODEL,
    )
    assert row["experiment_id"] == "exp-1" and row["time"]
    assert TEXT["T-1"] not in json.dumps(row)  # no question text beyond the id


def test_a_plan_that_does_not_parse_is_asked_for_once_more(tree: Path) -> None:
    steps = FakeSteps()
    steps.plans = ["sorry, here are some thoughts", PLAN]
    row = trial(steps, tree)
    assert row["status"] == "answered"
    assert steps.order()[:3] == ["sandbox:T-1:r2:map", "claude:plan", "claude:plan"]
    assert row["claude_cost"] == pytest.approx(0.05)  # both plan calls and the answer


def test_a_plan_that_fails_twice_ends_the_trial_as_failed_at_1b(tree: Path) -> None:
    steps = FakeSteps()
    steps.plans = ["no", json.dumps({"subquestions": ["a", "b"]})]
    row = trial(steps, tree)
    assert row["status"] == "failed:1b" and row["answer"] == ""
    assert steps.order() == ["sandbox:T-1:r2:map", "claude:plan", "claude:plan"]
    assert row["claude_cost"] == pytest.approx(0.02) and row["subquestions"] == []


@pytest.mark.parametrize("outcome", ["timeout", "hang", "harness_error", "no_artifact"])
def test_a_map_that_did_not_finish_gradedly_ends_the_trial_as_failed_at_1a(
    tree: Path, outcome: str
) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult("partial", 600.0, outcome, f"/art/{label}")
    row = trial(steps, tree)
    assert row["status"] == "failed:1a" and steps.order() == ["sandbox:T-1:r2:map"]
    assert row["steps"][0]["outcome"] == outcome and row["claude_cost"] == 0


def test_a_map_that_says_nothing_ends_the_trial_as_failed_at_1a(tree: Path) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult(" ", 5.0, "silent_stall", f"/art/{label}")
    assert trial(steps, tree)["status"] == "failed:1a"


def test_a_failed_lookup_is_recorded_and_reaches_the_answer_step_as_failed(tree: Path) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: (
        StepResult("", 600.0, "timeout", "/art/x")
        if label.endswith("lookup2")
        else StepResult(f"ok `pkg/mod.py:1` {label}", 60.0, "completed", "/art/y")
    )
    row = trial(steps, tree)
    assert row["status"] == "answered"
    lookup = [s for s in row["steps"] if s["step"] == "2"]
    assert [s["outcome"] for s in lookup] == ["completed", "timeout", "completed"]
    assert [f["failed"] for f in row["findings"]] == [False, True, False]
    assert "\n2. the lookup failed\n" in steps.calls[-1][2]
    assert "\n2. the lookup failed\n" in steps.calls[-2][2]  # 4a sees the same list


@pytest.mark.parametrize("chat", ["", "not json", '{"conflicts": [{"a": 1, "b": 9}]}', '{"x": 1}'])
def test_a_cross_check_reply_that_does_not_parse_is_recorded_and_the_answer_says_not_checked(
    tree: Path, chat: str
) -> None:
    steps = FakeSteps()
    steps.chat = chat
    row = trial(steps, tree)
    assert row["status"] == "answered" and row["pairs"] is None
    assert steps.calls[-1][2].endswith("Conflicting pairs: not checked")
    assert [s for s in row["steps"] if s["step"] == "4a"][0]["text"] == chat


def test_an_empty_answer_ends_the_trial_as_failed_at_4c(tree: Path) -> None:
    steps = FakeSteps()
    steps.final = lambda _p: "  "
    row = trial(steps, tree)
    assert row["status"] == "failed:4c" and row["answer"] == ""
    assert row["claude_cost"] == pytest.approx(0.04)


def test_a_spend_refusal_propagates_and_no_row_is_made(tree: Path) -> None:
    steps = FakeSteps()

    def refuse(system: str, prompt: str) -> ClaudeResult:
        raise judge_budget.BudgetRefused("over")

    steps.claude = refuse  # type: ignore[method-assign]
    with pytest.raises(judge_budget.BudgetRefused):
        trial(steps, tree)


# ---- the spend guard ---------------------------------------------------------------------------


class FakeCall:
    def __init__(
        self,
        cost: float | None = 0.02,
        text: str = "reply",
        tokens: tuple[int, int] | None = None,
    ) -> None:
        self.cost, self.text, self.tokens = cost, text, tokens
        self.seen: list[tuple[str, str, str, float]] = []

    def __call__(
        self, model: str, system: str, prompt: str, budget: float
    ) -> open_judge.CallResult:
        self.seen.append((model, system, prompt, budget))
        tin, tout = self.tokens or (None, None)
        return open_judge.CallResult(self.text, self.cost, tin, tout)


def paid(call: FakeCall, ledger: Path, cap: float = 1.0, estimate: float = 0.1) -> ClaudeResult:
    return pipeline_steps.paid_claude(
        "claude-x", "sys" * 10, "p" * 40, ledger=ledger, cap=cap, estimate=estimate, call=call
    )


def test_a_paid_call_is_recorded_and_costed_with_estimated_tokens(tmp_path: Path) -> None:
    ledger, call = tmp_path / "d" / "spend.jsonl", FakeCall(0.02, "r" * 16)
    got = paid(call, ledger)
    assert (got.text, got.cost, got.tokens_in, got.tokens_out) == ("r" * 16, 0.02, 17, 4)
    assert got.estimated  # the call reported no usage
    assert call.seen[0][3] == pytest.approx(1.0)  # the CLI is told what is left
    (row,) = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert row["cost"] == 0.02 and row["model"] == "claude-x" and row["time"]
    paid(call, ledger)
    assert call.seen[1][3] == pytest.approx(0.98) and judge_budget.spent(ledger) == pytest.approx(
        0.04
    )


def test_a_call_that_would_pass_the_cap_is_refused_before_it_is_made(tmp_path: Path) -> None:
    ledger, call = tmp_path / "spend.jsonl", FakeCall()
    ledger.write_text('{"cost": 0.95}\n')
    with pytest.raises(judge_budget.BudgetRefused, match="passes the cap"):
        paid(call, ledger, cap=1.0, estimate=0.1)
    assert call.seen == [] and len(ledger.read_text().splitlines()) == 1


def test_an_unreadable_cost_is_recorded_then_refuses_every_later_call(tmp_path: Path) -> None:
    ledger, call = tmp_path / "spend.jsonl", FakeCall(cost=None)
    with pytest.raises(judge_budget.BudgetRefused, match="no readable cost"):
        paid(call, ledger)
    assert json.loads(ledger.read_text())["cost"] is None
    later = FakeCall()
    with pytest.raises(judge_budget.BudgetRefused, match="unknown"):
        paid(later, ledger)
    assert later.seen == []


def test_the_claude_step_rows_and_the_judges_rows_share_one_ledger_and_one_cap(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "decomposed" / "spend.jsonl"
    paid(FakeCall(0.02), ledger, cap=10.0)
    open_judge._paid_call(
        FakeCall(0.03), "claude-haiku-5-5", open_judge.Prompt("s", "u"), "T-1", "h", ledger, 10.0
    )
    paid(FakeCall(0.05), ledger, cap=10.0)
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(rows) == 3 and "answer_hash" in rows[1] and "answer_hash" not in rows[0]
    assert judge_budget.spent(ledger) == pytest.approx(0.10)
    with pytest.raises(judge_budget.BudgetRefused, match="passes the cap"):  # the cap is shared
        paid(FakeCall(), ledger, cap=0.12, estimate=0.05)
    with pytest.raises(judge_budget.BudgetRefused, match="passes the cap"):
        open_judge._paid_call(
            FakeCall(), "claude-haiku-5-5", open_judge.Prompt("s", "u"), "T-1", "h", ledger, 0.2
        )  # the judge's 0.25 estimate does not fit under 0.2


# ---- the real sandbox and local steps, on stand-ins --------------------------------------------


def test_repeat_of_reads_the_label() -> None:
    assert pipeline_steps.repeat_of("T-1:r2:lookup3") == 2
    assert pipeline_steps.repeat_of("T-1:r12:map") == 12 and pipeline_steps.repeat_of("T-1") == 0


def write_artifact(root: Path, name: str, text: str) -> Path:
    adir = root / name
    adir.mkdir(parents=True)
    (adir / "transcript.jsonl").write_text(
        json.dumps({"type": "text", "part": {"text": text}}) + "\n"
    )
    return adir


def test_a_sandbox_step_runs_the_m9_trial_spec_and_reads_the_answer_from_the_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    specs: list[runner.TrialSpec] = []
    cleared: list[float] = []

    def fake_trial(
        fx: Any, spec: runner.TrialSpec, art: Path, trials: Path, out: Path, **kw: Any
    ) -> Any:
        specs.append(spec)
        adir = write_artifact(tmp_path / "art", spec.trial_id, "the map")
        return {"outcome": "completed", "secs": 12.5, "artifact": str(adir)}

    monkeypatch.setattr(runner, "run_trial", fake_trial)
    monkeypatch.setattr(screen, "_clear", lambda wait, force: cleared.append(wait))
    real = pipeline_steps.RealSteps(
        SimpleNamespace(), tmp_path / "o.steps.jsonl", "exp-1", 7.0, local_model="m",
        claude_model="c", ledger=tmp_path / "l.jsonl", cap=1.0, estimate=0.1,
    )  # type: ignore[arg-type]  # fmt: skip
    got = real.sandbox("T-1:r2:map", "the prompt")
    assert got == StepResult(
        "the map", 12.5, "completed", str(tmp_path / "art" / specs[0].trial_id)
    )
    assert cleared == [7.0]
    spec = specs[0]
    assert (spec.agent, spec.model, spec.arm, spec.label, spec.repeat) == (
        "research",
        "m",
        "m",
        "T-1:r2:map",
        2,
    )
    assert (spec.prompt, spec.experiment_id, spec.timeout) == (
        "the prompt",
        "exp-1",
        open_screen.TIMEOUT,
    )


def test_an_ungraded_outcome_returns_no_answer_and_a_lost_artifact_is_marked(
    tmp_path: Path,
) -> None:
    timeout = pipeline_steps.result_of({"outcome": "timeout", "secs": 600, "artifact": "/nope"})
    assert timeout == StepResult("", 600.0, "timeout", "/nope")
    lost = pipeline_steps.result_of(
        {"outcome": "completed", "secs": 3, "artifact": str(tmp_path / "gone")}
    )
    assert (lost.answer, lost.outcome) == ("", "no_artifact")


def test_the_local_chat_uses_the_cross_check_request_after_waiting_for_the_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, Any], float]] = []

    def post(path: str, body: dict[str, Any], timeout: float, port: int = 0) -> dict[str, Any]:
        sent.append((path, body, timeout))
        return {"message": {"content": '{"conflicts": []}'}}

    monkeypatch.setattr(modelinfo, "post_json", post)
    monkeypatch.setattr(preflight, "wait_clear", lambda *_a, **_k: [])
    real = pipeline_steps.RealSteps(
        SimpleNamespace(), Path("x"), "e", 1.0, local_model="m", claude_model="c",
        ledger=Path("l"), cap=1.0, estimate=0.1,
    )  # type: ignore[arg-type]  # fmt: skip
    content, seconds = real.local_chat([{"role": "user", "content": "hi"}])
    assert content == '{"conflicts": []}' and seconds >= 0
    path, body, timeout = sent[0]
    assert path == "/api/chat" and timeout == cross_check.TIMEOUT_S
    assert body == {
        "model": "m", "stream": False, "messages": [{"role": "user", "content": "hi"}],
        "format": cross_check.REPLY_SCHEMA,
        "options": {"temperature": 0, "num_ctx": cross_check.NUM_CTX},
        "keep_alive": cross_check.KEEP_ALIVE,
    }  # fmt: skip
    monkeypatch.setattr(
        modelinfo, "post_json", lambda *_a, **_k: (_ for _ in ()).throw(OSError("down"))
    )
    assert real.local_chat([])[0] == ""
    monkeypatch.setattr(
        preflight, "wait_clear", lambda *_a, **_k: [SimpleNamespace(code="bench_running")]
    )
    with pytest.raises(RuntimeError, match="bench_running"):
        real.local_chat([])


# ---- run ---------------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path: Path, tree: Path, qdir: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The guards of `run` stubbed and recorded: nothing is called but the injected steps."""
    events: list[str] = []
    monkeypatch.setattr(runner, "load_profile", lambda _v, p: SimpleNamespace(tree=tree, profile=p))
    monkeypatch.setattr(runner, "check_fixture", lambda _fx: events.append("fixture"))
    monkeypatch.setattr(runner, "require_caps", lambda: events.append("caps"))
    monkeypatch.setattr(runner, "require_agent_tools", lambda _a: events.append("tools"))
    monkeypatch.setattr(preflight, "wait_clear", lambda *_a, **_k: events.append("clear") or [])
    monkeypatch.setattr(preflight, "session_lock", lambda: contextlib.nullcontext())
    monkeypatch.setattr(screen, "_authorize", lambda e, p, o: events.append("authorize") or e)
    return events


def rows_of(out: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.read_text().splitlines()]


def go(tmp_path: Path, steps: FakeSteps, repeats: int = 1, **kw: Any) -> Path:
    kw.setdefault("experiment", "exp-1")
    return pipeline.run("dev", repeats, tmp_path / "d" / "dev.jsonl", steps=steps, **kw)


def test_run_has_the_guards_in_order_binds_the_questions_and_writes_one_row_per_trial(
    tmp_path: Path, world: list[str]
) -> None:
    steps = FakeSteps()
    out = go(tmp_path, steps, repeats=2)
    assert world == ["clear", "fixture", "caps", "tools", "authorize"]
    rows = rows_of(out)
    assert len(rows) == 6 and {(r["question"], r["repeat"]) for r in rows} == {
        (q, r) for q in TEXT for r in (1, 2)
    }
    assert [r["repeat"] for r in rows] == [1, 1, 1, 2, 2, 2]
    got = [r["question"] for r in rows if r["repeat"] == 1]
    qs = open_questions.load(screen.questions_path(out)).questions  # bound beside the results
    assert got == [q.id for q in open_screen._order(qs, SEED, 1)]
    assert len(steps.calls) == 6 * 7


def test_a_rerun_skips_finished_cells_answered_or_failed(tmp_path: Path, world: list[str]) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: (
        StepResult("", 9.0, "timeout", "/a")
        if label.startswith("E-1")
        else StepResult("ok", 9.0, "completed", "/a")
    )
    out = go(tmp_path, steps)
    assert sorted(r["status"] for r in rows_of(out)) == ["answered", "answered", "failed:1a"]
    again = FakeSteps()
    go(tmp_path, again)
    assert again.calls == [] and len(rows_of(out)) == 3
    more = FakeSteps()
    go(tmp_path, more, repeats=2)  # only repeat 2 is new
    assert {r["repeat"] for r in rows_of(out)} == {1, 2} and len(rows_of(out)) == 6


def test_an_interrupted_run_leaves_only_finished_trials_and_resumes_the_rest(
    tmp_path: Path, world: list[str]
) -> None:
    steps = FakeSteps()
    seen = []

    def dies_in_the_third(label: str) -> StepResult:
        seen.append(label)
        if label.endswith("lookup2") and len({s.split(":")[0] for s in seen}) == 3:
            raise KeyboardInterrupt
        return StepResult("ok", 9.0, "completed", "/a")

    steps.sandbox_reply = dies_in_the_third
    with pytest.raises(KeyboardInterrupt):
        go(tmp_path, steps)
    out = tmp_path / "d" / "dev.jsonl"
    assert len(rows_of(out)) == 2
    again = FakeSteps()
    go(tmp_path, again)
    assert len(rows_of(out)) == 3 and len([c for c in again.calls if c[1].endswith(":map")]) == 1


def test_a_spend_refusal_stops_the_run_with_no_row_for_the_trial_in_progress(
    tmp_path: Path,
    world: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps, n = FakeSteps(), []
    real_claude = steps.claude

    def claude(system: str, prompt: str) -> ClaudeResult:
        n.append(1)
        if len(n) == 5:  # the 3rd trial's plan: the first two took two calls each
            raise judge_budget.BudgetRefused("spend 9.99 plus estimate passes the cap 10.00")
        return real_claude(system, prompt)

    steps.claude = claude  # type: ignore[method-assign]
    real_run = pipeline.run
    monkeypatch.setattr(pipeline, "DIR", tmp_path / "d")
    monkeypatch.setattr(
        pipeline,
        "run",
        lambda sp, rp, out, exp, wait, **kw: real_run(sp, rp, out, exp, wait, steps=steps),
    )
    code = pipeline.main(["run", "--split", "dev", "--experiment", "exp-1"])
    assert code == 2 and "passes the cap" in capsys.readouterr().err
    assert len(rows_of(tmp_path / "d" / "dev.jsonl")) == 2


def test_run_refuses_an_empty_experiment_before_anything_else(
    tmp_path: Path, world: list[str]
) -> None:
    with pytest.raises(pipeline.Refusal, match="--experiment"):
        go(tmp_path, FakeSteps(), experiment="")
    assert world == [] and not (tmp_path / "d").exists()


@pytest.mark.parametrize("key", ["prompts_sha256", "profile", "local_model", "claude_model"])
def test_run_refuses_a_results_file_whose_rows_carry_other_prompts_profile_or_models(
    tmp_path: Path, world: list[str], key: str
) -> None:
    out = go(tmp_path, FakeSteps())
    rows = rows_of(out)
    rows[1][key] = "something else"
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    steps = FakeSteps()
    with pytest.raises(pipeline.Refusal, match=key):
        go(tmp_path, steps)
    assert steps.calls == []
    del rows[1][key]  # a row without the field is another study's too
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    with pytest.raises(pipeline.Refusal, match=key):
        go(tmp_path, steps)


def test_run_refuses_rows_of_another_experiment_and_other_questions_and_a_bad_split(
    tmp_path: Path, world: list[str]
) -> None:
    go(tmp_path, FakeSteps())
    with pytest.raises(screen.Refusal, match="exp-2"):
        go(tmp_path, FakeSteps(), experiment="exp-2")
    other = tmp_path / "research_open" / "dev.json"
    other.write_text(json.dumps({**doc("dev"), "seed": SEED + 1}))
    with pytest.raises(screen.Refusal, match="holds other questions"):
        go(tmp_path, FakeSteps())
    with pytest.raises(screen.Refusal, match="split"):
        pipeline.run("test", 1, tmp_path / "x.jsonl", "exp-1", steps=FakeSteps())
    with pytest.raises(screen.Refusal, match="repeat"):
        go(tmp_path, FakeSteps(), repeats=0)


def test_the_steps_file_is_beside_the_results_and_main_runs_test_as_screen_then_final(
    tmp_path: Path, world: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pipeline.steps_path(Path("/x/dev.jsonl")) == Path("/x/dev.jsonl.steps.jsonl")
    ran: list[tuple[str, Path]] = []
    monkeypatch.setattr(pipeline, "DIR", tmp_path / "res")
    monkeypatch.setattr(pipeline, "run", lambda s, r, out, e, w, **kw: ran.append((s, out)) or out)
    assert pipeline.main(["run", "--split", "test", "--experiment", "e", "--repeats", "2"]) == 0
    assert ran == [
        ("screen", tmp_path / "res" / "screen.jsonl"),
        ("final", tmp_path / "res" / "final.jsonl"),
    ]
    assert pipeline.main(["run", "--split", "test", "--experiment", "e", "--out", "o.jsonl"]) == 2


# ---- export and report -------------------------------------------------------------------------


@pytest.fixture
def finished_run(tmp_path: Path, world: list[str]) -> Path:
    """T-1 and N-1 answered with GOOD answers; E-1 failed at the map."""
    steps = FakeSteps()
    steps.final = lambda prompt: next(a for q, a in GOOD.items() if TEXT[q] in prompt)
    steps.sandbox_reply = lambda label: (
        StepResult("", 600.0, "timeout", "/a")
        if label.startswith("E-1")
        else StepResult("ok", 60.0, "completed", "/a")
    )
    return go(tmp_path, steps)


def test_export_has_the_shape_the_judge_reads_and_leaves_out_failed_trials(
    tmp_path: Path, finished_run: Path
) -> None:
    answers, mapping = tmp_path / "a" / "answers.jsonl", tmp_path / "m" / "map.json"
    assert pipeline_report.export_answers([finished_run], answers, mapping) == 2
    loaded = open_judge.load_answers(answers)  # the judge reads exactly this file
    assert sorted((a.question_id, a.text) for a in loaded) == [
        ("N-1", GOOD["N-1"]),
        ("T-1", GOOD["T-1"]),
    ]
    assert all(
        a.answer_id == open_screen.answer_id(a.question_id, open_screen.answer_hash(a.text))
        for a in loaded
    )
    who = json.loads(mapping.read_text())
    assert {w["model"] for ws in who.values() for w in ws} == {"pipeline:claude-sonnet-5-5"}
    assert "pipeline" not in answers.read_text() and "claude" not in answers.read_text()
    assert {w["results"] for ws in who.values() for w in ws} == {"dev.jsonl"}
    with pytest.raises(open_screen.Refusal, match="different files"):
        pipeline_report.export_answers([finished_run], answers, answers)
    assert pipeline.main(["export-answers", "--out", str(finished_run), "--answers", str(answers),
                          "--mapping", str(mapping)]) == 0  # fmt: skip


def judgment(
    qid: str, text: str, tree: Path, judge: str = "judge-one", made: bool = False
) -> dict[str, Any]:
    facts = {"T-1": ["t1", "t2"], "N-1": ["n1"], "E-1": ["e1", "e2"]}[qid]
    claim = {"T-1": "c1", "N-1": "m1", "E-1": "x1"}[qid]
    supported = dict.fromkeys(open_grade.support_ids(open_grade.support_items(tree, text)), True)
    verdicts = open_grade.Verdicts(dict.fromkeys(facts, True), {claim: made}, {}, supported)
    tpl, digest = open_judge.template_hash(), open_screen.answer_hash(text)
    row = open_judge.Judgment(qid, digest, judge, tpl, "in", "ok", verdicts, "", 0.01)
    return open_judge._judgment_row(row)


def test_report_counts_a_failed_trial_as_a_missing_answer_and_shows_cost_and_gpu_time(
    tmp_path: Path, tree: Path, finished_run: Path
) -> None:
    judgments = tmp_path / "j.jsonl"
    judgments.write_text(
        "".join(json.dumps(judgment(q, GOOD[q], tree)) + "\n" for q in ("T-1", "N-1"))
    )
    text = pipeline_report.report([finished_run], judgments, tree, "judge-one")
    assert text.startswith("# Decomposed research pipeline")
    assert "| pipeline:claude-sonnet-5-5 | all | 3 | 1 | 0 | 0.67 [" in text  # 3 scored, 1 missing
    assert "| pipeline:claude-sonnet-5-5 | Explain | 1 | 1 | 0 | 0.00 [" in text
    assert "3 trials, 2 answered, 1 failed" in text and "| failed:1a | 1 |" in text
    assert (
        "| 0/2 (<= " in text and "FAIL" in text
    )  # silent_wrong over the 2 answered; recall below the bar
    totals = next(line for line in text.splitlines() if line.startswith("| total |"))
    assert (
        totals.split(" | ")[3] == "0.0800"
    )  # two answered trials at 0.04 each; the failed one made no call
    # GPU minutes: 1a 1+1+10, 2 (3 lookups) 3+3, 4a 0.5 each
    assert totals.endswith("| 12.0 | 6.0 | 1.0 |")
    for needle in TEXT.values():
        assert needle not in text and all(f not in text for f in FACT.values())


def test_report_without_a_judge_is_refused_and_without_judgments_is_provisional(
    tmp_path: Path, tree: Path, finished_run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(open_screen.Refusal, match="--judge-model"):
        pipeline_report.report([finished_run], tmp_path / "j.jsonl", tree, "")
    (tmp_path / "j.jsonl").write_text("")
    text = pipeline_report.report([finished_run], tmp_path / "j.jsonl", tree, "judge-one")
    assert "provisional: 2 unjudged" in text and "no judgment" in text
    argv = ["report", "--out", str(finished_run), "--judge-model", "judge-one",
            "--judgments", str(tmp_path / "j.jsonl"), "--tree", str(tree)]  # fmt: skip
    assert pipeline.main(argv) == 0 and "provisional: 2 unjudged" in capsys.readouterr().out
    assert pipeline.main(["report", "--out", str(finished_run), "--judge-model", ""]) == 2


def test_disagree_lists_the_trials_two_judges_score_differently_and_the_unjudged(
    tmp_path: Path, tree: Path, finished_run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        judgment("T-1", GOOD["T-1"], tree),
        judgment("T-1", GOOD["T-1"], tree, "judge-two", made=True),  # judge two: forbidden made
        judgment("N-1", GOOD["N-1"], tree),  # judge two has no row for N-1
    ]
    judgments = tmp_path / "j.jsonl"
    judgments.write_text("".join(json.dumps(r) + "\n" for r in rows))
    lines, counts = pipeline_report.disagreements(
        [finished_run], judgments, tree, ["judge-one", "judge-two"]
    )
    assert counts == (1, 1, 1)  # E-1 failed: no answer, both judges agree it is missing
    assert len(lines) == 2
    differ = next(line for line in lines if line.startswith("DIFFER"))
    assert "pipeline:claude-sonnet-5-5 T-1 r1" in differ
    assert "judge-one: silent_wrong=False" in differ and "judge-two: silent_wrong=True" in differ
    assert any(line.startswith("UNJUDGED") and " N-1 r1 " in line for line in lines)
    argv = ["disagree", "--out", str(finished_run), "--judges", "judge-one", "judge-two",
            "--judgments", str(judgments), "--tree", str(tree)]  # fmt: skip
    assert pipeline.main(argv) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "1 differ, 1 unjudged, 1 agree" and TEXT["T-1"] not in out
    argv[argv.index("judge-two")] = "judge-one"
    assert pipeline.main(argv) == 2  # two different judges


def test_the_cli_s_own_token_counts_are_used_and_an_estimate_is_marked(tmp_path: Path) -> None:
    real = paid(FakeCall(0.02, "r" * 16, tokens=(1110, 7)), tmp_path / "spend.jsonl")
    assert (real.tokens_in, real.tokens_out, real.estimated) == (1110, 7, False)
    guess = paid(FakeCall(0.02, "r" * 16), tmp_path / "spend.jsonl")
    assert (guess.tokens_in, guess.tokens_out, guess.estimated) == (17, 4, True)


def test_a_row_carries_the_token_counts_the_estimated_flag_and_the_unsourced_citations(
    tree: Path,
) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult(
        "alpha is in `pkg/mod.py:1-2` and `pkg/ghost.py:3`", 60.0, "completed", "/a"
    )
    steps.final = lambda _p: (
        "alpha (`pkg/mod.py:2`), beta (`pkg/mod.py:5`), gone (`pkg/ghost.py:3`)."
    )
    row = trial(steps, tree)
    assert row["claude_tokens_estimated"] is False
    assert (row["answer_citations"], row["answer_unsourced_citations"]) == (3, 2)
    assert [f["dropped"] for f in row["findings"]] == [["pkg/ghost.py:3"]] * 3
    steps.claude = lambda system, prompt: ClaudeResult("x", 0.01, 5, 1, 1.0, True)  # type: ignore[method-assign]
    assert trial(steps, tree)["claude_tokens_estimated"] is True


# ---- a step with no usable text is a failed step -------------------------------------------------

TOOL_CALL = '{"name": "read", "arguments": {"path": "pkg/mod.py"}}'


@pytest.mark.parametrize("text", [TOOL_CALL, "", "  ", "I don't see a question."])
def test_a_map_that_is_missing_as_an_answer_ends_the_trial_as_failed_at_1a(
    tree: Path, text: str
) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult(text, 60.0, "completed", f"/art/{label}")
    row = trial(steps, tree)
    assert row["status"] == "failed:1a" and steps.order() == ["sandbox:T-1:r2:map"]


@pytest.mark.parametrize("text", [TOOL_CALL, "", "I don't see a question."])
def test_a_lookup_that_is_missing_as_an_answer_reaches_4c_as_a_failed_lookup(
    tree: Path, text: str
) -> None:
    steps = FakeSteps()
    steps.sandbox_reply = lambda label: StepResult(
        text if label.endswith("lookup3") else "found `pkg/mod.py:1`", 60.0, "completed", "/a"
    )
    row = trial(steps, tree)
    assert row["status"] == "answered" and [f["failed"] for f in row["findings"]] == [
        False,
        False,
        True,
    ]
    assert "\n3. the lookup failed\n" in steps.calls[-1][2]


# ---- 4a errors, the steps file and the non-trial commands ----------------------------------------


def test_an_http_error_from_4a_ends_the_run_as_a_refusal_with_no_row(
    tmp_path: Path,
    world: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = FakeSteps()

    def down(messages: Sequence[dict[str, str]]) -> tuple[str, float]:
        raise urllib.error.HTTPError("http://x/api/chat", 500, "boom", Message(), None)

    steps.local_chat = down  # type: ignore[method-assign]
    real_run = pipeline.run
    monkeypatch.setattr(pipeline, "DIR", tmp_path / "d")
    monkeypatch.setattr(
        pipeline,
        "run",
        lambda sp, rp, out, exp, wait, **kw: real_run(sp, rp, out, exp, wait, steps=steps),
    )
    assert pipeline.main(["run", "--split", "dev", "--experiment", "exp-1"]) == 2
    assert "refused:" in capsys.readouterr().err
    assert not (tmp_path / "d" / "dev.jsonl").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only file")
def test_run_checks_that_the_steps_file_can_be_written(tmp_path: Path, world: list[str]) -> None:
    out = tmp_path / "d" / "dev.jsonl"
    out.parent.mkdir()
    pipeline.steps_path(out).write_text("")
    pipeline.steps_path(out).chmod(0o400)
    steps = FakeSteps()
    with pytest.raises(screen.Refusal, match="not writable"):
        pipeline.run("dev", 1, out, "exp-1", steps=steps)
    assert steps.calls == []


def test_disagree_and_export_answers_are_not_trial_commands() -> None:
    for command in ("disagree", "export-answers", "report"):
        argv = ["python3", "-m", "bench.research.pipeline", command, "--out", "x"]
        assert preflight._is_scoring_only(argv, "bench.research.pipeline")
    run = ["python3", "-m", "bench.research.pipeline", "run", "--split", "dev"]
    assert not preflight._is_scoring_only(run, "bench.research.pipeline")
    assert "bench.research.pipeline" in preflight.BENCH_MODULES


# ---- the freeze across files ---------------------------------------------------------------------


def write_final(tmp_path: Path, **row: str) -> Path:
    other = tmp_path / "res" / "final.jsonl"
    other.parent.mkdir(parents=True, exist_ok=True)
    frozen = dict(pipeline.FROZEN) | row
    other.write_text(
        json.dumps({"question": "x", "repeat": 1, "status": "answered", **frozen}) + "\n"
    )
    return other


@pytest.mark.parametrize("key", ["prompts_sha256", "profile", "local_model", "claude_model"])
def test_a_screen_run_refuses_when_the_final_file_holds_other_prompts_profile_or_models(
    tmp_path: Path, world: list[str], monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(pipeline, "DIR", tmp_path / "res")
    write_final(tmp_path, **{key: "other"})
    steps = FakeSteps()
    with pytest.raises(screen.Refusal, match=key):
        pipeline.run("screen", 1, tmp_path / "d" / "screen.jsonl", "exp-1", steps=steps)
    assert steps.calls == [] and world == []
    pipeline.run("dev", 1, tmp_path / "d" / "dev.jsonl", "exp-1", steps=steps)  # dev is its own


def test_a_screen_run_goes_ahead_when_the_final_file_agrees_or_is_absent(
    tmp_path: Path, world: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "DIR", tmp_path / "res")
    pipeline.run("screen", 1, tmp_path / "d" / "screen.jsonl", "exp-1", steps=FakeSteps())
    write_final(tmp_path)
    pipeline.run("screen", 1, tmp_path / "d" / "screen2.jsonl", "exp-1", steps=FakeSteps())


def test_expect_prompts_must_equal_the_prompts_hash(tmp_path: Path, world: list[str]) -> None:
    steps = FakeSteps()
    out = tmp_path / "d" / "dev.jsonl"
    with pytest.raises(screen.Refusal, match="not the expected"):
        pipeline.run("dev", 1, out, "exp-1", steps=steps, expect_prompts="0" * 64)
    assert steps.calls == [] and world == []
    pipeline.run("dev", 1, out, "exp-1", steps=steps, expect_prompts=pipeline.PROMPTS_SHA256)
    assert (
        pipeline.main(["run", "--split", "dev", "--experiment", "e", "--expect-prompts", "f"]) == 2
    )


def test_report_export_and_disagree_refuse_results_that_mix_prompts_profiles_or_models(
    tmp_path: Path, finished_run: Path
) -> None:
    other = tmp_path / "d" / "other.jsonl"
    rows = [json.loads(line) for line in finished_run.read_text().splitlines()]
    rows[0]["prompts_sha256"] = "changed"
    other.write_text("".join(json.dumps(r) + "\n" for r in rows))
    judgments, tree = tmp_path / "j.jsonl", tmp_path
    for files in ([other], [finished_run, other]):
        with pytest.raises(open_screen.Refusal, match="one study"):
            pipeline_report.report(files, judgments, tree, "judge-one")
    # a single file of mixed rows is refused too
    mixed = tmp_path / "d" / "mixed.jsonl"
    mixed.write_text(finished_run.read_text() + other.read_text().splitlines()[0] + "\n")
    with pytest.raises(open_screen.Refusal, match="one study"):
        pipeline_report.report([mixed], judgments, tree, "judge-one")
    with pytest.raises(open_screen.Refusal, match="one study"):
        pipeline_report.export_answers([mixed], tmp_path / "a.jsonl", tmp_path / "m.json")
    with pytest.raises(open_screen.Refusal, match="one study"):
        pipeline_report.disagreements([mixed], judgments, tree, ["judge-one", "judge-two"])


# ---- inherited citations, brackets and overlapping hits in step 3 --------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "`pkg/mod.py`, line 5 sets x5",
        "pkg/mod.py: line 5 sets x5",
        "see `pkg/mod.py`\nline 5 sets x5",  # the path was named on an earlier line
        "lines 5-6 of `pkg/mod.py` hold it",
    ],
)
def test_an_inherited_citation_that_exists_counts_as_a_citation_and_as_a_source(
    tree: Path, text: str
) -> None:
    (found,) = pipeline.check_findings(tree, [text])
    assert found.cited and found.text == text and found.dropped == ()
    assert found.sources and found.sources[0][0] == "pkg/mod.py"
    assert pipeline.UNCITED not in pipeline.answer_prompt("Q", [found], ())
    assert pipeline.unsourced(tree, "alpha (`pkg/mod.py:5`) is there.", [found]) == (1, 0)


def test_an_inherited_citation_outside_the_file_is_left_in_the_text_and_not_counted(
    tree: Path,
) -> None:
    (found,) = pipeline.check_findings(tree, ["`pkg/mod.py`, line 400 sets x5"])
    assert found.text == "`pkg/mod.py`, line 400 sets x5"  # a guess is never cut
    assert (found.cited, found.citations, found.sources, found.dropped) == (False, (), (), ())
    assert pipeline.UNCITED in pipeline.answer_prompt("Q", [found], ())
    # the answer's own inherited guess outside the file is no citation either
    assert pipeline.unsourced(tree, "`pkg/mod.py`, line 400", [found]) == (0, 0)
    assert pipeline.unsourced(tree, "`pkg/mod.py`, line 5", [found]) == (1, 1)


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("see pkg/ghost.py (lines 3-5, the parser)", f"see ({CUT}, the parser)"),
        ("see pkg/ghost.py (lines 3-5) ok", f"see {CUT} ok"),
        ("see (pkg/ghost.py:3) ok", f"see {CUT} ok"),
        ("(see pkg/ghost.py:3)", f"(see {CUT})"),
        ("see [pkg/ghost.py (line 3, x] ok", f"see [({CUT}, x] ok"),
    ],
)
def test_a_cut_keeps_the_brackets_balanced(tree: Path, text: str, left: str) -> None:
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == left
    for pair in ("()", "[]"):  # as balanced as the text was
        assert found.text.count(pair[0]) - found.text.count(pair[1]) == text.count(
            pair[0]
        ) - text.count(pair[1])


def test_an_overlapping_group_with_a_valid_hit_is_left_as_it_is_and_counts_its_valid_hits(
    tree: Path,
) -> None:
    text = "see pkg/mod.py (line 5 of pkg/ghost.py) ok"
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == text and found.dropped == ()
    assert [status for _, status in found.citations] == ["valid"]
    assert found.sources == (("pkg/mod.py", 5, 5),)
    (both,) = pipeline.check_findings(tree, ["see pkg/ghost.py (line 5 of pkg/ghost2.py) ok"])
    assert both.text == f"see {CUT} ok" and len(both.dropped) == 2 and not both.cited


# ---- what a finding keeps comes from the first scan, never from the cut text ---------------------


def test_a_bare_line_never_reattaches_to_another_path_after_a_cut(tree: Path) -> None:
    text = "pkg/mod.py defines x5; pkg/ghost.py:3 assigns it at line 5"  # line 5 is ghost.py's
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == f"pkg/mod.py defines x5; {CUT} assigns it at line 5"
    assert (found.cited, found.citations, found.sources) == (False, (), ())
    assert found.dropped == ("pkg/ghost.py:3",)


def test_an_inherited_citation_survives_the_cut_of_a_path_citation_before_it(tree: Path) -> None:
    text = "`pkg/mod.py:400` is wrong, but line 5 sets x5"  # line 5 is mod.py's, which exists
    (found,) = pipeline.check_findings(tree, [text])
    assert found.text == f"{CUT} is wrong, but line 5 sets x5"
    assert found.cited and found.sources == (("pkg/mod.py", 5, 5),)
    assert [raw for raw, _ in found.citations] == ["line 5"] and found.dropped == (
        "pkg/mod.py:400",
    )


def test_a_cut_never_creates_a_citation_the_text_did_not_have(tree: Path) -> None:
    for text in ("x:pkg/ghost.py:3pkg/mod.py:5", "`pkg/ghost.py:3``pkg/mod.py:5`"):
        before = [h.source for h in pipeline_cite.scan(tree, text) if h.exists]
        (found,) = pipeline.check_findings(tree, [text])
        assert list(found.sources) == before  # only what the first scan found, none the cut made
