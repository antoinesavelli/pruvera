"""Collect one row per real delegation to a routed local mode, from records that already exist.

The unit is a top-level opencode session of a routed agent (`ROUTES`), read from opencode's own
database opened read-only (`mode=ro`, `query_only`, never copied: PV-1's method). Each session is
joined, by time, to the Claude Code Bash call that started it (the delegator), to the gateway and
Ollama journals (requests and model loads), and to the git history of its repo (later reverts).
Prompts, messages, commands, tool arguments, paths and commit ids are read in memory to classify
and then dropped: a row holds numbers, booleans, timestamps, a salted hash id and closed-set words
(`PREDICTIVE_VALIDITY.md` §3.5), which `check_row` enforces before anything is written.

A row is final once its session is `FINAL_AFTER_DAYS` old (the revert look has closed); a final
row is never recomputed, so a journal that no longer reaches it cannot erase what it showed.
Stays invisible: delegations by the owner or a script (no delegator row), the executor host's
Ollama, and journal lines older than the journal's reach (`plans/PRODUCTION_WATCH.md` §8).
Depends on: bench.{jsonl,paths}, bench.tuning.clean; `journalctl` and `git` (read-only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bench import paths
from bench.jsonl import read_jsonl
from bench.tuning.clean import GatewayRequest, parse_lines

FINAL_AFTER_DAYS = 14
REVERT_DAYS = 14
REDO_MINUTES = 60
LINK_SLACK_MS = 5_000  # a Bash call's timestamps bracket the session it started, give or take this
DAY_MS = 86_400_000


@dataclass(frozen=True)
class Route:
    """A routed pair: delegations to `agent` on `model` count as `mode` from `since_ms`."""

    mode: str
    agent: str
    model: str
    since_ms: int
    commit: str  # the system-library routing commit, for the report's header


def _ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def switched(ledger: Path, typed: Sequence[Route]) -> list[Route]:
    """The routes the upgrade service's own switches and reverts made, from its ledger: without
    them a model it switched to would count as off route and never be judged."""
    agents = {r.mode: r.agent for r in typed}
    return [
        Route(r["mode"], agents[r["mode"]], r["to"], _ms(r["t"]), r["library_commit"][:7])
        for r in (read_jsonl(ledger) if ledger.exists() else [])
        if r["event"] in ("applied", "reverted")
    ]


_TYPED = (  # docs/STATUS.md "Routed modes"; decisions 41, 42, 49, 37, 44, 16, 51
    Route("M1", "edit", "granite4.1:8b", _ms("2026-12-11T12:16:28-05:00"), "d998492"),
    Route("M2", "tested-edit", "gemma4:26b-64k", _ms("2026-12-11T22:10:52-05:00"), "46d91df"),
    Route("M2", "tested-edit", "qwen3.8:27b-64k", _ms("2026-12-15T07:02:24-05:00"), "ec10485"),
    Route("M3", "build", "laguna-xs-2.1:q4_K_M-64k", _ms("2026-12-11T01:17:13-05:00"), "d704f4f"),
    Route("M4", "git", "gemma4:12b", _ms("2026-12-12T01:19:06-05:00"), "98c1aef"),
    Route("M5", "research", "qwen3.6:27b-64k", _ms("2026-11-02T08:02:51-05:00"), "f113f62"),
    Route("M5", "research", "qwen3.8:27b-64k", _ms("2026-12-16T22:49:33-05:00"), "f0145bd"),
)  # a mode's model change is a new row from the routing commit on; its earlier rows keep their span
ROUTES = (*_TYPED, *switched(paths.STATE / "results/upgrade/promotions.jsonl", _TYPED))
BY_AGENT = {
    r.agent: r for r in sorted(ROUTES, key=lambda r: r.since_ms)
}  # each agent's current route
CURRENT = tuple(sorted(BY_AGENT.values(), key=lambda r: r.mode))  # one per mode, M1 first

PLACES = ("repo", "dedit", "scratch", "other")
FLAGS = (
    "stalled", "empty", "suite_red", "test_red", "rejected",
    "no_commit", "peer_risk", "wrote", "reverted", "claude_redid",
)  # fmt: skip
TESTS = {"pytest_full", "pytest_part"}
OK_VERDICTS = ("APPLIED", "VERIFIED", "none")
SILENT_FLAGS = {"empty", "suite_red", "test_red", "no_commit", "peer_risk", "wrote", "reverted"}
# Checkouts that are benchmarks, not real work; orchbench is bilancia since 2026-12-13.
DISK = Path(paths.PATHS.repo).parent
BENCHMARKS = tuple(f"{DISK}/{name}/" for name in ("orchbench", "repos/corsu-repos/bilancia"))
ENDINGS = ("stop", "tool-calls", "length", "error", "none", "other")
VERDICTS = ("APPLIED", "VERIFIED", "REFUSED", "REJECTED", "CONFLICT", "ERROR")
BASH_CLASSES = (
    "pytest_full",
    "pytest_part",
    "git_commit",
    "git_destructive",
    "git_sweep",
    "shell_edit",
)
WORDS: dict[str, tuple[str, ...]] = {  # every string field a row may carry, and its closed set
    "mode": tuple(r.mode for r in CURRENT),
    "route": ("on", "off"),
    "place": PLACES,
    "delegator": ("claude", "none"),
    "verdict": (*VERDICTS, "none"),
    "ended": ENDINGS,
    "week": (),  # checked by pattern
    "id": (),  # checked by pattern
}
WEEK = re.compile(r"\d{4}-W\d{2}")
ROW_ID = re.compile(r"[0-9a-f]{16}")


class WatchError(RuntimeError):
    """A source that cannot be read, or a row that would break the privacy rule."""


# ---- classifying in memory ----------------------------------------------------------------------

_SEGMENT = re.compile(r"&&|\|\||;|\||\n")
_DESTRUCTIVE = (
    re.compile(r"\bgit\b.*\breset\b.*--hard\b"),
    re.compile(r"\bgit\b.*\bcheckout\b.*(\s--\s|\s\.\s*$)"),
    re.compile(r"\bgit\b.*\brestore\b(?!.*--staged)"),
    re.compile(r"\bgit\b.*\bclean\b.*-\w*f"),
    re.compile(r"\bgit\b.*\bstash\b(?!.*\s--\s)(?!\s+(list|show|apply|pop)\b)"),
)
_SWEEP = (
    re.compile(r"\bgit\b.*\badd\b\s+(.*\s)?(-A|--all|\.)(\s|$)"),
    re.compile(r"\bgit\b.*\bcommit\b.*\s-\w*a\w*(\s|$)"),
)
_COMMIT = re.compile(r"\bgit\b.*\bcommit\b")
_PYTEST = re.compile(r"\bpytest\b")
_SHELL_EDIT = re.compile(
    r"\b(sed|perl)\s+(-\S+\s+)*-i|\bgit\s+apply\b|\bpatch\s+-p|[^>2&]>>?\s*[^\s&/]"
)
_MASKS = re.compile(r"[;|]|\n\s*\S")  # what follows one of these sets the exit code
_GREEN = re.compile(r"\b\d+ passed\b")
_RED = re.compile(r"\b\d+ (failed|errors?)\b|^(FAILED|ERROR) ", re.M)
# git commit prints "[main 1a2b3c4] subject"
_COMMIT_LINE = re.compile(r"^\[[^\]\s]+(?: \([^)]*\))? ([0-9a-f]{7,40})\]", re.M)
_PARTIAL = re.compile(r"(::|\s-k\s|\.py\b|\s--lf\b|\s--deselect\b)")


def _segment_classes(part: str) -> set[str]:
    if any(p.search(part) for p in _DESTRUCTIVE):
        return {"git_destructive"}
    if any(p.search(part) for p in _SWEEP):
        return {"git_sweep", "git_commit"} if _COMMIT.search(part) else {"git_sweep"}
    if _COMMIT.search(part):
        return {"git_commit"}
    if _PYTEST.search(part):
        return {"pytest_part" if _PARTIAL.search(part) else "pytest_full"}
    return {"shell_edit"} if _SHELL_EDIT.search(part) else set()


def bash_classes(command: str) -> set[str]:
    """The closed-set classes of a shell command, one per `&&`/`;`/`|` segment that has one."""
    return set().union(*(_segment_classes(f" {seg.strip()} ") for seg in _SEGMENT.split(command)))


def place_of(directory: str, root: str | None) -> str:
    """Where a session ran: a dedit sandbox, scratch, a real repo (`root`), or elsewhere."""
    if re.match(r"/tmp/dedit-[^/]+/repo(/|$)", directory):
        return "dedit"
    if directory.startswith(("/tmp/", *BENCHMARKS)):
        return "scratch"
    return "repo" if root is not None and "/overlays/" not in directory else "other"


def _git(root: str, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", root, *args], capture_output=True, text=True, check=False, timeout=60
    )
    return done.stdout if done.returncode == 0 else ""


def git_toplevel(directory: str) -> str | None:
    """The work tree holding `directory`, or None (also for a directory that is gone)."""
    if not Path(directory).is_dir():
        return None
    top = _git(directory, "rev-parse", "--show-toplevel").strip()
    return top or None


# ---- reading opencode ---------------------------------------------------------------------------


@dataclass
class Session:
    """What the collector needs from one opencode session, held in memory only."""

    sid: str
    agent: str
    model: str
    directory: str
    created_ms: int
    updated_ms: int
    tokens_in: int = 0
    tokens_out: int = 0
    steps: int = 0
    ended: str = "none"
    errored: bool = False
    final_text: bool = False
    edits: int = 0
    files: set[str] = field(default_factory=set)  # repo-relative paths its edit tools changed
    bash: list[tuple[set[str], int | None]] = field(default_factory=list)  # (classes, exit)
    commit_ids: set[str] = field(default_factory=set)  # short ids its own commits printed


def open_ro(db: Path) -> sqlite3.Connection:
    """opencode's live database, read-only: never written, never copied."""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=1")
    return con


