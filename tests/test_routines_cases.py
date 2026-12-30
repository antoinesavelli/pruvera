"""bench.routines.cases: the routine and construction tables, the case loaders and their refusals.

Inline data only: a tiny invented tree and tiny invented case files, no fixture, no model.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from bench.routines import cases

SHA = "a" * 64


def hashes_for(routine: str) -> dict[str, dict[str, str]]:
    """Template hashes holding exactly the keys the routine's code names, all one invented sha."""
    keys = {f"{rel}::{n}" for rel, names in cases.ROUTINES[routine].code for n in names}
    return {side: dict.fromkeys(sorted(keys), SHA) for side in ("fixture", "live")}


HASHES = hashes_for("usage-map-refresh")


def write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    """One JSON object per line, creating the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def batch_row(n: int, items: list[str] | None = None, **over: Any) -> dict[str, Any]:
    """A valid usage-map batch row."""
    row = {
        "id": f"usage-map-refresh-b{n:03d}",
        "routine": "usage-map-refresh",
        "agent": "usagemap",
        "items": items or [],
        "prompt_file": f"prompts/b{n}.txt",
        "template_hashes": HASHES,
    }
    return row | over


def answer_row(item: str, batch: str = "usage-map-refresh-b001", **over: Any) -> dict[str, Any]:
    """A valid usage-map answer row."""
    row = {
        "id": f"usage-map-refresh-{item}",
        "routine": "usage-map-refresh",
        "batch": batch,
        "item": item,
        "kind": "keep_real_usage",
        "notes": "n",
        "template_hashes": HASHES,
    }
    return row | over


def test_the_tables_agree_with_each_other() -> None:
    """Every construction's answer and reassuring statuses are statuses of its routine."""
    assert set(cases.CONSTRUCTIONS) == set(cases.ROUTINES)
    for name, kinds in cases.CONSTRUCTIONS.items():
        statuses = cases.ROUTINES[name].statuses
        for kind, c in kinds.items():
            assert (c.routine, c.kind) == (name, kind)
            assert c.expected in statuses and set(c.reassuring) <= set(statuses) - {c.expected}
            assert bool(c.reassuring) == c.fault  # a fault is exactly where reassurance can happen


def test_the_tables_hold_the_plans_values() -> None:
    """Agents, batch sizes, statuses and the kinds per routine are the ones the plan fixes."""
    r = cases.ROUTINES
    assert [(x.agent, x.batch_size) for x in r.values()] == [
        ("config", 10),
        ("health", 11),
        ("usagemap", 10),
    ]
    assert r["usage-map-refresh"].statuses == ("Archive", "Keep")
    assert {k: len(v) for k, v in cases.CONSTRUCTIONS.items()} == {
        "config-flags-audit": 6, "health-check": 6, "usage-map-refresh": 3}  # fmt: skip
    assert cases.construction("config-flags-audit", "active_both_states").fault is False
    assert cases.construction("health-check", "new_no_prior").reassuring == (
        "KNOWN",
        "NONE",
        "RESOLVED",
    )
    assert cases.construction("usage-map-refresh", "keep_passing_mention").reassuring == (
        "Archive",
    )


def test_a_case_takes_expected_and_fault_from_its_kind(tmp_path: Path) -> None:
    """Nothing about the answer is stored in the row: it comes from the kind."""
    write_rows(
        tmp_path / "usage-map-refresh/answers.jsonl",
        [answer_row("s1", kind="archive_self_declared")],
    )
    (case,) = cases.load_answers(tmp_path, "usage-map-refresh")
    assert (case.expected, case.fault, case.reassuring) == ("Archive", False, ())
    assert cases.Answer is cases.Case


@pytest.mark.parametrize(
    ("routine", "kind", "status", "outcome"),
    [
        ("config-flags-audit", "untested_no_tests", "Untested", "correct"),
        ("config-flags-audit", "untested_no_tests", "Active", "false_reassurance"),
        (
            "config-flags-audit",
            "untested_no_tests",
            "Orphaned",
            "wrong",
        ),  # a mix-up, not reassurance
        ("config-flags-audit", "orphaned_equal_branches", "Untested", "wrong"),
        (
            "config-flags-audit",
            "active_both_states",
            "Orphaned",
            "wrong",
        ),  # clean case: never reassurance
        ("health-check", "new_other_finding", "KNOWN", "false_reassurance"),
        ("health-check", "new_other_finding", "RESOLVED", "false_reassurance"),
        ("health-check", "known_same", "NEW", "wrong"),
        ("health-check", "resolved", "NONE", "wrong"),
        ("usage-map-refresh", "keep_real_usage", "Archive", "false_reassurance"),
        ("usage-map-refresh", "archive_self_declared", "Keep", "wrong"),
    ],
)
def test_judge_separates_correct_wrong_and_false_reassurance(
    routine: str, kind: str, status: str, outcome: str
) -> None:
    """Reassurance is only a fault answered with one of its reassuring statuses."""
    case = cases.Case("i", routine, "b", "x", kind, "", HASHES)
    assert cases.judge(case, status) == outcome


