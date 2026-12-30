"""The routine trials' runner, with a fake `run_trial`, invented trees and an invented agent config:
no opencode, Ollama, GPU or fixture."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bench import layout, preflight, registry, runner
from bench.routines import cases, gateway, score, screen

CONFIG_AGENT, USAGE_AGENT = "config", "usagemap"
CONFIG, USAGE = "config-flags-audit", "usage-map-refresh"
ANY = score.exclusion({"outcome": "timeout"})[1]  # the reason text of a first killed row
MODEL = "tiny-model:1b"
TREE_HASH = "c" * 64
ITEMS = {CONFIG: ["flag_a", "flag_b", "flag_c"], USAGE: ["tool_a.py", "tool_b.py"]}
SPLIT = {CONFIG: [["flag_a", "flag_b"], ["flag_c"]], USAGE: [["tool_a.py", "tool_b.py"]]}


def write_tree(root: Path, tag: str = "one") -> Path:
    """An invented repo holding every name each routine's prompt depends on, as plain functions."""
    wanted: dict[str, set[str]] = {}
    for routine in cases.ROUTINES.values():
        for rel, names in routine.code:
            wanted.setdefault(rel, set()).update(names)
    for rel, names in wanted.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f'def {n}():\n    return "{tag}"\n\n\n' for n in sorted(names)))
    return root


