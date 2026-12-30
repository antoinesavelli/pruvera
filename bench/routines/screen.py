"""The routine trials' command line: `run` (trials) and `dry-run` (what `run` would run, no GPU).

Each trial sends one batch prompt of a classifier routine (`bench.routines.cases`) to that routine's
production agent, on the model the assembled production config gives it, in the sandbox on the
`routine` profile of fixture v4 (`--profile` names another `routine*` profile, built from its own
case folder). `run` goes through every batch of every named routine once per repeat
(repeat-major, so repeat 1 completes first), appends one row per trial to the results file
the caller names, and skips the (routine, batch, repeat) cells whose row the scorer would count (a
harness failure, a not-clean row or a first killed or timed-out trial is run again, appended; a cell
killed twice stands as no answer: `score.classify_rows` is the one rule both use). Right after each
trial, inside the session lock, the gateway journal is read for the trial's window
(`bench.routines.gateway`, after the gateway has gone idle): the row gets `clean_check` and
`clean_detail`, the raw journal is saved beside the results as `<out>.gateway.jsonl`, and a journal
or status page it cannot read, or an agent that left no request of its own, stops the run with no
row written (the cell runs again on resume). A run
needs `--experiment`, a registered id. It has the guards of
`research.screen.run`, in its order, and reuses its helpers (profile name, writable file,
experiment rows, wait for the machine, session lock, registration). Beyond them:

- it refuses before doing anything unless the fixture version is v4, and a profile that is not
  `routine` or `routine-<tag>` (a profile other than `routine` needs `--cases`); the model is the
  agent's own unless `--model` names another;
- it refuses a drifted prompt template: the hashes of the production code a prompt depends on, taken
  from the profile tree and from the live repo (text only), must equal those recorded in each batch,
  checked before the session lock, again inside it and again before every trial;
- it stores a sha256 of the agent's assembled definition in each row and refuses a resume whose
  definition differs from the routine's first recorded row;
- it refuses a resume over rebuilt inputs: a recorded row whose prompt differs from its batch's
  current prompt, or whose fixture tree hash is not the profile's, stops the run;
- `--variant NAME` (one routine only) applies the exact text replacements of
  `issues/routines/<routine>/variants/<name>.toml` to every rendered prompt of the routine before
  the trial (a candidate prompt fix, Paramo untouched). A replacement whose old text does not occur
  exactly once in a prompt (`all = true`: at least once, and all are replaced) is refused for the
  whole routine before any trial; each row records `prompt_variant` and `prompt_variant_sha256`
  (the file's hash; empty with no variant), and a results file holds one variant only: a resume
  under another name or hash is refused;
- `--shape prior-per-category` (health-check only; Phase 2c's arm S) adds, under each category's
  evidence block, the prior entry's own lines for that category and one sentence (`SHAPE_TEXT`),
  after any variant. The lines are taken from the prior section the production prompt already holds,
  so Paramo could build the same text from what it has. A category with no line naming it, or a
  line naming two categories, is refused for the whole routine before any trial; each row records
  `prompt_shape` and `prompt_shape_sha256`, and a results file holds one shape only;
- `--model TAG` runs the routine's agent on a local model other than its own (Phase 2c's arm M):
  only the model changes, the definition hash covers it, each row records `model_override`, and the
  run needs a registration whose `[models]` names that agent and tag (`registry.authorize`), so a
  registered override cannot run without it nor an unregistered one with it; a `run` refuses a tag
  missing from the Ollama tag list before the lock.

The trial's argv is `opencode run --agent <agent> --title <title> --format json <prompt>`. It is
not production's command: production also passes `--dir` and `--model`, which this one does not
(the sandbox fixes the directory and the trial's config the model), and `--format json` is ours,
so the transcript can be read. The title, `routine: <routine> #<experiment>-<batch>-r<repeat>`,
is the same on every resume. A row is the runner's record plus `routine`, `title` and
`agent_sha256`; it has no verdict (`bench.routines.score` reads the answers). Design:
`plans/ROUTINE_TRIALS.md` (Pre-registration).
Depends on: bench.{agentconfig,jsonl,layout,paths,preflight,runner}, bench.research.screen,
bench.registry, bench.routines.{cases,gateway,score}; a built fixture v4 with the `routine` profile.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from bench import agentconfig, layout, paths, preflight, registry, runner
from bench.jsonl import read_jsonl
from bench.research import screen
from bench.routines import cases, gateway, score

Refusal = screen.Refusal
Cell = screen.Cell  # (routine, batch id, repeat): the runner's (arm, label, repeat)
PROFILE = "routine"
FIXTURE_VERSION = "v4"
REPEATS = 3  # classifiers run n = 3 (plan, Pre-registration)
TIMEOUT = 600  # seconds a trial may take: opencode starts and the agent may use its tools
HANG_SECONDS = 400  # silence that calls a trial hung: two thirds of the timeout
SHAPE = "prior-per-category"  # the one prompt shape (plans/ROUTINE_TRIALS.md, Phase 2c, arm S)
SHAPE_ROUTINE = "health-check"
SHAPE_HEAD = "Prior entry's lines for this category:"
SHAPE_TEXT = (
    "Compare the current finding with these lines: if the current evidence shows any finding these "
    "lines do not describe, the status is NEW."
)
SHAPE_SHA256 = hashlib.sha256(f"{SHAPE}\n{SHAPE_HEAD}\n{SHAPE_TEXT}".encode()).hexdigest()
_PRIOR_OPEN = (
    "Prior run's log entry (Active incidents / Errors and warnings / Performance anomalies "
    "sections):\n```\n"
)
_EVIDENCE_END = "\n\nFor each category, respond with exactly one status:"
_LOCAL_TAG = re.compile(r"[a-z0-9][a-z0-9._-]*(:[a-z0-9][a-z0-9._-]*)?")


@dataclass(frozen=True)
class Entry:
    """One batch to run: its record (with the template hashes) and its prompt text, verbatim."""

    batch: cases.Batch
    prompt: str
    variant: str = ""  # the prompt variant applied to `prompt`, and the sha256 of its file
    variant_sha256: str = ""
    shape: str = ""  # the prompt shape applied after the variant, and `SHAPE_SHA256`
    shape_sha256: str = ""


@dataclass(frozen=True)
class AgentDef:
    """A routine's agent as the assembled config has it: its model tag and the hash of the whole
    definition (model, prompt, tools, permission, whatever the entry holds)."""

    model: str
    sha256: str


# ---- loading and drift -------------------------------------------------------------------------


def default_root() -> Path:
    """Where the batches and prompts are kept: `issues/routines/` (local only)."""
    return layout.ROOT / "issues" / "routines"


def load_entries(root: Path, routines: Sequence[str]) -> list[Entry]:
    """The batches of each routine, in file order, with their prompt texts; `Refusal` if unusable.

    Answers are never opened. A prompt file must lie inside its routine's directory.
    """
    entries: list[Entry] = []
    for name in routines:
        try:
            batches = cases.load_batches(root, name)
            home = (root / name).resolve()
            for batch in batches:
                path = (home / batch.prompt_file).resolve()
                if not path.is_relative_to(home):
                    raise cases.CaseError(
                        f"{batch.id}: prompt_file {batch.prompt_file!r} leaves {home}"
                    )
                if not (prompt := path.read_text()).strip():
                    raise cases.CaseError(
                        f"{batch.id}: the prompt file {batch.prompt_file!r} is empty"
                    )
                entries.append(Entry(batch, prompt))
        except (cases.CaseError, OSError, ValueError) as exc:
            raise Refusal(f"cannot load the {name} batches from {root}: {exc}") from None
        if not batches:
            raise Refusal(f"{name} has no batches under {root}")
    return entries


def _replacement(where: str, item: object) -> tuple[str, str, bool]:
    """One `[[replace]]` entry as (old, new, all); `Refusal` (naming `where`) if it is malformed."""
    if not isinstance(item, dict):
        raise Refusal(f"{where} is not a table")
    old, new, every = item.get("old"), item.get("new"), item.get("all", False)
    if not {"old", "new"} <= item.keys() <= {"old", "new", "all"}:
        raise Refusal(f"{where} needs the keys old and new, and may have all")
    if not isinstance(old, str) or not isinstance(new, str) or not old:
        raise Refusal(f"{where}: old must be a non-empty string and new a string")
    if not isinstance(every, bool):
        raise Refusal(f"{where}: all is not a boolean")
    return old, new, every


def load_variant(root: Path, routine: str, name: str) -> tuple[list[tuple[str, str, bool]], str]:
    """A variant file's replacements as (old, new, all) and its sha256; `Refusal` for a file that is
    missing or malformed (no replacements, a key other than `description` and `replace`, an entry
    without a non-empty `old` and a `new`, a non-boolean `all`)."""
    path = root / routine / "variants" / f"{name}.toml"
    try:
        raw = path.read_bytes()
        doc = tomllib.loads(raw.decode())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise Refusal(f"cannot read the variant {name} of {routine} at {path}: {exc}") from None
    if unknown := doc.keys() - {"description", "replace"}:
        raise Refusal(f"variant {name}: unknown keys {sorted(unknown)}")
    if not isinstance(doc.get("description", ""), str):
        raise Refusal(f"variant {name}: description is not a string")
    if not isinstance(items := doc.get("replace"), list) or not items:
        raise Refusal(f"variant {name} has no [[replace]] entries")
    pairs = [_replacement(f"variant {name}: replacement {n}", i) for n, i in enumerate(items, 1)]
    return pairs, hashlib.sha256(raw).hexdigest()


def _check_names(entry: Entry, prompt: str, name: str) -> None:
    """Refuse a replaced prompt that is blank or lost an item name of its batch: the scorer matches
    answers by those names, so a variant may never change one."""
    if not prompt.strip():
        raise Refusal(f"{entry.batch.id}: variant {name} leaves the prompt blank")
    if lost := [i for i in entry.batch.items if i not in prompt]:
        raise Refusal(f"{entry.batch.id}: variant {name} changes the item names {lost}")


def apply_variant(root: Path, routine: str, name: str, entries: list[Entry]) -> list[Entry]:
    """The routine's entries with the variant's replacements applied, in order, to each prompt.

    `Refusal` for a replacement whose old text does not occur exactly once in a prompt (as the
    earlier replacements left it; with `all = true`, at least once, and every occurrence is
    replaced), and for a result that is blank or no longer holds every item name of its batch; the
    message names the batch. Every batch is checked before any trial.
    """
    pairs, sha = load_variant(root, routine, name)
    out = []
    for entry in entries:
        prompt = entry.prompt
        for n, (old, new, every) in enumerate(pairs, 1):
            if (found := prompt.count(old)) != 1 and not (every and found):
                raise Refusal(
                    f"{entry.batch.id}: variant {name} replacement {n} (old {old[:40]!r}) occurs "
                    f"{found} times in the prompt, not {'at least once' if every else 'once'}"
                )
            prompt = prompt.replace(old, new)
        _check_names(entry, prompt, name)
        out.append(replace(entry, prompt=prompt, variant=name, variant_sha256=sha))
    return out


def _names_category(line: str, name: str) -> bool:
    """Whether a prior-entry line names category `name` in one of the log writer's forms."""
    return f"] {name} — " in line or line.startswith(f"- {name} — ") or f"**{name}**" in line


