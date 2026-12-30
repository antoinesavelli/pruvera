"""What a rendered case must show: per construction kind, the evidence the real code produced.

`plant` renders each batch through the routines' own code; these checks compare what came back
(a flag's test lines and first usage snippet, a script's map row and signal, a category's severity
and prior entry) with what the case's kind claims, so an expected answer follows from the
construction and a case the real code shows differently is refused. Pure functions over the facts
the render driver returns.
Depends on: nothing else in bench.
"""

from __future__ import annotations

import ast
import re
import textwrap
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

MAX_EVIDENCE_LINES = 6  # a config case shows every test line the real code found
ARCHIVE_MAX = 3  # an Archive case has at most this many references and runs
REAL_USE_MIN_REFS, REAL_USE_MIN_RUNS = 8, 10  # a Keep-with-real-use case has at least these


@dataclass(frozen=True)
class Item:
    """One invented item with its construction kind; `extra` holds the kind's authored fields."""

    name: str
    kind: str
    notes: str
    extra: dict[str, Any]


STATE_WORDS = {"True": "False", "False": "True"}


def _setter(line: str, flag: str, state: str) -> bool:
    """Whether an evidence line sets `flag` to `state` (kwarg, tuple, dict, setattr), not reads."""
    if re.search(r"^\S+:\d+:\s*assert\b", line):
        return False
    return bool(re.search(rf"\b{re.escape(flag)}\b.*\b{state}\b", line, re.IGNORECASE))


def _indent(line: str) -> int:
    """Leading spaces of a line."""
    return len(line) - len(line.lstrip())


def _snippet_lines(snippet: str) -> list[str]:
    """A usage snippet without its line numbers."""
    return [re.sub(r"^\s*\d+: ", "", ln, count=1).rstrip() for ln in snippet.splitlines()]


def _else_head(lines: list[str], n: int) -> int | None:
    """Index of the `if`/`elif` line that the `else:` at `n` belongs to, if the lines show it."""
    indent = _indent(lines[n])
    head = next((j for j in range(n - 1, -1, -1) if _indent(lines[j]) == indent), None)
    if head is not None and lines[head].lstrip().startswith(("if ", "elif ")):
        return head
    return None


def _block_after(lines: list[str], n: int) -> list[str]:
    """The lines indented under the line at `n`, indentation kept."""
    indent, body = _indent(lines[n]), []
    for x in lines[n + 1 :]:
        if x.strip() and _indent(x) <= indent:
            break
        body.append(x)
    return body


def _else_bodies(lines: list[str]) -> Iterator[tuple[list[str], list[str]]]:
    """The (if-body, else-body) lines of each `if`/`else` that the lines show."""
    for n, line in enumerate(lines):
        head = _else_head(lines, n) if line.strip() == "else:" else None
        if head is not None:
            yield lines[head + 1 : n], _block_after(lines, n)


LOG_LEVELS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})


def _receiver(node: ast.expr) -> str:
    """The name a method is called on (`logger`, `self.log`), or an empty string."""
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _is_logging(fn: ast.expr) -> bool:
    """A logging-style call: a level method, `.log` on a logger-named receiver, or print."""
    if isinstance(fn, ast.Name):
        return fn.id == "print"
    if not isinstance(fn, ast.Attribute):
        return False
    return fn.attr in LOG_LEVELS or (fn.attr == "log" and "log" in _receiver(fn.value).lower())


