"""Route a mode to a new local model everywhere the routing is written, and nothing else.

The live opencode config (backed up first, then checked with `opencode debug config`), and in
system-library: model-routing.yaml (the global opencode entries of the mode's fields, plus a catalog
entry for the new tag), the tracked opencode.json, and the M-row of each local-model skill's table.
`check_model_config_sync.py` must pass before the system-library commit, which holds only this
change (`gitcommit`). Each edit is idempotent and checks the old value first, so a run cut short
resumes without editing twice, and a file that does not hold the expected old text is refused before
anything is written. A revert is the same call with the old and new tags swapped.
Depends on: bench.upgrade.{allowlist,gitcommit}.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bench.upgrade import gitcommit
from bench.upgrade.allowlist import MODES

YAML = "machines/workstation/model-routing.yaml"
TRACKED = "machines/workstation/opencode/opencode.json"
SKILLS = tuple(
    f"skills/local-model-{s}/SKILL.md" for s in ("plan", "subagent", "research")
)  # their M-row tables
CHECK = "scripts/check_model_config_sync.py"
GLOBAL_FILE = "    file: ~/.config/opencode/opencode.json"
Run = Callable[[Sequence[str]], int]  # a command's exit status
CHECK_LIMIT = 600.0  # seconds a routing check (opencode debug config, the sync check) may take
TIMED_OUT = 124  # the status of a command killed at its limit, as timeout(1) reports it


class RoutingError(RuntimeError):
    """The routing could not be changed as asked; what was written is put back."""


@dataclass(frozen=True)
class Change:
    mode: str
    old: str  # tag, without `ollama/`
    new: str
    why: str  # one sentence of evidence, no double quotes
    decision: str  # the skills' decision cell
    label: str  # names the live config's backup


def run(argv: Sequence[str], limit: float = CHECK_LIMIT) -> int:
    """Run a command, its output to this process's own; the exit status, or TIMED_OUT when it
    ran past `limit` seconds and was killed, so a caller puts its files back as on any failure."""
    try:
        return subprocess.run(list(argv), check=False, timeout=limit).returncode
    except subprocess.TimeoutExpired:
        print(f"{argv[0]}: killed after {limit:.0f} s", file=sys.stderr)
        return TIMED_OUT


# ---- text edits (pure) --------------------------------------------------------------------------


def _dump(doc: Any) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def json_models(text: str, mode: str) -> list[str]:
    """The values of a mode's routing fields in an opencode config."""
    doc = json.loads(text)
    out = []
    for field in MODES[mode][1]:
        node = doc
        for key in field.split("."):
            node = node.get(key, {}) if isinstance(node, dict) else {}
        out.append(node if isinstance(node, str) else "")
    return out


def edit_json(text: str, ch: Change) -> str:
    """Route the mode's fields to the new tag and list it in the ollama catalog."""
    doc = json.loads(text)
    if _dump(doc) != text:
        raise RoutingError("an opencode config is not in its indent-2 form: refusing a rewrite")
    for field, now in zip(MODES[ch.mode][1], json_models(text, ch.mode), strict=True):
        if now not in (f"ollama/{ch.old}", f"ollama/{ch.new}"):
            raise RoutingError(f"{field} is {now!r}, not ollama/{ch.old}")
        *parents, last = field.split(".")
        node = doc
        for key in parents:
            node = node[key]
        node[last] = f"ollama/{ch.new}"
    doc["provider"]["ollama"]["models"].setdefault(ch.new, {"name": ch.new})
    return _dump(doc)


def _blocks(lines: list[str]) -> list[tuple[int, int]]:
    starts = [i for i, line in enumerate(lines) if line.startswith("  - tool: ")]
    return list(zip(starts, [*starts[1:], len(lines)], strict=True))