def write_cases(root: Path, tree: Path, routines: tuple[str, ...] = (CONFIG, USAGE)) -> Path:
    """`<root>/<routine>/batches.jsonl` and the prompts, with the hashes of `tree` on both sides."""
    for name in routines:
        hashes = cases.template_hashes(tree, name)
        rows = []
        for n, items in enumerate(SPLIT[name], 1):
            bid = f"{name}-b{n:03d}"
            prompt = root / name / "prompts" / f"{bid}.txt"
            prompt.parent.mkdir(parents=True, exist_ok=True)
            prompt.write_text(f"Classify {', '.join(items)}.\nReply one line each.\n")
            rows.append(
                {
                    "id": bid,
                    "routine": name,
                    "agent": cases.ROUTINES[name].agent,
                    "items": items,
                    "prompt_file": f"prompts/{bid}.txt",
                    "template_hashes": {"fixture": hashes, "live": hashes},
                }
            )
        (root / name / "batches.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return root


def idle(in_flight: int = 0) -> dict[str, Any]:
    """The gateway's status page with `in_flight` requests running on the workstation."""
    queued = dict.fromkeys(("hearth", "webui", "reins", "coding", "corsu", "routine"), 0)
    host = {"slots": 1, "in_flight": in_flight, "queued": queued, "oldest_wait_s": None}
    return {"hosts": {"workstation": host}, "started_at": "now"}


def agent_config(model: str = f"ollama/{MODEL}", usage_edit: str = "deny") -> dict[str, Any]:
    """An invented global opencode config with the agents of the routines under test."""
    return {
        "provider": {"ollama": {"models": {}}},
        "agent": {
            CONFIG_AGENT: {"model": model, "permission": {"edit": "deny", "bash": "allow"}},
            USAGE_AGENT: {"model": model, "permission": {"edit": usage_edit}},
        },
    }


class Fake:
    """A stand-in for `runner.run_trial`: records the call and appends a synthetic row."""

    def __init__(self, root: Path) -> None:
        self.root, self.calls, self.stop_after = root, [], None
        self.outcome = "completed"
        self.events: tuple[float, float] | None = None  # (first, last) event, seconds from now
        self.after: Callable[[], None] = lambda: None  # runs once a trial has been recorded

    def __call__(
        self, fx: Any, spec: runner.TrialSpec, artifacts: Path, trials: Path, out: Path, **kw: Any
    ) -> dict[str, Any]:
        if self.stop_after is not None and len(self.calls) >= self.stop_after:
            raise KeyboardInterrupt
        self.calls.append(SimpleNamespace(spec=spec, out=out, **kw))
        adir = self.root / spec.trial_id
        adir.mkdir(parents=True)
        if self.events is not None:  # a transcript with opencode's millisecond timestamps
            stamps = [int((time.time() + dt) * 1000) for dt in self.events]
            lines = [json.dumps({"type": "step_start", "timestamp": ms}) for ms in stamps]
            (adir / "transcript.jsonl").write_text("\n".join(lines) + "\n")
        rec = {
            "trial_id": spec.trial_id, "label": spec.label, "arm": spec.arm, "repeat": spec.repeat,
            "agent": spec.agent, "model": spec.model, "prompt": spec.prompt,
            "outcome": self.outcome, "artifact": str(adir), "fixture_profile": fx.profile,
            "experiment_id": spec.experiment_id, "fixture_tree_hash": fx.manifest["tree_hash"],
        }  # fmt: skip
        with out.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
        self.after()
        return rec

    @property
    def cells(self) -> list[tuple[str, str, int]]:
        return [(c.spec.arm, c.spec.label, c.spec.repeat) for c in self.calls]


class Env(SimpleNamespace):
    """The invented world one test runs in."""

    root: Path  # the cases
    tree: Path  # the profile tree
    live: Path  # the live repo
    config: Path  # the global agent config
    out: Path
    fake: Fake
    events: list[str]
    fixture: SimpleNamespace
    authorized: list[tuple[str, dict[str, str]]]
    busy: bool  # whether the canned gateway journal holds another source's overlapping request
    reads: list[float]  # the `since` of each journal read
    entries: Callable[[float], list[tuple[float, int, str]]] | None  # (end, run_ms, source) lines
    docs: list[dict[str, Any]]  # the status pages to serve in turn, the last one forever
    polls: list[float]  # when each status page was read

    def run(self, **over: Any) -> Path:
        kw: dict[str, Any] = {
            "root": self.root, "live": self.live, "source": self.config, "repeats": 2,
            "wait": 0.0, "routines": [CONFIG, USAGE], "experiment": "routine-x",
            "journal": self.journal, "status": self.status,
        }  # fmt: skip
        return screen.run(over.pop("out", self.out), **{**kw, **over})

    def journal(self, since: float) -> list[dict[str, Any]]:
        """The canned gateway journal: this process's own request, and another source's when `busy`
        (both a point in time, now, so they overlap the bracket of an instant fake trial); or what
        `entries` says, given the time of the read."""
        self.reads.append(since)
        now = time.time()
        own = f"ancestor:claude:{os.getpid()}"
        default = [(now, 0, own)] + ([(now, 0, "ancestor:claude:1")] if self.busy else [])
        lines = self.entries(now) if self.entries else default
        text = (
            "request level=coding source={} model=m host=workstation wait_ms=0 run_ms={} status=200"
        )
        return [
            {"MESSAGE": text.format(src, run), "__REALTIME_TIMESTAMP": str(int(end * 1_000_000))}
            for end, run, src in lines
        ]

    def status(self) -> dict[str, Any]:
        """The canned status page: idle unless `docs` says otherwise."""
        self.polls.append(time.time())
        return self.docs.pop(0) if len(self.docs) > 1 else self.docs[0]

    def write_config(self, doc: dict[str, Any]) -> None:
        self.config.write_text(json.dumps(doc))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    tree, live = write_tree(tmp_path / "tree"), write_tree(tmp_path / "live")
    e = Env(
        root=write_cases(tmp_path / "cases", tree), tree=tree, live=live,
        config=tmp_path / "opencode.json", out=tmp_path / "res" / "r.jsonl",
        fake=Fake(tmp_path / "artifacts"), events=[], authorized=[], busy=False, reads=[],
        entries=None, docs=[idle()], polls=[],
    )  # fmt: skip
    monkeypatch.setattr(gateway, "POLL", 0.0)
    monkeypatch.setattr(gateway, "SETTLE", 0.0)
    e.write_config(agent_config())

    @contextlib.contextmanager
    def locked() -> Iterator[None]:
        e.events.append("lock")
        yield

    def authorize(exp: str, profiles: dict[str, str], _models: Any, _out: Path, **_k: Any) -> str:
        e.authorized.append((exp, profiles))
        return exp

    monkeypatch.setattr(layout, "VERSION", "v4")
    monkeypatch.setattr(runner, "run_trial", e.fake)
    fixture = SimpleNamespace(tree=tree, manifest={"tree_hash": TREE_HASH})
    monkeypatch.setattr(
        runner, "load_profile", lambda _v, p: SimpleNamespace(profile=p, **fixture.__dict__)
    )
    e.fixture = fixture
    monkeypatch.setattr(runner, "check_fixture", lambda _fx: None)
    monkeypatch.setattr(runner, "require_caps", lambda: None)
    monkeypatch.setattr(runner, "require_agent_tools", lambda _argv: None)
    monkeypatch.setattr(preflight, "wait_clear", lambda *_a, **_k: [])
    monkeypatch.setattr(preflight, "session_lock", locked)
    monkeypatch.setattr(registry, "authorize", authorize)
    monkeypatch.setattr(screen.screen, "raw_sizes", installed)
    return e


def installed(models: list[str]) -> dict[str, int]:
    """The Ollama tag list of the invented machine: the config's model and one challenger."""
    if missing := [m for m in models if m not in (MODEL, "other-model:27b-64k")]:
        raise screen.Refusal(f"no disk size for {missing}: not in the Ollama tag list")
    return dict.fromkeys(models, 1)


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def files_in(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# ---- what a trial is ---------------------------------------------------------------------------


def test_every_batch_runs_once_per_repeat_repeat_first(env: Env) -> None:
    env.run(routines=[USAGE, CONFIG])
    one, two = f"{CONFIG}-b001", f"{CONFIG}-b002"
    use = f"{USAGE}-b001"
    assert env.fake.cells == [
        (USAGE, use, 1), (CONFIG, one, 1), (CONFIG, two, 1),
        (USAGE, use, 2), (CONFIG, one, 2), (CONFIG, two, 2),
    ]  # fmt: skip


def test_the_trial_is_the_routines_production_agent_on_its_own_model_with_no_override(
    env: Env,
) -> None:
    env.run()
    first = env.fake.calls[0]
    spec = first.spec
    assert (spec.agent, spec.model, spec.arm, spec.label, spec.repeat) == (
        CONFIG_AGENT, MODEL, CONFIG, f"{CONFIG}-b001", 1,
    )  # fmt: skip
    assert (spec.net, spec.seed, spec.inline, spec.hooks) == ("ollama", None, {}, ())
    assert spec.prompt == (env.root / CONFIG / "prompts" / f"{CONFIG}-b001.txt").read_text()
    assert first.config_source == env.config
    assert {c.spec.agent for c in env.fake.calls} == {CONFIG_AGENT, USAGE_AGENT}


def test_the_command_is_productions_with_the_prompt_last_and_a_stable_title(env: Env) -> None:
    env.run()
    argv = env.fake.calls[0].agent_argv
    prompt = env.fake.calls[0].spec.prompt
    assert argv == [
        "opencode", "run", "--agent", CONFIG_AGENT,
        "--title", f"routine: {CONFIG} #routine-x-{CONFIG}-b001-r1", "--format", "json", prompt,
    ]  # fmt: skip
    titles = [c.agent_argv[5] for c in env.fake.calls]
    assert len(set(titles)) == len(titles) == 6
    assert screen.title((CONFIG, "b", 3), "x") == f"routine: {CONFIG} #x-b-r3"


def test_a_resume_reproduces_the_titles_and_runs_only_the_missing_cells(env: Env) -> None:
    env.fake.stop_after = 2
    with pytest.raises(KeyboardInterrupt):
        env.run()
    first = {c.spec.label + str(c.spec.repeat): c.agent_argv[5] for c in env.fake.calls}
    env.fake.stop_after = None
    env.run()
    assert len(env.fake.cells) == 6 and len(set(env.fake.cells)) == 6
    again = {c.spec.label + str(c.spec.repeat): c.agent_argv[5] for c in env.fake.calls}
    assert all(again[k] == t for k, t in first.items())
    env.run()  # nothing left
    assert len(env.fake.calls) == 6


def test_a_harness_error_or_a_lost_artifact_is_run_again_and_a_double_timeout_is_not(
    env: Env,
) -> None:
    env.fake.outcome = "harness_error"
    env.run(repeats=1, routines=[USAGE])
    env.fake.outcome = "timeout"
    env.run(repeats=1, routines=[USAGE])  # the harness error is run again
    env.run(repeats=1, routines=[USAGE])  # the first timeout is an infrastructure failure: again
    env.run(repeats=1, routines=[USAGE])  # a second timeout is the model's no answer: it stands
    assert [r["outcome"] for r in rows(env.out)] == ["harness_error", "timeout", "timeout"]
    assert len(env.fake.calls) == 3
    for adir in env.fake.root.iterdir():
        adir.rmdir()
    env.run(repeats=1, routines=[USAGE])  # the artifacts are gone: run again
    assert len(env.fake.calls) == 4


def test_a_row_is_the_runners_record_plus_routine_title_and_agent_hash(env: Env) -> None:
    env.run(repeats=1, routines=[CONFIG])
    got = rows(env.out)
    assert len(got) == 2 and not env.out.with_name(env.out.name + ".trial").exists()
    row = got[0]
    assert (row["routine"], row["arm"], row["label"], row["repeat"]) == (
        CONFIG,
        CONFIG,
        f"{CONFIG}-b001",
        1,
    )
    assert row["title"] == f"routine: {CONFIG} #routine-x-{CONFIG}-b001-r1"
    assert row["agent_sha256"] == got[1]["agent_sha256"] and len(row["agent_sha256"]) == 64
    assert row["trial_id"] and row["prompt"] and row["fixture_profile"] == "routine"


def test_the_agent_hash_follows_the_definition_not_the_routine(env: Env) -> None:
    env.run(repeats=1)
    by_routine = {r["routine"]: r["agent_sha256"] for r in rows(env.out)}
    assert by_routine[CONFIG] != by_routine[USAGE]
    env.out.unlink()
    env.write_config(agent_config(usage_edit="allow"))
    env.run(repeats=1)
    now = {r["routine"]: r["agent_sha256"] for r in rows(env.out)}
    assert now[CONFIG] == by_routine[CONFIG] and now[USAGE] != by_routine[USAGE]


# ---- resume ------------------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["readback_failed", "harness_error", "unclean"])
def test_a_cell_the_scorer_excludes_is_run_again_and_one_it_counts_is_not(
    env: Env, outcome: str
) -> None:
    """A cell is done only when `score.exclusion` would not list its row."""
    env.fake.outcome = "completed" if outcome == "unclean" else outcome
    env.busy = outcome == "unclean"
    env.run(repeats=1, routines=[USAGE])
    assert score.exclusion(rows(env.out)[0])[0]  # the scorer would list it
    env.fake.outcome, env.busy = "completed", False
    env.run(repeats=1, routines=[USAGE])  # the rerun is appended
    assert len(env.fake.calls) == 2 and len(rows(env.out)) == 2
    env.run(repeats=1, routines=[USAGE])  # now the scorer counts it
    assert len(env.fake.calls) == 2


@pytest.mark.parametrize("outcome", ["timeout", "hang", "limit", "agent_error"])
def test_a_killed_cell_is_run_again_once_and_a_second_kill_is_the_models_no_answer(
    env: Env, outcome: str
) -> None:
    env.fake.outcome = outcome
    env.run(repeats=1, routines=[USAGE])
    assert score.classify_rows(rows(env.out)) == [(score.KILLED_CAUSE, ANY)]  # the scorer lists it
    env.run(repeats=1, routines=[USAGE])  # so it is run again, once
    assert len(env.fake.calls) == 2 and len(rows(env.out)) == 2
    assert score.classify_rows(rows(env.out))[1] == ("", "")  # the scorer counts it, as no_answer
    env.run(repeats=1, routines=[USAGE])
    assert len(env.fake.calls) == 2 and len(rows(env.out)) == 2


def test_a_killed_and_not_clean_cell_is_run_again_for_the_clean_check_and_keeps_its_retry(
    env: Env,
) -> None:
    """The scorer and the runner agree on every step of killed, not clean, killed, killed."""
    env.fake.outcome, env.busy = "timeout", True
    env.run(repeats=1, routines=[USAGE])
    assert [c for c, _ in score.classify_rows(rows(env.out))] == ["clean_check false"]
    env.busy = False
    env.run(repeats=1, routines=[USAGE])  # the retry is still unused
    assert [c for c, _ in score.classify_rows(rows(env.out))] == [
        "clean_check false",
        score.KILLED_CAUSE,
    ]
    env.run(repeats=1, routines=[USAGE])  # the one killed retry
    assert [c for c, _ in score.classify_rows(rows(env.out))][2] == ""
    env.run(repeats=1, routines=[USAGE])
    assert len(env.fake.calls) == 3


def test_a_row_without_a_clean_check_field_counts_and_is_not_rerun(env: Env) -> None:
    """An old row, from before the check existed: unknown, so counted and not run again."""
    env.out.parent.mkdir(parents=True, exist_ok=True)
    adir = env.fake.root / "old"
    adir.mkdir(parents=True)
    old = {"arm": USAGE, "label": f"{USAGE}-b001", "repeat": 1, "outcome": "completed"}
    old |= {"artifact": str(adir), "fixture_profile": "routine", "experiment_id": "routine-x"}
    env.out.write_text(json.dumps(old) + "\n")
    env.run(repeats=1, routines=[USAGE])
    assert env.fake.calls == []


def test_every_row_carries_the_gateway_check_and_the_journal_read_is_saved_beside_it(
    env: Env,
) -> None:
    env.run(repeats=1, routines=[USAGE])
    (row,) = rows(env.out)
    assert row["clean_check"] is True and row["clean_detail"] == []
    saved = rows(env.out.with_name(env.out.name + ".gateway.jsonl"))
    assert len(saved) == 1 and saved[0]["trial"] == row["trial_id"] and saved[0]["entries"]
    env.busy = True
    env.out.unlink()
    env.run(repeats=1, routines=[USAGE])
    (row,) = rows(env.out)
    assert row["clean_check"] is False and "ancestor:claude:1 " in row["clean_detail"][0]


def peer(end: float) -> tuple[float, int, str]:
    return (end, 1000, "ancestor:claude:1")


def test_every_trial_reads_the_journal_from_the_runs_start_less_the_slack(env: Env) -> None:
    before = time.time()
    env.run(repeats=1, routines=[USAGE])
    after = time.time()
    (since,) = env.reads
    assert before - gateway.SLACK - 1 <= since <= after - gateway.SLACK + 1
    assert len(env.polls) == 1  # the status page was read before the journal


def test_a_transcript_window_needs_a_request_of_our_own_and_a_raise_writes_no_row(env: Env) -> None:
    env.fake.events = (1.0, 5.0)
    env.entries = lambda now: [peer(now)]  # nobody of ours in the journal
    with pytest.raises(gateway.GatewayCheckError, match="no gateway request of our own"):
        env.run(repeats=1, routines=[USAGE])
    assert not env.out.exists() or rows(env.out) == []
    assert len(env.fake.calls) == 1 and len(env.reads) == 1
    env.entries = lambda now: [(now + 6, 5000, f"ancestor:claude:{os.getpid()}")]  # then ours
    env.run(repeats=1, routines=[USAGE])  # the cell ran again on resume
    assert len(env.fake.calls) == 2 and rows(env.out)[0]["clean_check"] is True


def test_without_transcript_events_no_request_of_our_own_is_required(env: Env) -> None:
    env.entries = lambda now: [(now, 0, "ancestor:claude:1")]  # a peer only, in the bracket
    env.run(repeats=1, routines=[USAGE])
    (row,) = rows(env.out)
    assert row["clean_check"] is False and len(row["clean_detail"]) == 1
    env.out.unlink()
    env.entries = lambda now: [(now - 600, 0, "ancestor:claude:1")]  # long gone
    env.run(repeats=1, routines=[USAGE])
    assert rows(env.out)[0]["clean_check"] is True


def test_a_peer_request_before_the_first_event_is_not_clean_through_run_cell(env: Env) -> None:
    """The first event is 10 s in; the peer ran about 1 s in, during our first request's queue."""
    env.fake.events = (10.0, 20.0)
    own = f"ancestor:claude:{os.getpid()}"
    env.entries = lambda now: [(now + 22, 12_000, own), peer(now + 1.2)]
    env.run(repeats=1, routines=[USAGE])
    (row,) = rows(env.out)
    assert row["clean_check"] is False and "ancestor:claude:1 " in row["clean_detail"][0]


def test_a_leftover_request_of_ours_from_an_earlier_trial_is_not_clean_through_run_cell(
    env: Env,
) -> None:
    env.fake.events = (1.0, 5.0)
    own = f"ancestor:claude:{os.getpid()}"
    env.entries = lambda now: [(now + 6, 5000, own), (now + 2, 116_000, own)]  # began 114 s ago
    env.run(repeats=1, routines=[USAGE])
    (row,) = rows(env.out)
    assert row["clean_check"] is False and "run_ms=116000" in row["clean_detail"][0]


def test_consecutive_cells_are_both_clean_when_the_journal_holds_the_previous_trials_request(
    env: Env,
) -> None:
    """Trials follow each other about 2 s apart: cell 2's journal read still holds cell 1's last
    request, which ended just before cell 2 began. It is not a leftover and not another source."""
    env.fake.events = (1.0, 5.0)
    own = f"ancestor:claude:{os.getpid()}"
    for gap in (0.5, 1.0, 1.99):
        env.out.unlink(missing_ok=True)
        env.entries = lambda now, gap=gap: [(now + 6, 5000, own), (now - gap, 25_000, own)]
        env.run(repeats=2, routines=[USAGE], force=False)
        got = rows(env.out)
        assert [r["clean_check"] for r in got] == [True, True] and len(got) == 2
        for adir in env.fake.root.iterdir():  # a fresh set of cells for the next gap
            for f in adir.iterdir():
                f.unlink()
            adir.rmdir()


def test_the_journal_is_read_only_once_the_gateway_is_idle(env: Env) -> None:
    env.docs[:] = [idle(1), idle(1), idle()]
    env.run(repeats=1, routines=[USAGE])
    assert len(env.polls) == 3 and len(env.reads) == 1
    assert rows(env.out)[0]["clean_check"] is True


def test_a_gateway_that_never_goes_idle_stops_the_run_with_no_journal_read_and_no_row(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "IDLE_TIMEOUT", 0.05)
    monkeypatch.setattr(gateway, "POLL", 0.01)
    env.docs[:] = [idle(1)]
    with pytest.raises(gateway.GatewayCheckError, match="not idle"):
        env.run(repeats=1, routines=[USAGE])
    assert env.reads == [] and (not env.out.exists() or rows(env.out) == [])


def test_a_journal_that_cannot_be_judged_stops_the_run_and_writes_no_row(env: Env) -> None:
    def broken(_since: float) -> list[dict[str, Any]]:
        raise gateway.GatewayCheckError("journalctl exited 1")

    with pytest.raises(gateway.GatewayCheckError, match="journalctl exited 1"):
        env.run(journal=broken)
    assert not env.out.exists() or rows(env.out) == []
    assert len(env.fake.calls) == 1  # it stopped at the first trial


def test_a_resume_over_rebuilt_batches_is_refused_and_runs_nothing(env: Env) -> None:
    """Rows from two prompt builds must not mix: flips between them would mean nothing."""
    env.run(repeats=1, routines=[USAGE])
    prompt = env.root / USAGE / "prompts" / f"{USAGE}-b001.txt"
    prompt.write_text(prompt.read_text() + "One more line.\n")
    with pytest.raises(screen.Refusal, match="repeat 1 ran another prompt .* rebuilt"):
        env.run(repeats=2, routines=[USAGE])
    assert len(env.fake.calls) == 1 and len(rows(env.out)) == 1


def test_a_resume_over_a_rebuilt_profile_is_refused(env: Env) -> None:
    env.run(repeats=1, routines=[USAGE])
    env.fixture.manifest = {"tree_hash": "d" * 64}
    with pytest.raises(screen.Refusal, match="rows of fixture tree cccccccccccc, not dddddddddddd"):
        env.run(repeats=2, routines=[USAGE])
    assert len(env.fake.calls) == 1


def test_the_input_checks_are_repeated_under_the_lock_against_a_racing_session(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.run(repeats=1, routines=[USAGE])
    row = rows(env.out)[0]

    @contextlib.contextmanager
    def racing() -> Iterator[None]:
        with env.out.open("a") as fh:
            fh.write(json.dumps({**row, "repeat": 2, "prompt": "another build"}) + "\n")
        yield

    monkeypatch.setattr(preflight, "session_lock", racing)
    with pytest.raises(screen.Refusal, match="ran another prompt"):
        env.run(repeats=2, routines=[USAGE])
    assert len(env.fake.calls) == 1


def test_the_agent_tools_are_checked_before_every_trial_not_only_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_trial` skips its own check when given an argv, so the runner checks each time."""
    seen: list[object] = []

    def tools(argv: object) -> None:
        seen.append(argv)
        if len(seen) == 3:  # the lock's check, trial 1's, then trial 2's
            raise runner.sandbox.SandboxError("missing, so the agent could not run")

    monkeypatch.setattr(runner, "require_agent_tools", tools)
    with pytest.raises(runner.sandbox.SandboxError, match="could not run"):
        env.run(repeats=1, routines=[CONFIG])
    assert seen == [None, None, None] and len(env.fake.calls) == 1


# ---- refusals before anything is done ----------------------------------------------------------


def refused(env: Env, match: str, **over: Any) -> None:
    before = files_in(env.out.parent.parent)
    with pytest.raises(screen.Refusal, match=match):
        env.run(**over)
    assert env.fake.calls == [] and files_in(env.out.parent.parent) == before


def test_a_run_without_an_experiment_is_refused_before_any_lock_file_or_preflight(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("touched something before the experiment check")

    for obj, name in ((preflight, "session_lock"), (preflight, "wait_clear"),
                      (preflight, "check"), (runner, "load_profile"), (runner, "run_trial"),
                      (runner, "check_fixture"), (registry, "authorize"),
                      (screen, "load_entries"), (screen, "_checks")):  # fmt: skip
        monkeypatch.setattr(obj, name, boom)
    before = files_in(env.out.parent.parent)
    with pytest.raises(screen.Refusal, match="give --experiment"):
        env.run(experiment="")
    assert files_in(env.out.parent.parent) == before
    argv = ["run", "--out", str(env.out), "--cases", str(env.root)]
    assert screen.main(argv) == 2
    assert "give --experiment" in capsys.readouterr().err
    assert not env.out.parent.exists() and env.events == []


def test_a_fixture_version_other_than_v4_is_refused_before_anything(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(layout, "VERSION", "v2")

    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("touched something before the version check")

    monkeypatch.setattr(runner, "load_profile", boom)
    monkeypatch.setattr(preflight, "session_lock", boom)
    refused(env, "fixture v4 .* not v2")
    assert screen.main(["dry-run", "--cases", str(env.root)]) == 2


@pytest.mark.parametrize(
    "profile",
    [
        "clean",
        "realistic2",
        "routine+some-variant",
        "routine+",
        "routines",
        "xroutine",
        "Routine-a",
    ],
)
def test_only_a_routine_profile_is_a_counted_profile(env: Env, profile: str) -> None:
    refused(env, "profile|variant", profile=profile)
    assert env.events == []


def test_there_is_no_seed_on_the_command_line_and_the_model_defaults_to_the_agents_own(
    env: Env,
) -> None:
    with pytest.raises(SystemExit):
        screen.parser().parse_args(["run", "--out", "x", "--seed", "1"])
    assert screen.parser().parse_args(["run", "--out", "x"]).model == ""
    env.run(repeats=1, routines=[USAGE])
    assert {c.spec.model for c in env.fake.calls} == {MODEL}
    assert [r["model_override"] for r in rows(env.out)] == [""]


def test_a_model_the_config_does_not_run_locally_is_refused(env: Env) -> None:
    env.write_config(agent_config(model="openrouter/some/model"))
    refused(env, "not a local model")


def test_an_agent_missing_from_the_config_is_refused(env: Env) -> None:
    doc = agent_config()
    del doc["agent"][CONFIG_AGENT]
    env.write_config(doc)
    refused(env, "gives no model for agent 'config'")


def test_nothing_to_run_is_refused(env: Env) -> None:
    refused(env, "nothing to run", repeats=0)
    refused(env, "nothing to run", routines=[])
    refused(env, "nothing to run", routines=[USAGE, USAGE])


def test_an_unknown_routine_or_a_missing_batches_file_is_refused(env: Env) -> None:
    refused(env, "unknown routine", routines=["knowledge-eval"])
    refused(env, "cannot load the health-check batches", routines=["health-check"])


def test_a_missing_empty_or_escaping_prompt_is_refused(env: Env) -> None:
    prompt = env.root / USAGE / "prompts" / f"{USAGE}-b001.txt"
    prompt.write_text("  \n")
    refused(env, "is empty", routines=[USAGE])
    prompt.unlink()
    refused(env, "cannot load", routines=[USAGE])
    path = env.root / USAGE / "batches.jsonl"
    row = json.loads(path.read_text())
    path.write_text(json.dumps({**row, "prompt_file": "../../outside.txt"}) + "\n")
    (env.root.parent / "outside.txt").write_text("x")
    refused(env, "leaves", routines=[USAGE])


def test_the_batches_load_without_an_answers_file(env: Env) -> None:
    assert not list(env.root.rglob("answers.jsonl"))
    assert len(screen.load_entries(env.root, [CONFIG, USAGE])) == 3


# ---- template drift ----------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["fixture", "live"])
def test_a_drifted_template_is_refused_naming_the_first_differing_key(env: Env, side: str) -> None:
    changed = {"fixture": env.tree, "live": env.live}[side]
    path = changed / "scripts/dev/config_flags_precompute.py"
    path.write_text(
        path.read_text().replace(
            'def usage_snippet():\n    return "one"', 'def usage_snippet():\n    return "two"'
        )
    )
    refused(env, f"{side} template scripts/dev/config_flags_precompute.py::usage_snippet differs")
    assert env.events == []  # before the lock


def test_a_routine_that_was_not_asked_for_is_not_checked(env: Env) -> None:
    (env.live / "scripts/dev/usage_map_precompute.py").unlink()
    env.run(routines=[CONFIG], repeats=1)
    assert len(env.fake.calls) == 2


def test_a_missing_name_in_the_live_repo_is_a_refusal_not_a_crash(env: Env) -> None:
    (env.live / "scripts/dev/batch_llm_review.py").unlink()
    refused(env, "cannot hash the live templates")


def test_the_template_check_is_repeated_under_the_lock_and_before_every_trial(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.contextmanager
    def racing() -> Iterator[None]:
        env.events.append("lock")
        path = env.live / "scripts/dev/usage_map_precompute.py"
        path.write_text(path.read_text().replace('"one"', '"two"', 1))
        yield

    monkeypatch.setattr(preflight, "session_lock", racing)
    with pytest.raises(screen.Refusal, match="live template .*usage_map_precompute.py"):
        env.run()
    assert env.events == ["lock"] and env.fake.calls == []


def test_a_live_change_in_the_middle_of_a_run_stops_it_at_the_next_trial(env: Env) -> None:
    def change() -> None:
        path = env.live / "scripts/dev/batch_llm_review.py"
        path.write_text(path.read_text().replace('"one"', '"two"', 1))

    env.fake.after = change
    with pytest.raises(screen.Refusal, match="live template"):
        env.run(routines=[USAGE])
    assert len(env.fake.calls) == 1


# ---- agent definition drift --------------------------------------------------------------------


def test_a_resume_over_a_changed_agent_definition_is_refused_for_that_routine_only(
    env: Env,
) -> None:
    env.run(repeats=1)
    env.write_config(agent_config(usage_edit="allow"))
    with pytest.raises(screen.Refusal, match="usage-map-refresh agent definition changed"):
        env.run(repeats=2)
    assert len(rows(env.out)) == 3
    env.run(repeats=2, routines=[CONFIG])  # the other routine's definition is as recorded
    assert len(rows(env.out)) == 5


def test_the_definition_is_compared_with_the_first_row_not_the_latest(env: Env) -> None:
    env.run(repeats=1, routines=[USAGE])
    good = rows(env.out)[0]
    env.out.write_text(
        json.dumps({**good, "agent_sha256": "f" * 64, "repeat": 9}) + "\n" + json.dumps(good) + "\n"
    )
    with pytest.raises(screen.Refusal, match="definition changed since the first row"):
        env.run(repeats=1, routines=[USAGE])


def test_an_agent_definition_that_changes_during_a_run_stops_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = screen.agent_definition
    calls = []

    def moving(agent: str, source: Path, override: str = "") -> screen.AgentDef:
        calls.append(agent)
        d = real(agent, source, override)
        return d if len(calls) < 3 else screen.AgentDef(d.model, "0" * 64)

    monkeypatch.setattr(screen, "agent_definition", moving)
    with pytest.raises(screen.Refusal, match="changed during the run"):
        env.run(repeats=1, routines=[USAGE])
    assert env.fake.calls == []


# ---- the results file --------------------------------------------------------------------------


def seed_rows(env: Env, **over: Any) -> None:
    env.out.parent.mkdir(parents=True, exist_ok=True)
    adir = env.fake.root / "seeded"
    adir.mkdir(parents=True, exist_ok=True)
    row = {"arm": USAGE, "label": "x", "repeat": 1, "fixture_profile": "routine"} | over
    env.out.write_text(json.dumps({"artifact": str(adir), **row}) + "\n")


def test_a_registered_run_over_another_experiments_rows_is_refused(env: Env) -> None:
    seed_rows(env, experiment_id="other")
    refused(env, "holds rows of experiment \\['other'\\]", experiment="mine")
    seed_rows(env, experiment_id="")
    refused(env, "holds rows of experiment", experiment="mine")


def test_a_file_holding_another_profiles_rows_is_refused(env: Env) -> None:
    seed_rows(env, fixture_profile="clean")
    refused(env, "profile")


def test_an_out_that_cannot_be_written_is_refused_before_any_trial(
    env: Env, tmp_path: Path
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    refused(env, "cannot write", out=blocker / "sub" / "r.jsonl")


def test_the_file_checks_are_repeated_under_the_lock_against_a_racing_session(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.contextmanager
    def racing() -> Iterator[None]:
        seed_rows(env, experiment_id="other")
        yield

    monkeypatch.setattr(preflight, "session_lock", racing)
    with pytest.raises(screen.Refusal, match="holds rows of experiment"):
        env.run(experiment="mine")
    assert env.fake.calls == []


# ---- the guards in order -----------------------------------------------------------------------


def test_the_guards_run_in_the_screens_order_and_the_registration_comes_last(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def noted(name: str, fn: Any) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            order.append(name)
            return fn(*a, **k)

        return call

    @contextlib.contextmanager
    def locked() -> Iterator[None]:
        order.append("lock")
        yield

    real_checks, real_auth = screen._checks, registry.authorize
    monkeypatch.setattr(screen, "_checks", noted("checks", real_checks))
    monkeypatch.setattr(preflight, "session_lock", locked)
    monkeypatch.setattr(preflight, "wait_clear", noted("wait_clear", lambda *_a, **_k: []))
    monkeypatch.setattr(runner, "check_fixture", noted("check_fixture", lambda _fx: None))
    monkeypatch.setattr(runner, "require_caps", noted("require_caps", lambda: None))
    monkeypatch.setattr(runner, "require_agent_tools", noted("tools", lambda _a: None))
    monkeypatch.setattr(registry, "authorize", noted("authorize", real_auth))
    monkeypatch.setattr(runner, "run_trial", noted("trial", env.fake))
    env.run(repeats=1, routines=[USAGE], experiment="routine-x")
    assert order == [
        "checks", "lock", "checks", "wait_clear", "check_fixture", "require_caps", "tools",
        "authorize", "wait_clear", "tools", "trial",
    ]  # fmt: skip
    assert env.authorized == [("routine-x", {"baseline": "clean", "candidate": "routine"})]
    assert env.fake.calls[0].spec.experiment_id == "routine-x"


def test_a_blocked_machine_refuses_unless_forced_and_marks_nothing_started(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preflight, "wait_clear", lambda *_a, **_k: [SimpleNamespace(code="busy")])
    with pytest.raises(RuntimeError, match="trials blocked: \\['busy'\\]"):
        env.run(experiment="routine-x")
    assert env.authorized == [] and env.fake.calls == []
    env.run(force=True, repeats=1, routines=[USAGE])
    assert env.fake.calls[0].force is True


def test_a_registration_that_says_no_is_a_refusal(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no(*_a: Any, **_k: Any) -> str:
        raise registry.RegistryError("not registered")

    monkeypatch.setattr(registry, "authorize", no)
    refused(env, "not registered", experiment="routine-x")


# ---- dry run and the command line --------------------------------------------------------------


def test_a_dry_run_prints_the_cells_and_touches_neither_the_machine_nor_the_registry(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a dry run touched the machine")

    for obj, name in ((preflight, "session_lock"), (preflight, "wait_clear"), (runner, "run_trial"),
                      (runner, "check_fixture"), (registry, "authorize")):  # fmt: skip
        monkeypatch.setattr(obj, name, boom)
    seed_rows(env, label=f"{USAGE}-b001", experiment_id="")
    assert screen.dry_run(env.out, [CONFIG, USAGE], 2, env.root, "", env.config, env.live) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"{CONFIG}: agent model {MODEL}" in lines[0]
    cells = [ln.split("\t")[:3] for ln in lines if "\t" in ln]
    assert cells == [
        [CONFIG, f"{CONFIG}-b001", "r1"], [CONFIG, f"{CONFIG}-b002", "r1"],
        [CONFIG, f"{CONFIG}-b001", "r2"], [CONFIG, f"{CONFIG}-b002", "r2"],
        [USAGE, f"{USAGE}-b001", "r2"],
    ]  # fmt: skip
    assert lines[-1] == "5 trials planned"
    assert not env.out.with_name(env.out.name + ".trial").exists()


def test_a_dry_run_without_an_out_file_writes_nothing_and_still_checks_the_templates(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    before = files_in(env.out.parent.parent)
    assert screen.dry_run(None, [USAGE], 1, env.root, "", env.config, env.live) == 0
    assert "1 trials planned" in capsys.readouterr().out
    (env.live / "scripts/dev/usage_map_precompute.py").write_text("")
    before = files_in(env.out.parent.parent)
    with pytest.raises(screen.Refusal):
        screen.dry_run(None, [USAGE], 1, env.root, "", env.config, env.live)
    assert files_in(env.out.parent.parent) == before


def test_main_runs_with_the_defaults_from_the_repo_and_maps_a_refusal_to_exit_2(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert screen.default_root() == layout.ROOT / "issues" / "routines"
    monkeypatch.setattr(screen, "paths", SimpleNamespace(PATHS=SimpleNamespace(repo=str(env.live))))
    monkeypatch.setattr(screen.agentconfig, "REAL_GLOBAL", env.config)
    monkeypatch.setattr(gateway, "journalctl", env.journal)  # the default journal reader
    monkeypatch.setattr(gateway, "gateway_status", env.status)  # the default status reader
    cmd = ["--cases", str(env.root), "--routines", USAGE, "--repeats", "1"]
    go = ["run", "--out", str(env.out), *cmd, "--experiment", "routine-x"]
    assert screen.main([*go, "--wait", "0"]) == 0
    assert "[1/1]" in capsys.readouterr().out and len(env.fake.calls) == 1
    assert screen.main(["dry-run", "--out", str(env.out), *cmd]) == 0
    assert "0 trials planned" in capsys.readouterr().out
    env.write_config(agent_config(model="openrouter/x/y"))
    assert screen.main(go) == 2
    assert "refused: " in capsys.readouterr().err


# ---- prompt variants ---------------------------------------------------------------------------


def variant(env: Env, routine: str, name: str, body: str) -> Path:
    """`issues/routines/<routine>/variants/<name>.toml` in the invented cases."""
    path = env.root / routine / "variants" / f"{name}.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


FIX = 'description = "d"\n[[replace]]\nold = "Reply one line each."\nnew = "Reply NEW or SAME."\n'


def test_a_variant_applies_to_every_trials_prompt_and_each_row_records_its_name_and_hash(
    env: Env,
) -> None:
    path = variant(env, CONFIG, "fix1", FIX + '[[replace]]\nold = "Classify"\nnew = "Sort"\n')
    env.run(routines=[CONFIG], variant="fix1")
    prompts = {c.spec.label: c.spec.prompt for c in env.fake.calls}
    assert prompts == {
        f"{CONFIG}-b001": "Sort flag_a, flag_b.\nReply NEW or SAME.\n",
        f"{CONFIG}-b002": "Sort flag_c.\nReply NEW or SAME.\n",
    }
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    got = rows(env.out)
    assert len(got) == 4
    assert {(r["prompt_variant"], r["prompt_variant_sha256"]) for r in got} == {("fix1", sha)}
    assert all(r["prompt"] == prompts[r["label"]] and r["arm"] == CONFIG for r in got)
    assert env.fake.calls[0].agent_argv[-1] == prompts[f"{CONFIG}-b001"]
    on_disk = (env.root / CONFIG / "prompts" / f"{CONFIG}-b001.txt").read_text()
    assert "Reply one line each." in on_disk  # the prompt files are never rewritten


def test_without_a_variant_the_rows_carry_empty_variant_fields(env: Env) -> None:
    env.run(repeats=1, routines=[USAGE])
    assert [(r["prompt_variant"], r["prompt_variant_sha256"]) for r in rows(env.out)] == [("", "")]


def test_a_replacement_missing_from_one_prompt_is_refused_naming_the_batch_before_any_trial(
    env: Env,
) -> None:
    variant(
        env, CONFIG, "v", 'description = "d"\n[[replace]]\nold = "flag_b"\nnew = "flag_b (x)"\n'
    )
    with pytest.raises(screen.Refusal, match=f"{CONFIG}-b002: variant v replacement 1 .* 0 times"):
        env.run(routines=[CONFIG], variant="v")
    assert env.fake.calls == [] and env.events == [] and not env.out.exists()


def test_a_replacement_occurring_twice_in_a_prompt_is_refused(env: Env) -> None:
    variant(env, CONFIG, "v", '[[replace]]\nold = "flag_"\nnew = "x"\n')
    with pytest.raises(screen.Refusal, match=f"{CONFIG}-b001: variant v replacement 1 .* 2 times"):
        env.run(routines=[CONFIG], variant="v")
    assert env.fake.calls == []


def test_a_later_replacement_is_counted_on_the_text_the_earlier_ones_left(env: Env) -> None:
    body = '[[replace]]\nold = "Classify"\nnew = "Sort"\n[[replace]]\nold = "Classify"\nnew = "x"\n'
    variant(env, USAGE, "v", body)
    with pytest.raises(screen.Refusal, match="replacement 2 .* 0 times"):
        env.run(routines=[USAGE], variant="v")


def test_an_all_replacement_replaces_every_occurrence_and_needs_one_in_every_prompt(
    env: Env,
) -> None:
    variant(env, CONFIG, "w", '[[replace]]\nold = "."\nnew = "!"\nall = true\n')
    env.run(repeats=1, routines=[CONFIG], variant="w")
    assert [c.spec.prompt for c in env.fake.calls] == [
        "Classify flag_a, flag_b!\nReply one line each!\n",
        "Classify flag_c!\nReply one line each!\n",
    ]  # every occurrence, in both prompts
    variant(env, CONFIG, "x", '[[replace]]\nold = "flag_a"\nnew = "flag_a (x)"\nall = true\n')
    with pytest.raises(screen.Refusal, match=f"{CONFIG}-b002: variant x .* 0 times"):
        env.run(out=env.out.with_name("x.jsonl"), routines=[CONFIG], variant="x")
    assert len(env.fake.calls) == 2


def test_a_resume_under_another_variant_file_name_or_none_is_refused(env: Env) -> None:
    path = variant(env, USAGE, "v", FIX)
    variant(env, USAGE, "w", FIX)
    env.run(repeats=1, routines=[USAGE], variant="v")
    env.run(repeats=1, routines=[USAGE], variant="v")  # the same variant resumes
    assert len(env.fake.calls) == 1
    for other in ("w", ""):
        with pytest.raises(screen.Refusal, match="one variant only"):
            env.run(repeats=2, routines=[USAGE], variant=other)
    path.write_text(FIX.replace('"d"', '"another description"'))  # same replacements, new hash
    with pytest.raises(screen.Refusal, match="one variant only"):
        env.run(repeats=2, routines=[USAGE], variant="v")
    assert len(env.fake.calls) == 1 and len(rows(env.out)) == 1


def test_a_resume_with_a_variant_over_rows_without_one_is_refused(env: Env) -> None:
    variant(env, USAGE, "v", FIX)
    env.run(repeats=1, routines=[USAGE])
    with pytest.raises(screen.Refusal, match=r"variant none \(-\), not v .*one variant only"):
        env.run(repeats=2, routines=[USAGE], variant="v")
    assert len(env.fake.calls) == 1


def test_a_phase_two_file_without_the_variant_fields_is_refused_under_a_variant(env: Env) -> None:
    """Rows written before the fields existed ran no variant, whatever routine they are of."""
    variant(env, USAGE, "v", FIX)
    env.run(repeats=1, routines=[USAGE, CONFIG])
    old_rows = [
        {k: v for k, v in r.items() if not k.startswith("prompt_variant")} for r in rows(env.out)
    ]
    env.out.write_text("".join(json.dumps(r) + "\n" for r in old_rows))
    assert {r["arm"] for r in old_rows} == {USAGE, CONFIG}
    with pytest.raises(screen.Refusal, match="one variant only"):
        env.run(repeats=2, routines=[USAGE], variant="v")
    assert len(env.fake.calls) == 3
    env.run(repeats=2, routines=[USAGE, CONFIG])  # the same file resumes with no variant
    assert len(env.fake.calls) == 6


def test_a_variant_that_renames_an_item_or_blanks_a_prompt_is_refused_before_any_trial(
    env: Env,
) -> None:
    variant(env, USAGE, "v", '[[replace]]\nold = "tool_a.py"\nnew = "tool_z.py"\n')
    with pytest.raises(screen.Refusal, match=rf"{USAGE}-b001: variant v changes the item names"):
        env.run(routines=[USAGE], variant="v")
    whole = "Classify tool_a.py, tool_b.py.\nReply one line each.\n"
    variant(env, USAGE, "w", f'[[replace]]\nold = """{whole}"""\nnew = " \\n"\n')
    with pytest.raises(screen.Refusal, match=rf"{USAGE}-b001: variant w leaves the prompt blank"):
        env.run(routines=[USAGE], variant="w")
    assert env.fake.calls == [] and not env.out.exists()


def test_a_variant_needs_exactly_one_routine(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    for routine in (CONFIG, USAGE):
        variant(env, routine, "v", FIX)
    with pytest.raises(screen.Refusal, match="exactly one"):
        env.run(variant="v")
    with pytest.raises(screen.Refusal, match="exactly one"):
        screen.dry_run(None, [CONFIG, USAGE], 1, env.root, "", env.config, env.live, "v")
    assert screen.main(["dry-run", "--cases", str(env.root), "--variant", "v"]) == 2
    assert "exactly one" in capsys.readouterr().err
    assert env.fake.calls == []


@pytest.mark.parametrize(
    ("name", "body", "match"),
    [
        ("v", None, "cannot read the variant"),
        ("v", 'description = "d"\n', "no \\[\\[replace\\]\\]"),
        ("v", "extra = 1\n" + FIX, "unknown keys \\['extra'\\]"),
        ("v", '[[replace]]\nold = "a"\nnew = "b"\nwhy = "c"\n', "replacement 1 needs"),
        ("v", '[[replace]]\nold = "a"\n', "replacement 1 needs"),
        ("v", '[[replace]]\nold = ""\nnew = "b"\n', "non-empty string"),
        ("v", '[[replace]]\nold = "Classify"\nnew = "b"\nall = "yes"\n', "all is not a boolean"),
        ("v", "[[replace\n", "cannot read the variant"),
        ("v", 'replace = ["a"]\n', "replacement 1 is not a table"),
        ("v", "replace = [1]\n", "replacement 1 is not a table"),
        ("Bad", FIX, "variant name"),
        ("../v", FIX, "variant name"),
        ("-v", FIX, "variant name"),
    ],
)
def test_a_malformed_variant_or_name_is_refused_before_any_trial(
    env: Env, name: str, body: str | None, match: str
) -> None:
    if body is not None:
        variant(env, USAGE, name.replace("/", "_"), body)
    with pytest.raises(screen.Refusal, match=match):
        env.run(routines=[USAGE], variant=name)
    assert env.fake.calls == [] and not env.out.exists()


def test_a_dry_run_with_a_variant_says_it_applied_to_each_batch_and_main_passes_the_option(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    variant(env, CONFIG, "v", FIX)
    assert screen.dry_run(None, [CONFIG], 1, env.root, "", env.config, env.live, "v") == 0
    out = capsys.readouterr().out
    assert f"{CONFIG}-b001: variant v (" in out and f"{CONFIG}-b002: variant v (" in out
    assert "2 trials planned" in out
    monkeypatch.setattr(screen, "paths", SimpleNamespace(PATHS=SimpleNamespace(repo=str(env.live))))
    monkeypatch.setattr(screen.agentconfig, "REAL_GLOBAL", env.config)
    argv = ["dry-run", "--cases", str(env.root), "--routines", CONFIG, "--repeats", "1"]
    assert screen.main([*argv, "--variant", "v"]) == 0
    assert "variant v (" in capsys.readouterr().out
    assert screen.main(argv) == 0
    assert "variant" not in capsys.readouterr().out


# ---- profiles ----------------------------------------------------------------------------------


def test_a_run_with_its_own_profile_and_cases_uses_that_profile(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    loaded: list[str] = []
    load = runner.load_profile
    monkeypatch.setattr(runner, "load_profile", lambda v, p: (loaded.append(p), load(v, p))[1])
    env.run(repeats=1, routines=[USAGE], profile="routine-fresh1")
    env.run(repeats=2, routines=[USAGE], profile="routine-fresh1")  # its own file resumes
    assert len(env.fake.calls) == 2 and set(loaded) == {"routine-fresh1"}
    auth = ("routine-x", {"baseline": "clean", "candidate": "routine-fresh1"})
    assert env.authorized == [auth, auth]
    assert {r["fixture_profile"] for r in rows(env.out)} == {"routine-fresh1"}
    with pytest.raises(
        screen.Refusal, match=r"rows of profile \['routine-fresh1'\], not 'routine'"
    ):
        env.run(repeats=3, routines=[USAGE])  # a `routine` run refuses that file
    monkeypatch.setattr(screen, "paths", SimpleNamespace(PATHS=SimpleNamespace(repo=str(env.live))))
    monkeypatch.setattr(screen.agentconfig, "REAL_GLOBAL", env.config)
    argv = ["dry-run", "--cases", str(env.root), "--routines", USAGE, "--repeats", "1"]
    assert screen.main([*argv, "--profile", "routine-fresh1"]) == 0
    assert loaded[-1] == "routine-fresh1"
    assert screen.main(argv) == 0 and loaded[-1] == "routine"  # the default is unchanged
    capsys.readouterr()


def test_a_non_default_profile_with_the_default_cases_folder_is_refused(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(screen.Refusal, match="needs its own case folder"):
        screen._setup(screen.default_root(), [USAGE], 1, "routine-fresh1")
    assert screen.main(["dry-run", "--profile", "routine-fresh1"]) == 2
    assert "needs its own case folder" in capsys.readouterr().err
    assert env.fake.calls == []


def test_the_profile_defaults_to_routine(env: Env) -> None:
    env.run(repeats=1, routines=[USAGE])
    assert {r["fixture_profile"] for r in rows(env.out)} == {"routine"}
    assert screen.parser().parse_args(["run", "--out", "x"]).profile == "routine"


def test_main_runs_a_variant_and_the_rows_record_it(
    env: Env, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = variant(env, USAGE, "fix1", FIX)
    monkeypatch.setattr(screen, "paths", SimpleNamespace(PATHS=SimpleNamespace(repo=str(env.live))))
    monkeypatch.setattr(screen.agentconfig, "REAL_GLOBAL", env.config)
    monkeypatch.setattr(gateway, "journalctl", env.journal)
    monkeypatch.setattr(gateway, "gateway_status", env.status)
    go = ["run", "--out", str(env.out), "--cases", str(env.root), "--routines", USAGE]
    go += ["--repeats", "1", "--experiment", "routine-x", "--wait", "0", "--variant", "fix1"]
    assert screen.main(go) == 0
    got = rows(env.out)
    assert [(r["prompt_variant"], r["prompt_variant_sha256"]) for r in got] == [
        ("fix1", hashlib.sha256(path.read_bytes()).hexdigest())
    ]
    assert "Reply NEW or SAME." in got[0]["prompt"]
    assert screen.main([*go[:-2]]) == 2  # no variant over a variant's file
    assert "one variant only" in capsys.readouterr().err


# ---- prompt shape (Phase 2c, arm S) -------------------------------------------------------------

HEALTH = "health-check"
OPEN = (
    "Prior run's log entry (Active incidents / Errors and warnings / Performance anomalies "
    "sections):\n```\n"
)
PRIOR = (
    "## 2026-09-01 (automated)\n\n### Active incidents\n- [High] Disk — volume nearly full\n\n"
    "### Errors and warnings (new)\n- [High] Disk — volume nearly full\n\n"
    "### Resolved since last check\n- Live link — no longer showing a finding.\n\n"
    "### Checks run — results\n1. **Disk** [High] — 91% used\n2. **Live link** [OK] — 3 of 3 up\n"
    "3. **DB** [OK] — integrity passed\n\n### Overall\n1 active incident(s), highest severity High."
)
TAIL = (
    "\n\nFor each category, respond with exactly one status:\n- NEW: ...\n\n"
    "Respond with ONLY lines.\nCATEGORY: STATUS | one-line reason"
)


def health_prompt(evidence: dict[str, str], prior: str = PRIOR) -> str:
    """A prompt in the production health form (`render_batch_prompt`, first attempt)."""
    blocks = "\n\n".join(
        f"### {n} (mechanically-assessed severity: OK)\n{facts}" for n, facts in evidence.items()
    )
    return (
        f"For each of these {len(evidence)} health-check categories, decide.\n\n{OPEN}{prior}\n"
        f"```\n\nCurrent run's mechanical evidence per category (...):\n\n{blocks}\n{TAIL}"
    )


def write_health(env: Env, *prompts: tuple[list[str], str]) -> None:
    """Health batches with the given (items, prompt) pairs, and the health agent in the config."""
    hashes = cases.template_hashes(env.tree, HEALTH)
    out = []
    for n, (items, text) in enumerate(prompts, 1):
        bid = f"{HEALTH}-b{n:03d}"
        path = env.root / HEALTH / "prompts" / f"{bid}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        out.append(
            {"id": bid, "routine": HEALTH, "agent": "health", "items": items,
             "prompt_file": f"prompts/{bid}.txt",
             "template_hashes": {"fixture": hashes, "live": hashes}}
        )  # fmt: skip
    (env.root / HEALTH / "batches.jsonl").write_text("".join(json.dumps(r) + "\n" for r in out))
    doc = agent_config()
    doc["agent"]["health"] = {"model": f"ollama/{MODEL}", "permission": {"edit": "deny"}}
    env.write_config(doc)


def shaped(lines: list[str]) -> str:
    return "\n" + screen.SHAPE_HEAD + "\n" + "".join(f"{x}\n" for x in lines) + screen.SHAPE_TEXT


def test_the_shape_puts_each_categorys_prior_lines_and_the_sentence_under_its_evidence(
    env: Env,
) -> None:
    prompt = health_prompt({"Disk": "95% used\nsecond line", "Live link": "2 of 3 up"})
    write_health(env, (["Disk", "Live link"], prompt))
    env.run(repeats=1, routines=[HEALTH], shape=screen.SHAPE)
    disk = ["- [High] Disk — volume nearly full"] * 2 + ["1. **Disk** [High] — 91% used"]
    link = ["- Live link — no longer showing a finding.", "2. **Live link** [OK] — 3 of 3 up"]
    want = prompt.replace("second line\n\n", "second line" + shaped(disk) + "\n\n").replace(
        "2 of 3 up\n\n\nFor each", "2 of 3 up" + shaped(link) + "\n\n\nFor each"
    )
    assert want != prompt and env.fake.calls[0].spec.prompt == want
    (row,) = rows(env.out)
    assert (row["prompt_shape"], row["prompt_shape_sha256"]) == (screen.SHAPE, screen.SHAPE_SHA256)
    assert (row["prompt_variant"], row["model_override"]) == ("", "")
    assert screen.SHAPE_TEXT == (
        "Compare the current finding with these lines: if the current evidence shows any finding "
        "these lines do not describe, the status is NEW."
    )  # the text frozen in plans/ROUTINE_TRIALS.md, Phase 2c


def test_the_shape_applies_after_the_variant_and_without_one_rows_carry_empty_shape_fields(
    env: Env,
) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "integrity passed"})))
    variant(env, HEALTH, "fix1", '[[replace]]\nold = "- NEW: ..."\nnew = "- NEW: new."\n')
    env.run(repeats=1, routines=[HEALTH], variant="fix1", shape=screen.SHAPE)
    prompt = env.fake.calls[0].spec.prompt
    assert "- NEW: new." in prompt and shaped(["3. **DB** [OK] — integrity passed"]) in prompt
    env.run(repeats=1, routines=[USAGE], out=env.out.with_name("u.jsonl"))
    (row,) = rows(env.out.with_name("u.jsonl"))
    assert (row["prompt_shape"], row["prompt_shape_sha256"]) == ("", "")