def _prior_section(prompt: str) -> str:
    """The prior section of a health prompt; `Refusal` when it is missing or not closed."""
    if prompt.count(_PRIOR_OPEN) != 1:
        raise Refusal("the prompt has no prior section in the production form")
    rest = prompt.split(_PRIOR_OPEN, 1)[1]
    if "\n```\n" not in rest:
        raise Refusal("the prior section is not closed")
    return rest.split("\n```\n", 1)[0]


def prior_lines(prompt: str, items: Sequence[str]) -> dict[str, list[str]]:
    """Each item's lines of the prior section in a health prompt, verbatim; `Refusal` when the
    prompt has no prior section, an item has no line, or a line names two categories (the
    categories are those the entry's "Checks run" list numbers, `N. **<name>** [`)."""
    section = _prior_section(prompt)
    lines = section.splitlines()
    known = set(re.findall(r"^\d+\. \*\*([^*\n]+)\*\* \[", section, re.M)) | set(items)
    out = {}
    for item in items:
        mine = [ln for ln in lines if _names_category(ln, item)]
        if not mine:
            raise Refusal(f"no line of the prior entry names the category {item}")
        for ln in mine:
            if others := sorted(n for n in known - {item} if _names_category(ln, n)):
                raise Refusal(f"a prior-entry line names {item} and {others}: {ln!r}")
        out[item] = mine
    return out


