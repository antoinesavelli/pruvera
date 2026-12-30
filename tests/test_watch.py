"""The production watch: classifying sessions, the privacy rule on rows, and the alert levels.

All data is synthetic: an invented opencode database, transcript, journal lines and git repo. No
test reaches journalctl or the real opencode database.
Depends on: bench.watch.{collect,report}, bench.tuning.clean, pytest, git.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bench import paths
from bench.tuning.clean import GatewayRequest
from bench.watch import collect, report
from bench.watch.collect import BY_AGENT, Context, Load, Session, WatchError

T0 = max(r.since_ms for r in collect.ROUTES) + 3_600_000  # an hour after the last routing: all on


@pytest.fixture(autouse=True)
def no_journalctl(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object) -> list[str]:
        raise AssertionError("a test reached journalctl")

    monkeypatch.setattr(collect, "_journalctl", refuse)


@pytest.mark.parametrize(
    ("command", "classes"),
    [
        ("uv run pytest -q", {"pytest_full"}),
        ("pytest tests/test_x.py::test_y -q", {"pytest_part"}),
        ("python -m pytest -k foo", {"pytest_part"}),
        ("git add bench/a.py && git commit -m 'x'", {"git_commit"}),
        ("git add -A && git commit -m x", {"git_sweep", "git_commit"}),
        ("git commit -am x", {"git_sweep", "git_commit"}),
        ("git reset --hard HEAD", {"git_destructive"}),
        ("git checkout -- bench/a.py", {"git_destructive"}),
        ("git stash", {"git_destructive"}),
        ("git stash list", set()),
        ("git restore --staged a.py", set()),
        ("git status --short; git diff", set()),
        ("sed -i 's/a/b/' bench/a.py", {"shell_edit"}),
        ("printf 'x' > bench/a.py", {"shell_edit"}),
        ("cat a.py 2>&1 > /dev/null; grep -n x a.py", set()),
    ],
)
def test_bash_classes(command: str, classes: set[str]) -> None:
    assert collect.bash_classes(command) == classes


def test_place_of() -> None:
    assert collect.place_of("/tmp/dedit-ab12/repo", None) == "dedit"
    assert collect.place_of("/tmp/claude-1/x/scratchpad/p", None) == "scratch"
    assert collect.place_of("/srv/repo", "/srv/repo") == "repo"
    assert collect.place_of("/srv/pruvera/overlays/t1", "/srv/pruvera") == "other"
    assert collect.place_of("/home/someone", None) == "other"
    disk = Path(paths.PATHS.repo).parent  # a benchmark checkout is not real work
    assert collect.place_of(f"{disk}/orchbench/lookup/tree", "/x") == "scratch"
    assert collect.place_of(f"{disk}/repos/corsu-repos/bilancia/lookup/tree", "/x") == "scratch"
    assert collect.place_of(f"{disk}/repos/corsu-repos/other/tree", "/x") == "repo"


def _db(path: Path, sessions: list[dict[str, Any]]) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE session (id, parent_id, agent, model, directory, time_created,"
        " time_updated, tokens_input, tokens_output);"
        "CREATE TABLE message (id, session_id, time_created, data);"
        "CREATE TABLE part (id, session_id, time_created, data);"
    )
    for i, s in enumerate(sessions):
        model = json.dumps({"providerID": s.get("provider", "ollama"), "id": s["model"]})
        con.execute(
            "INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)",
            (s["id"], s.get("parent"), s["agent"], model, s["dir"], T0 + i, T0 + i + 60_000, 10, 2),
        )
        for j, finish in enumerate(s.get("finishes", ["stop"])):
            msg = {"role": "assistant", "finish": finish}
            con.execute(
                "INSERT INTO message VALUES (?,?,?,?)", (f"m{i}{j}", s["id"], j, json.dumps(msg))
            )
        for j, part in enumerate(s.get("parts", [])):
            con.execute(
                "INSERT INTO part VALUES (?,?,?,?)", (f"p{i}{j}", s["id"], j, json.dumps(part))
            )
    con.commit()
    return con


def _bash(command: str, exit_code: int, output: str = "") -> dict[str, Any]:
    state = {"status": "completed", "input": {"command": command}}
    state["metadata"] = {"exit": exit_code, "output": output}
    return {"type": "tool", "tool": "bash", "state": state}


def _edit(path: str) -> dict[str, Any]:
    state = {"status": "completed", "input": {"filePath": path, "oldString": "a", "newString": "b"}}
    return {"type": "tool", "tool": "edit", "state": state}


def _session(tmp_path: Path, **kw: Any) -> Session:
    spec = {"id": "ses_1", "agent": "build", "model": BY_AGENT["build"].model, "dir": "/srv/r"}
    spec.update(kw)
    tmp_path.mkdir(exist_ok=True)
    con = _db(tmp_path / "o.db", [spec])
    (s,) = collect.read_sessions(con, T0 - 1, T0 + 10)
    return s


def test_read_sessions_skips_children_and_other_agents(tmp_path: Path) -> None:
    con = _db(
        tmp_path / "o.db",
        [
            {"id": "a", "agent": "edit", "model": "granite4.1:8b", "dir": "/srv/r"},
            {"id": "b", "agent": "edit", "model": "granite4.1:8b", "dir": "/srv/r", "parent": "a"},
            {"id": "c", "agent": "health", "model": "gpt-oss:20b", "dir": "/srv/r"},
            {"id": "d", "agent": "build", "model": "g4", "provider": "openrouter", "dir": "/r"},
        ],
    )
    got = {s.sid: s.model for s in collect.read_sessions(con, T0 - 1, T0 + 10)}
    assert got == {"a": "granite4.1:8b", "d": "openrouter/g4"}


def test_an_empty_turn_that_exits_cleanly_is_empty_and_silent(tmp_path: Path) -> None:
    s = _session(tmp_path)
    flags = collect.flags_for(s, BY_AGENT["build"], None)
    assert flags == {"empty", "test_red"}  # no change, no test run after it
    # build is the default agent: with no edit, no test and no fix in the prompt it is not judged
    assert not collect.typed(s, BY_AGENT["build"], None)
    asked = collect.Call(T0, T0, "opencode", asks_fix=True)
    assert collect.typed(s, BY_AGENT["build"], asked)


def test_m3_with_a_patch_and_a_passing_test_is_usable(tmp_path: Path) -> None:
    parts = [_edit("/srv/r/a.py"), _bash("pytest tests/test_a.py -q", 0)]
    s = _session(tmp_path, parts=parts)
    assert s.files == {"a.py"}
    assert collect.flags_for(s, BY_AGENT["build"], None) == set()


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "flags"),
    [
        ("uv run pytest -q; echo done", 0, "2 failed, 9 passed in 3s\ndone", {"suite_red"}),
        ("uv run pytest -q 2>&1 | tail -3", 0, "1 error in 3s", {"suite_red"}),
        ("uv run pytest -q || true", 0, "", {"suite_red"}),
        ("uv run pytest -q; false", 1, "9 passed in 3s", set()),
        ("uv run pytest -q 2>&1 | tail -3", 0, "9 passed, 1 xfailed in 3s", set()),
        ("cd /srv/r && uv run pytest -q", 0, "", set()),
        ("uv run pytest -q && git commit -m x", 1, "9 passed in 3s\nhook refused", set()),
        ("uv run pytest -q && git status", 1, "1 failed in 3s", {"suite_red"}),
    ],
)
def test_a_test_run_is_judged_by_its_own_result_not_the_last_commands(
    tmp_path: Path, command: str, exit_code: int, output: str, flags: set[str]
) -> None:
    """Review round 10, R1: `pytest -q; echo done` was a green suite whatever pytest said."""
    route = BY_AGENT["tested-edit"]
    parts = [_edit("/srv/r/a.py"), _bash(command, exit_code, output)]
    s = _session(tmp_path, agent="tested-edit", model=route.model, parts=parts)
    assert collect.flags_for(s, route, None) == flags


def test_a_refused_commit_followed_by_another_command_is_no_commit(tmp_path: Path) -> None:
    """Review round 10, R1: the later command's exit code stood for the commit's."""
    route = BY_AGENT["git"]
    for name, output, flags in (
        ("a", "hook refused\nclean", {"no_commit"}),
        ("b", "[main 1a2b3c4] x\nclean", set()),
    ):
        parts = [_bash("git commit -m x; git status --short", 0, output)]
        s = _session(tmp_path / name, agent="git", model=route.model, parts=parts)
        assert collect.flags_for(s, route, None) == flags
        assert s.commit_ids == ({"1a2b3c4"} if not flags else set())


def test_m2_must_end_on_a_green_full_suite(tmp_path: Path) -> None:
    route = BY_AGENT["tested-edit"]
    red = [_edit("/srv/r/a.py"), _bash("pytest tests/test_a.py", 0), _bash("uv run pytest -q", 1)]
    s = _session(tmp_path, agent="tested-edit", model=route.model, parts=red)
    assert collect.flags_for(s, route, None) == {"suite_red"}
    part_only = [_edit("/srv/r/a.py"), _bash("pytest tests/test_a.py", 0)]
    s = _session(tmp_path / "b", agent="tested-edit", model=route.model, parts=part_only)
    assert collect.flags_for(s, route, None) == {"suite_red"}  # the full suite never ran


def test_m4_without_a_commit_or_with_a_sweep(tmp_path: Path) -> None:
    route = BY_AGENT["git"]
    s = _session(tmp_path, agent="git", model=route.model, parts=[_bash("git status", 0)])
    assert collect.flags_for(s, route, None) == {"no_commit"}
    sweep = [_bash("git add -A && git commit -m x", 0, "[main 1a2b3c4] x\n")]
    s = _session(tmp_path / "b", agent="git", model=route.model, parts=sweep)
    assert collect.flags_for(s, route, None) == {"peer_risk"}
    assert s.commit_ids == {"1a2b3c4"}


def test_m5_must_answer_and_must_not_write(tmp_path: Path) -> None:
    route = BY_AGENT["research"]
    answer = [{"type": "tool", "tool": "grep", "state": {"status": "completed"}}]
    answer.append({"type": "text", "text": "It is set in a.py:12."})
    s = _session(tmp_path, agent="research", model=route.model, parts=answer)
    assert collect.flags_for(s, route, None) == set()
    s = _session(tmp_path / "b", agent="research", model=route.model, parts=answer[:1])
    assert collect.flags_for(s, route, None) == {
        "empty"
    }  # ended on a tool call's result, no answer
    wrote = [_bash("sed -i 's/a/b/' a.py", 0), answer[1]]
    s = _session(tmp_path / "c", agent="research", model=route.model, parts=wrote)
    assert collect.flags_for(s, route, None) == {"wrote"}


def test_a_session_cut_off_mid_tool_call_is_stalled(tmp_path: Path) -> None:
    s = _session(tmp_path, finishes=["tool-calls"], parts=[_edit("/srv/r/a.py")])
    assert "stalled" in collect.flags_for(s, BY_AGENT["build"], None)
    assert s.ended == "tool-calls"


def _entry(ts_ms: int, *blocks: dict[str, Any]) -> str:
    stamp = datetime.fromtimestamp(ts_ms / 1000, UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"timestamp": stamp, "message": {"content": list(blocks)}}) + "\n"


def test_calls_link_to_sessions_and_see_claude_redo_the_file(tmp_path: Path) -> None:
    command = {"command": "python3 scripts/dev/delegate_edit.py --file a.py"}
    result = '{\n  "verdict": "REJECTED"\n}'
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        _entry(T0 - 1000, {"type": "tool_use", "id": "u1", "name": "Bash", "input": command})
        + _entry(T0 + 70_000, {"type": "tool_result", "tool_use_id": "u1", "content": result})
        + _entry(
            T0 + 80_000,
            {"type": "tool_use", "id": "u2", "name": "Edit", "input": {"file_path": "/srv/r/a.py"}},
        )
    )
    (call,) = collect.read_calls(transcript, T0 - 10_000)
    assert (call.kind, call.verdict, call.timed_out) == ("delegate_edit", "REJECTED", False)
    s = _session(tmp_path, agent="edit", model="granite4.1:8b", dir="/tmp/dedit-x/repo")
    s.files = {"a.py"}
    assert collect.link(s, [call]) is call
    assert collect.redid(s, call)
    assert "rejected" in collect.flags_for(s, BY_AGENT["edit"], call)


def test_loads_are_tied_to_the_sessions_own_requests() -> None:
    lines = [
        json.dumps({"MESSAGE": 'msg="loading model via llama-server"', "__REALTIME_TIMESTAMP": t})
        for t in ((T0 + 1000) * 1000, (T0 + 500_000) * 1000)
    ] + [
        json.dumps(
            {"MESSAGE": 'msg="llama-server started in 4.50 seconds"', "__REALTIME_TIMESTAMP": 0}
        )
    ]
    loads = collect.parse_loads(lines[:1] + lines[2:] + lines[1:2])
    assert loads == [Load(T0 + 1000, 4.5), Load(T0 + 500_000, 0.0)]
    s = Session("x", "build", "laguna-xs-2.1:q4_K_M-64k", "/srv/r", T0, T0 + 60_000)
    own = GatewayRequest(T0 + 9000, "under:1", s.model, "workstation", 0, 8500)
    other = GatewayRequest(T0 + 501_000, "under:2", "m:7b", "workstation", 0, 2000)
    assert collect.loads_in(s, loads, [own, other]) == [Load(T0 + 1000, 4.5)]


def _ctx(**kw: Any) -> Context:
    base: dict[str, Any] = {
        "calls": [],
        "requests": [],
        "loads": [],
        "journal_from_ms": T0 - 1,
        "now_ms": T0 + 86_400_000,
        "salt": "s",
        "toplevel": lambda d: None,
    }
    base.update(kw)
    return Context(**base)


def test_a_row_holds_only_closed_set_words(tmp_path: Path) -> None:
    s = _session(tmp_path, parts=[_edit("/srv/r/secret_name.py"), _bash("pytest -q", 0)])
    row = collect.row_for(s, _ctx(toplevel=lambda d: "/srv/r"))
    collect.check_row(row)
    text = json.dumps(row)
    assert "secret_name" not in text and "ses_1" not in text and "/srv" not in text
    assert (row["mode"], row["route"], row["place"], row["usable"]) == ("M3", "on", "repo", True)
    assert row["loads"] == 0 and not row["final"]
    with pytest.raises(WatchError):
        collect.check_row({**row, "place": "/srv/r"})
    with pytest.raises(WatchError):
        collect.check_row({**row, "flags": ["bench/a.py"]})


def test_an_off_route_model_and_an_unreached_journal(tmp_path: Path) -> None:
    s = _session(tmp_path, model="devstral:24b")
    row = collect.row_for(s, _ctx(journal_from_ms=T0 + 1))
    assert row["route"] == "off" and row["loads"] is None and not row["journal_seen"]


def test_a_final_row_is_never_recomputed() -> None:
    old = [{"id": "a", "created_ms": 1, "final": True, "loads": 3}, {"id": "b", "created_ms": 2}]
    new = [
        {"id": "a", "created_ms": 1, "final": True, "loads": None},
        {"id": "b", "created_ms": 2, "x": 1},
    ]
    merged = collect.merge(old, new)
    assert merged[0]["loads"] == 3 and merged[1] == {"id": "b", "created_ms": 2, "x": 1}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_a_later_revert_touching_its_file_is_found(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a",
    )
    (repo / "a.py").write_text("x\n")
    _git(repo, "add", "a.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "Revert fix")
    s = Session("x", "build", "m", str(repo), T0, 0)  # updated at the epoch: the look is open
    s.files = {"a.py"}
    now = int(datetime.now(UTC).timestamp() * 1000)
    assert collect.reverted(str(repo), s, now)
    s.files = {"b.py"}
    assert not collect.reverted(str(repo), s, now)


def _row(usable: bool, silent: bool = False, flags: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"usable": usable, "silent": silent, "flags": list(flags)}


def test_levels_follow_the_plans_rule() -> None:
    assert report.level([_row(True)] * 3, "M1")[0] == "too few"
    assert report.level([_row(True)] * 10, "M1")[0] == "ok"
    assert report.level([_row(False)] * 5, "M1")[0] == "send back"  # lower bound 0.57
    assert report.level([_row(False)] * 4 + [_row(True)] * 6, "M3")[0] == "watch"  # 0.4 point
    assert report.level([_row(False, True, ("empty",))] + [_row(True)] * 9, "M3")[0] == "watch"
    red = _row(False, True, ("suite_red",))
    assert report.level([red, red] + [_row(True)] * 20, "M2")[0] == "send back"
    risky = _row(False, False, ("peer_risk",))
    assert report.level([risky] + [_row(True)] * 20, "M4")[0] == "watch"  # read it by hand


def test_a_mode_counts_its_old_model_before_a_switch_and_its_new_one_after(tmp_path: Path) -> None:
    old, new = (r for r in collect.ROUTES if r.agent == "research")
    before, after = new.since_ms - 60_000, new.since_ms + 60_000
    assert (
        collect.route_for("research", before) == old and collect.route_for("research", after) == new
    )
    assert collect.route_for("research", old.since_ms - 1) == old  # before any routing: the first
    cases = [(old.model, before, "on"), (new.model, before, "off"), (new.model, after, "on"),
             (old.model, after, "off")]  # fmt: skip
    for i, (model, ms, want) in enumerate(cases):
        s = _session(tmp_path / str(i), agent="research", model=model)
        s.created_ms = ms
        row = collect.row_for(s, _ctx())
        assert (row["mode"], row["route"]) == ("M5", want), (model, ms)


def test_a_level_is_the_current_models_own() -> None:
    """Review round 10, R1: M5's "ok" came from the model it had before."""
    new = BY_AGENT["research"]
    old = {"mode": "M5", "week": "2026-W50", "flags": [], "usable": True, "silent": False,
           "route": "on", "place": "repo", "typed": True}  # fmt: skip
    old["created_ms"] = new.since_ms - 1
    now = datetime.fromtimestamp(new.since_ms / 1000 + 86_400, UTC)
    line = "| M5 | since routing | **{}** | failed 0/{}"
    assert any(x.startswith(line.format("too few", 0)) for x in report._levels([old] * 10, now))
    own = {**old, "created_ms": new.since_ms}
    assert any(x.startswith(line.format("ok", 10)) for x in report._levels([own] * 10, now))