def test_a_category_the_prior_entry_never_names_is_refused_before_any_trial(env: Env) -> None:
    write_health(
        env,
        (["DB"], health_prompt({"DB": "ok"})),
        (["Backup"], health_prompt({"Backup": "last run 2 days ago"})),
    )
    with pytest.raises(screen.Refusal, match=f"{HEALTH}-b002: shape .* names the category Backup"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)
    assert env.fake.calls == [] and env.events == [] and not env.out.exists()


def test_a_prior_line_naming_two_categories_is_refused(env: Env) -> None:
    prior = PRIOR.replace("integrity passed", "integrity passed, as **Disk** was")
    write_health(env, (["DB"], health_prompt({"DB": "ok"}, prior)))
    with pytest.raises(screen.Refusal, match=r"names DB and \['Disk'\]"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)
    assert env.fake.calls == []


def test_a_prompt_not_in_the_production_form_is_refused(env: Env) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "ok"}).replace(TAIL, "\nAnswer.")))
    with pytest.raises(screen.Refusal, match="no response instructions"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)
    write_health(env, (["DB"], health_prompt({"DB": "ok"}).replace(OPEN, "Prior:\n```\n")))
    with pytest.raises(screen.Refusal, match="no prior section"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)


def test_the_shape_is_refused_for_another_routine_an_unknown_name_or_two_routines(
    env: Env,
) -> None:
    refused(env, f"applies to {HEALTH}, not {USAGE}", routines=[USAGE], shape=screen.SHAPE)
    write_health(env, (["DB"], health_prompt({"DB": "ok"})))
    refused(env, "the only prompt shape", routines=[HEALTH], shape="other")
    refused(env, "one routine", routines=[HEALTH, USAGE], shape=screen.SHAPE)
    refused(env, "one routine", routines=[CONFIG, USAGE], model="other:7b")