def _evidence_heads(prompt: str, items: Sequence[str]) -> list[tuple[int, str]]:
    """(offset, item) of each item's evidence header after the prior section; `Refusal` for a
    block of a category outside the batch or an item whose header is not found exactly once."""
    start = prompt.index(_PRIOR_OPEN) + len(_PRIOR_OPEN)
    start = prompt.index("\n```\n", start)
    if extra := [
        h
        for h in re.findall(r"\n### (.+?) \(mechanically-assessed severity: ", prompt[start:])
        if h not in items
    ]:
        raise Refusal(f"evidence blocks for categories outside the batch: {extra}")
    heads = []
    for item in items:
        head = f"\n### {item} (mechanically-assessed severity: "
        if prompt.count(head, start) != 1:
            raise Refusal(f"the evidence block of {item} is not found exactly once")
        heads.append((prompt.index(head, start), item))
    return heads


def shape_prompt(prompt: str, items: Sequence[str]) -> str:
    """The prompt with `SHAPE_HEAD`, the item's prior lines and `SHAPE_TEXT` after each item's
    evidence block (which ends at the next item's header or at the response instructions)."""
    lines = prior_lines(prompt, items)
    if prompt.count(_EVIDENCE_END) != 1:
        raise Refusal("the prompt has no response instructions in the production form")
    heads = _evidence_heads(prompt, items)
    ends = [h for h, _ in sorted(heads)][1:] + [prompt.index(_EVIDENCE_END)]
    out, cut = [], 0
    for (_, item), end in zip(sorted(heads), ends, strict=True):
        while prompt[end - 1] == "\n":  # the blank line between blocks stays after the insertion
            end -= 1
        out += [prompt[cut:end], "\n", SHAPE_HEAD, "\n", *(f"{ln}\n" for ln in lines[item])]
        out.append(SHAPE_TEXT)
        cut = end
    return "".join([*out, prompt[cut:]])


