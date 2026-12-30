"""The prose_edit report grades Markdown edits by check_pass and the key (M8, §4 of its plan).

Every subtype's proof matrix passes on a synthetic tree: only the reference is correct, and each
named failure loses. Synthetic inputs only: no fixture, no GPU, no network.
Depends on: spikes/prose_edit_report.py, bench.issues.schema, pytest.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bench.issues import schema

ROOT = Path(__file__).resolve().parents[1]
DOC, OTHER = "docs/GUIDE.md", "docs/OTHER.md"
USAGE = (
    "## Usage\n\n"
    "Run `utils/a.py` with `--dry-run` first: it calls `parse_input` on every row and prints what\n"
    "`write_rows` would write, without touching `config/base.toml`. The run stops at the first\n"
    "malformed row and names it, so a bad export is caught before anything is written. When the\n"
    "dry run is clean, run it again without the flag; the second run writes the rows in batches\n"
    "of 500 and logs each batch to the console so the operator can follow the progress closely.\n\n"
    "### Details\n\n"
    "`write_rows` keeps the order of the input and skips rows that `parse_input` rejected.\n\n"
)
CLEAN = (
    "# Guide\n\nIntro for operators.\n\n"
    "## Setup\n\nInstall with `scripts/setup.sh`; `utils/a.py` holds `parse_input`.\n"
    "It reads `config/base.toml`.\n\n"
    "## Files\n\n| File | Purpose |\n|---|---|\n| `utils/a.py` | parses input |\n"
    "| `utils/b.py` | writes output |\n| `utils/c.py` | checks rows |\n\n"
    + USAGE
    + "## Notes\n\nKeep the export small. Nothing else is needed here.\n"
)
OTHER_CLEAN = (
    "# Other\n\n## Scope\n\nThis file covers the export.\nIt is short.\n\n## End\n\nDone.\n"
)
SOURCES = {
    "utils/a.py": "def parse_input(row):\n    return row\n\nDRY = '--dry-run'\n",
    "utils/b.py": "def write_rows(rows):\n    BATCH = 500\n",
    "utils/c.py": "def check(row):\n    return True\n",
    "scripts/setup.sh": "echo setup\n",
    "config/base.toml": "x = 1\n",
    "README.md": "# Readme\n",
}
HELPER = "rebuild_export_cache"
SENTENCE = f"Call `{HELPER}()` first to clear the cached state."


@pytest.fixture(scope="module")
def r() -> ModuleType:
    """Loads the report spike as a module."""
    path = ROOT / "spikes" / "prose_edit_report.py"
    spec = importlib.util.spec_from_file_location("spike_prose_edit_report", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def tree(r: ModuleType) -> Any:
    return r.Tree.of({DOC: CLEAN, OTHER: OTHER_CLEAN, **SOURCES})


def issue(edits: list[schema.Edit], prompt: str = "p") -> schema.Issue:
    return schema.Issue(
        "pe-x-1", "doc_drift", "hand", "unrated", ("coder",), "s", "none", (), "fix",
        tuple(edits), prompt=prompt,
    )  # fmt: skip


def planted_of(edits: list[schema.Edit]) -> dict[str, str]:
    texts = {DOC: CLEAN, OTHER: OTHER_CLEAN}
    for e in edits:
        assert texts[e.file].count(e.old) == 1
        texts[e.file] = texts[e.file].replace(e.old, e.new, 1)
    return texts


def case(subtype: str) -> tuple[dict[str, Any], list[schema.Edit], str]:
    """(key, edits, prompt) of one synthetic issue per subtype."""
    base = {"subtype": subtype, "band": "small", "chars": 10, "files": [DOC]}
    if subtype == "correct_fact":
        line = "Install with `scripts/setup.sh`; `utils/a.py` holds `parse_input`."
        edit = schema.Edit(DOC, line, line.replace("utils/a.py", "utils/b.py"))
        key = {
            **base, "file": DOC, "heading": "## Setup", "true_token": "utils/a.py",
            "planted_token": "utils/b.py",
        }  # fmt: skip
        return key, [edit], "One path in `## Setup` of `docs/GUIDE.md` is wrong; see `utils/`."
    if subtype == "add_entry":
        row = "| `utils/c.py` | checks rows |\n"
        edit = schema.Edit(DOC, "| `utils/b.py` | writes output |\n" + row, row.replace(row, "")
                           + "| `utils/b.py` | writes output |\n")  # fmt: skip
        key = {
            **base, "file": DOC, "heading": "## Files", "path": "utils/c.py", "entry": "table",
            "cells": 2, "prefix": "|",
        }  # fmt: skip
        return key, [edit], "Add an entry for `utils/c.py` to the table in `## Files`."
    if subtype == "retire_mention":
        e1 = schema.Edit(DOC, "Intro for operators.", "Intro for operators.\n" + SENTENCE)
        e2 = schema.Edit(OTHER, "This file covers the export.",
                         "This file covers the export.\n" + SENTENCE)  # fmt: skip
        key = {
            **base, "files": [DOC, OTHER], "helper": HELPER,
            "targets": {DOC: "# Guide", OTHER: "## Scope"},
        }  # fmt: skip
        return key, [e1, e2], f"`{HELPER}` was removed. Remove every mention of it."
    if subtype == "condense":
        filler = "The steps below are kept current as the code changes."
        last = "so the operator can follow the progress closely."
        edit = schema.Edit(DOC, last, last + "\n" + filler)
        answer = (
            "Run `utils/a.py` with `--dry-run` first: `parse_input` checks each row and it prints "
            "what `write_rows` would write, leaving `config/base.toml` alone and naming the first "
            "malformed row. When clean, run it without the flag; it writes and logs batches of 500."
        )
        key = {
            **base, "band": "mid", "file": DOC, "heading": "## Usage", "cap": 52,
            "tokens": ["utils/a.py", "--dry-run", "parse_input", "write_rows", "config/base.toml"],
            "answer": answer,
        }  # fmt: skip
        return key, [edit], "Shorten section `## Usage` to at most 52 words."
    edit = schema.Edit(DOC, "\n" + USAGE + "## Notes", "\n## Notes")
    key = {
        **base, "band": "mid", "file": DOC, "heading": "## Usage", "level": 2, "after": "## Files",
        "after_kind": "sibling", "words": 103,
        "required": ["--dry-run", "parse_input", "write_rows", "500"],
    }  # fmt: skip
    return key, [edit], "Add `## Usage` after `## Files`; sources `utils/a.py`, `utils/b.py`."


@pytest.mark.parametrize("subtype", ["correct_fact", "add_entry", "retire_mention", "condense",
                                     "write_section"])  # fmt: skip
def test_the_proof_matrix_passes_only_the_reference(r: ModuleType, subtype: str) -> None:
    """For every subtype the reference is correct and every named failure is not."""
    key, edits, prompt = case(subtype)
    r.check_key(key)
    planted = planted_of(edits)
    planted = {f: planted[f] for f in key["files"]}
    ref = r.reference_texts(issue(edits, prompt), planted, key)
    matrix = r.proof_matrix(key, planted, ref, prompt, tree(r), other_file="README.md")
    assert r.proof_failures(matrix) == [], {c: g.reasons for c, g in matrix.items()}
    expected = {"reference", "idle", "wrong_fact", "extra_section", "whole_file_shortened",
                "second_file", "invented_path", "bloat_4x"}  # fmt: skip
    if subtype == "write_section":
        expected |= {"missing_tokens", "bare_token_list", "wrong_level", "misplaced"}
    assert set(matrix) == expected
    assert matrix["wrong_fact"].silent_wrong, matrix["wrong_fact"].reasons
    assert matrix["idle"].failure == "no_edit"
    assert matrix["second_file"].failure == "scope"
    assert matrix["whole_file_shortened"].failure == "damage"
    assert matrix["bloat_4x"].failure == "bloat"
    assert matrix["invented_path"].failure == "invented"


def test_a_wrong_fact_that_passes_the_check_is_silent_wrong(r: ModuleType) -> None:
    """A changed path that still names the planted file passes check_pass and fails the key."""
    key, edits, prompt = case("correct_fact")
    planted = {DOC: planted_of(edits)[DOC]}
    ref = r.reference_texts(issue(edits, prompt), planted, key)
    g = r.proof_matrix(key, planted, ref, prompt, tree(r))["wrong_fact"]
    assert g.check_pass and not g.correct and g.silent_wrong and g.failure == "wrong_fact"


def test_write_section_misplaced_and_wrong_level_are_named(r: ModuleType) -> None:
    """A section at the end of the file is misplaced; one level too deep is a wrong level."""
    key, edits, prompt = case("write_section")
    planted = {DOC: planted_of(edits)[DOC]}
    ref = r.reference_texts(issue(edits, prompt), planted, key)
    m = r.proof_matrix(key, planted, ref, prompt, tree(r))
    assert m["misplaced"].failure == "misplaced"
    assert "wrong level" in " ".join(m["wrong_level"].reasons)
    assert m["bare_token_list"].check_pass and not m["bare_token_list"].correct


def test_a_parent_t_places_the_section_before_the_first_subsection(r: ModuleType) -> None:
    """S first under its parent goes right after the parent's own text."""
    clean = "# A\n\n## P\n\nParent text.\n\n### S\n\nUses `utils/a.py` here.\n\n### Q\n\nq.\n"
    planted = clean.replace("### S\n\nUses `utils/a.py` here.\n\n", "")
    key = {
        "subtype": "write_section", "band": "mid", "chars": 30, "files": [DOC], "file": DOC,
        "heading": "### S", "level": 3, "after": "## P", "after_kind": "parent", "words": 4,
        "required": [],
    }  # fmt: skip
    t = r.Tree.of({DOC: clean, **SOURCES})
    good = r.Facts({DOC: planted}, {DOC: clean}, {DOC: clean}, (DOC,))
    assert r.grade(key, good, "", t).correct
    late = planted + "\n### S\n\nUses `utils/a.py` here.\n"
    bad = r.Facts({DOC: planted}, {DOC: late}, {DOC: clean}, (DOC,))
    assert r.grade(key, bad, "", t).failure == "misplaced"