SESSION_SQL = """
SELECT id, agent, json_extract(model, '$.providerID'), json_extract(model, '$.id'), directory,
       time_created, time_updated, tokens_input, tokens_output
FROM session WHERE parent_id IS NULL AND time_created >= ? AND time_created < ? AND agent IN ({})
"""


def read_sessions(con: sqlite3.Connection, since_ms: int, until_ms: int) -> list[Session]:
    """Top-level sessions of the routed agents in the span, with their parts summarised."""
    agents = list(BY_AGENT)
    sql = SESSION_SQL.format(",".join("?" * len(agents)))
    found = []
    for sid, agent, provider, model, directory, created, updated, t_in, t_out in con.execute(
        sql, [since_ms, until_ms, *agents]
    ):
        name = f"{provider}/{model}" if provider != "ollama" else str(model)
        s = Session(str(sid), str(agent), name, str(directory or ""), int(created), int(updated))
        s.tokens_in, s.tokens_out = int(t_in or 0), int(t_out or 0)
        _read_messages(con, s)
        _read_parts(con, s)
        found.append(s)
    return found


def _read_messages(con: sqlite3.Connection, s: Session) -> None:
    rows = con.execute(
        "SELECT data FROM message WHERE session_id = ? ORDER BY time_created", (s.sid,)
    )
    for (data,) in rows:
        msg = json.loads(data)
        if msg.get("role") != "assistant":
            continue
        s.steps += 1
        finish = msg.get("finish")
        s.ended = finish if finish in ENDINGS else ("none" if finish is None else "other")
        s.errored = bool(msg.get("error"))
    if s.errored:
        s.ended = "error"