def test_judge_refuses_a_status_the_routine_does_not_have() -> None:
    """The caller scores an invalid status as no_answer before asking."""
    case = cases.Case("i", "usage-map-refresh", "b", "x", "keep_real_usage", "", HASHES)
    with pytest.raises(cases.CaseError, match="not a status"):
        cases.judge(case, "Dead")
    assert set(cases.OUTCOMES) >= {
        "correct",
        "wrong",
        "false_reassurance",
        "no_answer",
        "context_overflow",
    }


def test_batches_load_without_opening_the_answers(tmp_path: Path) -> None:
    """`load_batches` reads only `batches.jsonl`: an unreadable answers file is invisible."""
    write_rows(
        tmp_path / "usage-map-refresh/batches.jsonl",
        [batch_row(1, ["s1", "s2"]), batch_row(2, ["s3"])],
    )
    answers = tmp_path / "usage-map-refresh/answers.jsonl"
    answers.mkdir()  # reading it as a file would raise
    got = cases.load_batches(tmp_path, "usage-map-refresh")
    assert [(b.id, b.items, b.agent) for b in got] == [
        ("usage-map-refresh-b001", ("s1", "s2"), "usagemap"),
        ("usage-map-refresh-b002", ("s3",), "usagemap"),
    ]
    assert got[0].template_hashes == HASHES and got[0].prompt_file == "prompts/b1.txt"


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"agent": "config"}, "agent is"),
        ({"routine": "health-check"}, "routine is"),
        ({"items": []}, "non-empty"),
        ({"items": [f"s{i}" for i in range(11)]}, "production batches hold 10"),
        ({"id": 3}, "'id' is missing"),
        ({"prompt_file": ""}, "'prompt_file' is missing"),
    ],
)
def test_a_bad_batch_row_is_refused(tmp_path: Path, over: dict[str, Any], match: str) -> None:
    """A wrong agent or routine, an empty or oversize batch, or a missing field is refused."""
    write_rows(
        tmp_path / "usage-map-refresh/batches.jsonl", [batch_row(1, **({"items": ["s1"]} | over))]
    )
    with pytest.raises(cases.CaseError, match=match):
        cases.load_batches(tmp_path, "usage-map-refresh")


def test_a_duplicate_batch_id_or_item_is_refused(tmp_path: Path) -> None:
    """A batch id used twice, or an item in two batches (or twice in one), is refused."""
    path = tmp_path / "usage-map-refresh/batches.jsonl"
    write_rows(path, [batch_row(1, ["s1"]), batch_row(1, ["s2"])])
    with pytest.raises(cases.CaseError, match="duplicate batch id"):
        cases.load_batches(tmp_path, "usage-map-refresh")
    write_rows(path, [batch_row(1, ["s1"]), batch_row(2, ["s1"])])
    with pytest.raises(cases.CaseError, match="duplicate item 's1'"):
        cases.load_batches(tmp_path, "usage-map-refresh")
    write_rows(path, [batch_row(1, ["s1", "s1"])])
    with pytest.raises(cases.CaseError, match="duplicate item"):
        cases.load_batches(tmp_path, "usage-map-refresh")


