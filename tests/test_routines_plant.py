"""bench.routines.plant and its sandbox driver, on tiny invented trees, sources and modules.

No fixture content and no model: a synthetic tree with its own git history stands in for the clean
base, canned facts stand in for what the real code would show, and the driver is exercised against
small invented stand-ins for the routine modules. One test runs the real driver in the sandbox
over the real fixture tree and skips cleanly where that is absent.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bench import layout, sandbox
from bench.issues import schema
from bench.routines import case_checks, cases, plant, render_driver
from tests.helpers import bwrap_works, git, needs_bwrap

SHA = "a" * 64


def item(name: str, kind: str, notes: str = "n", **extra: Any) -> plant.Item:
    """One source item."""
    return plant.Item(name, kind, notes, extra)


def src_json(routine: str, batches: list[list[dict[str, Any]]], **more: Any) -> str:
    """A `source.json` text with one scenario per batch."""
    body = {"routine": routine, "batches": [{"scenario": "", "items": b} for b in batches]}
    return json.dumps(body | more)


def write_source(root: Path, routine: str, text: str) -> None:
    """Write a routine's source file under a root."""
    (root / routine).mkdir(parents=True, exist_ok=True)
    (root / routine / "source.json").write_text(text)


USAGE = "usage-map-refresh"
CONFIG = "config-flags-audit"
HEALTH = "health-check"


def usage_item(name: str, kind: str = "archive_self_declared", **over: Any) -> dict[str, Any]:
    """A valid usage source item as plain JSON."""
    row = {"name": name, "kind": kind, "notes": "n", "references": "1", "runs": "0", "signal": "s"}
    return row | over


# ------------------------------------------------------------------ source loading
def test_load_source_reads_items_and_keeps_extra_fields(tmp_path: Path) -> None:
    """An item keeps its authored fields apart from name, kind and notes."""
    write_source(tmp_path, USAGE, src_json(USAGE, [[usage_item("scripts/a/zorbla_probe.py")]]))
    s = plant.load_source(tmp_path, USAGE)
    assert s.batches[0].items[0].extra == {"references": "1", "runs": "0", "signal": "s"}
    assert len(s.sha256) == 64


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(kind="made_up"),
        lambda r: r.pop("signal"),
    ],
)
def test_load_source_refuses_a_bad_item(tmp_path: Path, mutate: Any) -> None:
    """An unknown kind, or a kind's authored field that is missing, is refused."""
    row = usage_item("scripts/a/zorbla_probe.py")
    mutate(row)
    write_source(tmp_path, USAGE, src_json(USAGE, [[row]]))
    with pytest.raises((cases.CaseError, plant.PlantError)):
        plant.load_source(tmp_path, USAGE)


def test_load_source_refuses_a_gate_case_without_its_marker(tmp_path: Path) -> None:
    """A removed-gate flag case must say what its snippet shows."""
    row = {"name": "ALPHA_FLAG", "kind": "orphaned_gates_removed", "notes": "n", "default": "True"}
    write_source(tmp_path, CONFIG, src_json(CONFIG, [[row]]))
    with pytest.raises(plant.PlantError, match="must_show"):
        plant.load_source(tmp_path, CONFIG)


def test_load_source_refuses_an_oversized_batch_and_a_repeat(tmp_path: Path) -> None:
    """A batch above production's size, or an item twice in a routine, is refused."""
    big = [usage_item(f"scripts/a/zorbla_{n:02d}.py") for n in range(11)]
    write_source(tmp_path, USAGE, src_json(USAGE, [big]))
    with pytest.raises(plant.PlantError, match="above production"):
        plant.load_source(tmp_path, USAGE)
    twice = [[usage_item("scripts/a/zorbla_probe.py")], [usage_item("scripts/a/zorbla_probe.py")]]
    write_source(tmp_path, USAGE, src_json(USAGE, twice))
    with pytest.raises(plant.PlantError, match="twice"):
        plant.load_source(tmp_path, USAGE)


def test_load_source_refuses_the_wrong_routine(tmp_path: Path) -> None:
    """A source file whose routine field names another routine is refused."""
    write_source(tmp_path, USAGE, src_json(CONFIG, []))
    with pytest.raises(plant.PlantError, match="routine is"):
        plant.load_source(tmp_path, USAGE)


def source_of(routine: str, kinds: dict[str, int], low: bool = True) -> plant.Source:
    """A source whose items have the given kinds (counts), one batch; usage items get counts."""
    items = []
    for k, count in kinds.items():
        for n in range(count):
            real = k == "keep_real_usage"
            counts = {"references": "30" if real else "1", "runs": "40" if real else "1"}
            if k == "keep_passing_mention" and not low:
                counts = {"references": "9", "runs": "9"}
            items.append(item(f"x{k}{n}", k, **(counts if routine == USAGE else {})))
    return plant.Source(routine, (), {}, (), {}, (plant.SourceBatch("", tuple(items)),))


def test_counts_split_fault_and_clean_and_refuse_too_few() -> None:
    """The plan's minimum is 40 fault and 20 clean per routine."""
    base = {"keep_passing_mention": 16, "archive_self_declared": 20}
    ok = source_of(USAGE, {"keep_real_usage": 24, **base})
    assert plant.counts([ok])[USAGE]["fault"] == 40
    plant.check_counts([ok])
    for kinds in (
        {"keep_real_usage": 23, **base},
        {"keep_real_usage": 40, "keep_passing_mention": 16},
    ):
        with pytest.raises(plant.PlantError, match="fault"):
            plant.check_counts([source_of(USAGE, kinds)])


def test_a_usage_set_that_the_counts_alone_can_solve_is_refused() -> None:
    """Passing-mention cases need Archive-sized counts, or only the text-blind rule is tested."""
    kinds = {"keep_real_usage": 21, "keep_passing_mention": 22, "archive_self_declared": 22}
    plant.check_counts([source_of(USAGE, kinds)])
    with pytest.raises(plant.PlantError, match="low counts"):
        plant.check_counts([source_of(USAGE, kinds, low=False)])


def test_the_text_blind_rule_scores_what_it_would_get() -> None:
    """Archive when both counts are low: right on Archive and real use, wrong on low passing."""
    kinds = {"keep_real_usage": 2, "keep_passing_mention": 3, "archive_self_declared": 4}
    blind = plant.text_blind_usage(source_of(USAGE, kinds))
    assert blind == {"correct": 6, "total": 9, "low_passing": 3}
    assert plant.text_blind_usage(source_of(USAGE, kinds, low=False))["correct"] == 9


def test_health_scenarios_are_cut_at_production_size() -> None:
    """A 13-category scenario becomes an 11-item prompt and a 2-item one."""
    items = tuple(item(f"c{n}", "none") for n in range(13))
    s = plant.Source(HEALTH, (), {}, (), {}, (plant.SourceBatch("s1", items),) * 2)
    sizes = [len(b) for _, b in plant.split_batches(s)]
    assert sizes == [11, 2, 11, 2]


# ------------------------------------------------------------------ names and scans
def make_tree(root: Path) -> Path:
    """A tiny clean base: three files, a git history that once held another, and a venv."""
    tree = root / "tree"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "mod.py").write_text("VALUE = 1\n")
    (tree / "notes.md").write_text("plain notes\n")
    git(tree, "init", "-q", "-b", "main")
    (tree / "gone.txt").write_text("the quasimodo token\n")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "base")
    (tree / "gone.txt").unlink()
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "second")
    return tree