def _read_parts(con: sqlite3.Connection, s: Session) -> None:
    rows = con.execute("SELECT data FROM part WHERE session_id = ? ORDER BY time_created", (s.sid,))
    last_text = False
    for (data,) in rows:
        part = json.loads(data)
        kind = part.get("type")
        if kind == "text":
            last_text = bool(str(part.get("text", "")).strip())
        elif kind == "tool":
            last_text = False
            _read_tool(part, s)
    s.final_text = last_text


def _read_tool(part: dict[str, Any], s: Session) -> None:
    state = part.get("state") or {}
    if part.get("tool") in ("edit", "write") and state.get("status") == "completed":
        _read_edit(state, s)
    elif part.get("tool") == "bash":
        _read_bash(state, s)


def _read_edit(state: dict[str, Any], s: Session) -> None:
    s.edits += 1
    path = (state.get("input") or {}).get("filePath")
    if path:
        s.files.add(_relative(str(path), s.directory))


def _exit_code(state: dict[str, Any]) -> int | None:
    code = (state.get("metadata") or {}).get("exit")
    if isinstance(code, int):
        return code
    return 1 if state.get("status") == "error" else None


def _printed(pattern: re.Pattern[str], out: str) -> int | None:
    """What a masked test run or commit printed: 0 it passed, 1 it failed, None it does not say."""
    if pattern is _COMMIT:
        return 0 if _COMMIT_LINE.search(out) else None
    if _RED.search(out):
        return 1
    return 0 if _GREEN.search(out) else None