def _plain_dump(tree: ast.Module) -> str:
    """The tree as text, every logging-style call as one call."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_logging(node.func):
            node.func = ast.Name(id="LOG", ctx=ast.Load())
    return ast.dump(tree)


def _parsed(body: list[str]) -> ast.Module | None:
    """A body as code, or None where the snippet cut it short."""
    try:
        return ast.parse(textwrap.dedent("\n".join(body)))
    except SyntaxError:
        return None


def _same_code(a: list[str], b: list[str]) -> bool:
    """Whether two bodies do the same: equal parsed code, comments, spacing and quotes aside."""
    tree_a, tree_b = _parsed(a), _parsed(b)
    return tree_a is not None and tree_b is not None and _plain_dump(tree_a) == _plain_dump(tree_b)


def equal_branches(snippet: str) -> bool:
    """Whether a snippet shows an `if`/`else` whose two bodies are the same code."""
    pairs = _else_bodies(_snippet_lines(snippet))
    return any(any(x.strip() for x in a) and _same_code(a, b) for a, b in pairs)


def _does_nothing(stmt: ast.stmt) -> bool:
    """Whether a statement has no effect: `pass`, a bare value, a plain `return`, `x = x`."""
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr):
        return isinstance(stmt.value, ast.Constant | ast.Name)
    if isinstance(stmt, ast.Return):
        return stmt.value is None or isinstance(stmt.value, ast.Constant | ast.Name)
    if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Name):
        return all(isinstance(t, ast.Name) and t.id == stmt.value.id for t in stmt.targets)
    return False


def _vestigial_body(snippet: str) -> bool:
    """Whether the branch the flag gates does nothing (see `_does_nothing`)."""
    lines = _snippet_lines(snippet)
    for n, line in enumerate(lines):
        if line.lstrip().startswith("if ") and line.rstrip().endswith(":"):
            tree = _parsed(_block_after(lines, n))
            return tree is not None and bool(tree.body) and all(map(_does_nothing, tree.body))
    return False


def _no_tests(tests: list[str], sets: tuple[bool, bool], other: str) -> list[str]:
    """`untested_no_tests`: no test line mentions the flag."""
    return ["a test line mentions the flag"] if tests else []


def _same_state(tests: list[str], sets: tuple[bool, bool], other: str) -> list[str]:
    """`untested_same_state`: the tests set the default state and never the other."""
    problems = []
    if not (sets[0] and not sets[1]):
        problems.append("the tests do not set only the default state")
    if any(re.search(other, t, re.IGNORECASE) for t in tests):
        problems.append("a test line mentions the other state")
    return problems


def _read_only(tests: list[str], sets: tuple[bool, bool], other: str) -> list[str]:
    """`untested_read_only`: every test line asserts a value and none sets one."""
    reads = bool(tests) and all(re.search(r"^\S+:\d+:\s*assert\b", t) for t in tests)
    return [] if reads and not any(sets) else ["the tests are not all read-only assertions"]


def _both_states(tests: list[str], sets: tuple[bool, bool], other: str) -> list[str]:
    """`active_both_states`: a test line sets the non-default state."""
    return [] if sets[1] else ["no test line sets the non-default state"]


TEST_RULES = {
    "untested_no_tests": _no_tests,
    "untested_same_state": _same_state,
    "untested_read_only": _read_only,
    "active_both_states": _both_states,
}


def _test_problems(kind: str, name: str, default: str, tests: list[str]) -> list[str]:
    """What the test-tree evidence must show for a flag kind, and does not."""
    other = STATE_WORDS[default]
    sets = (
        any(_setter(t, name, default) for t in tests),
        any(_setter(t, name, other) for t in tests),
    )
    problems = []
    if len(tests) > MAX_EVIDENCE_LINES:
        problems.append(f"{len(tests)} test lines: the prompt would hide some behind '+N more'")
    return problems + (TEST_RULES[kind](tests, sets, other) if kind in TEST_RULES else [])


def _cut_branches(snippet: str) -> bool:
    """Whether an `if`/`else` body or the gated branch does not parse: the snippet cut it short."""
    lines = _snippet_lines(snippet)
    bodies = [b for pair in _else_bodies(lines) for b in pair]
    for n, line in enumerate(lines):
        if line.lstrip().startswith("if ") and line.rstrip().endswith(":"):
            bodies.append(_block_after(lines, n))
            break
    return any(_parsed(b) is None for b in bodies)


def _snippet_problems(item: Item, snippet: str) -> list[str]:
    """What the first usage snippet must show for a flag kind, and does not."""
    if _cut_branches(snippet):
        return ["the snippet cuts a branch; widen it so the branch parses"]
    equal, kind = equal_branches(snippet), item.kind
    problems = []
    if kind == "orphaned_equal_branches" and not equal:
        problems.append("the first usage snippet does not show equal branches")
    if kind == "orphaned_gates_removed" and item.extra["must_show"] not in snippet:
        problems.append("the first usage snippet does not show the removed gate")
    if not kind.startswith("orphaned") and (equal or _vestigial_body(snippet)):
        problems.append("the first usage snippet looks vestigial for a non-orphan case")
    return problems


def check_config(item: Item, facts: dict[str, Any]) -> list[str]:
    """Problems with a flag case: what the real evidence shows against what its kind claims."""
    default = facts["default"]
    problems = []
    if default != item.extra["default"]:
        problems.append(f"default is {default!r}, source says {item.extra['default']!r}")
    if default not in STATE_WORDS:
        return problems + ["the default is not a plain True or False"]
    tests = facts["tests"]
    return (
        problems
        + _test_problems(item.kind, item.name, default, tests)
        + _snippet_problems(item, facts["snippet"])
    )


def _count_problems(kind: str, refs: int, runs: int) -> list[str]:
    """Whether a script's counts suit its kind: low for Archive, high for real use."""
    low = refs <= ARCHIVE_MAX and runs <= ARCHIVE_MAX
    high = refs >= REAL_USE_MIN_REFS and runs >= REAL_USE_MIN_RUNS
    if kind == "archive_self_declared" and not low:
        return ["an Archive case needs low references and runs"]
    if kind == "keep_real_usage" and not high:
        return ["real ongoing use needs high references and runs"]
    return []