def apply_shape(routine: str, name: str, entries: list[Entry]) -> list[Entry]:
    """The entries with the prompt shape `name` applied; `Refusal` for an unknown shape, a routine
    other than `SHAPE_ROUTINE`, or any batch it cannot shape (checked for every batch first)."""
    if name != SHAPE:
        raise Refusal(f"the only prompt shape is {SHAPE!r}, not {name!r}")
    if routine != SHAPE_ROUTINE:
        raise Refusal(f"--shape {SHAPE} applies to {SHAPE_ROUTINE}, not {routine}")
    out = []
    for entry in entries:
        try:
            prompt = shape_prompt(entry.prompt, entry.batch.items)
        except Refusal as exc:
            raise Refusal(f"{entry.batch.id}: shape {name}: {exc}") from None
        _check_names(entry, prompt, name)
        out.append(replace(entry, prompt=prompt, shape=name, shape_sha256=SHAPE_SHA256))
    return out


def check_templates(entries: Sequence[Entry], tree: Path, live: Path) -> None:
    """Refuse when the production code a batch's prompt depends on is not what the batch recorded.

    Hashes are taken from `tree` (the profile) and `live` (the real repo, text only) and compared
    with each batch's `fixture` and `live` hashes; the message names the first differing key.
    """
    now: dict[tuple[str, str], dict[str, str]] = {}
    for entry in entries:
        for side, root in (("fixture", tree), ("live", live)):
            routine = entry.batch.routine
            if (routine, side) not in now:
                try:
                    now[routine, side] = cases.template_hashes(root, routine)
                except (cases.CaseError, OSError, SyntaxError) as exc:
                    raise Refusal(f"cannot hash the {side} templates of {routine}: {exc}") from None
            recorded = entry.batch.template_hashes[side]
            for key in sorted(recorded.keys() | now[routine, side].keys()):
                if recorded.get(key) != now[routine, side].get(key):
                    raise Refusal(
                        f"{entry.batch.id}: the {side} template {key} differs from the hash "
                        "recorded in the batch"
                    )