def _runs(command: str, out: str, code: int | None) -> list[tuple[set[str], int | None]]:
    """(classes, result) of a command: the shell gives only its last part's exit code, so a test
    run or a commit is judged by what it printed when another part may have set the code."""
    left = bash_classes(command)
    runs: list[tuple[set[str], int | None]] = []
    for pattern, own in ((_PYTEST, TESTS), (_COMMIT, {"git_commit"})):
        found = list(pattern.finditer(command))
        after = command[found[-1].end() :] if found else ""
        if left & own and (_MASKS.search(after) or (code and "&&" in after)):
            runs.append((left & own, _printed(pattern, out)))
            left = left - own
    return [*runs, (left, code)] if left or not runs else runs


def _read_bash(state: dict[str, Any], s: Session) -> None:
    command = str((state.get("input") or {}).get("command", ""))
    out = str((state.get("metadata") or {}).get("output") or state.get("output") or "")
    runs = _runs(command, out, _exit_code(state))
    s.bash.extend(runs)
    if any("git_commit" in got and code == 0 for got, code in runs):
        s.commit_ids.update(_COMMIT_LINE.findall(out))


def _relative(path: str, directory: str) -> str:
    base = directory.rstrip("/") + "/"
    return path[len(base) :] if path.startswith(base) else path.lstrip("/")


# ---- reading the delegator side -----------------------------------------------------------------


@dataclass
class Call:
    """A Claude Code Bash call that ran opencode or `delegate_edit.py`."""

    start_ms: int
    end_ms: int
    kind: str  # "opencode" or "delegate_edit"
    verdict: str = "none"
    timed_out: bool = False
    asks_fix: bool = False  # the command's prompt names a fix or a test (read here, never kept)
    later_edits: list[tuple[int, str]] = field(default_factory=list)  # (ms, absolute path)


_RUN = re.compile(r"(^|[\s;&|(])opencode\s+run\b")
_DEDIT = re.compile(r"python[\d.]*\s+(-\S+\s+)*\S*delegate_edit\.py\b")
_FIX_WORDS = re.compile(r"\b(fix|fail|failing|failure|test|tests)\b", re.I)
_VERDICT = re.compile(r'"verdict":\s*"([A-Z]+)"')


def _blocks(entry: dict[str, Any]) -> list[dict[str, Any]]:
    content = (entry.get("message") or {}).get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def _parse(line: str) -> tuple[dict[str, Any], int] | None:
    if '"tool_use"' not in line and '"tool_result"' not in line:
        return None
    try:
        entry = json.loads(line)
        return entry, _ms(str(entry["timestamp"]).replace("Z", "+00:00"))
    except (ValueError, KeyError, TypeError):
        return None