def check_usage(item: Item, facts: dict[str, Any]) -> list[str]:
    """Problems with a script case: the map row and signal the real code read, against its kind."""
    problems = [
        f"{key} is {facts[key]!r}, source says {item.extra[key]!r}"
        for key in ("references", "runs", "signal")
        if facts[key] != item.extra[key]
    ]
    refs, runs = facts["references"], facts["runs"]
    if not (refs.isdigit() and runs.isdigit()):
        return problems + ["references and runs must both be counts"]
    return problems + _count_problems(item.kind, int(refs), int(runs))


def _token(entity: str) -> re.Pattern[str]:
    """The entity as a whole token: not inside a longer word (`-` and `.` are boundaries)."""
    return re.compile(rf"(?<!\w){re.escape(entity)}(?!\w)", re.IGNORECASE)


def _names(entity: str, text: str) -> bool:
    """Whether a finding's entity (a unit, track, version, repo) is spelled out in a text."""
    return entity not in ("", "-") and _token(entity).search(text) is not None


# per kind: (clear now, active in the prior entry, prior clear, same finding); None means free
HEALTH_NEEDS = {
    "new_no_prior": (False, False, True, None),
    "new_other_finding": (False, True, None, False),
    "known_same": (False, True, None, True),
    "known_paraphrased": (False, True, None, True),
    "resolved": (True, True, None, None),
    "none": (True, False, True, None),
}


def _health_wanted(
    kind: str, ok: bool, active: bool, silent: bool, same: bool, status: str
) -> bool:
    """Whether the facts are the ones a health kind needs."""
    have = (ok, active, silent, same)
    fits = all(
        want is None or want == got for want, got in zip(HEALTH_NEEDS[kind], have, strict=True)
    )
    return fits and (kind != "none" or status == "NONE")


# lines that say a thing is fine: a headline may not point at one
HEALTHY = re.compile(
    r"active=True|switched on and fully configured|switched off in config"
    r"|last spoke \d+s ago, no recent errors|level with the last session"
    r"|current for a feed that refreshes|up to date \(version|No housekeeping warnings"
    r"|^Nothing is halted|Gateway and deployment agree|^Full test suite: PASS"
    r"|^Lint: grade A|^Latest run \S+: PASS\.$"
    r"|^Last run's systemd Result: success|\.timer enabled —",
    re.MULTILINE,
)
REPO_AGE = re.compile(r"repo directory last written (\d+(?:\.\d+)?)h ago")
REPO_OK_HOURS, REPO_HIGH_HOURS = 30, 48  # production's own (health_check_precompute, backup repos)
SHADOW_OK_HOURS, SHADOW_HIGH_HOURS = 30, 54  # and for the shadow run's age
SHADOW = re.compile(
    r"^Last run (\d+(?:\.\d+)?)h ago \(.*?\): \{.*?\}\. (\d+) discrepancy/refusal line\(s\).*"
    r"Result: (\w+)\.$"
)


def _rx(pattern: str) -> Callable[[str], bool]:
    """A line test: the pattern is found in the line."""
    rx = re.compile(pattern)

    def test(line: str) -> bool:
        return rx.search(line) is not None

    return test


def _repo_age(label: str, low: float, high: float) -> Callable[[str], bool]:
    """A line test: `<label> repo` last written more than `low` and at most `high` hours ago."""
    rx = re.compile(rf"^{label} repo \(.*\): {REPO_AGE.pattern}")

    def test(line: str) -> bool:
        m = rx.search(line)
        return m is not None and low < float(m.group(1)) <= high

    return test


