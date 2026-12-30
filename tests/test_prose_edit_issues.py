"""The prose_edit builder walks a tree deterministically per seed and keeps only proven issues; the
catalogue's pe- issues hold the properties the plan pre-registers (M8, §1 and §3 of its plan).

The walk tests use a synthetic tree under no fixture; the catalogue tests read the local, private
catalogue and skip without it. No GPU, no network.
Depends on: spikes/prose_edit_issues.py, spikes/prose_edit_report.py, bench.issues.{schema,tasks}.
"""

from __future__ import annotations

import collections
import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from bench.issues import schema, tasks
from tests.helpers import needs_catalogue

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def b() -> ModuleType:
    """Loads the builder spike as a module."""
    path = ROOT / "spikes" / "prose_edit_issues.py"
    spec = importlib.util.spec_from_file_location("spike_prose_edit_issues", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def section(n: int, words: int) -> str:
    """A prose section naming three source files and their functions."""
    body = " ".join(f"word{k}" for k in range(words))
    return (
        f"## Part {n}\n\nThe module `src/m{n}.py` defines `func_{n}` and `Klass{n}`; it uses "
        f"`helper_{n}` from `src/h{n}.py` and `CONST_{n}`. {body}.\n\n"
    )


def synthetic() -> dict[str, str]:
    texts: dict[str, str] = {}
    for d in range(4):
        doc = "# Area\n\nIntro text for the area.\n\n"
        doc += "".join(section(n, 60 + 30 * n) for n in range(5))
        doc += "## Files\n\n| File | Purpose |\n|---|---|\n"
        doc += "".join(f"| `src/t{n}.py` | part {n} |\n" for n in range(5))
        texts[f"{'ab'[d // 2]}/d{d}/README.md"] = doc
    for n in range(5):
        texts[f"src/m{n}.py"] = f"def func_{n}():\n    pass\n\nclass Klass{n}:\n    CONST_{n} = 1\n"
        texts[f"src/h{n}.py"] = f"def helper_{n}():\n    return {n}\n"
        texts[f"src/t{n}.py"] = f"def table_{n}():\n    return {n}\n"
    texts["CLAUDE.md"] = "# rules\n"
    texts["docs/planning/P.md"] = "# plan\n"
    return texts


def test_eligibility_excludes_plans_instructions_ask_first_and_planted_files(b: ModuleType) -> None:
    """§3's file rules, each with its reason."""
    keep, skip = b.eligible(
        ["a/README.md", "docs/planning/P.md", "x/CLAUDE.md", "AGENTS.md", "q.md", "h.md"],
        held=["h.md"], ask_first=["q.md"],
    )  # fmt: skip
    assert keep == ["a/README.md"]
    assert skip == {
        "docs/planning/P.md": "excluded directory", "x/CLAUDE.md": "agent instructions",
        "AGENTS.md": "agent instructions", "q.md": "ask-first path",
        "h.md": "holds a catalogue issue",
    }  # fmt: skip


def test_widen_grows_an_edit_until_both_sides_are_unique(b: ModuleType) -> None:
    """A repeated line is widened by its neighbours; the planted text holds the new text once."""
    text = "a\nx\nb\nx\nc\n"
    e = b.widen(text, 3, 4, "")
    assert e is not None and text.count(e.old) == 1
    planted = text.replace(e.old, e.new, 1)
    assert planted.count(e.new) == 1 and planted == "a\nx\nb\nc\n"
    assert e.new not in e.old


def test_the_walk_is_deterministic_per_seed_and_keeps_only_proven_issues(
    b: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same seed, same set; every kept issue passes the proof matrix; caps hold; logs skips."""
    texts = synthetic()
    tree = b.R.Tree.of(texts)
    docs, _ = b.eligible([p for p in texts if p.endswith(".md")], [], [])
    quota = {("small", "add_entry"): 2, ("small", "correct_fact"): 1}
    monkeypatch.setattr(b, "QUOTA", {**quota, ("small", "retire_mention"): 1})
    cands = b.candidates([b.Doc(p, texts[p]) for p in docs], texts, frozenset(texts), tree.holds)
    assert {c.subtype for c in cands} >= {"add_entry", "correct_fact", "retire_mention", "condense"}

    def proof(c: object) -> list[str]:
        return list(b.prove(c, texts, tree, "CLAUDE.md"))

    one = b.walk(cands, 7, set(), proof)
    assert len(one.kept) == 4 and not one.short()
    again = b.walk(cands, 7, set(), proof)
    assert [c.sort_key() for c in one.kept] == [c.sort_key() for c in again.kept]
    assert one.log == again.log
    for c in one.kept:
        assert proof(c) == [], c.sort_key()
    files = collections.Counter(f for c in one.kept for f in c.files)
    assert max(files.values()) <= b.PER_FILE
    dirs = collections.Counter(d for c in one.kept for d in {b.top_dir(f) for f in c.files})
    assert max(dirs.values()) <= b.PER_DIR
    other = b.walk(cands, 8, {f for c in one.kept for f in c.files}, proof)
    assert not {f for c in other.kept for f in c.files} & set(files)


# ---------------------------------------------------------------- the committed sets
def _pe() -> dict[str, schema.Issue]:
    return {i: it for i, it in schema.load_all(ROOT / "issues").items() if i.startswith("pe-")}


@needs_catalogue
def test_every_pe_issue_has_a_valid_key_and_a_fair_prompt(b: ModuleType) -> None:
    """Fields, the key, the frame and the leak rule: no reference line of 12 or more characters
    in the prompt (headings apart: the prompt names its sections), every named file in it, and
    the REPORT sentence last."""
    issues = _pe()
    assert issues, "the prose_edit sets are in the catalogue"
    for iid, it in issues.items():
        assert (it.kind, it.source, it.detector, it.expected_action, it.roles) == (
            "doc_drift", "hand", "none", "fix", ("coder",)
        ), iid  # fmt: skip
        key = tomllib.loads((ROOT / "issues" / iid / "key.toml").read_text())
        b.R.check_key(key)
        assert iid.startswith(f"pe-{key['subtype']}-"), iid
        lo, hi = b.R.BANDS[key["band"]]
        assert lo <= key["chars"] <= hi, (iid, key["chars"])
        assert tasks.prompt_for(it) == it.prompt and it.prompt.endswith(tasks.REPORT), iid
        assert sorted(key["files"]) == sorted({e.file for e in it.edits}), iid
        for f in key["files"]:
            assert it.prompt.count(f"`{f}`") >= 1, (iid, f)
        for e in it.edits:
            for line in e.old.splitlines():
                heading = line.lstrip().startswith("#")  # the prompt names its sections
                if len(line.strip()) >= 12 and line not in e.new and not heading:
                    assert line.strip() not in it.prompt, (iid, line)
        if key["subtype"] == "condense":
            assert key["answer"] and len(key["answer"]) == key["chars"], iid


@needs_catalogue
def test_each_set_fills_the_size_mix_and_the_sets_share_no_file(b: ModuleType) -> None:
    """§1's cells per built set, the caps of §3, and no file in two sets."""
    seen: dict[str, str] = {}
    for name, prof in b.PROFILES.items():
        path = ROOT / "issues" / "profiles" / f"{prof}.toml"
        if not path.exists():
            continue
        ids = schema.load_profile(path)[1]
        keys = [tomllib.loads((ROOT / "issues" / i / "key.toml").read_text()) for i in ids]
        assert collections.Counter((k["band"], k["subtype"]) for k in keys) == b.QUOTA, name
        files = collections.Counter(f for k in keys for f in k["files"])
        assert max(files.values()) <= b.PER_FILE
        for f in files:
            assert seen.setdefault(f, name) == name, f"{f} is in two sets"