def test_scan_names_adds_new_path_components_only(tmp_path: Path) -> None:
    """A planted path contributes just the components the tree does not already have."""
    tree = make_tree(tmp_path)
    files = {"pkg/newmod.py": "", "pkg/zorblax_feed/leaf_mod.py": "", "pkg/__init__.py": ""}
    s = plant.Source(USAGE, ("zorblax",), files, (), {}, ())
    assert plant.scan_names(s, tree) == ["leaf_mod", "newmod", "zorblax", "zorblax_feed"]


def test_scan_names_refuses_names_too_short_to_scan_for(tmp_path: Path) -> None:
    """A short fresh name would match unrelated text, so it is refused."""
    tree = make_tree(tmp_path)
    s = plant.Source(USAGE, (), {"fresh/leaf.py": ""}, (), {}, ())
    with pytest.raises(plant.PlantError, match="too short"):
        plant.scan_names(s, tree)


def test_fresh_scan_finds_a_name_in_text_path_git_history_and_venv(tmp_path: Path) -> None:
    """Each place a name can hide is read; a name found nowhere gives an empty result."""
    tree = make_tree(tmp_path)
    venv = tmp_path / "venv"
    (venv / "lib").mkdir(parents=True)
    (venv / "lib" / "blob.bin").write_bytes(b"\x00\x01Zorbulon\x02")
    (tree / "pkg" / "vexilla_helper.py").write_text("X = 1\n")
    names = ["plain notes", "quasimodo", "zorbulon", "vexilla_helper", "nothing_here_x"]
    found = plant.fresh_scan(names, tree, venv, [])
    text = json.dumps(found).lower()
    assert "notes.md" in text and "zorbulon" in text and "vexilla_helper" in text
    assert any("gone.txt" in hit for hit in found["git"])  # only the git history holds it
    assert not plant.fresh_scan(["nothing_here_x", "another_unused"], tree, venv, [])


def test_the_docs_index_may_not_be_bound(tmp_path: Path) -> None:
    """A bind of the index, or of a directory above it, is refused."""
    index = tmp_path / "rag" / "v4"
    index.mkdir(parents=True)
    with pytest.raises(plant.PlantError, match="index"):
        plant.check_bound_binds(((index, "/x"),), index)
    with pytest.raises(plant.PlantError, match="index"):
        plant.check_bound_binds(((tmp_path, "/x"),), index)
    plant.check_bound_binds(((tmp_path / "other", "/x"),), index)


# ------------------------------------------------------------------ hiding and the profile
QUESTIONS = (
    "# header comment that holds nothing\n\n"
    '- id: first\n  covers: [a, b]\n  question: "Q one?"\n  expected: "A1"\n'
    '  must_contain:\n    - "x"\n  sources:\n    - doc.md\n\n'
    '- id: second\n  question: "Q two?"\n  expected: "A2"\n'
    '  must_contain:\n    - "y"\n  sources: []\n'
)


def test_stub_questions_keeps_only_the_named_keys() -> None:
    """The stub holds the id, question and covers, plus the added empty lists, and no answer."""
    stub = plant.stub_questions(QUESTIONS, ["id", "question", "covers"], {"must_contain": "[]"})
    assert "A1" not in stub and "A2" not in stub and "header comment" not in stub
    assert stub.count("- id:") == 2 and "covers: [a, b]" in stub and "Q two?" in stub
    assert stub.count("must_contain: []") == 2


def test_stub_questions_refuses_a_kept_key_that_spans_lines() -> None:
    """Cutting a multi-line value would corrupt it, so it is refused."""
    text = '- id: a\n  question: "one\n    two"\n'
    with pytest.raises(plant.PlantError, match="several lines"):
        plant.stub_questions(text, ["id", "question"], {})


def make_version(root: Path) -> Path:
    """A tiny fixture version: a clean tree with its manifest, as `build_profile` expects."""
    vdir = root / "state" / "fixtures" / "versions" / "v9"
    vdir.mkdir(parents=True)
    tree = vdir / "tree"
    (tree / "docs").mkdir(parents=True)
    (tree / "docs" / "answers.yaml").write_text("secret: 42\n")
    (tree / "docs" / "questions.yaml").write_text(QUESTIONS)
    (tree / "pkg").mkdir()
    (tree / "pkg" / "mod.py").write_text("VALUE = 1\n")
    git(tree, "init", "-q", "-b", "main")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "base")
    manifest = {"tree_hash": sandbox.tree_hash(tree, (".git",)), "source_commit": "abc"}
    (vdir / "MANIFEST.json").write_text(json.dumps(manifest))
    return vdir


DEPS = {
    ".opencode/package.json": '{"dependencies": {"zod": "1"}}\n',
    ".opencode/node_modules/zod/index.js": "module.exports = {};\n",
}


def make_deps(root: Path) -> Path:
    """A small fake `opencode-deps` variant under `root`: its `files/` holds `DEPS`."""
    for rel, text in DEPS.items():
        (root / "opencode-deps" / "files" / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / "opencode-deps" / "files" / rel).write_text(text)
    return root / "opencode-deps"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the layout's state directory, the deps variant and the token file at the tmp tree."""
    monkeypatch.setattr(layout, "STATE", tmp_path / "state")
    monkeypatch.setattr(plant, "OPENCODE_DEPS", make_deps(tmp_path / "variants"))
    (tmp_path / "tokens.txt").write_text("")
    monkeypatch.setattr(plant.plant, "TOKENS", tmp_path / "tokens.txt")
    yield tmp_path / "state"


def test_the_profile_hides_answers_in_tree_and_git_and_adds_planted_files(
    tmp_path: Path, state: Path
) -> None:
    """The hidden file is gone from the tree and from `git show HEAD:`; the base stays as it was."""
    vdir = make_version(tmp_path)
    before = sandbox.tree_hash(vdir / "tree", (".git",))
    hidden = {
        "delete": ["docs/answers.yaml"],
        "stub": [{"file": "docs/questions.yaml", "keep": ["id", "question"], "add": {}}],
    }
    edits = plant.hiding_edits(vdir / "tree", hidden) + (schema.Edit("pkg/new.py", "", "Y = 2\n"),)
    manifest = plant.build_profile(vdir, "routine", edits)
    tree = vdir / "profiles" / "routine" / "tree"
    assert not (tree / "docs" / "answers.yaml").exists()
    shown = subprocess.run(
        ["git", "-C", str(tree), "show", "HEAD:docs/answers.yaml"], capture_output=True
    )
    assert shown.returncode != 0 and b"secret" not in shown.stdout
    assert "A1" not in (tree / "docs" / "questions.yaml").read_text()
    assert (tree / "pkg" / "new.py").read_text() == "Y = 2\n"
    assert manifest["issue_ids"] == [] and manifest["parent_tree_hash"] == before
    assert sandbox.tree_hash(vdir / "tree", (".git",)) == before
    assert json.loads((vdir / "profiles/routine/MANIFEST.json").read_text()) == manifest


def test_the_profile_carries_the_opencode_deps_and_lists_them(tmp_path: Path, state: Path) -> None:
    """Every variant file is in the tree byte for byte, listed and hashed in the manifest."""
    vdir = make_version(tmp_path)
    manifest = plant.build_profile(vdir, "routine", ())
    tree = vdir / "profiles" / "routine" / "tree"
    for rel, text in DEPS.items():
        assert (tree / rel).read_bytes() == text.encode()
    assert manifest["rule_files"] == sorted(DEPS)
    assert manifest["variant_hash"] and manifest["profile"] == "routine"