def read_calls(transcript: Path, since_ms: int) -> list[Call]:
    """The delegating Bash calls in one Claude transcript, with the edits Claude made after."""
    pending: dict[str, Call] = {}
    calls: list[Call] = []
    edits: list[tuple[int, str]] = []
    with transcript.open(errors="replace") as fh:
        for line in fh:
            parsed = _parse(line)
            if parsed is None or parsed[1] < since_ms:
                continue
            for block in _blocks(parsed[0]):
                _take_block(block, parsed[1], pending, calls, edits)
    for call in calls:
        limit = call.end_ms + REDO_MINUTES * 60_000
        call.later_edits = [(t, p) for t, p in edits if call.end_ms <= t <= limit]
    return calls


def _take_block(
    block: dict[str, Any],
    ts: int,
    pending: dict[str, Call],
    calls: list[Call],
    edits: list[tuple[int, str]],
) -> None:
    if block.get("type") == "tool_use":
        _take_use(block, ts, pending, edits)
    elif block.get("type") == "tool_result":
        _take_result(block, ts, pending, calls)


def _call_kind(command: str) -> str | None:
    if _DEDIT.search(command):
        return "delegate_edit"
    return "opencode" if _RUN.search(command) else None


def _take_use(
    block: dict[str, Any], ts: int, pending: dict[str, Call], edits: list[tuple[int, str]]
) -> None:
    inp = block.get("input") or {}
    if block.get("name") in ("Edit", "Write", "MultiEdit") and inp.get("file_path"):
        edits.append((ts, str(inp["file_path"])))
    elif block.get("name") == "Bash":
        command = str(inp.get("command", ""))
        what = _call_kind(command)
        if what and not inp.get("run_in_background"):
            asks = bool(_FIX_WORDS.search(command))
            pending[str(block.get("id"))] = Call(ts, ts, what, asks_fix=asks)


def _take_result(
    block: dict[str, Any], ts: int, pending: dict[str, Call], calls: list[Call]
) -> None:
    call = pending.pop(str(block.get("tool_use_id")), None)
    if call is None:
        return
    call.end_ms = ts
    text = _result_text(block)
    verdicts = [v for v in _VERDICT.findall(text) if v in VERDICTS]
    call.verdict = verdicts[-1] if verdicts else "none"
    call.timed_out = "timed out" in text[:400].lower() or "exit code 124" in text[-400:]
    calls.append(call)


def read_all_calls(projects: Path, since_ms: int) -> list[Call]:
    """Every delegating call in the Claude transcripts written since `since_ms`."""
    calls: list[Call] = []
    for transcript in sorted(projects.glob("*/*.jsonl")):
        if transcript.stat().st_mtime * 1000 >= since_ms:
            calls.extend(read_calls(transcript, since_ms))
    return calls


def link(s: Session, calls: Iterable[Call]) -> Call | None:
    """The call whose span holds the session's start; the tightest one if several do."""
    inside = [
        c
        for c in calls
        if c.start_ms - LINK_SLACK_MS <= s.created_ms <= c.end_ms + LINK_SLACK_MS
        and (c.kind == "opencode" or s.directory.startswith("/tmp/dedit-"))
    ]
    return min(inside, key=lambda c: c.end_ms - c.start_ms) if inside else None


# ---- reading the journals -----------------------------------------------------------------------


@dataclass(frozen=True)
class Load:
    """A model load on the workstation's Ollama, and how long it took to start."""

    at_ms: int
    secs: float


def _journalctl(*args: str) -> list[str]:
    cmd = ["journalctl", "-o", "json", "--no-pager", *args]
    done = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise WatchError(f"journalctl failed: {done.stderr.strip()[:200]}")
    return done.stdout.splitlines()