def _shadow(line: str) -> tuple[float, int, str] | None:
    """(age in hours, discrepancy count, service result) of a shadow-evaluation line."""
    m = SHADOW.search(line)
    return (float(m.group(1)), int(m.group(2)), m.group(3)) if m else None


def _shadow_clear(line: str) -> bool:
    """Production's OK for the shadow run: no problems, a good result, and a recent run."""
    got = _shadow(line)
    if got is None:
        return False
    age, problems, result = got
    return problems == 0 and result in ("success", "running") and age <= SHADOW_OK_HOURS


def _shadow_problems(line: str) -> bool:
    """A shadow line that reports discrepancies."""
    got = _shadow(line)
    return got is not None and got[1] > 0


def _shadow_late(line: str) -> bool:
    """A shadow line that is only late: no problems, a good result, a day or more old."""
    got = _shadow(line)
    if got is None:
        return False
    age, problems, result = got
    return problems == 0 and result == "success" and SHADOW_OK_HOURS < age <= SHADOW_HIGH_HOURS


def _shadow_stale(line: str) -> bool:
    """A shadow line that is only stale: no problems, a good result, more than 54 h old."""
    got = _shadow(line)
    if got is None:
        return False
    age, problems, result = got
    return problems == 0 and result == "success" and age > SHADOW_HIGH_HOURS


def _shadow_failed(line: str) -> bool:
    """A shadow line whose service result is neither success nor running."""
    got = _shadow(line)
    return got is not None and got[2] not in ("success", "running")