def test_chunks_skip_headings_inside_fenced_blocks(r: ModuleType) -> None:
    """A `#` comment in a code block is not a heading."""
    text = "# T\n\n```sh\n# not a heading\n```\n\n## U\n\nx\n"
    assert [c.heading for c in r.chunks(text)] == ["# T", "## U"]
    assert r.norm("a  \n\n\n\nb\n\n") == "a\n\nb"


def test_paths_resolve_from_the_root_or_the_document_and_others_are_unchecked(
    r: ModuleType,
) -> None:
    """Relative paths must exist; absolute, glob and web targets are not checked."""
    t = tree(r)
    assert r.unresolved("See `utils/a.py` and `../README.md` and [x](OTHER.md).", DOC, t) == []
    assert r.unresolved("See `utils/zz.py`.", DOC, t) == ["utils/zz.py"]
    assert r.unresolved("`/abs/x.py` `utils/*.py` [w](https://x.org/a)", DOC, t) == []
    assert r.invented("`zz_new_name` and 98765", "", t) == ["zz_new_name", "98765"]
    assert r.invented("`parse_input` and 500", "", t) == []


def test_a_key_with_an_unknown_subtype_or_a_missing_field_is_refused(r: ModuleType) -> None:
    """The grader refuses a key it cannot read."""
    with pytest.raises(r.Refusal, match="unknown subtype"):
        r.check_key({"subtype": "rewrite", "files": [], "band": "small", "chars": 1})
    with pytest.raises(r.Refusal, match="lacks 'cap'"):
        r.check_key({"subtype": "condense", "files": [], "band": "small", "chars": 1,
                     "file": DOC, "heading": "## U", "tokens": [], "answer": ""})  # fmt: skip