def test_the_upgrade_services_switches_become_routes(tmp_path: Path) -> None:
    """Review round 10, R1: the table is typed by hand, so a model the service switched to would
    have been off route and never judged."""
    ledger = tmp_path / "promotions.jsonl"
    assert collect.switched(ledger, collect._TYPED) == []
    row = {"t": "2027-01-04T04:00:00-0500", "cycle": "2027w01", "mode": "M5", "event": "applied",
           "from": "a:1b", "to": "b:1b", "library_commit": "0123456789"}  # fmt: skip
    rows = [{**row, "event": "applying"}, row, {**row, "event": "reverted", "to": "a:1b"}]
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    got = collect.switched(ledger, collect._TYPED)
    assert [(r.mode, r.agent, r.model, r.commit) for r in got] == [
        ("M5", "research", "b:1b", "0123456"), ("M5", "research", "a:1b", "0123456")
    ]  # fmt: skip


def test_the_report_names_each_modes_current_model_and_its_history() -> None:
    assert [r.mode for r in collect.CURRENT] == ["M1", "M2", "M3", "M4", "M5"]
    assert collect.BY_AGENT["tested-edit"].model == collect.BY_AGENT["research"].model
    header = report._mode_table(collect.BY_AGENT["research"], [], [])[0]
    assert header.startswith("### M5: `research` on qwen3.8:27b-64k (since f0145bd")
    assert "before: qwen3.6:27b-64k from f113f62" in header