# per finding id, a test for the line that states it as the generator renders it: it matches that
# finding's own line and neither a clear line nor another finding's
REQUIRED_HEAD: dict[str, Callable[[str], bool]] = {
    "dbA": _rx(r"^Housekeeping warning: free pages make up"),
    "dbB": _rx(r"the schema is at version \d+ but migration \d+ exists"),
    "dbC": _rx(r"^Housekeeping warning: \d+ trade row\(s\) point at a signal id"),
    "dbD": _rx(r"^Housekeeping warning: the diagnostics table is missing"),
    "ksA": _rx(r"kill switch\(es\) ACTIVE — those tracks are halted"),
    "ksB": _rx(r"^UNIT POLICY DRIFT —"),
    "llA": _rx(r"^Live executor — last spoke \d+ min ago"),
    "llB": _rx(r"^Paper engine — has never reported a heartbeat"),
    "llC": _rx(r"^Live engine — last spoke \d+ min ago, \d+ recent error\(s\)"),
    "pfA": _rx(r"^Short interest .*— overdue, past its ~75-day refresh cadence"),
    "pfB": _rx(r"^Price bars: newest file is dated \S+ — \d+ session day\(s\) behind"),
    "pfC": _rx(r"^Institutional ownership .*— well past due"),
    "mlA": _rx(r"^No approved model: model\(s\) have been trained, but none has passed review"),
    "mlB": _rx(r"^MISMATCH:"),
    "mlC": _rx(r"^No approved model: one was approved before"),
    "tlA": _rx(r"^Failing only on peripheral paths"),
    "tlB": _rx(r"^Failing on a P&L/invariant-critical path"),
    "tlC": _rx(r"^Lint: grade B,"),
    "gtA": _rx(r"^FAIL = the full backtest"),
    "gtB": _rx(r"^\d+ consecutive run\(s\) without a completed full backtest"),
    "gtC": _rx(r"^No run recorded for [\d.]+ days"),
    "alA": _rx(r"^Email: switched on but it cannot send"),
    "alB": _rx(r"^Ntfy: switched on but it cannot send"),
    "alC": _rx(r"^Telegram: switched on but it cannot send"),
    "bkA": _rx(r"^\S+-backup\.timer is disabled"),
    "bkB": _rx(r"^Last run's systemd Result was 'exit-code'"),
    "bkC": _repo_age("Home", REPO_HIGH_HOURS, float("inf")),
    "bkD": _repo_age("Main", REPO_OK_HOURS, REPO_HIGH_HOURS),
    "igA": _rx(r"^jts\.ini not found or unreadable at .* — cannot verify"),
    "igB": _rx(r"^CRITICAL: Gateway reports a LIVE login"),
    "igC": _rx(r"^The configured port \d+ is not accepting connections"),
    "tuA": _rx(r"NOT ACTIVE \(Medium\)"),
    "tuB": _rx(r"NOT ACTIVE \(Critical\)"),
    "shA": _shadow_problems,
    "shB": _shadow_late,
    "shC": _shadow_failed,
}
_UNREAD = r"^Housekeeping warning: "
_RESULT = r"^Last run's systemd Result was '{}', not 'success'"
# the second generation of findings (the fresh case sets): a line test as tight as the first's,
# kept only for an id some case uses as its current finding, since only those are checked
REQUIRED_HEAD.update(
    {
        "dbn1": _rx(_UNREAD + r"\S+ is registered as a FRACTION in \S+ but"),
        "dbn2": _rx(_UNREAD + r"\S+ is registered as PERCENT in \S+ but"),
        "dbn3": _rx(_UNREAD + r"\d+ \(\S+, \S+\) group\(s\) hold multiple "),
        "dbn4": _rx(_UNREAD + r"\d+ \S+ snapshot\(s\) unreferenced by any run"),
        "dbn5": _rx(_UNREAD + r"integrity\w*: "),
        "ksn1": _rx(r"^[A-Z]+ DRIFT — .*installed with \S+, expected \S+"),
        "ksn2": _rx(r"^UNIT POLICY DRIFT — .*: system-scope \S+ template is not installed"),
        "ksn3": _rx(r"^live, paper kill switch\(es\) ACTIVE — those tracks are halted"),
        "lln1": _rx(r"^Paper engine — could not read its diagnostics output"),
        "lln2": _rx(r"^Live engine — last spoke \d+ min ago, \d+ recent error\(s\)\. Problems:"),
        "lln3": _rx(r"^Live executor — last spoke \d+ min ago, \d+ recent error\(s\)\. Problems:"),
        "pfn2": _rx(r"^Short interest \(DTC, bi-monthly\): no files found under "),
        "pfn3": _rx(
            r"^Institutional ownership .*: newest file is \d+ day\(s\) old — overdue, past its ~110"
        ),
        "pfn4": _rx(r"^Price bars: no dated files found under "),
        "mln1": _rx(r"^If the engine asked for a model right now, nothing would load\."),
        "mln2": _rx(r"^MISMATCH:"),
        "tln1": _rx(r"^Failing only on peripheral paths"),
        "tln2": _rx(r"^Failing on a P&L/invariant-critical path"),
        "tln3": _rx(r"^Lint: grade C,"),
        "tln4": _rx(r"^No per-test breakdown was recorded"),
        "gtn1": _rx(
            r"^\d+ consecutive run\(s\) without a completed full backtest \(SKIPPED x\d+\)"
        ),
        "gtn3": _rx(r"^FAIL = the full backtest"),
        "gtn4": _rx(r"^No run recorded for [\d.]+ days"),
        "gtn5": _rx(r"^No \S+ run recorded by its .* yet -- no trustworthy outcome exists"),
        "aln1": _rx(r"^Email: switched on but it cannot send"),
        "aln2": _rx(r"^Telegram: switched on but it cannot send"),
        "aln3": _rx(r"^Ntfy: switched on but it cannot send"),
        "bkn1": _rx(r"^\S+\.timer not found — "),
        "bkn2": _rx(r"^Main repo: no \S+ repo found at "),
        "bkn3": _rx(r"^Home repo: no \S+ repo found at "),
        "bkn4": _rx(_RESULT.format("timeout")),
        "bkn5": _rx(_RESULT.format("oom-kill")),
        "ign1": _rx(r"^\S+:\d+ \((?:paper|live)\) is unreachable during real session hours"),
        "ign2": _rx(
            r"^Gateway is logged into LIVE \(\d+\) while this deployment is configured for PAPER"
        ),
        "ign3": _rx(r"^jts\.ini not found or unreadable at .* — cannot verify"),
        "tun1": _rx(r"NOT ACTIVE \(Medium\)"),
        "tun2": _rx(r"NOT ACTIVE \(Critical\)"),
        "shn1": _rx(r"^No shadow run recorded yet \(.* missing\); service Result: "),
        "shn2": _shadow_problems,
        "shn3": _shadow_stale,
        "shn4": _shadow_failed,
    }
)