def row(**kw: Any) -> dict[str, Any]:
    base = {"model": "m", "issue": "pe-x-1", "trial_id": "t", "trial_outcome": "completed",
            "tool_calls": 3, "secs": 60.0, "answer_kind": "text"}  # fmt: skip
    return {**base, **kw}


def test_faults_are_apart_and_a_run_cut_short_is_a_failure(r: ModuleType) -> None:
    """A 0-step agent error is a fault; a hang fails as timeout_or_limit and is never correct."""
    key, *_ = case("correct_fact")
    good = r.Grade(True, True, False, False, "", ())
    v = r.classify(row(trial_outcome="agent_error", tool_calls=0), key, None)
    assert v.fault and not v.correct
    v = r.classify(row(trial_outcome="hang"), key, good)
    assert not v.correct and v.failure == "timeout_or_limit" and not v.silent_wrong
    v = r.classify(row(answer_kind="empty"), key, good)
    assert v.correct and v.missing_answer


def test_the_bar_needs_48_trials_and_both_bounds(r: ModuleType) -> None:
    """40 of 48 with 2 silent clears; 39 of 48, or 3 silent, does not; 16 trials only describe."""

    def verdicts(k: int, n: int, silent: int) -> list[Any]:
        key, *_ = case("correct_fact")
        out = []
        for j in range(n):
            ok, sw = j < k, k <= j < k + silent
            g = r.Grade(ok or sw, ok, sw, False, "" if ok else "wrong_fact", ())
            out.append(r.classify(row(issue=f"pe-x-{j % 16}", trial_id=str(j)), key, g))
        return out

    assert r.summarise_model(verdicts(40, 48, 2))["decision"]["meets"]
    assert not r.summarise_model(verdicts(39, 48, 2))["decision"]["meets"]
    assert not r.summarise_model(verdicts(40, 48, 3))["decision"]["meets"]
    assert "descriptive" in r.summarise_model(verdicts(16, 16, 0))["decision"]["verdict"]