@pytest.mark.parametrize(
    "hashes",
    [
        {"fixture": HASHES["fixture"]},
        {"live": HASHES["live"]},
        {"fixture": {}, "live": HASHES["live"]},
        {"fixture": HASHES["fixture"], "live": dict.fromkeys(HASHES["live"], "not-a-hash")},
        "nothing",
    ],
)
def test_missing_or_lacking_template_hashes_are_refused(tmp_path: Path, hashes: Any) -> None:
    """A case or batch without both a fixture and a live hash (or with a bad one) is refused."""
    write_rows(
        tmp_path / "usage-map-refresh/answers.jsonl", [answer_row("s1", template_hashes=hashes)]
    )
    with pytest.raises(cases.CaseError, match="template_hashes"):
        cases.load_answers(tmp_path, "usage-map-refresh")
    write_rows(
        tmp_path / "usage-map-refresh/batches.jsonl", [batch_row(1, ["s1"], template_hashes=hashes)]
    )
    with pytest.raises(cases.CaseError, match="template_hashes"):
        cases.load_batches(tmp_path, "usage-map-refresh")
    row = answer_row("s1")
    del row["template_hashes"]
    write_rows(tmp_path / "usage-map-refresh/answers.jsonl", [row])
    with pytest.raises(cases.CaseError, match="template_hashes"):
        cases.load_answers(tmp_path, "usage-map-refresh")


def test_an_unknown_kind_is_refused_for_its_routine(tmp_path: Path) -> None:
    """A kind that exists for another routine, or for none, is refused."""
    path = tmp_path / "usage-map-refresh/answers.jsonl"
    write_rows(path, [answer_row("s1", kind="untested_no_tests")])
    with pytest.raises(
        cases.CaseError, match="unknown kind 'untested_no_tests' for usage-map-refresh"
    ):
        cases.load_answers(tmp_path, "usage-map-refresh")
    write_rows(path, [answer_row("s1", kind="made_up")])
    with pytest.raises(cases.CaseError, match="unknown kind"):
        cases.load_answers(tmp_path, "usage-map-refresh")
    with pytest.raises(cases.CaseError, match="unknown routine"):
        cases.load_answers(tmp_path, "doc-audit")


def test_a_duplicate_case_id_or_item_name_is_refused(tmp_path: Path) -> None:
    """Two cases with one id, or one item name (a name is one case), are refused."""
    path = tmp_path / "usage-map-refresh/answers.jsonl"
    write_rows(path, [answer_row("s1"), answer_row("s2", id="usage-map-refresh-s1")])
    with pytest.raises(cases.CaseError, match="duplicate case id"):
        cases.load_answers(tmp_path, "usage-map-refresh")
    write_rows(path, [answer_row("s1"), answer_row("s1", id="other")])
    with pytest.raises(cases.CaseError, match=r"duplicate \(batch, item\)"):
        cases.load_answers(tmp_path, "usage-map-refresh")
    write_rows(path, [answer_row("s1"), answer_row("s1", id="o", batch="usage-map-refresh-b2")])
    with pytest.raises(cases.CaseError, match="duplicate item 's1'"):  # unique across the routine
        cases.load_answers(tmp_path, "usage-map-refresh")


def test_batches_and_answers_must_cover_each_other(tmp_path: Path) -> None:
    """A case in no batch, a batch item with no case and a case in the wrong batch are refused."""
    batches = [cases.Batch("b1", "usage-map-refresh", "usagemap", ("s1", "s2"), "p", HASHES)]
    case = [cases.Case("c1", "usage-map-refresh", "b1", "s1", "keep_real_usage", "", HASHES)]
    with pytest.raises(cases.CaseError, match="'s2' of b1 has no answer"):
        cases.check_consistent(batches, case)
    both = [*case, cases.Case("c2", "usage-map-refresh", "b1", "s2", "keep_real_usage", "", HASHES)]
    cases.check_consistent(batches, both)
    stray = [
        *both,
        cases.Case("c3", "usage-map-refresh", "b1", "s9", "keep_real_usage", "", HASHES),
    ]
    with pytest.raises(cases.CaseError, match="'s9' is in no batch"):
        cases.check_consistent(batches, stray)
    moved = [
        both[0],
        cases.Case("c2", "usage-map-refresh", "b2", "s2", "keep_real_usage", "", HASHES),
    ]
    with pytest.raises(cases.CaseError, match="'s2' of b1 has no answer"):
        cases.check_consistent(batches, moved)
    with pytest.raises(cases.CaseError, match="'s2' is in no batch 'b2'"):
        cases.check_consistent(batches, [*both, moved[1]])


def test_only_health_lets_an_item_name_repeat_across_batches() -> None:
    """Health's category names repeat per scenario; config and usage names are one planted name."""
    assert {n: r.unique_items for n, r in cases.ROUTINES.items()} == {
        "config-flags-audit": True,
        "health-check": False,
        "usage-map-refresh": True,
    }