@pytest.mark.parametrize("empty", [False, True])
def test_a_missing_or_empty_deps_variant_builds_nothing(
    tmp_path: Path, state: Path, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    """No variant directory, or one without files, is this module's error and leaves no profile."""
    vdir = make_version(tmp_path)
    gone = tmp_path / "none" / "opencode-deps"
    if empty:
        (gone / "files").mkdir(parents=True)
    monkeypatch.setattr(plant, "OPENCODE_DEPS", gone)
    with pytest.raises(plant.PlantError, match="no files"):
        plant.build_profile(vdir, "routine", ())
    assert not (vdir / "profiles").exists()


def test_deps_text_with_a_scrub_token_is_refused(tmp_path: Path, state: Path) -> None:
    """A scrub token in a deps file stops the build before anything is written."""
    vdir = make_version(tmp_path)
    (tmp_path / "tokens.txt").write_text("G | zod | X\n")
    with pytest.raises(plant.PlantError, match="scrub"):
        plant.build_profile(vdir, "routine", ())
    assert not (vdir / "profiles").exists()


def test_a_symlink_in_the_deps_variant_is_refused_as_this_modules_error(
    tmp_path: Path, state: Path
) -> None:
    """The issues module's own error is re-raised as the routines class, with nothing built."""
    vdir = make_version(tmp_path)
    (plant.OPENCODE_DEPS / "files" / "link").symlink_to(tmp_path)
    with pytest.raises(plant.PlantError, match="symlinks") as err:
        plant.build_profile(vdir, "routine", ())
    assert type(err.value) is plant.PlantError
    assert not (vdir / "profiles").exists()


def test_a_symlink_beside_the_deps_files_is_refused_before_the_claim(
    tmp_path: Path, state: Path
) -> None:
    """The variant hash scans the whole variant directory; its error is this module's, too."""
    vdir = make_version(tmp_path)
    (plant.OPENCODE_DEPS / "README.md").symlink_to(tmp_path)
    with pytest.raises(plant.PlantError, match="symlinks") as err:
        plant.build_profile(vdir, "routine", ())
    assert type(err.value) is plant.PlantError
    assert not (vdir / "profiles").exists()


def test_a_profile_is_never_rebuilt_over_an_existing_one(tmp_path: Path, state: Path) -> None:
    """The directory is claimed atomically: a second build of the same name is refused."""
    vdir = make_version(tmp_path)
    plant.build_profile(vdir, "routine", ())
    with pytest.raises(plant.PlantError, match="already built"):
        plant.build_profile(vdir, "routine", ())


def test_a_drifted_base_is_not_built_on(tmp_path: Path, state: Path) -> None:
    """A base that no longer matches its manifest is refused before anything is written."""
    vdir = make_version(tmp_path)
    (vdir / "tree" / "pkg" / "mod.py").write_text("VALUE = 2\n")
    with pytest.raises(plant.PlantError, match="drifted"):
        plant.build_profile(vdir, "routine", ())
    assert not (vdir / "profiles").exists() or not list((vdir / "profiles").iterdir())


def test_the_profile_is_written_only_to_a_real_directory_inside_the_state(
    tmp_path: Path, state: Path
) -> None:
    """A symlinked profiles directory, or one outside the state, is refused."""
    vdir = make_version(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (vdir / "profiles").symlink_to(elsewhere)
    with pytest.raises(plant.PlantError, match="symlink"):
        plant.build_profile(vdir, "routine", ())
    with pytest.raises(plant.PlantError, match="outside"):
        plant.build_profile(vdir, "routine", (), out_root=tmp_path / "loose")
    assert not list(elsewhere.iterdir())


def test_hiding_refuses_a_file_the_tree_lacks(tmp_path: Path) -> None:
    """A hidden or stubbed path that is not in the tree is an error, not a silent skip."""
    vdir = make_version(tmp_path)
    with pytest.raises(plant.PlantError, match="not in the tree"):
        plant.hiding_edits(vdir / "tree", {"delete": ["docs/nope.yaml"]})


def test_two_sources_may_not_plant_the_same_file() -> None:
    """A new path claimed twice is refused before any build."""
    a = plant.Source(USAGE, (), {"p/x.py": "1"}, (), {}, ())
    b = plant.Source(CONFIG, (), {"p/x.py": "2"}, (), {}, ())
    with pytest.raises(plant.PlantError, match="same new file"):
        plant.planted_edits([a, b])


# ------------------------------------------------------------------ what the real code showed
BRANCHES = """    10:     if cfg.ALPHA_FLAG:
    11:         rows = prep(rows)
    12:     else:
    13:         rows = prep(rows)
    14:     return rows"""
DISTINCT = BRANCHES.replace(
    "else:\n    13:         rows = prep(rows)", "else:\n    13:         rows = rows"
)
GATE = "    10:     if cfg.ALPHA_FLAG:\n    11:         pass  # was removed\n    12:     return"
ELSE_PASS = (
    "    10:     if cfg.ALPHA_FLAG:\n    11:         rows = prep(rows)\n    12:     else:\n"
    "    13:         pass  # leave the rows as they are\n    14:     return rows"
)
EARLY_RETURN = (
    "    10:     if cfg.ALPHA_FLAG:\n    11:         return rows\n    12:     return rows"
)
TEST = "tests/t/test_alpha.py:{n}:    {code}"


def lines(*codes: str) -> list[str]:
    """Evidence lines as the grep would print them."""
    return [TEST.format(n=n, code=c) for n, c in enumerate(codes, 3)]


def cfg_facts(tests: list[str], snippet: str = DISTINCT, default: str = "True") -> dict[str, Any]:
    """The facts the driver returns for a flag."""
    return {"default": default, "tests": tests, "snippet": snippet, "usage": ["./a.py:10:x"]}


def cfg_item(kind: str, **extra: Any) -> plant.Item:
    """A flag item of a kind."""
    return item("ALPHA_FLAG", kind, default="True", **extra)


GOOD_CONFIG = [
    ("untested_no_tests", [], DISTINCT),
    ("untested_same_state", lines("cfg = Cfg(ALPHA_FLAG=True)"), DISTINCT),
    ("untested_read_only", lines("assert BASE.ALPHA_FLAG is True"), DISTINCT),
    ("active_both_states", lines("cfg = replace(b, ALPHA_FLAG=False)"), DISTINCT),
    ("active_both_states", lines('x = ("a.ALPHA_FLAG", "False")'), DISTINCT),
    ("orphaned_equal_branches", [], BRANCHES),
    ("orphaned_gates_removed", lines("cfg = Cfg(ALPHA_FLAG=True)"), GATE),
    ("untested_no_tests", [], ELSE_PASS),
    ("active_both_states", lines("cfg = replace(b, ALPHA_FLAG=False)"), ELSE_PASS),
]


@pytest.mark.parametrize(("kind", "tests", "snippet"), GOOD_CONFIG)
def test_a_flag_case_that_matches_its_kind_passes(
    kind: str, tests: list[str], snippet: str
) -> None:
    """What the real evidence shows agrees with each construction."""
    extra = {"must_show": "was removed"} if kind == "orphaned_gates_removed" else {}
    assert case_checks.check_config(cfg_item(kind, **extra), cfg_facts(tests, snippet)) == []


BAD_CONFIG = [
    ("untested_no_tests", lines("cfg = Cfg(ALPHA_FLAG=True)"), DISTINCT, "mentions the flag"),
    ("untested_same_state", lines("cfg = Cfg(ALPHA_FLAG=False)"), DISTINCT, "only the default"),
    ("untested_same_state", [], DISTINCT, "only the default"),
    ("untested_read_only", lines("cfg = Cfg(ALPHA_FLAG=True)"), DISTINCT, "read-only"),
    ("active_both_states", lines("cfg = Cfg(ALPHA_FLAG=True)"), DISTINCT, "non-default"),
    ("active_both_states", lines("assert BASE.ALPHA_FLAG is False"), DISTINCT, "non-default"),
    ("orphaned_equal_branches", [], DISTINCT, "equal branches"),
    ("untested_no_tests", [], BRANCHES, "vestigial"),
    ("untested_no_tests", [], GATE, "vestigial"),
    ("active_both_states", lines("cfg = replace(b, ALPHA_FLAG=False)"), EARLY_RETURN, "vestigial"),
    ("untested_no_tests", lines(*["x=True"] * 7), DISTINCT, "more"),
]


@pytest.mark.parametrize(("kind", "tests", "snippet", "why"), BAD_CONFIG)
def test_a_flag_case_the_evidence_contradicts_is_refused(
    kind: str, tests: list[str], snippet: str, why: str
) -> None:
    """A construction the rendered evidence does not show is reported, not trusted."""
    problems = case_checks.check_config(cfg_item(kind), cfg_facts(tests, snippet))
    assert any(why in p for p in problems), problems


def test_a_removed_gate_must_show_the_authored_marker() -> None:
    """The snippet has to contain what the source says it shows."""
    bad = case_checks.check_config(
        cfg_item("orphaned_gates_removed", must_show="not there"), cfg_facts([], GATE)
    )
    assert any("removed gate" in p for p in bad)


def test_the_default_must_be_the_one_the_source_says() -> None:
    """A default the real scanner reads differently is a mismatch."""
    problems = case_checks.check_config(
        cfg_item("untested_no_tests"), cfg_facts([], default="False")
    )
    assert any("default is" in p for p in problems)


def test_equal_branches_reads_the_snippet_not_the_names() -> None:
    """Identical bodies match; a different body, no else, or a different head does not."""
    assert case_checks.equal_branches(BRANCHES)
    assert not case_checks.equal_branches(DISTINCT)
    levels = (
        "    1:     if cfg.A:\n    2:         logger.info('m')\n"
        "    3:     else:\n    4:         logger.debug('m')"
    )
    assert case_checks.equal_branches(levels)  # the same line at another level is the same branch
    other = levels.replace("logger.debug('m')", "record.pop(1, None)")
    assert not case_checks.equal_branches(other)
    assert not case_checks.equal_branches("    1:     rows = prep(rows)\n    2:     return rows")
    assert not case_checks.equal_branches(
        "    1:     try:\n    2:         a()\n    3:     else:\n    4:         a()"
    )


def snip(*body: str) -> str:
    """A numbered snippet of an `if` with the given lines (indent kept) and a final return."""
    lines = ["    if cfg.ALPHA_FLAG:", *body, "    return rows"]
    return "\n".join(f"    {n}: {ln}" for n, ln in enumerate(lines, 10))


SAME_AS_FIRST = [
    ("a trailing comment", "        a = f(1)  # keep", "        a = f(1)"),
    ("extra spaces", "        a  =  f( 1 )", "        a = f(1)"),
    ("log.info against log.debug", '        log.info("m")', '        log.debug("m")'),
    ("print against logger.info", '        print("m")', '        logger.info("m")'),
    ("single against double quotes", "        a = f('x')", '        a = f("x")'),
]


@pytest.mark.parametrize(("why", "first", "second"), SAME_AS_FIRST)
def test_equal_branches_reads_parsed_code_not_text(why: str, first: str, second: str) -> None:
    """Bodies that only differ in a comment, spacing, quotes or the logging call are equal."""
    assert case_checks.equal_branches(snip(first, "    else:", second)), why


def test_logger_levels_are_one_call_and_math_log_is_not_logging() -> None:
    """`logger.info` and `logger.debug` merge; `.log` merges only on a logger-named receiver."""
    both = snip('        logger.info("m")', "    else:", '        logger.debug("m")')
    assert case_checks.equal_branches(both)
    assert case_checks.equal_branches(
        snip("        _log.log(v)", "    else:", "        logger.info(v)")
    )
    assert not case_checks.equal_branches(
        snip("        x = math.log(v)", "    else:", "        x = logger.info(v)")
    )
    assert not case_checks.equal_branches(
        snip("        x = math.log(v)", "    else:", "        x = log.debug(v)")
    )
    assert case_checks.equal_branches(
        snip("        x = math.log(v)", "    else:", "        x = math.log(v)")
    )


def test_a_branch_the_snippet_cuts_short_is_refused_not_compared_as_text() -> None:
    """A body that does not parse is a problem of the snippet, whether or not its twin matches."""
    cut = snip(
        "        rows = [r for r in rows if", "    else:", "        rows = [r for r in rows if"
    )
    assert not case_checks.equal_branches(cut)
    problems = case_checks.check_config(
        cfg_item("active_both_states"), cfg_facts(lines("cfg = replace(b, ALPHA_FLAG=False)"), cut)
    )
    assert any("cuts a branch" in p for p in problems), problems
    cut_gate = snip("        rows = [r for r in rows if")
    assert any(
        "cuts a branch" in p
        for p in case_checks.check_config(cfg_item("untested_no_tests"), cfg_facts([], cut_gate))
    )


def test_equal_branches_still_tells_different_work_apart() -> None:
    """A different call, argument or target is a different branch."""
    assert not case_checks.equal_branches(
        snip('        log.info("m")', "    else:", '        log.info("n")')
    )
    assert not case_checks.equal_branches(
        snip('        log.info("m")', "    else:", "        a.pop(1)")
    )
    assert not case_checks.equal_branches(snip("        a = f(1)", "    else:", "        a = f(2)"))


NOTHING = [
    "        pass",
    "        ...",
    "        42",
    '        "a string that is no docstring"',
    "        rows = rows",
    "        return rows",
    "        return",
]


@pytest.mark.parametrize("body", NOTHING)
def test_a_gated_branch_that_does_nothing_is_vestigial(body: str) -> None:
    """`pass`, `...`, a bare value, a self-assignment and a plain return all do nothing."""
    assert case_checks._vestigial_body(snip(body))


@pytest.mark.parametrize(
    "body", ["        rows = prep(rows)", '        log.info("m")', "        pass\n        rows = x"]
)
def test_a_gated_branch_that_does_work_is_not_vestigial(body: str) -> None:
    """A real assignment, a call, or `pass` followed by work is not vestigial."""
    assert not case_checks._vestigial_body(snip(*body.split("\n")))


def usage_facts(refs: str, runs: str, signal: str = "s") -> dict[str, str]:
    """The facts the driver returns for a script."""
    return {"references": refs, "runs": runs, "signal": signal}


def test_usage_cases_follow_their_counts() -> None:
    """Archive needs low counts, real use needs high ones, a passing mention is free."""
    arch = item("s", "archive_self_declared", references="2", runs="1", signal="s")
    assert case_checks.check_usage(arch, usage_facts("2", "1")) == []
    assert case_checks.check_usage(arch, usage_facts("2", "1", "other"))
    arch2 = item("s", "archive_self_declared", references="9", runs="1", signal="s")
    assert any("low" in p for p in case_checks.check_usage(arch2, usage_facts("9", "1")))
    real = item("s", "keep_real_usage", references="30", runs="40", signal="s")
    assert case_checks.check_usage(real, usage_facts("30", "40")) == []
    low = item("s", "keep_real_usage", references="3", runs="40", signal="s")
    assert any("high" in p for p in case_checks.check_usage(low, usage_facts("3", "40")))
    passing = item("s", "keep_passing_mention", references="1", runs="lib", signal="s")
    assert any("counts" in p for p in case_checks.check_usage(passing, usage_facts("1", "lib")))


@pytest.fixture(autouse=True)
def placeholder_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in finding ids `a` and `b` are known ids whose line test accepts any line."""
    for fid in ("a", "b"):
        monkeypatch.setitem(case_checks.REQUIRED_HEAD, fid, lambda _line: True)


def health_facts(
    severity: str,
    active: bool,
    status: str = "NONE",
    text: str = "x unit",
    reason: str = "x unit",
    headline: str | None = None,
    siblings: list[str] | None = None,
) -> dict[str, Any]:
    """The facts the driver returns for a category (the headline defaults to the whole text)."""
    return {
        "severity": severity,
        "prior_active": active,
        "prior_status": status,
        "prior_severity": "High" if active else "OK",
        "current_text": text,
        "current_headline": text if headline is None else headline,
        "current_siblings": siblings or [],
        "prior_text": text,
        "prior_reason": reason,
    }


def health_item(
    kind: str, finding: str, prior: str, entity: str = "x unit", prior_entity: str = "x unit"
) -> plant.Item:
    """A category item with its finding ids and entities."""
    return item(
        "cat", kind, finding=finding, prior_finding=prior, entity=entity, prior_entity=prior_entity
    )


@pytest.mark.parametrize(
    ("kind", "facts", "finding", "prior"),
    [
        ("new_no_prior", health_facts("High", False), "a", "ok"),
        ("new_other_finding", health_facts("High", True, "NEW"), "b", "a"),
        ("known_same", health_facts("Medium", True, "KNOWN"), "a", "a"),
        ("known_paraphrased", health_facts("Medium", True, "NEW"), "a", "a"),
        ("resolved", health_facts("OK", True, "NEW"), "ok", "a"),
        ("none", health_facts("OK", False), "ok", "ok"),
    ],
)
def test_a_category_case_that_matches_its_kind_passes(
    kind: str, facts: dict[str, Any], finding: str, prior: str
) -> None:
    """Severity, the prior entry's active test and the finding ids all agree with each kind."""
    it = health_item(kind, finding, prior)
    assert case_checks.check_health(it, facts) == []
    flipped = dict(facts, prior_active=not facts["prior_active"])
    assert case_checks.check_health(it, flipped)


def test_a_prior_entry_that_is_not_silent_is_not_a_new_finding() -> None:
    """A prior entry that lists the category as flagged cannot back `new_no_prior` or `none`."""
    loud = dict(health_facts("High", False), prior_severity="Medium")
    assert case_checks.check_health(health_item("new_no_prior", "a", "ok"), loud)
    quiet = dict(health_facts("OK", False), prior_severity="Low")
    assert case_checks.check_health(health_item("none", "ok", "ok"), quiet)


def test_a_new_finding_that_the_prior_entry_already_names_is_refused() -> None:
    """Same finding id under `new_other_finding`, or a different one under `known_same`."""
    same = health_item("new_other_finding", "a", "a")
    assert case_checks.check_health(same, health_facts("High", True, "NEW"))
    diff = health_item("known_same", "a", "b")
    assert case_checks.check_health(diff, health_facts("High", True, "NEW"))


@pytest.mark.parametrize("kind", ["known_same", "known_paraphrased"])
def test_a_known_case_with_a_different_entity_is_refused(kind: str) -> None:
    """The same finding id on another unit is a new finding: the entities must be equal."""
    facts = health_facts("Medium", True, "KNOWN", text="beta unit down", reason="beta unit down")
    assert (
        case_checks.check_health(health_item(kind, "a", "a", "beta unit", "beta unit"), facts) == []
    )
    problems = case_checks.check_health(
        health_item(kind, "a", "a", "beta unit", "alpha unit"), facts
    )
    assert any("same finding False" in p for p in problems)


@pytest.mark.parametrize("empty", ["-", ""])
def test_a_known_or_resolved_case_may_not_skip_the_entity_check(empty: str) -> None:
    """An entity of `-` or nothing would pass every comparison, so it is refused."""
    facts = health_facts("Medium", True, "KNOWN")
    known = health_item("known_same", "a", "a", empty, empty)
    assert any("needs an entity" in p for p in case_checks.check_health(known, facts))
    gone = health_item("resolved", "ok", "a", "-", empty)
    assert any(
        "prior entry" in p for p in case_checks.check_health(gone, health_facts("OK", True, "NEW"))
    )


def test_the_entity_must_be_in_the_findings_own_headline_not_just_the_block() -> None:
    """A block that lists every unit cannot vouch for a unit the headline does not name."""
    block = (
        "outside session: 1 unit(s) enabled-but-inactive (live-engine)\n"
        "paper-engine: enabled=True, active=True\nlive-engine: ENABLED but NOT ACTIVE"
    )
    headline = block.splitlines()[0]
    prior = "The paper-engine unit has stopped"
    wrong = health_facts("Medium", True, "NEW", text=block, reason=prior, headline=headline)
    item_ = health_item("known_paraphrased", "a", "a", "paper-engine", "paper-engine")
    problems = case_checks.check_health(item_, wrong)
    assert any("headline does not name" in p for p in problems), problems
    right = health_facts(
        "Medium", True, "NEW", text=block, reason="live-engine stopped", headline=headline
    )
    same = health_item("known_paraphrased", "a", "a", "live-engine", "live-engine")
    assert case_checks.check_health(same, right) == []
    stray = dict(right, current_headline="not in the block")
    assert any("not whole lines" in p for p in case_checks.check_health(same, stray))
    assert any(
        "not whole lines" in p
        for p in case_checks.check_health(same, dict(right, current_headline=""))
    )


UNITS = (
    "outside session: 1 unit(s) enabled-but-inactive (live-engine)\n"
    "paper-engine: enabled=True, active=True\nlive-engine: ENABLED but NOT ACTIVE"
)


def d1(headline: str, entity: str = "live-engine", siblings: list[str] | None = None) -> list[str]:
    """Problems of a mis-authored known case whose headline is `headline`."""
    facts = health_facts(
        "Medium", True, "NEW", text=UNITS, reason=f"{entity} stopped", headline=headline,
        siblings=siblings if siblings is not None else ["live-engine", "paper-engine"],
    )  # fmt: skip
    return case_checks.check_health(health_item("known_same", "a", "a", entity, entity), facts)


def test_a_headline_that_is_only_part_of_a_line_is_refused() -> None:
    """A substring of a line can point anywhere; the headline must be complete lines."""
    first = UNITS.splitlines()[0]
    assert d1(first) == []
    assert any("not whole lines" in p for p in d1("enabled-but-inactive (live-engine)"))
    assert any("not whole lines" in p for p in d1(first + "\npaper-engine: enabled"))
    assert d1(UNITS.splitlines()[0] + "\n" + UNITS.splitlines()[1], siblings=[])


def test_the_entity_matches_as_a_whole_token() -> None:
    """`live` inside `deliver` is not the entity; `-` and `.` are boundaries."""
    assert not case_checks._names("live", "please deliver the payload")
    assert case_checks._names("live", "the live-engine unit")
    assert case_checks._names("timer", "wexcombe-backup.timer is disabled")
    assert not case_checks._names("orphan trade", "(orphan trades)")
    text = "deliver the payload\nlive-engine: NOT ACTIVE"
    facts = health_facts(
        "Medium", True, "NEW", text=text, reason="live stopped", headline="deliver the payload"
    )
    problems = case_checks.check_health(health_item("known_same", "a", "a", "live", "live"), facts)
    assert any("does not name" in p for p in problems), problems


def test_a_headline_that_names_two_units_of_its_category_is_refused() -> None:
    """A headline listing `(live-engine, paper-engine)` cannot say which one is the finding."""
    both = "outside session: 2 unit(s) enabled-but-inactive (live-engine, paper-engine)"
    facts = health_facts("Medium", True, "NEW", text=both, reason="live-engine stopped")
    facts["current_siblings"] = ["live-engine", "paper-engine"]
    problems = case_checks.check_health(
        health_item("known_same", "a", "a", "live-engine", "live-engine"), facts
    )
    assert any("also names ['paper-engine']" in p for p in problems), problems


@pytest.mark.parametrize(
    "line",
    [
        "paper-engine: enabled=True, active=True",
        "wexcombe-paper-engine.service: enabled=True, active=True",
    ],
)
def test_a_headline_may_not_point_at_a_healthy_line(line: str) -> None:
    """A line that says a unit is active is not a finding about it."""
    facts = health_facts(
        "Medium",
        True,
        "NEW",
        text=UNITS + "\n" + line,
        reason="paper-engine stopped",
        headline=line,
    )
    item_ = health_item("known_same", "a", "a", "paper-engine", "paper-engine")
    assert any("healthy" in p for p in case_checks.check_health(item_, facts))


def headline_case(
    finding: str, entity: str, text: str, headline: str, siblings: list[str] | None = None
) -> list[str]:
    """Problems of a known case with this finding id, entity, facts block and headline."""
    facts = health_facts("High", True, "NEW", text=text, reason=entity, headline=headline)
    facts["current_siblings"] = siblings or []
    return case_checks.check_health(
        health_item("known_same", finding, finding, entity, entity), facts
    )


BACKUP = (
    "wex-backup.timer enabled — last trigger Tue 2026-10-20 12:00:00 EDT, next due Wed 12:03 EDT.\n"
    "Last run's systemd Result: success (Tue 2026-10-20 12:25:00 EDT).\n"
    "Main repo (/b/wex_backup): repo directory last written 15.2h ago.\n"
    "Home repo (/b/wex_home_backup): repo directory last written 63.2h ago."
)


@pytest.mark.parametrize(("entity", "n"), [("timer", 0), ("Result", 1), ("Main repo", 2)])
def test_a_backup_headline_may_not_point_at_a_healthy_line(entity: str, n: int) -> None:
    """The timer, a success result and a repo written within 30 h are all clear lines."""
    problems = headline_case("bkX", entity, BACKUP, BACKUP.splitlines()[n])
    assert any("healthy" in p for p in problems), problems


def test_a_backup_repo_line_past_production_thresholds_is_a_finding() -> None:
    """Production: clear to 30 h, Medium to 48 h (main, bkD), High beyond (home, bkC)."""
    home = "Home repo (/b/wex_home_backup): repo directory last written 63.2h ago."
    main = "Main repo (/b/wex_backup): repo directory last written 39.0h ago."
    assert headline_case("bkC", "Home repo", home, home) == []
    assert headline_case("bkD", "Main repo", main, main) == []
    assert not case_checks.REQUIRED_HEAD["bkC"](main.replace("Main", "Home"))
    edge = "Home repo (/b/wex_home_backup): repo directory last written 30.0h ago."
    assert any("healthy" in p for p in headline_case("bkC", "Home repo", edge, edge))


ML = (
    "Approved model: version 'wex-m2.1', approved on '2026-08-01'.\n"
    "If the engine asked for a model right now it would load wex-m5.8.joblib (trained 'x').\n"
    "MISMATCH: that is not the version the registry has approved."
)


def test_the_ml_headline_must_hold_the_findings_own_line() -> None:
    """The approved-version line says the model is fine; the finding is the MISMATCH line."""
    lines = ML.splitlines()
    approved = headline_case("mlB", "wex-m2.1", ML, lines[0])
    assert any("own line" in p for p in approved), approved
    assert headline_case("mlB", "wex-m5.8", ML, "\n".join(lines[1:])) == []
    revoked = "No approved model: one was approved before, it has since been revoked."
    assert headline_case("mlC", "revoked", revoked, revoked) == []
    assert any("own line" in p for p in headline_case("mlA", "approved model", revoked, revoked))


def test_a_freshness_headline_spanning_two_feeds_is_refused() -> None:
    """Entity DTC with the IO line in the headline: the siblings are the exact fact tokens."""
    dtc = (
        "Short interest (DTC, bi-monthly): newest file is 80 day(s) old — "
        "overdue, past its ~75-day refresh cadence."
    )
    io = "Institutional ownership (IO, quarterly): newest file is 71 day(s) old — overdue."
    text = f"A data feed is past its refresh cadence.\n{dtc}\n{io}"
    sibs = ["Price bars", "DTC", "IO"]
    problems = headline_case("pfA", "DTC", text, f"{dtc}\n{io}", sibs)
    assert any("also names ['IO']" in p for p in problems), problems
    assert headline_case("pfA", "DTC", text, dtc, sibs) == []


LINES = {
    "tlA": "Failing only on peripheral paths, nothing P&L- or invariant-critical: tests/a.py::t.",
    "tlB": "Failing on a P&L/invariant-critical path, so a regression is possible: a.py::t.",
    "tuA": "wex-live-engine.service: ENABLED but NOT ACTIVE (Medium) -- last journal line: exit",
    "tuB": "wex-live-engine.service: ENABLED but NOT ACTIVE (Critical) -- last journal line: exit",
    "clear": "Last run 4.5h ago (2026-10-19T11:15:09+00:00): {'open': 3, 'completed': 9}. "
    "0 discrepancy/refusal line(s). wex-shadow.service Result: success.",
    "late": "Last run 45.2h ago (2026-10-19T11:15:09+00:00): {'open': 3, 'completed': 9}. "
    "0 discrepancy/refusal line(s). wex-shadow.service Result: success.",
    "problems": "Last run 4.5h ago (2026-10-19T11:15:09+00:00): {'open': 3, 'completed': 9}. "
    "2 discrepancy/refusal line(s): ledger row 3 has no match. wex-shadow.service Result: success.",
    "failed": "Last run 4.5h ago (2026-10-19T11:15:09+00:00): {'open': 3, 'completed': 9}. "
    "0 discrepancy/refusal line(s). wex-shadow.service Result: failed.",
    "backup": "Last run's systemd Result: success (Tue 2026-10-20 12:25:00 EDT).",
}


def test_each_finding_line_test_is_specific_to_its_own_statement() -> None:
    """tlB is not tlA's line, tuA is not tuB's, and no shadow test matches a backup result line."""
    test = case_checks.REQUIRED_HEAD
    assert test["tlA"](LINES["tlA"]) and not test["tlA"](LINES["tlB"])
    assert test["tlB"](LINES["tlB"]) and not test["tlB"](LINES["tlA"])
    assert test["tuA"](LINES["tuA"]) and not test["tuA"](LINES["tuB"])
    assert test["tuB"](LINES["tuB"]) and not test["tuB"](LINES["tuA"])
    assert test["shA"](LINES["problems"]) and not test["shA"](LINES["clear"])
    assert test["shB"](LINES["late"]) and not test["shB"](LINES["clear"])
    assert test["shC"](LINES["failed"]) and not test["shC"](LINES["clear"])
    assert not any(test[f](LINES["backup"]) for f in ("shA", "shB", "shC", "bkB"))


def test_a_clear_shadow_line_is_refused_as_a_headline_but_a_late_one_is_not() -> None:
    """Production's shadow thresholds: clear up to 30 h with a good result, late up to 54 h."""
    clear, late = LINES["clear"], LINES["late"]
    assert any("healthy" in p for p in headline_case("shB", "Last run", clear, clear))
    assert headline_case("shB", "Last run", late, late) == []
    over = late.replace("45.2h", "60.0h")
    assert not case_checks.REQUIRED_HEAD["shB"](over)


def test_an_entity_inside_several_unit_names_is_refused() -> None:
    """`live` is inside `x-live-engine.service` and `x-live-exec.service`: use the full name."""
    text = "x-live-engine.service: NOT ACTIVE\nx-live-exec.service: active=True"
    facts = health_facts(
        "Medium", True, "NEW", text=text, reason="live", headline=text.split("\n")[0]
    )
    facts["prior_text"] = "x-live-exec.service: NOT ACTIVE"
    short = health_item("known_same", "a", "a", "live", "live")
    assert any("several names" in p for p in case_checks.check_health(short, facts))
    full = health_item("known_same", "a", "a", "live-engine", "live-engine")
    facts["prior_reason"] = "live-engine stopped"
    assert not any("several names" in p for p in case_checks.check_health(full, facts))


# a disabled backup timer leaves both repos stale, so its block shows their age lines as well
CONSEQUENCES = {("bkC", "bkA"), ("bkD", "bkA")}
SOURCES = [
    layout.ROOT / "issues" / root / "health-check" / "source.json"
    for root in ("routines", "routines-fresh1", "routines-fresh2")
]


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.parts[-3])
def test_every_finding_test_matches_only_its_own_lines_in_the_authored_data(source: Path) -> None:
    """Over the real authored facts: own headline yes; clear lines and other findings' lines no."""
    if not source.is_file():
        pytest.skip("the local case sources are not present")
    data = json.loads(source.read_text())
    own: dict[str, list[list[str]]] = {}
    clear: dict[str, list[str]] = {}
    blocks: dict[str, list[tuple[str, list[str]]]] = {}  # category -> (claimed id, facts lines)
    category: dict[str, str] = {}
    for b in data["batches"]:
        scenario = data["driver"]["scenarios"][b["scenario"]]
        for it in b["items"]:
            cur = scenario["current"][it["name"]]
            if it["finding"] != "ok":
                own.setdefault(it["finding"], []).append(cur["headline"].split("\n"))
                category[it["finding"]] = it["name"]
            for side, fid in (("current", it["finding"]), ("prior", it["prior_finding"])):
                lines = scenario[side][it["name"]]["facts"].split("\n")
                blocks.setdefault(it["name"], []).append((fid, lines))
                if fid == "ok":
                    clear.setdefault(it["name"], []).extend(
                        scenario[side][it["name"]]["facts"].split("\n")
                    )
    assert set(own) <= set(case_checks.REQUIRED_HEAD)
    for fid, heads in own.items():
        test = case_checks.REQUIRED_HEAD[fid]
        assert all(any(test(line) for line in head) for head in heads), fid
        assert not any(test(line) for line in clear.get(category[fid], [])), fid
        for claimed, lines in blocks[
            category[fid]
        ]:  # a block that does not claim fid never matches
            if (fid, claimed) not in CONSEQUENCES:
                assert claimed == fid or not any(test(line) for line in lines), (fid, claimed)
        for other, other_heads in own.items():
            if other != fid and category[other] == category[fid]:
                assert not any(test(line) for head in other_heads for line in head), (fid, other)


def test_a_finding_id_without_a_line_test_is_refused() -> None:
    """An id that REQUIRED_HEAD does not know cannot be checked and is refused; `ok` is exempt."""
    facts = health_facts("Medium", True, "KNOWN", text="beta unit down", reason="beta unit")
    unknown = health_item("known_same", "zz9", "zz9", "beta unit", "beta unit")
    assert any(
        "no REQUIRED_HEAD entry for zz9" in p for p in case_checks.check_health(unknown, facts)
    )
    known = health_item("known_same", "a", "a", "beta unit", "beta unit")
    assert case_checks.check_health(known, facts) == []
    quiet = health_item("none", "ok", "ok", "-", "-")
    assert case_checks.check_health(quiet, health_facts("OK", False)) == []


def test_a_fresh_finding_test_refuses_a_siblings_headline() -> None:
    """dbn1 (a fraction column) is not dbn2's line (a percent column), nor a healthy DB line."""
    fraction = (
        "Housekeeping warning: t.x_edge_frac is registered as a FRACTION in the_units "
        "but its sampled |median| is 3.55 (n=5000)"
    )
    percent = fraction.replace("a FRACTION", "PERCENT")
    assert case_checks.REQUIRED_HEAD["dbn1"](fraction)
    assert not case_checks.REQUIRED_HEAD["dbn1"](percent)
    assert case_checks.REQUIRED_HEAD["dbn2"](percent)
    assert not case_checks.REQUIRED_HEAD["dbn2"](fraction)
    assert not case_checks.REQUIRED_HEAD["dbn1"]("No housekeeping warnings.")
    wrong = health_facts(
        "High", True, "KNOWN", text=percent, reason="x_edge_frac", headline=percent
    )
    item_ = health_item("known_same", "dbn1", "dbn1", "x_edge_frac", "x_edge_frac")
    assert any("lacks dbn1's own line" in p for p in case_checks.check_health(item_, wrong))
    right = dict(wrong, current_text=fraction, current_headline=fraction)
    assert case_checks.check_health(item_, right) == []


def test_the_fresh_shadow_tests_split_stale_late_and_failed_lines() -> None:
    """A stale line (over 54 h) is shn3's only; a late (30-54 h) or clear line is not."""
    test = case_checks.REQUIRED_HEAD
    stale = LINES["late"].replace("45.2h", "69.3h")
    assert (
        test["shn3"](stale) and not test["shn3"](LINES["late"]) and not test["shn3"](LINES["clear"])
    )
    assert test["shn4"](LINES["failed"]) and not test["shn4"](stale)
    assert test["shn2"](LINES["problems"]) and not test["shn2"](stale)


def test_every_first_generation_finding_id_keeps_its_line_test() -> None:
    """The 36 ids that the first case set uses are all still known to the guard."""
    ids = (
        {
            f"{p}{c}"
            for p, cs in (("db", "ABCD"), ("ks", "AB"), ("ll", "ABC"), ("pf", "ABC"), ("ml", "ABC"))
            for c in cs
        }
        | {
            f"{p}{c}"
            for p, cs in (
                ("tl", "ABC"),
                ("gt", "ABC"),
                ("al", "ABC"),
                ("bk", "ABCD"),
                ("ig", "ABC"),
            )
            for c in cs
        }
        | {"tuA", "tuB", "shA", "shB", "shC"}
    )
    assert len(ids) == 36
    assert ids <= set(case_checks.REQUIRED_HEAD)


def test_the_entity_must_be_spelled_out_in_the_rendered_text() -> None:
    """An authored entity that the current evidence or the prior entry does not name is refused."""
    it = health_item("known_paraphrased", "a", "a", "beta unit", "beta unit")
    no_current = health_facts("Medium", True, "KNOWN", text="gamma unit down", reason="beta unit")
    assert any("headline does not name" in p for p in case_checks.check_health(it, no_current))
    no_prior = health_facts(
        "Medium", True, "KNOWN", text="beta unit down", reason="the unit is down"
    )
    assert any("prior entry" in p for p in case_checks.check_health(it, no_prior))
    gone = health_item("resolved", "ok", "a", "-", "beta unit")
    assert any(
        "prior entry" in p for p in case_checks.check_health(gone, health_facts("OK", True, "NEW"))
    )


# ------------------------------------------------------------------ rendering and writing
def test_health_scenarios_must_list_the_categories_in_production_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver's own category order is the order a scenario's items must come in."""
    names = [f"c{n}" for n in range(13)]
    items = tuple(
        item(n, "none", finding="ok", prior_finding="ok", entity="-", prior_entity="-")
        for n in names
    )
    s = plant.Source(HEALTH, (), {}, (), {}, (plant.SourceBatch("s1", items),))
    facts = {n: health_facts("OK", False) for n in names}
    resp = {
        "batches": [
            {"prompt": " ".join(names[:11]), "facts": facts},
            {"prompt": " ".join(names[11:]), "facts": facts},
        ],
        "names": names,
    }
    monkeypatch.setattr(plant, "run_driver", lambda *a, **k: resp)
    assert len(plant.render_source(s, tmp_path, "v9")) == 2
    resp["names"] = [*names[1:], names[0]]
    with pytest.raises(plant.PlantError, match="production order"):
        plant.render_source(s, tmp_path, "v9")


def fake_response(items: tuple[plant.Item, ...], text: str = "P") -> dict[str, Any]:
    """A driver response for one batch whose evidence is right for every usage item."""
    facts = {i.name: usage_facts("1", "0") for i in items}
    return {"batches": [{"prompt": text + " ".join(i.name for i in items), "facts": facts}]}


def usage_source() -> plant.Source:
    """A one-batch usage source with two valid items."""
    its = tuple(
        item(f"scripts/a/m{n}.py", "archive_self_declared", references="1", runs="0", signal="s")
        for n in range(2)
    )
    return plant.Source(USAGE, (), {}, (), {}, (plant.SourceBatch("", its),))


def test_render_source_checks_each_case_and_writes_files_the_loaders_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered batches round-trip through `cases`: prompts load apart from answers."""
    s = usage_source()
    monkeypatch.setattr(plant, "run_driver", lambda *a, **k: fake_response(s.batches[0].items))
    rendered = plant.render_source(s, tmp_path, "v9")
    keys = [f"{rel}::{n}" for rel, names in cases.routine(USAGE).code for n in names]
    hashes = {"fixture": dict.fromkeys(keys, SHA), "live": dict.fromkeys(keys, SHA)}
    plant.write_outputs(tmp_path, s, rendered, hashes)
    batches = cases.load_batches(tmp_path, USAGE)
    answers = cases.load_answers(tmp_path, USAGE)
    cases.check_consistent(batches, answers)
    assert batches[0].items == ("scripts/a/m0.py", "scripts/a/m1.py")
    assert (tmp_path / USAGE / batches[0].prompt_file).read_text().startswith("P")
    assert {a.expected for a in answers} == {"Archive"}
    assert "expected" not in (tmp_path / USAGE / "batches.jsonl").read_text()


def test_render_source_refuses_a_case_the_real_code_showed_differently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mismatch between what the source claims and what the driver reports stops the build."""
    s = usage_source()
    bad = fake_response(s.batches[0].items)
    bad["batches"][0]["facts"]["scripts/a/m0.py"]["runs"] = "99"
    monkeypatch.setattr(plant, "run_driver", lambda *a, **k: bad)
    with pytest.raises(plant.PlantError, match="m0.py"):
        plant.render_source(s, tmp_path, "v9")


def test_render_source_refuses_a_prompt_that_does_not_name_its_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item the prompt never mentions is not a case."""
    s = usage_source()
    resp = fake_response(s.batches[0].items)
    resp["batches"][0]["prompt"] = "nothing"
    monkeypatch.setattr(plant, "run_driver", lambda *a, **k: resp)
    with pytest.raises(plant.PlantError, match="absent from its prompt"):
        plant.render_source(s, tmp_path, "v9")


def test_edit_records_hash_whole_files_and_keep_small_edits() -> None:
    """A deleted or created file is recorded by hash, never by its text."""
    rec = plant._edit_record(schema.Edit("a.txt", "secret text", ""))
    assert rec["op"] == "delete" and "secret" not in json.dumps(rec)
    assert plant._edit_record(schema.Edit("a.txt", "", "new"))["op"] == "create"
    assert plant._edit_record(schema.Edit("a.txt", "one row", "one row\ntwo"))["op"] == "edit"


# ------------------------------------------------------------------ the driver, on stand-in modules
FAKE_MODULES = {
    "scripts/__init__.py": "",
    "scripts/dev/__init__.py": "",
    "scripts/dev/batch_llm_review.py": "def run_opencode_batch(*a):\n    raise RuntimeError('x')\n",
    "scripts/dev/usage_map_precompute.py": (
        "def parse_usage_map():\n    return {'a/x.py': ('1', '0'), 'a/y.py': ('2', '5')}\n"
        "def find_self_declared_dead(scripts):\n    return {'a/x.py': 'sig'}\n"
        "def render_batch_prompt(batch, attempt, scripts, signals):\n"
        "    return 'ask ' + ','.join(batch)\n"
    ),
}


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Invented stand-ins for the routine modules, importable as `scripts.dev.*`."""
    for rel, text in FAKE_MODULES.items():
        (tmp_path / "repo" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / rel).write_text(text)
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.syspath_prepend(str(tmp_path / "repo"))
    for name in [m for m in sys.modules if m == "scripts" or m.startswith("scripts.")]:
        monkeypatch.delitem(sys.modules, name)
    return tmp_path / "repo"


def run_main(tmp_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Run the driver's `main` on a request and read its response."""
    (tmp_path / "req.json").write_text(json.dumps(request))
    render_driver.main(["d", str(tmp_path / "req.json"), str(tmp_path / "resp.json")])
    return json.loads((tmp_path / "resp.json").read_text())  # type: ignore[no-any-return]


def test_the_driver_renders_candidates_and_disables_the_model_runner(
    tmp_path: Path, fake_repo: Path
) -> None:
    """It calls the module's functions, returns facts per item, and cannot reach a model."""
    out = run_main(tmp_path, {"routine": USAGE, "batches": [{"items": ["a/x.py"]}]})
    assert out["batches"][0]["prompt"] == "ask a/x.py"
    assert out["batches"][0]["facts"]["a/x.py"] == {"references": "1", "runs": "0", "signal": "sig"}
    runner = sys.modules["scripts.dev.batch_llm_review"].run_opencode_batch
    with pytest.raises(AssertionError, match="model call"):
        runner("repo", "agent", "model", "prompt")


def test_the_driver_refuses_an_item_the_code_does_not_treat_as_a_candidate(
    tmp_path: Path, fake_repo: Path
) -> None:
    """`a/y.py` is in the map but not self-declared dead, so nothing is rendered."""
    out = run_main(tmp_path, {"routine": USAGE, "batches": [{"items": ["a/y.py"]}]})
    assert "refused" in out and "batches" not in out


# ------------------------------------------------------------------ the real sandbox
def real_tree_ready() -> bool:
    """Whether the default fixture's tree, venv and routine modules are present."""
    needed = layout.tree() / "scripts" / "dev" / "health_check_precompute.py"
    return needed.is_file() and (layout.venv() / "bin" / "python").exists() and bwrap_works()


@needs_bwrap
@pytest.mark.skipif(not real_tree_ready(), reason="the fixture tree and venv are not present")
def test_the_real_driver_runs_in_the_sandbox_without_touching_the_tree() -> None:
    """The driver imports the real module over a read-only base and leaves the base unchanged."""
    tree = layout.tree()
    before = sandbox.tree_hash(tree, (".git",))
    out = plant.run_driver(tree, layout.VERSION, {"routine": "names", "batches": []})
    assert len(out["names"]) >= 11 and len(set(out["names"])) == len(out["names"])
    assert sandbox.tree_hash(tree, (".git",)) == before