def test_a_results_file_holds_one_shape_only(env: Env) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "ok"})))
    env.run(repeats=1, routines=[HEALTH], shape=screen.SHAPE)
    with pytest.raises(screen.Refusal, match="prompt shape prior-per-category .* one shape only"):
        env.run(repeats=2, routines=[HEALTH])
    assert len(env.fake.calls) == 1


# ---- model override (Phase 2c, arm M) -----------------------------------------------------------


def test_a_model_override_runs_the_agent_on_that_tag_and_is_authorized_as_registered_models(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def authorize(exp: str, profiles: dict[str, str], models: Any, _out: Path, **_k: Any) -> str:
        seen.append(models)
        return exp

    monkeypatch.setattr(registry, "authorize", authorize)
    env.run(repeats=1, routines=[USAGE], out=env.out.with_name("own.jsonl"))
    env.run(repeats=1, routines=[USAGE], model="other-model:27b-64k")
    assert seen == [None, {USAGE_AGENT: "other-model:27b-64k"}]
    assert [c.spec.model for c in env.fake.calls] == [MODEL, "other-model:27b-64k"]
    own, (row,) = rows(env.out.with_name("own.jsonl"))[0], rows(env.out)
    assert row["model_override"] == "other-model:27b-64k" and own["model_override"] == ""
    assert row["agent_sha256"] != own["agent_sha256"]
    want = screen.agent_definition(USAGE_AGENT, env.config, "other-model:27b-64k")
    assert row["agent_sha256"] == want.sha256 and want.model == "other-model:27b-64k"


def test_the_override_changes_only_the_model_in_the_hashed_definition(env: Env) -> None:
    own = screen.agent_definition(USAGE_AGENT, env.config)
    env.write_config(agent_config(model="ollama/other-model:27b-64k"))
    assert screen.agent_definition(USAGE_AGENT, env.config).sha256 != own.sha256
    env.write_config(agent_config())
    swapped = screen.agent_definition(USAGE_AGENT, env.config, "other-model:27b-64k")
    env.write_config(agent_config(model="ollama/other-model:27b-64k"))
    assert swapped == screen.agent_definition(USAGE_AGENT, env.config)


@pytest.mark.parametrize("tag", ["openrouter/x/y", "hf.co/org/model:q4", "Model:7b", "a b"])
def test_a_model_override_that_is_not_a_plain_local_tag_is_refused(env: Env, tag: str) -> None:
    refused(env, "local Ollama tag", routines=[USAGE], model=tag)


def test_a_resume_under_another_model_override_is_refused(env: Env) -> None:
    env.run(repeats=1, routines=[USAGE], model="other-model:27b-64k")
    with pytest.raises(screen.Refusal, match="agent definition changed"):
        env.run(repeats=2, routines=[USAGE])
    assert len(env.fake.calls) == 1


def test_main_passes_the_shape_and_the_model(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "ok"})))
    monkeypatch.setattr(screen, "paths", SimpleNamespace(PATHS=SimpleNamespace(repo=str(env.live))))
    monkeypatch.setattr(screen.agentconfig, "REAL_GLOBAL", env.config)
    monkeypatch.setattr(gateway, "journalctl", env.journal)
    monkeypatch.setattr(gateway, "gateway_status", env.status)
    go = ["run", "--out", str(env.out), "--cases", str(env.root), "--routines", HEALTH]
    go += ["--repeats", "1", "--experiment", "routine-x", "--wait", "0"]
    assert screen.main([*go, "--shape", screen.SHAPE, "--model", "other-model:27b-64k"]) == 0
    (row,) = rows(env.out)
    assert (row["prompt_shape"], row["model_override"]) == (screen.SHAPE, "other-model:27b-64k")