def agent_definition(agent: str, source: Path, override: str = "") -> AgentDef:
    """The agent's model and definition hash from the assembled config.

    The model is the one the real config names; the config is assembled with it, so nothing is
    replaced, and a remote model (which assembly would swap for a local one) is refused. With
    `override` (a local tag) the agent runs on that model instead: only the entry's model changes,
    as the trial's inline config sets it, and the hash covers the change.
    """
    try:
        entry = json.loads(source.read_bytes())["agent"][agent]
        model = str(entry["model"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refusal(f"{source} gives no model for agent {agent!r}: {exc!r}") from None
    if not model.startswith("ollama/") or model == "ollama/":
        raise Refusal(
            f"agent {agent!r} runs on {model!r}, not a local model: it cannot be trialled"
        )
    if override and not _LOCAL_TAG.fullmatch(override):
        raise Refusal(f"--model takes a local Ollama tag, not {override!r}")
    tag = override or model.removeprefix("ollama/")
    assembled = dict(agentconfig.assemble(agent, tag, source).config["agent"][agent])
    if assembled["model"] != model:
        raise Refusal(f"assembly changed the model of agent {agent!r}: {assembled['model']!r}")
    assembled["model"] = f"ollama/{tag}"
    text = json.dumps(assembled, sort_keys=True, separators=(",", ":"))
    return AgentDef(tag, hashlib.sha256(text.encode()).hexdigest())


def recorded(out: Path | None) -> set[Cell]:
    """The cells that need no rerun: those with a row the scorer counts (`score.classify_rows`
    leaves no cause) and an artifact still on disk. A harness error, a read-back failure, a
    `clean_check` false row or the first killed or timed-out trial of a cell is excluded by the
    scorer, so the cell is run again; a cell killed twice stands as `no_answer`."""
    if not out or not out.exists():
        return set()
    rows = read_jsonl(out)
    return {
        (r["arm"], r["label"], int(r["repeat"]))
        for r, (cause, _) in zip(rows, score.classify_rows(rows), strict=True)
        if r.get("arm")
        and r.get("artifact")
        and not cause
        and layout.artifact_dir(r["artifact"]).is_dir()
    }


def check_variant(out: Path, row: dict[str, object], entry: Entry) -> None:
    """Refuse a recorded row written under another prompt variant or shape than the run's: a
    results file holds one of each only. A row without the fields ran none."""
    for kind, value, sha in (
        ("variant", entry.variant, entry.variant_sha256),
        ("shape", entry.shape, entry.shape_sha256),
    ):
        held = (str(row.get(f"prompt_{kind}", "")), str(row.get(f"prompt_{kind}_sha256", "")))
        if held != (value, sha):
            raise Refusal(
                f"{out} holds rows of prompt {kind} {held[0] or 'none'} ({held[1][:12] or '-'}), "
                f"not {value or 'none'} ({sha[:12] or '-'}): a results file holds one {kind} only"
            )


def check_inputs(out: Path, entries: Sequence[Entry], tree_hash: str) -> None:
    """Refuse a results file with rows from other inputs: a fixture tree other than the profile's,
    or a prompt other than the batch's current one (the batches were rebuilt), or another prompt
    variant (name or hash; a row without the fields ran none). A row without a tree hash or prompt
    is not compared. Like `research.screen.check_questions`: no run may mix such rows."""
    if not out.exists():
        return
    prompts = {(e.batch.routine, e.batch.id): e.prompt for e in entries}
    for row in read_jsonl(out):
        check_variant(out, row, entries[0])
        if (held := row.get("fixture_tree_hash")) and held != tree_hash:
            raise Refusal(
                f"{out} holds rows of fixture tree {str(held)[:12]}, not {tree_hash[:12]}"
            )
        key = (row.get("arm"), row.get("label"))
        if key in prompts and row.get("prompt") not in (None, prompts[key]):
            raise Refusal(
                f"{out}: the row of {key[1]} repeat {row.get('repeat')} ran another prompt than "
                "the batch has now: the batches were rebuilt"
            )


def check_agent(out: Path, routine: str, definition: AgentDef) -> None:
    """Refuse a definition that differs from the routine's first recorded row in `out`."""
    if not out.exists():
        return
    rows = (r for r in read_jsonl(out) if r.get("arm") == routine and r.get("agent_sha256"))
    first = next(rows, None)
    if first and first["agent_sha256"] != definition.sha256:
        raise Refusal(
            f"the {routine} agent definition changed since the first row of {out} "
            f"({str(first['agent_sha256'])[:12]} then, {definition.sha256[:12]} now)"
        )


def _checks(
    out: Path | None,
    entries: Sequence[Entry],
    fx: runner.Fixture,
    live: Path,
    experiment: str,
    source: Path,
    profile: str = PROFILE,
    model: str = "",
) -> dict[str, AgentDef]:
    """Every read-only test of the inputs and of the file a run would extend (none if `out` is
    None); run again under the lock. Returns each routine's agent definition, on `model` if
    given."""
    check_templates(entries, fx.tree, live)
    definitions = {}
    for routine in dict.fromkeys(e.batch.routine for e in entries):
        agent = next(e.batch.agent for e in entries if e.batch.routine == routine)
        definitions[routine] = agent_definition(agent, source, model)
        if out:
            check_agent(out, routine, definitions[routine])
    if out:
        check_inputs(out, entries, str(fx.manifest["tree_hash"]))
        screen.check_profile(out, profile)
        screen.check_experiment_rows(out, experiment)
        screen.check_writable(out)
    return definitions


def check_variant_name(variant: str, routines: Sequence[str]) -> None:
    """Refuse a variant name that is not a plain identifier, or one with other than one routine."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", variant):
        raise Refusal(f"a variant name is lowercase letters, digits and hyphens, not {variant!r}")
    if len(routines) != 1:
        raise Refusal("--variant applies to one routine: name exactly one in --routines")


def check_profile_choice(profile: str, root: Path) -> None:
    """Refuse a profile that is not `routine` or `routine-<tag>` (never an issue profile, nor a `+`
    variant), and a profile other than `routine` run over the default case folder."""
    screen.check_profile_name(profile)
    if not re.fullmatch(rf"{PROFILE}(-[a-z0-9-]+)?", profile):
        raise Refusal(
            f"a counted run uses the profile {PROFILE!r} or {PROFILE}-<tag>, not {profile!r}"
        )
    if profile != PROFILE and root.resolve() == default_root().resolve():
        raise Refusal(f"profile {profile!r} needs its own case folder: give --cases")


def _check_arguments(
    root: Path,
    routines: Sequence[str],
    repeats: int,
    profile: str,
    variant: str,
    shape: str,
    model: str,
) -> None:
    """Refuse the fixture version, profile, routines, repeats, variant, shape and model."""
    if layout.VERSION != FIXTURE_VERSION:
        raise Refusal(
            f"routine trials run on fixture {FIXTURE_VERSION} (AGENT_TESTING_FIXTURE_VERSION), "
            f"not {layout.VERSION}"
        )
    check_profile_choice(profile, root)
    if repeats < 1 or not routines or len(set(routines)) != len(routines):
        raise Refusal("nothing to run: needs one or more distinct routines and one repeat")
    if variant:
        check_variant_name(variant, routines)
    if (shape or model) and len(routines) != 1:
        raise Refusal("--shape and --model apply to one routine: name exactly one in --routines")


def _setup(
    root: Path,
    routines: Sequence[str],
    repeats: int,
    profile: str,
    variant: str = "",
    shape: str = "",
    model: str = "",
) -> tuple[runner.Fixture, list[Entry]]:
    """The first refusals, with nothing written: version, profile, routines, repeats, variant,
    shape, model, batches."""
    _check_arguments(root, routines, repeats, profile, variant, shape, model)
    try:
        fx = runner.load_profile(layout.VERSION, profile)
    except FileNotFoundError as exc:
        raise Refusal(f"no such profile {profile!r}: {exc}") from None
    entries = load_entries(root, routines)
    entries = apply_variant(root, routines[0], variant, entries) if variant else entries
    return fx, apply_shape(routines[0], shape, entries) if shape else entries


# ---- plan and trials ---------------------------------------------------------------------------


def plan(entries: Sequence[Entry], repeats: int, out: Path | None) -> list[tuple[Cell, Entry]]:
    """The cells left to run: repeat-major, then the routines and batches in order."""
    done = recorded(out)
    cells = [((e.batch.routine, e.batch.id, r), e) for r in range(1, repeats + 1) for e in entries]
    return [(cell, e) for cell, e in cells if cell not in done]


def title(cell: Cell, experiment: str) -> str:
    """The session title: production's `routine: <name> #<id>` form, the same on every resume."""
    routine, batch, repeat = cell
    return f"routine: {routine} #{experiment}-{batch}-r{repeat}"


def trial_spec(cell: Cell, entry: Entry, model: str, experiment: str) -> runner.TrialSpec:
    """One trial: the routine's production agent on its own model, labelled by batch and repeat."""
    routine, batch, repeat = cell
    return runner.TrialSpec(
        agent=entry.batch.agent,
        model=model,
        prompt=entry.prompt,
        label=batch,
        arm=routine,
        repeat=repeat,
        timeout=TIMEOUT,
        hang_seconds=HANG_SECONDS,
        experiment_id=experiment,
    )


def agent_argv(spec: runner.TrialSpec, session_title: str) -> list[str]:
    """Production's command, with the prompt as an argument and the session title it would carry."""
    return [
        "opencode", "run", "--agent", spec.agent, "--title", session_title,
        "--format", "json", spec.prompt,
    ]  # fmt: skip


def run_cell(
    fx: runner.Fixture,
    cell: Cell,
    entry: Entry,
    definition: AgentDef,
    out: Path,
    experiment: str,
    source: Path,
    force: bool,
    journal: gateway.Reader = gateway.journalctl,
    status: gateway.StatusReader = gateway.gateway_status,
    model_override: str = "",
) -> dict[str, object]:
    """Run one trial and append its row to `out`: the runner's record plus the routine, the session
    title, the agent definition hash, the prompt variant and shape, the model override (empty for
    the agent's own) and the gateway clean check (`clean_check`, `clean_detail`).
    The runner writes to a scratch file beside `out` first. The check runs before the row is
    written: if it cannot judge, it raises, no row is appended and the cell is run again on
    resume."""
    spec = trial_spec(cell, entry, definition.model, experiment)
    session_title = title(cell, experiment)
    scratch = out.with_name(out.name + ".trial")
    scratch.unlink(missing_ok=True)
    argv = agent_argv(spec, session_title)
    began = time.time()
    record = runner.run_trial(
        fx, spec, layout.ARTIFACTS, layout.OVERLAYS, scratch,
        agent_argv=argv, config_source=source, force=force,
    )  # fmt: skip
    scratch.unlink(missing_ok=True)
    clean = gateway.check_trial(
        record,
        (began, time.time()),
        reader=journal,
        status=status,
        save=out.with_name(out.name + ".gateway.jsonl"),
    )
    row = {
        **record, "routine": cell[0], "title": session_title, "agent_sha256": definition.sha256,
        "prompt_variant": entry.variant, "prompt_variant_sha256": entry.variant_sha256,
        "prompt_shape": entry.shape, "prompt_shape_sha256": entry.shape_sha256,
        "model_override": model_override, **clean.fields(),
    }  # fmt: skip
    with out.open("a") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def _authorize(experiment: str, profile: str, out: Path, agent: str, model: str) -> str:
    """`screen._authorize`, with the model override as `{agent: model}` (none without one), so the
    registration's `[models]` must match the run's exactly."""
    try:
        return registry.authorize(
            experiment,
            {"baseline": "clean", "candidate": profile},
            {agent: model} if model else None,
            out,
        )
    except registry.RegistryError as exc:
        raise Refusal(str(exc)) from None


def run(
    out: Path,
    routines: Sequence[str] = tuple(cases.ROUTINES),
    repeats: int = REPEATS,
    root: Path | None = None,
    wait: float = 120.0,
    force: bool = False,
    profile: str = PROFILE,
    experiment: str = "",
    source: Path | None = None,
    live: Path | None = None,
    journal: gateway.Reader | None = None,
    status: gateway.StatusReader | None = None,
    variant: str = "",
    shape: str = "",
    model: str = "",
) -> Path:
    """Run the batches of `routines` (resumable); returns the results file.

    Every run is a counted run, so `experiment` is required: without it the run is refused before
    the version is read, a file is opened or the lock is taken (experiments are pre-registered).
    The guards are `screen.run`'s, in its order: version, profile, routines and batches first; then
    the templates, agent definitions and results file are checked; then the session lock is taken
    and those checks repeated, the machine, fixture and agent tools are checked as the first trial
    would, and the registration is authorized (which records a registered study as started). Nothing
    is written on a refusal. The registration must be live, with baseline `clean` and candidate
    the chosen `profile` (`routine` by default), and a file holding rows of another experiment is
    refused. `journal` and `status` read the gateway journal and status page for the clean check
    (defaults `gateway.journalctl`, `gateway.gateway_status`; tests pass canned ones). `variant`
    names a prompt variant of the one routine (`apply_variant`), `shape` a prompt shape
    (`apply_shape`), and `model` a local tag the routine's agent runs on instead of its own, which
    the registration must name under `[models]` for that agent.
    """
    if not experiment:
        raise Refusal(
            "every run of this screen is a counted run: give --experiment (a registered id)"
        )
    source = source or agentconfig.REAL_GLOBAL
    live = live or Path(paths.PATHS.repo)
    fx, entries = _setup(root or default_root(), routines, repeats, profile, variant, shape, model)
    _checks(out, entries, fx, live, experiment, source, profile, model)
    if model:
        screen.raw_sizes([model])  # refuses a tag the Ollama tag list does not hold
    with preflight.session_lock():
        definitions = _checks(out, entries, fx, live, experiment, source, profile, model)
        screen._clear(wait, force)  # what the first trial would refuse, before the study starts
        runner.check_fixture(fx)
        runner.require_caps()
        runner.require_agent_tools(None)
        experiment = _authorize(experiment, profile, out, entries[0].batch.agent, model)
        out.parent.mkdir(parents=True, exist_ok=True)
        todo = plan(entries, repeats, out)
        for i, (cell, entry) in enumerate(todo, 1):
            screen._clear(wait, force)
            runner.require_agent_tools(None)  # a custom argv makes the runner's own check a no-op
            check_templates([entry], fx.tree, live)  # the live repo may change during a long run
            definition = agent_definition(entry.batch.agent, source, model)
            check_agent(
                out, cell[0], definition
            )  # first-row hash, which a mid-run edit would break
            if definition != definitions[cell[0]]:
                raise Refusal(f"the {cell[0]} agent definition changed during the run")
            run_cell(
                fx,
                cell,
                entry,
                definition,
                out,
                experiment,
                source,
                force,
                journal or gateway.journalctl,
                status or gateway.gateway_status,
                model,
            )
            print(f"[{i}/{len(todo)}] {cell[0]} {cell[1]} r{cell[2]}", flush=True)
    return out


def _print_applied(entries: Sequence[Entry], variant: str, shape: str) -> None:
    """A line per batch saying the variant, then the shape, applied (none for an empty name)."""
    for e in entries if variant else ():
        print(f"{e.batch.id}: variant {variant} ({e.variant_sha256[:12]}) applied")
    for e in entries if shape else ():
        print(f"{e.batch.id}: shape {shape} ({e.shape_sha256[:12]}) applied")


def dry_run(
    out: Path | None,
    routines: Sequence[str],
    repeats: int,
    root: Path | None = None,
    experiment: str = "",
    source: Path | None = None,
    live: Path | None = None,
    variant: str = "",
    profile: str = PROFILE,
    shape: str = "",
    model: str = "",
) -> int:
    """Run the refusals that need no GPU and print the model per routine and the (batch, repeat)
    cells `run` would run (titles show `<experiment>` when none is given). No lock, preflight,
    registration or trial; writes nothing. With `variant` or `shape`, a line per batch says it
    applied."""
    source = source or agentconfig.REAL_GLOBAL
    live = live or Path(paths.PATHS.repo)
    fx, entries = _setup(root or default_root(), routines, repeats, profile, variant, shape, model)
    definitions = _checks(out, entries, fx, live, experiment, source, profile, model)
    for name, d in definitions.items():
        print(f"{name}: agent model {d.model}, definition {d.sha256[:12]}")
    _print_applied(entries, variant, shape)
    todo = plan(entries, repeats, out)
    for cell, _ in todo:
        print(
            "\t".join(
                [*map(str, cell[:2]), f"r{cell[2]}", title(cell, experiment or "<experiment>")]
            )
        )
    print(f"{len(todo)} trials planned")
    return 0


# ---- command line ------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    """The command line."""
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "dry-run"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, required=name == "run", help="the results file")
        p.add_argument("--routines", default=",".join(cases.ROUTINES), help="comma-separated")
        p.add_argument("--repeats", type=int, default=REPEATS)
        p.add_argument(
            "--cases", type=Path, help="the issues/routines/ folder (default: the repo's)"
        )
        p.add_argument("--experiment", default="", help="the registered id (`run` needs it)")
        p.add_argument("--profile", default=PROFILE, help="a routine* profile (needs --cases)")
        p.add_argument("--variant", default="", help="a prompt variant of the one routine named")
        p.add_argument("--shape", default="", help=f"a prompt shape ({SHAPE}, {SHAPE_ROUTINE})")
        p.add_argument("--model", default="", help="a local tag the one routine's agent runs on")
        if name == "run":
            p.add_argument("--wait", type=float, default=120.0)
            p.add_argument("--force", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Dispatch a command; returns the exit code."""
    args = parser().parse_args(argv)
    routines = [r for r in args.routines.split(",") if r]
    try:
        if args.cmd == "dry-run":
            return dry_run(
                args.out, routines, args.repeats, args.cases, args.experiment,
                variant=args.variant, profile=args.profile, shape=args.shape, model=args.model,
            )  # fmt: skip
        run(
            args.out, routines, args.repeats, args.cases, args.wait, args.force,
            experiment=args.experiment, variant=args.variant, profile=args.profile,
            shape=args.shape, model=args.model,
        )  # fmt: skip
    except Refusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