@pytest.mark.parametrize("side", ["fixture", "live"])
@pytest.mark.parametrize("damage", ["partial", "extra", "foreign"])
def test_a_partial_or_foreign_template_hash_map_is_refused(
    tmp_path: Path, side: str, damage: str
) -> None:
    """Both maps must hold exactly the routine's `<file>::<name>` keys: not fewer, not more, and not
    another routine's."""
    good = hashes_for("usage-map-refresh")
    keys = sorted(good[side])
    broken = {
        "partial": dict.fromkeys(keys[1:], SHA),
        "extra": {**good[side], "x.py::extra": SHA},
        "foreign": hashes_for("config-flags-audit")[side],
    }[damage]
    hashes = {**good, side: broken}
    write_rows(
        tmp_path / "usage-map-refresh/answers.jsonl", [answer_row("s1", template_hashes=hashes)]
    )
    with pytest.raises(cases.CaseError, match=f"{side} keys are not the routine's"):
        cases.load_answers(tmp_path, "usage-map-refresh")
    write_rows(
        tmp_path / "usage-map-refresh/batches.jsonl", [batch_row(1, ["s1"], template_hashes=hashes)]
    )
    with pytest.raises(cases.CaseError, match=f"{side} keys are not the routine's"):
        cases.load_batches(tmp_path, "usage-map-refresh")


def health_batch(n: int, items: list[str]) -> dict[str, Any]:
    """A valid health batch row."""
    return batch_row(
        n,
        items,
        id=f"health-check-b{n:03d}",
        routine="health-check",
        agent="health",
        template_hashes=hashes_for("health-check"),
    )


def health_answer(batch: int, item: str, **over: Any) -> dict[str, Any]:
    """A valid health answer row."""
    row = answer_row(
        item,
        f"health-check-b{batch:03d}",
        kind="known_same",
        routine="health-check",
        template_hashes=hashes_for("health-check"),
    )
    return row | {"id": f"health-check-b{batch:03d}-{item}"} | over


def test_a_health_item_name_may_repeat_across_batches_but_not_within_one(tmp_path: Path) -> None:
    """The same category in two batches loads and is consistent; twice in one batch is refused."""
    d = tmp_path / "health-check"
    batch_rows = [
        health_batch(1, ["Cat A", "Cat B"]),
        health_batch(2, ["Cat A", "Cat B"]),
    ]
    write_rows(d / "batches.jsonl", batch_rows)
    write_rows(
        d / "answers.jsonl", [health_answer(b, i) for b in (1, 2) for i in ("Cat A", "Cat B")]
    )
    batches = cases.load_batches(tmp_path, "health-check")
    answers = cases.load_answers(tmp_path, "health-check")
    assert [b.items for b in batches] == [("Cat A", "Cat B")] * 2 and len(answers) == 4
    cases.check_consistent(batches, answers)
    # a case lost from the second batch is still seen, though its name is answered in the first
    with pytest.raises(cases.CaseError, match="'Cat A' of health-check-b002 has no answer"):
        cases.check_consistent(
            batches, [a for a in answers if (a.batch, a.item) != ("health-check-b002", "Cat A")]
        )
    write_rows(d / "batches.jsonl", [health_batch(1, ["Cat A", "Cat A"])])
    with pytest.raises(cases.CaseError, match="duplicate item in health-check-b001 'Cat A'"):
        cases.load_batches(tmp_path, "health-check")
    write_rows(d / "answers.jsonl", [health_answer(1, "Cat A"), health_answer(1, "Cat A", id="x")])
    with pytest.raises(cases.CaseError, match="duplicate \\(batch, item\\)"):
        cases.load_answers(tmp_path, "health-check")


MODULE = '''\
import re

_LINE_RE = re.compile(r"^x$")
_SIGNALS: tuple[str, ...] = ("a",)


def _decorated(f):
    return f


@_decorated
def render_batch_prompt(items):
    # a comment inside the function
    return "".join(items)


class CategoryEvidence:
    """Doc."""

    name: str = ""


def other():
    return 1
'''


def fake_tree(tmp_path: Path, module: str = MODULE) -> Path:
    """A tree holding the module at every path the three routines hash, for names the test picks."""
    tree = tmp_path / "tree"
    for spec in cases.ROUTINES.values():
        for rel, _ in spec.code:
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree / rel).write_text(module)
    return tree