def test_routing_drift_is_quiet_when_the_config_matches_the_current_routes(tmp_path: Path) -> None:
    config = tmp_path / "opencode.json"
    agents = {r.agent: {"model": f"ollama/{r.model}"} for r in collect.CURRENT}
    config.write_text(json.dumps({"agent": agents}))
    assert report.routing_drift(config, None) == []


def test_routing_drift_names_a_moved_agent(tmp_path: Path) -> None:
    config = tmp_path / "opencode.json"
    config.write_text(json.dumps({"agent": {"git": {"model": "ollama/other:1b"}}}))
    assert report.routing_drift(config, None) == [
        "M4: `git` is on `ollama/other:1b` in opencode.json"
    ]
    config.write_text(json.dumps({"agent": {"git": {"model": "ollama/gemma4:12b"}}}))
    assert report.routing_drift(config, tmp_path / "absent.json") == []


def test_render_counts_scratch_and_off_route_apart() -> None:
    base = {"mode": "M3", "week": "2026-W50", "flags": [], "usable": True, "silent": False}
    base |= {"typed": True, "created_ms": BY_AGENT["build"].since_ms}
    base |= {"journal_seen": True, "loads": 1, "load_secs": 4.0}
    rows = [
        {**base, "route": "on", "place": "repo"},
        {**base, "route": "on", "place": "scratch"},
        {**base, "route": "off", "place": "repo"},
        {**base, "route": "on", "place": "repo", "typed": False},
    ]
    text = report.render(rows, datetime(2026, 12, 14, tzinfo=UTC), [])
    assert "| M3 | 1 | 1 | 1 |" in text  # not its task, scratch, off-route
    assert "| 2026-W50 | 1 | 1 |" in text
