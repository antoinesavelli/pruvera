"""The decomposed research pipeline's real steps (`bench.research.pipeline` runs them through the
`Steps` protocol, so tests run it with fakes).

* `sandbox` runs one prompt as a sandboxed research-agent trial (`runner.run_trial` with
  `open_screen.trial_spec`, so the same profile, limits and registration as the M9 screen) and
  appends the runner's row to a steps file. Before each trial it waits for the machine
  (`screen._clear`). The answer is read from the row's artifact as `open_screen.read_trials` does;
  an outcome the screen does not grade, or an artifact that is gone, comes back with no answer.
* `claude` is one `open_judge.claude_call` under a spend ledger of its own. As `open_judge`'s
  paid call does, it holds the ledger lock across the check, the call and the record, refuses
  before the call when the total plus the per-call estimate passes the cap, and refuses for good
  when a call's cost is unreadable (`judge_budget`). Token counts are the CLI's own (`usage`:
  input plus cache creation plus cache reads, and output); a reply without them gets an estimate
  of 4 characters a token, marked `estimated`.
* `local_chat` posts one `/api/chat` request to the local model as `cross_check` does (its
  schema, context and keep-alive), after `preflight.wait_clear`; it stops on a blocked machine or
  an HTTP error status and returns an empty reply for any other failure.
Depends on: bench.{layout,modelinfo,preflight,runner}, bench.rag.experiment (transcript reading),
bench.research.{screen,screen_report,open_judge,judge_budget,open_screen,cross_check}.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import time
import urllib.error
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from bench import layout, modelinfo, preflight, runner
from bench.rag.experiment import read_transcript
from bench.research import cross_check, judge_budget, open_judge, open_screen, screen, screen_report

CHARS_PER_TOKEN = 4  # the CLI reports no tokens: an estimate
_REPEAT = re.compile(r":r(\d+):")


@dataclass(frozen=True)
class StepResult:
    """One sandboxed step: the final text (empty unless the outcome is graded), the seconds the
    trial took, the runner's outcome and the artifact directory it left."""

    answer: str
    seconds: float
    outcome: str
    artifact: str


@dataclass(frozen=True)
class ClaudeResult:
    """One Claude call: text, cost in USD, tokens in and out (an estimate when `estimated`),
    seconds."""

    text: str
    cost: float
    tokens_in: int
    tokens_out: int
    seconds: float
    estimated: bool = False


class Steps(Protocol):
    """What the pipeline needs from the world; a test supplies fakes."""

    def sandbox(self, label: str, prompt: str) -> StepResult: ...

    def claude(self, system: str, prompt: str) -> ClaudeResult: ...

    def local_chat(self, messages: Sequence[dict[str, str]]) -> tuple[str, float]: ...


def repeat_of(label: str) -> int:
    """The repeat a pipeline label (`<question>:r<repeat>:<step>`) names, else 0."""
    found = _REPEAT.search(label)
    return int(found[1]) if found else 0


def result_of(record: dict[str, Any]) -> StepResult:
    """A runner row as a step result, the answer read from its artifact."""
    outcome, answer = str(record["outcome"]), ""
    if outcome in screen_report.GRADED_OUTCOMES:
        try:
            answer, _ = read_transcript(layout.artifact_dir(record["artifact"]))
        except (OSError, ValueError):
            outcome = "no_artifact"
    return StepResult(answer, float(record["secs"]), outcome, str(record.get("artifact", "")))


def paid_claude(
    model: str,
    system: str,
    prompt: str,
    *,
    ledger: Path,
    cap: float,
    estimate: float,
    call: open_judge.Call = open_judge.claude_call,
) -> ClaudeResult:
    """One Claude call under the ledger lock; `BudgetRefused` before the call when the cap would
    be passed, and after it, the call recorded, when its cost is unreadable."""
    system_id = hashlib.sha256(system.encode()).hexdigest()[:12]
    with judge_budget.locked(ledger):
        left = judge_budget.check_budget(ledger, cap, estimate)
        started = time.monotonic()
        reply = call(model, system, prompt, left)
        seconds = time.monotonic() - started
        judge_budget.append_row(
            ledger,
            {
                "model": model,
                "system": system_id,
                "cost": reply.cost,
                "time": judge_budget.utc_now(),
            },
        )
    cost = judge_budget.cost_of(reply.cost)
    if cost is None:
        raise judge_budget.BudgetRefused("a call returned no readable cost: spend is unknown")
    if reply.tokens_in is not None and reply.tokens_out is not None:
        return ClaudeResult(reply.text, cost, reply.tokens_in, reply.tokens_out, seconds)
    tokens = (len(system + prompt) // CHARS_PER_TOKEN, len(reply.text) // CHARS_PER_TOKEN)
    return ClaudeResult(reply.text, cost, *tokens, seconds, True)


def chat_body(model: str, messages: Sequence[dict[str, str]]) -> dict[str, Any]:
    """The `/api/chat` request of step 4a: `cross_check`'s settings and reply schema."""
    return {
        "model": model,
        "stream": False,
        "messages": list(messages),
        "format": cross_check.REPLY_SCHEMA,
        "options": {"temperature": 0, "num_ctx": cross_check.NUM_CTX},
        "keep_alive": cross_check.KEEP_ALIVE,
    }


class RealSteps:
    """The steps for real: the sandbox, the Claude CLI and the local Ollama."""

    def __init__(
        self,
        fx: runner.Fixture,
        steps_file: Path,
        experiment: str,
        wait: float,
        *,
        local_model: str,
        claude_model: str,
        ledger: Path,
        cap: float,
        estimate: float,
    ) -> None:
        self.fx, self.steps_file, self.experiment, self.wait = fx, steps_file, experiment, wait
        self.local_model, self.claude_model = local_model, claude_model
        self.ledger, self.cap, self.estimate = ledger, cap, estimate

    def sandbox(self, label: str, prompt: str) -> StepResult:
        """One trial of the research agent, after waiting for the machine to clear."""
        screen._clear(self.wait, False)
        spec = open_screen.trial_spec(
            (self.local_model, label, repeat_of(label)), prompt, self.experiment
        )
        record = runner.run_trial(self.fx, spec, layout.ARTIFACTS, layout.OVERLAYS, self.steps_file)
        return result_of(record)

    def claude(self, system: str, prompt: str) -> ClaudeResult:
        """One Claude call, spend-guarded."""
        return paid_claude(
            self.claude_model,
            system,
            prompt,
            ledger=self.ledger,
            cap=self.cap,
            estimate=self.estimate,
        )

    def local_chat(self, messages: Sequence[dict[str, str]]) -> tuple[str, float]:
        """(reply content, seconds); the content is empty when the request failed or was bad."""
        if blocked := preflight.wait_clear(self.wait, me=os.getpid()):
            raise RuntimeError(f"4a blocked: {[p.code for p in blocked]}")
        started = time.monotonic()
        try:
            reply = modelinfo.post_json(
                "/api/chat", chat_body(self.local_model, messages), cross_check.TIMEOUT_S
            )
            content = cross_check._content(reply)
        except urllib.error.HTTPError:
            raise
        except (OSError, ValueError, RecursionError, http.client.HTTPException, TimeoutError):
            content = ""
        return content, time.monotonic() - started