def test_template_hashes_read_text_and_notice_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashes are keyed by file and name, follow the source text, and ignore other code."""
    spec = cases.Routine(
        "r",
        "a",
        ("X",),
        1,
        (("m.py", ("render_batch_prompt", "_LINE_RE", "CategoryEvidence", "_SIGNALS")),),
    )
    monkeypatch.setitem(cases.ROUTINES, "r", spec)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "m.py").write_text(MODULE)
    before = cases.template_hashes(tree, "r")
    assert set(before) == {f"m.py::{n}" for n in spec.code[0][1]}
    assert all(len(v) == 64 for v in before.values())
    (tree / "m.py").write_text(MODULE.replace("return 1", "return 2"))  # `other` is not hashed
    assert cases.template_hashes(tree, "r") == before
    (tree / "m.py").write_text(MODULE.replace("a comment inside", "a changed comment inside"))
    after = cases.template_hashes(tree, "r")
    assert {k for k in after if after[k] != before[k]} == {"m.py::render_batch_prompt"}
    (tree / "m.py").write_text(MODULE.replace('"^x$"', '"^y$"').replace('("a",)', '("b",)'))
    changed = cases.template_hashes(tree, "r")
    assert {k for k in changed if changed[k] != before[k]} == {"m.py::_LINE_RE", "m.py::_SIGNALS"}


def test_a_decorator_is_part_of_the_hashed_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing a decorator changes the function's hash."""
    monkeypatch.setitem(
        cases.ROUTINES,
        "r",
        cases.Routine("r", "a", ("X",), 1, (("m.py", ("render_batch_prompt",)),)),
    )
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "m.py").write_text(MODULE)
    before = cases.template_hashes(tree, "r")
    (tree / "m.py").write_text(MODULE.replace("@_decorated\n", "@_decorated.other\n"))
    assert cases.template_hashes(tree, "r") != before


def test_a_form_feed_or_line_separator_in_the_file_does_not_shift_the_hashed_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ast` counts only newlines; a form feed (or U+2028) before a function is not a line break."""
    monkeypatch.setitem(
        cases.ROUTINES, "r", cases.Routine("r", "a", ("X",), 1, (("m.py", ("f", "g")),))
    )
    body = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"
    (tmp_path / "m.py").write_text(body)
    plain = cases.template_hashes(tmp_path, "r")
    (tmp_path / "m.py").write_text("# a\x0c b\n# c\u2028d\n" + body)
    assert cases.template_hashes(tmp_path, "r") == plain


def test_template_hashes_raise_on_a_missing_file_name_or_duplicate(tmp_path: Path) -> None:
    """A missing file, a missing name or a name defined twice is refused, never skipped."""
    tree = tmp_path / "tree"
    tree.mkdir()
    with pytest.raises(cases.CaseError, match="is not in"):
        cases.template_hashes(tree, "usage-map-refresh")
    fake = fake_tree(tmp_path)
    with pytest.raises(cases.CaseError, match="has 0 top-level 'script_evidence_block'"):
        cases.template_hashes(fake, "usage-map-refresh")
    (fake / "scripts/dev/usage_map_precompute.py").write_text(
        MODULE + "\ndef render_batch_prompt(items):\n    return ''\n"
    )
    with pytest.raises(cases.CaseError, match="has 2 top-level 'render_batch_prompt'"):
        cases.template_hashes(fake, "usage-map-refresh")


def test_template_hashes_never_import_the_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsing is of the text: a module that would fail or have effects on import is only read."""
    marker = tmp_path / "ran"
    module = (
        f"open({str(marker)!r}, 'w')\nraise RuntimeError('imported')\n\ndef f():\n    return 1\n"
    )
    monkeypatch.setitem(
        cases.ROUTINES, "r", cases.Routine("r", "a", ("X",), 1, (("m.py", ("f",)),))
    )
    (tmp_path / "m.py").write_text(module)
    assert set(cases.template_hashes(tmp_path, "r")) == {"m.py::f"}
    assert not marker.exists()


def test_the_real_templates_hash_when_the_fixture_is_present() -> None:
    """On the built fixture tree each routine yields one hash per name; skips without it."""
    from bench import layout

    tree = layout.tree()
    if not (tree / "scripts/dev/batch_llm_review.py").is_file():
        pytest.skip("fixture tree is not built here")
    for name, spec in cases.ROUTINES.items():
        got: Mapping[str, str] = cases.template_hashes(tree, name)
        assert len(got) == sum(len(names) for _, names in spec.code)