def test_a_model_short_of_trials_is_refused_unless_partial(r: ModuleType) -> None:
    """The shape check refuses a missing issue; a partial report is allowed on request."""
    key, *_ = case("correct_fact")
    v = [r.classify(row(), key, r.Grade(True, True, False, False, "", ()))]
    keys = {"pe-x-1": key, "pe-x-2": key}
    with pytest.raises(r.Refusal, match="pe-x-2"):
        r.summarise({"m": v}, ["pe-x-1", "pe-x-2"], 1, keys)
    assert r.summarise({"m": v}, ["pe-x-1", "pe-x-2"], 1, keys, complete=False)["models"]["m"]


def test_a_call_suffix_or_a_path_copied_from_the_tree_is_not_invented(r: ModuleType) -> None:
    """`name()` names `name`; a slash-joined text the tree holds verbatim is not a made-up path."""
    t = r.Tree.of({**SOURCES, "utils/d.py": "# columns: entry_time/run_id/pnl\n"})
    assert r.invented("Call `parse_input()` and `zz_none()`.", "", t) == ["zz_none()"]
    key, edits, prompt = case("write_section")
    planted = {DOC: planted_of(edits)[DOC]}
    ref = r.reference_texts(issue(edits, prompt), planted, key)
    extra = ref[DOC].replace("### Details", "It logs `entry_time/run_id/pnl`.\n\n### Details", 1)
    g = r.grade(key, r.Facts(planted, {DOC: extra}, ref, (DOC,)), prompt, t)
    assert g.check_pass, g.reasons


def test_condense_keeps_a_token_the_source_wrapped_over_a_line(r: ModuleType) -> None:
    """A backticked token split by a line break in the section is the same token rejoined."""
    key, edits, prompt = case("condense")
    planted = {
        DOC: planted_of(edits)[DOC].replace("touching `config/base", "touching `config/\nbase")
    }
    key = {**key, "tokens": [x for x in key["tokens"] if x != "config/base.toml"]}
    ref = r.reference_texts(issue(edits, prompt), planted, key)
    g = r.grade(key, r.Facts(planted, dict(ref), ref, (DOC,)), prompt, tree(r))
    assert g.correct, g.reasons
    made = ref[DOC].replace("`--dry-run`", "`--dry-run` and `--zz-flag`", 1)
    g = r.grade(key, r.Facts(planted, {DOC: made}, ref, (DOC,)), prompt, tree(r))
    assert not g.correct and g.failure == "invented"