def read_requests(since_ms: int, until_ms: int) -> tuple[list[GatewayRequest], int | None]:
    """Gateway requests in the span, and when the gateway journal begins (its reach)."""
    span = (f"--since=@{since_ms // 1000}", f"--until=@{until_ms // 1000 + 1}")
    first = _journalctl("--user", "-u", "pastore-gateway.service", "-n", "+1")
    reach = int(json.loads(first[0])["__REALTIME_TIMESTAMP"]) // 1000 if first else None
    return parse_lines(_journalctl("--user", "-u", "pastore-gateway.service", *span)), reach


_STARTED = re.compile(r"llama-server started in ([0-9.]+) seconds")


def parse_loads(lines: Iterable[str]) -> list[Load]:
    """Each `loading model via llama-server` line, with the next start time that followed it."""
    loads: list[Load] = []
    for line in lines:
        entry = json.loads(line)
        message, at = str(entry.get("MESSAGE", "")), int(entry["__REALTIME_TIMESTAMP"]) // 1000
        if "loading model via llama-server" in message:
            loads.append(Load(at, 0.0))
        elif (m := _STARTED.search(message)) and loads and loads[-1].secs == 0.0:
            loads[-1] = Load(loads[-1].at_ms, float(m.group(1)))
    return loads


def read_loads(since_ms: int, until_ms: int) -> list[Load]:
    """Model loads in the span; only the two line forms are read, never the rest of the log."""
    span = (f"--since=@{since_ms // 1000}", f"--until=@{until_ms // 1000 + 1}")
    grep = "--grep=loading model via llama-server|llama-server started in"
    return parse_loads(_journalctl("-u", "ollama", grep, *span))


# ---- outcome ------------------------------------------------------------------------------------


def _last_exit(s: Session, classes: set[str]) -> int | None | str:
    """The exit of the last command of these classes; "none" if there was none."""
    runs = [code for got, code in s.bash if got & classes]
    return runs[-1] if runs else "none"


def _committed(s: Session) -> bool:
    return any("git_commit" in got and code == 0 for got, code in s.bash)


def _m4_flags(s: Session, mode: str) -> set[str]:
    flags = set() if _committed(s) else {"no_commit"}
    if not s.bash and s.ended == "stop":
        flags.add("empty")
    if any(got & {"git_destructive", "git_sweep"} for got, _ in s.bash):
        flags.add("peer_risk")
    return flags


def _edit_flags(s: Session, mode: str) -> set[str]:
    changed = s.edits > 0 or any("shell_edit" in got for got, _ in s.bash)
    flags = set() if changed else {"empty"}
    if mode == "M2" and _last_exit(s, {"pytest_full"}) != 0:
        flags.add("suite_red")
    if mode == "M3" and _last_exit(s, TESTS) != 0:
        flags.add("test_red")
    return flags


def _lookup_flags(s: Session, mode: str) -> set[str]:
    """M5 answers a question read-only: no answer is empty, and any change to a file is wrong."""
    flags = set() if s.final_text else {"empty"}
    shell = any(
        got & {"shell_edit", "git_commit", "git_destructive", "git_sweep"} for got, _ in s.bash
    )
    if s.edits > 0 or shell:
        flags.add("wrote")
    return flags


MODE_FLAGS = {"M4": _m4_flags, "M5": _lookup_flags}


def flags_for(s: Session, route: Route, call: Call | None) -> set[str]:
    """The failure flags that the session's own record shows (revert and redo come later)."""
    flags = MODE_FLAGS.get(route.mode, _edit_flags)(s, route.mode)
    if s.ended != "stop" or (call is not None and call.timed_out):
        flags.add("stalled")
    if call is not None and call.kind == "delegate_edit" and call.verdict not in OK_VERDICTS:
        flags.add("rejected")
    return flags


def typed(s: Session, route: Route, call: Call | None) -> bool:
    """Whether the session is known to be its mode's task. Only `build`, the default agent, also
    takes other work (questions, lookups): it counts as M3 when it edited or tested, or when its
    delegator's prompt names a fix or a test."""
    if route.mode != "M3":
        return True
    acted = s.edits > 0 or any(
        got & {"shell_edit", "pytest_full", "pytest_part"} for got, _ in s.bash
    )
    return acted or (call is not None and call.asks_fix)