def _global_block(lines: list[str], field: str, slug: str = "") -> list[tuple[int, int]]:
    want = {GLOBAL_FILE, f"    field: {field}"} | ({f"    slug: {slug}"} if slug else set())
    return [(a, b) for a, b in _blocks(lines) if want <= set(lines[a:b])]


def _retarget(lines: list[str], field: str, ch: Change) -> None:
    found = _global_block(lines, field)
    if len(found) != 1:
        raise RoutingError(f"{YAML}: {len(found)} global entries for {field}, not 1")
    a, b = found[0]
    slug = next(i for i in range(a, b) if lines[i].startswith("    slug: "))
    if lines[slug] == f"    slug: ollama/{ch.new}":
        return  # done by an earlier, interrupted run
    if lines[slug] != f"    slug: ollama/{ch.old}":
        raise RoutingError(f"{YAML}: {field} slug is {lines[slug]!r}, not ollama/{ch.old}")
    lines[slug] = f"    slug: ollama/{ch.new}"
    why = next((i for i in range(a, b) if lines[i].startswith('    verified_via: "')), None)
    if why is None:
        raise RoutingError(f"{YAML}: {field} has no double-quoted verified_via")
    # Only the first line changes: a value that runs over several lines keeps the rest as it is.
    lines[why] = f'    verified_via: "CHANGED {ch.why} Previous: {lines[why][19:]}'


def edit_yaml(text: str, ch: Change) -> str:
    """Retarget the mode's global entries and add a catalog entry for the new tag."""
    lines = text.split("\n")
    for field in MODES[ch.mode][1]:
        _retarget(lines, field, ch)
    catalog = _global_block(lines, "provider.ollama.models")
    if catalog and not _global_block(lines, "provider.ollama.models", ch.new):
        end = catalog[-1][1]
        while lines[end - 1].strip() == "":
            end -= 1
        lines[end:end] = [
            "", "  - tool: opencode", GLOBAL_FILE, "    purpose: local Ollama model catalog",
            "    field: provider.ollama.models", f"    slug: {ch.new}",
            f'    verified_via: "added with {ch.mode} routing: {ch.why}"',
        ]  # fmt: skip
    return "\n".join(lines)


def edit_skill(text: str, ch: Change) -> str:
    """The skill table's row for the mode: its model cell and decision cell."""
    lines = text.split("\n")
    rows = [i for i, line in enumerate(lines) if line.startswith(f"| {ch.mode} ")]
    if len(rows) != 1:
        raise RoutingError(f"{len(rows)} table rows for {ch.mode}, not 1")
    cells = lines[rows[0]].split("|")
    targets = {f" `ollama/{ch.old}` ", f" `ollama/{ch.new}` "}
    at = [i for i, c in enumerate(cells) if c in targets]
    if len(at) != 1:
        raise RoutingError(f"the {ch.mode} row names neither ollama/{ch.old} nor ollama/{ch.new}")
    cells[at[0]], cells[at[0] + 1] = f" `ollama/{ch.new}` ", f" {ch.decision} "
    lines[rows[0]] = "|".join(cells)
    return "\n".join(lines)


EDITS: dict[str, Callable[[str, Change], str]] = {
    YAML: edit_yaml,
    TRACKED: edit_json,
    **dict.fromkeys(SKILLS, edit_skill),
}


def library_edits(texts: Mapping[str, str | None], ch: Change) -> dict[str, str]:
    """Each system-library file's new text; any file that cannot take the edit raises."""
    out = {}
    for path, edit in EDITS.items():
        text = texts.get(path)
        if text is None:
            raise RoutingError(f"system-library has no {path}")
        out[path] = edit(text, ch)
    return out


# ---- applying ----------------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".upgrade-tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _note(journal: Path | None, texts: Mapping[Path, tuple[str, str]]) -> None:
    """Write down each file's text before and after an edit that is about to be made, so that a
    run killed half way can be undone by the next (`recover`)."""
    if journal is None:
        return
    known = json.loads(journal.read_text()) if journal.exists() else {}
    journal.parent.mkdir(parents=True, exist_ok=True)
    tmp = journal.with_suffix(".tmp")
    tmp.write_text(json.dumps(known | {str(p): pair for p, pair in texts.items()}))
    os.replace(tmp, journal)