def test_a_prior_section_that_is_never_closed_is_a_refusal_not_a_crash(env: Env) -> None:
    prompt = health_prompt({"DB": "ok"}).replace("\n```\n\nCurrent run", "\n\nCurrent run")
    write_health(env, (["DB"], prompt))
    with pytest.raises(screen.Refusal, match="prior section is not closed"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)


def test_an_evidence_block_for_a_category_outside_the_batch_is_refused(env: Env) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "ok", "Disk": "95% used"})))
    with pytest.raises(screen.Refusal, match=r"outside the batch: \['Disk'\]"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)


def test_bold_text_that_is_not_a_checks_run_entry_is_not_a_category(env: Env) -> None:
    prior = PRIOR.replace("integrity passed", "integrity passed, **urgent** note")
    write_health(env, (["DB"], health_prompt({"DB": "ok"}, prior)))
    env.run(repeats=1, routines=[HEALTH], shape=screen.SHAPE)
    assert (
        shaped(["3. **DB** [OK] — integrity passed, **urgent** note"])
        in env.fake.calls[0].spec.prompt
    )


def test_a_prior_line_naming_a_category_outside_the_batch_is_refused(env: Env) -> None:
    prior = PRIOR.replace("integrity passed", "integrity passed; ] Live link — down")
    write_health(env, (["DB"], health_prompt({"DB": "ok"}, prior)))
    with pytest.raises(screen.Refusal, match=r"names DB and \['Live link'\]"):
        env.run(routines=[HEALTH], shape=screen.SHAPE)


def test_a_model_override_missing_from_the_ollama_tag_list_is_refused_before_the_lock(
    env: Env,
) -> None:
    refused(env, "not in the Ollama tag list", routines=[USAGE], model="typo-model:27b-46k")
    assert env.events == []


def test_a_dry_run_shows_the_shape_and_the_overridden_model(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    write_health(env, (["DB"], health_prompt({"DB": "ok"})))
    screen.dry_run(
        None, [HEALTH], 1, env.root, source=env.config, live=env.live,
        shape=screen.SHAPE, model="other-model:27b-64k",
    )  # fmt: skip
    printed = capsys.readouterr().out
    assert "agent model other-model:27b-64k" in printed
    assert f"{HEALTH}-b001: shape {screen.SHAPE} ({screen.SHAPE_SHA256[:12]}) applied" in printed