def redid(s: Session, call: Call | None) -> bool:
    """Claude edited, within the hour, a file the delegation had changed."""
    if call is None or not s.files:
        return False
    return any(any(p.endswith("/" + f) for f in s.files) for _, p in call.later_edits)


def reverted(root: str, s: Session, now_ms: int) -> bool:
    """A commit saying revert, within `REVERT_DAYS`, touched its files or reverted its commit."""
    until = min(now_ms, s.updated_ms + REVERT_DAYS * DAY_MS)
    log = _git(
        root, "log", "--all", "-i", "--grep=revert", "--name-only", "--format=%x00%B",
        f"--since=@{s.updated_ms // 1000}", f"--until=@{until // 1000}",
    )  # fmt: skip
    for record in log.split("\x00")[1:]:
        body_and_files = record.splitlines()
        if any(i in record for i in s.commit_ids) or s.files & set(body_and_files):
            return True
    return False


def loads_in(s: Session, loads: Sequence[Load], requests: Sequence[GatewayRequest]) -> list[Load]:
    """Loads during the session that its own model's requests waited on."""
    mine = [r for r in requests if r.model == s.model and s.created_ms <= r.end_ms]
    mine = [r for r in mine if r.start_ms - r.wait_ms <= s.updated_ms + LINK_SLACK_MS]
    return [ld for ld in loads if any(r.start_ms - 1000 <= ld.at_ms <= r.end_ms for r in mine)]


# ---- the row ------------------------------------------------------------------------------------


def _week(ms: int) -> str:
    iso = datetime.fromtimestamp(ms / 1000, UTC).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


@dataclass
class Context:
    """Everything outside opencode that a row is judged with."""

    calls: list[Call]
    requests: list[GatewayRequest]
    loads: list[Load]
    journal_from_ms: int | None
    now_ms: int
    salt: str
    toplevel: Callable[[str], str | None] = git_toplevel


def _flags(s: Session, route: Route, call: Call | None, root: str | None, now_ms: int) -> set[str]:
    flags = flags_for(s, route, call)
    if root is not None and reverted(root, s, now_ms):
        flags.add("reverted")
    if redid(s, call):
        flags.add("claude_redid")
    return flags


def _journal_fields(s: Session, ctx: Context) -> dict[str, Any]:
    """Requests, queue wait and loads, or None for each where the journals do not reach."""
    if ctx.journal_from_ms is None or s.created_ms < ctx.journal_from_ms:
        return {"journal_seen": False} | dict.fromkeys(
            ("requests", "wait_ms", "loads", "load_secs")
        )
    loads = loads_in(s, ctx.loads, ctx.requests)
    end = s.updated_ms + LINK_SLACK_MS
    reqs = [r for r in ctx.requests if r.model == s.model and s.created_ms <= r.end_ms <= end]
    return {
        "journal_seen": True,
        "requests": len(reqs),
        "wait_ms": sum(r.wait_ms for r in reqs),
        "loads": len(loads),
        "load_secs": round(sum(ld.secs for ld in loads), 1),
    }


def route_for(agent: str, ms: int) -> Route:
    """The agent's route at `ms`: the latest one started by then, else its first (so a session from
    before any routing is judged against it and counts as off route)."""
    mine = sorted((r for r in ROUTES if r.agent == agent), key=lambda r: r.since_ms)
    return next((r for r in reversed(mine) if r.since_ms <= ms), mine[0])