def _committed(library: Path, ch: Change) -> bool:
    """Whether system-library's HEAD routes the new tag already."""
    text = gitcommit.head_text(library, YAML)
    try:
        return text is not None and edit_yaml(text, ch) == text
    except RoutingError:
        return False


def recover(journal: Path, library: Path, ch: Change) -> None:
    """Undo what a killed run of this switch left in the files. When its commit had landed they
    stay: the switch then only has to be finished."""
    if not journal.exists():
        return
    if not _committed(library, ch):
        for name, (before, after) in json.loads(journal.read_text()).items():
            if Path(name).read_text() != before:
                put_back(Path(name), after, before)
    journal.unlink()


def route_live(
    live: Path, ch: Change, runner: Run = run, journal: Path | None = None
) -> tuple[str, str]:
    """Edit the live opencode config after a backup; (its text before, the text written), the same
    when it already routes the new tag."""
    text = live.read_text()
    if all(v == f"ollama/{ch.new}" for v in json_models(text, ch.mode)):
        return text, text
    backup = live.with_name(f"{live.name}.bak-upgrade-{ch.label}")
    if not backup.exists():
        backup.write_text(text)
    new = edit_json(text, ch)
    _note(journal, {live: (text, new)})
    _write(live, new)
    if not _passes(runner, ["opencode", "debug", "config"]):
        undo_live(live, ch, new, text)
        raise RoutingError("opencode debug config failed on the edited config; put back")
    return text, new


def undo_live(live: Path, ch: Change, wrote: str, before: str) -> None:
    """Take this service's edit out of the live config; when a peer has changed the file since,
    only the mode's own fields go back and their edit stays."""
    if wrote != before and not put_back(live, wrote, before):
        _write(live, edit_json(live.read_text(), dataclasses.replace(ch, old=ch.new, new=ch.old)))


def _passes(runner: Run, argv: Sequence[str]) -> bool:
    """Whether the check ran and passed; a command that cannot start did not."""
    try:
        return runner(argv) == 0
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{argv[0]}: {exc}", file=sys.stderr)
        return False


def put_back(path: Path, mine: str, before: str) -> bool:
    """Undo this service's own write; False, and said, when a peer has changed the file since."""
    if path.read_text() == mine:
        _write(path, before)
        return True
    print(f"{path}: changed by someone else since the edit; not put back", file=sys.stderr)
    return False


def route_library(library: Path, ch: Change, runner: Run = run, journal: Path | None = None) -> str:
    """Edit, check and commit system-library; the commit, or '' when HEAD already routes it."""
    since = gitcommit.head(library)
    if _committed(library, ch):
        return ""  # an earlier run committed it
    head = {p: gitcommit.head_text(library, p) for p in EDITS}
    if gitcommit.staged_by_peer(library, list(EDITS)):
        raise RoutingError("a peer has staged a routing file in system-library")
    work = {p: (library / p).read_text() for p in EDITS}
    new_head, new_work = library_edits(head, ch), library_edits(work, ch)
    _note(journal, {library / p: (work[p], new_work[p]) for p in EDITS})
    message = f"routing: {ch.mode} on {ch.new}, not {ch.old} (pruvera upgrade service)\n\n{ch.why}"
    try:
        for path, text in new_work.items():
            _write(library / path, text)
        if not _passes(runner, ["python3", str(library / CHECK)]):
            raise RoutingError(f"{CHECK} failed after the edit; the files are put back")
        return gitcommit.commit(library, new_head, message, since)
    except (RoutingError, gitcommit.CommitRefused, OSError):
        for path, text in new_work.items():
            put_back(library / path, text, work[path])
        raise