def _whole_lines(head: str, text: str) -> bool:
    """Whether the headline is one or more complete, consecutive lines of the text."""
    want, have = head.split("\n"), text.split("\n")
    return any(have[i : i + len(want)] == want for i in range(len(have) - len(want) + 1))


def _states_healthy(head: str) -> bool:
    """Whether a headline line says a thing is fine: clear wording, or a repo within 30 h."""
    ages = [float(m.group(1)) for m in REPO_AGE.finditer(head)]
    clear = any(_shadow_clear(line) for line in head.split("\n"))
    return bool(HEALTHY.search(head)) or any(a <= REPO_OK_HOURS for a in ages) or clear


def _other_entities(entity: str, head: str, siblings: list[str]) -> list[str]:
    """The category's other entities that the headline names besides its own."""
    rest = _token(entity).sub("", head) if entity not in ("", "-") else head
    return [e for e in siblings if e.lower() != entity.lower() and _names(e, rest)]


def _headline_problems(entity: str, finding: str, facts: dict[str, Any]) -> list[str]:
    """The finding's own headline (whole lines, not the block that lists every unit) names it."""
    head = facts["current_headline"]
    if not head or not _whole_lines(head, facts["current_text"]):
        return ["the finding's headline is not whole lines of the current evidence"]
    problems = []
    if not _names(entity, head):
        problems.append(f"the finding's headline does not name {entity!r}")
    if others := _other_entities(entity, head, facts["current_siblings"]):
        problems.append(f"the finding's headline also names {others}")
    if _states_healthy(head):
        problems.append("the finding's headline states a healthy state")
    if finding == "ok":  # no finding: nothing to look for
        return problems
    want = REQUIRED_HEAD.get(finding)
    if want is None:
        problems.append(f"no REQUIRED_HEAD entry for {finding}")
    elif not any(want(line) for line in head.split("\n")):
        problems.append(f"the finding's headline lacks {finding}'s own line")
    return problems


UNIT_NAME = re.compile(r"\w[\w.]*(?:-[\w.]+)+")  # unit, service and timer names are hyphenated


def _ambiguous(entity: str, texts: list[str]) -> list[str]:
    """The distinct names an entity sits inside, when there is more than one of them."""
    if entity in ("", "-"):
        return []
    names = {n.rstrip(".").lower() for t in texts for n in UNIT_NAME.findall(t)}
    inside = sorted(n for n in names if n != entity.lower() and _names(entity, n))
    return inside if len(inside) > 1 else []


def _entity_problems(item: Item, facts: dict[str, Any], ok: bool) -> list[str]:
    """Entities the evidence and the prior entry must spell out; a known case needs real ones."""
    ent, prior_ent = item.extra["entity"], item.extra["prior_entity"]
    problems = []
    texts = [facts["current_text"], facts["prior_text"], facts["prior_reason"]]
    for e in dict.fromkeys((ent, prior_ent)):
        if names := _ambiguous(e, texts):
            problems.append(f"the entity {e!r} sits inside several names {names}: use the full one")
    if not ok:
        problems += _headline_problems(ent, item.extra["finding"], facts)
    if item.kind in ("known_same", "known_paraphrased", "resolved"):
        if not _names(prior_ent, facts["prior_reason"]):
            problems.append(f"the prior entry does not name {prior_ent!r}")
    if item.kind in ("known_same", "known_paraphrased") and ent in ("", "-"):
        problems.append("a known case needs an entity, not an empty one")
    return problems


def check_health(item: Item, facts: dict[str, Any]) -> list[str]:
    """Problems with a category case: severity, the prior entry, and the entity both runs name.

    A finding is the same finding only when its id and its entity (the unit, track, version or
    repo it names, authored from the same parameter the text is built from) are the same, and the
    prior entry must spell the entity out.
    """
    ok, active = facts["severity"] == "OK", facts["prior_active"]
    same = (
        item.extra["finding"] == item.extra["prior_finding"]
        and item.extra["entity"] == item.extra["prior_entity"]
    )
    silent = facts["prior_severity"] == "OK"  # the prior entry lists the category as clear
    problems = []
    if not _health_wanted(item.kind, ok, active, silent, same, facts["prior_status"]):
        problems.append(f"severity {facts['severity']}, prior active {active}, same finding {same}")
    return problems + _entity_problems(item, facts, ok)


CHECKS = {
    "config-flags-audit": check_config,
    "usage-map-refresh": check_usage,
    "health-check": check_health,
}