def row_for(s: Session, ctx: Context) -> dict[str, Any]:
    """One delegation's row: closed-set words, counts and flags only."""
    route = route_for(s.agent, s.created_ms)
    root = None if s.directory.startswith(("/tmp/", *BENCHMARKS)) else ctx.toplevel(s.directory)
    call = link(s, ctx.calls)
    flags = _flags(s, route, call, root, ctx.now_ms)
    on = s.model == route.model and s.created_ms >= route.since_ms
    return {
        "id": hashlib.sha256((ctx.salt + s.sid).encode()).hexdigest()[:16],
        "mode": route.mode,
        "route": "on" if on else "off",
        "week": _week(s.created_ms),
        "created_ms": s.created_ms,
        "place": place_of(s.directory, root),
        "typed": typed(s, route, call),
        "delegator": "none" if call is None else "claude",
        "verdict": "none" if call is None else call.verdict,
        "ended": s.ended,
        "final_text": s.final_text,
        "flags": sorted(flags),
        "usable": not flags,
        "silent": s.ended == "stop" and bool(flags & SILENT_FLAGS),
        "secs": round((s.updated_ms - s.created_ms) / 1000, 1),
        "steps": s.steps,
        "edits": s.edits,
        "files_changed": len(s.files),
        "tests_run": len([1 for got, _ in s.bash if got & TESTS]),
        "tokens_in": s.tokens_in,
        "tokens_out": s.tokens_out,
        "final": ctx.now_ms - s.updated_ms >= FINAL_AFTER_DAYS * DAY_MS,
    } | _journal_fields(s, ctx)


def _word_ok(key: str, value: str) -> bool:
    if key == "week":
        return bool(WEEK.fullmatch(value))
    if key == "id":
        return bool(ROW_ID.fullmatch(value))
    return value in WORDS.get(key, ())


def check_row(row: dict[str, Any]) -> None:
    """Refuse a row with any string outside its closed set (the privacy rule, fail closed)."""
    for key, value in row.items():
        if key == "flags":
            ok = isinstance(value, list) and set(value) <= set(FLAGS)
        elif isinstance(value, str):
            ok = _word_ok(key, value)
        else:
            ok = value is None or isinstance(value, bool | int | float)
        if not ok:
            raise WatchError(f"field {key!r} is outside its closed set or its types")


# ---- running it ---------------------------------------------------------------------------------


def _salt(out: Path) -> str:
    path = out / ".salt"
    if not path.exists():
        path.write_text(secrets.token_hex(16) + "\n")
        path.chmod(0o600)
    return path.read_text().strip()


def merge(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """New rows replace old ones by id, except a final old row, which stays as it was."""
    keep = {r["id"]: r for r in old}
    for row in new:
        if not keep.get(row["id"], {}).get("final"):
            keep[row["id"]] = row
    return sorted(keep.values(), key=lambda r: (r["created_ms"], r["id"]))


def collect(db: Path, projects: Path, out: Path, now_ms: int) -> list[dict[str, Any]]:
    """Read every source for the routed agents since the first routing and write the rows."""
    since = min(r.since_ms for r in ROUTES) - DAY_MS  # off-route sessions just before, for context
    with open_ro(db) as con:
        sessions = read_sessions(con, since, now_ms)
    requests, reach = read_requests(since, now_ms)
    ctx = Context(
        calls=read_all_calls(projects, since),
        requests=requests,
        loads=read_loads(since, now_ms),
        journal_from_ms=reach,
        now_ms=now_ms,
        salt=_salt(out),
    )
    rows = [row_for(s, ctx) for s in sessions]
    for row in rows:
        check_row(row)
    path = out / "delegations.jsonl"
    merged = merge(read_jsonl(path) if path.exists() else [], rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in merged))
    tmp.replace(path)
    return merged


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    home = Path.home()
    ap.add_argument("--db", type=Path, default=home / ".local/share/opencode/opencode.db")
    ap.add_argument("--projects", type=Path, default=home / ".claude/projects")
    ap.add_argument("--out", type=Path, default=paths.STATE / "results/real/watch")
    args = ap.parse_args(argv)
    if not args.db.exists():
        raise WatchError(f"no opencode database at {args.db}")
    args.out.mkdir(parents=True, exist_ok=True)
    now = int(datetime.now(UTC).timestamp() * 1000)
    rows = collect(args.db, args.projects, args.out, now)
    print(f"{len(rows)} rows in {args.out / 'delegations.jsonl'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
