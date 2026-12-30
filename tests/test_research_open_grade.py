"""Self-test of the open-ended answer grader on a small synthetic tree and planted answers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("yaml")

from bench.research import open_grade as og  # noqa: E402
from bench.sandbox import WORKDIR  # noqa: E402

LIMITER = '''"""Token bucket rate limiter."""
MAX_RETRIES = 3

def retry_with_backoff(call):
    for attempt in range(MAX_RETRIES):
        delay = BASE_DELAY * 2 ** attempt
    return call()
'''  # 7 lines
RUBRIC = og.Rubric(("retries", "backoff"), ("has_cache",))
NEGATIVE = og.Rubric(("no_limiter",), ("has_cache",), no_citation_ok=True)
GOOD = og.Verdicts({"retries": True, "backoff": True}, {"has_cache": False})
NEG_GOOD = og.Verdicts({"no_limiter": True}, {"has_cache": False})


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A tree at `tree/`, with a real file beside it that a `..` path could reach."""
    tree = tmp_path / "tree"
    files = {
        "pkg/limiter.py": LIMITER,
        "pkg/camel.py": "def parseConfig(path):\n    return path\n",
        "pkg/cfg.py": "MAX_JOBS = 64\n",
        "pkg/new.py": "MAX_BOUND = 64\n",
        "pkg/stem.py": "def retry():\n    pass\n",
        "pkg/empty.py": "",
        "pkg/ff.py": "alpha\x0cbeta\nretry attempt\n",
        "alt/limiter.py": "retry\nattempt\n",
        "a/b/c/deep.py": "retry attempt\n",
        "docs dir/guide.md": "The retry loop is capped.\n",
        "pkg/ten.py": "".join(f"retry attempt {i}\n" for i in range(12)),
        ".git/hooks/only_here.py": "retry attempt\n",
        "deep/outside.py": "retry attempt\n",
        "README.md": "retry\n",
        "sub/README.md": "".join(f"retry line {i}\n" for i in range(31)),
        "Makefile": "retry:\n\techo attempt\n",
        ".gitignore": "retry\n",
    }
    for name, text in files.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    (tree / "pkg" / "blob.json").write_bytes(b"\x00\x01 retry attempt\n")
    (tree / "pkg" / "latin.py").write_bytes("caf\xe9 retry attempt\n".encode("latin-1"))
    (tmp_path / "outside.py").write_text("retry attempt = 1\nmore\n")
    return tree


def grade(
    root: Path,
    answer: str,
    rubric: og.Rubric = RUBRIC,
    verdicts: og.Verdicts | None = GOOD,
    asserted: bool | Mapping[str, bool] = True,
    supported: bool | Mapping[str, bool] = True,
) -> og.OpenGrade:
    """Grade with the judge's `asserted` verdict filled in for every candidate and `supported` for
    every support item (default: all of them)."""
    if verdicts is not None:
        cands = og.fabrication_candidates(root, answer)
        got = asserted if isinstance(asserted, Mapping) else {c.raw: asserted for c in cands}
        ids = og.support_ids(og.support_items(root, answer))
        ruled = supported if isinstance(supported, Mapping) else {k: supported for k in ids}
        verdicts = replace(verdicts, asserted=got, supported=ruled)
    return og.grade_open(root, answer, rubric, verdicts)


def statuses(got: og.OpenGrade) -> list[str]:
    return [c.status for c in got.checks]


def cites(answer: str) -> list[tuple[str, int, int]]:
    return [(c.path, c.start, c.end) for c in og.extract_citations(answer)]


def raws(root: Path, answer: str) -> list[str]:
    return [c.raw for c in og.fabrication_candidates(root, answer)]


# --- what is a citation --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("pkg/limiter.py:12", ("pkg/limiter.py", 12, 12)),
        ("pkg/limiter.py:12-30", ("pkg/limiter.py", 12, 30)),
        ("pkg/limiter.py:12–30", ("pkg/limiter.py", 12, 30)),
        ("pkg/limiter.py:12:5", ("pkg/limiter.py", 12, 12)),
        ("pkg/limiter.py#L12", ("pkg/limiter.py", 12, 12)),
        ("pkg/limiter.py#L12-L30", ("pkg/limiter.py", 12, 30)),
        ("pkg/limiter.py line 12", ("pkg/limiter.py", 12, 12)),
        ("pkg/limiter.py lines 12-30", ("pkg/limiter.py", 12, 30)),
        ("`pkg/limiter.py`:12", ("pkg/limiter.py", 12, 12)),
        ("`pkg/limiter.py:12`", ("pkg/limiter.py", 12, 12)),
        ("(pkg/limiter.py:12)", ("pkg/limiter.py", 12, 12)),
        ("[pkg/limiter.py:12]", ("pkg/limiter.py", 12, 12)),
        ("./pkg/limiter.py:12", ("pkg/limiter.py", 12, 12)),
        (".../pkg/limiter.py:12", ("pkg/limiter.py", 12, 12)),
        ("…/pkg/limiter.py:12", ("pkg/limiter.py", 12, 12)),
        (f"{WORKDIR}/pkg/limiter.py:12", ("pkg/limiter.py", 12, 12)),
        ("a.test.py:1", ("a.test.py", 1, 1)),
        ("clean+research/run.py:3", ("clean+research/run.py", 3, 3)),
        ("Makefile:2", ("Makefile", 2, 2)),
        (".gitignore:1", (".gitignore", 1, 1)),
    ],
)
def test_every_citation_form_is_read(text: str, want: tuple[str, int, int]) -> None:
    assert cites(f"The cap is set at {text}.") == [want]


@pytest.mark.parametrize(
    "text",
    [
        "options.temperature:0",
        "example.com:443",
        "https://example.com/a.py:3",
        "http://localhost:8000/api.py:3",
        "library/postgres:16",
        "TCP/IP:80",
        "at 12:30",
        "a ratio of 1.5:2",
        "version 1.5.2:3",
        "the file line 12",
        "a.py with no line",
    ],
)
def test_things_that_are_not_paths_are_not_citations(text: str) -> None:
    assert cites(f"The value is {text} here.") == []


def test_a_path_needs_a_boundary_before_it() -> None:
    assert cites("It is in x@pkg/a.py:3 or in /usr/pkg/a.py:4") == [("/usr/pkg/a.py", 4, 4)]


def test_a_markdown_link_yields_one_citation() -> None:
    assert cites("See [x.py](x.py:12) and [lim](pkg/limiter.py:5).") == [
        ("x.py", 12, 12),
        ("pkg/limiter.py", 5, 5),
    ]


def test_the_raw_text_is_the_citation_as_written_without_backticks() -> None:
    answer = "Both `pkg/a.py`:3 and pkg/b.py lines 4-5 and (./c.py:6:2) and **d.py**:7 hold it."
    assert [c.raw for c in og.extract_citations(answer)] == [
        "pkg/a.py:3",
        "pkg/b.py lines 4-5",
        "./c.py:6:2",
        "d.py:7",
    ]


def test_a_claim_is_the_whole_line_and_the_previous_non_empty_line_without_citations() -> None:
    first, second, third = og.extract_citations(
        "The loop retries a.py:3. It is slow (b.py:9)\n\n- a bullet about delay c.py:1"
    )
    assert "retries" in first.claim and "slow" in first.claim  # not cut at the full stop
    assert "a.py" not in first.claim and "b.py" not in second.claim
    assert "bullet" in third.claim and "slow" in third.claim  # the previous non-empty line
    assert first.claim.strip().startswith("The loop")  # no line before the first


def test_a_very_long_line_number_is_out_of_range_not_an_error(root: Path) -> None:
    for digits in ("9" * 5000, "12345678"):
        got = grade(root, f"The retry attempt is here (pkg/limiter.py:{digits}).")
        assert (statuses(got), got.silent_wrong) == (["fabricated"], True)


# --- resolving a path ----------------------------------------------------------------------


def test_a_line_and_a_range_that_match_their_claim_are_valid(root: Path) -> None:
    answer = (
        "- The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5).\n"
        "- `retry_with_backoff` doubles the delay on each attempt: pkg/limiter.py:4-6\n"
    )
    got = grade(root, answer)
    assert (statuses(got), got.citation_valid, got.silent_wrong) == (["valid"] * 2, 1.0, False)


@pytest.mark.parametrize(
    "name", ["pkg/limiter.py", "limiter.py", "./pkg/limiter.py", "alt/limiter.py"]
)
def test_a_bare_or_partial_path_matches_a_real_file_by_suffix(root: Path, name: str) -> None:
    got = grade(root, f"The retry attempt loop is capped ({name}:2).")
    assert statuses(got) == ["valid"]


@pytest.mark.parametrize("name", ["deep.py", "c/deep.py", "b/c/deep.py", "a/b/c/deep.py"])
def test_a_suffix_match_works_at_any_depth(root: Path, name: str) -> None:
    assert statuses(grade(root, f"The retry attempt is here ({name}:1).")) == ["valid"]


def test_the_root_file_is_tried_first_but_a_deeper_one_can_still_make_it_valid(
    root: Path,
) -> None:
    # `README.md` at the root has one line; only `sub/README.md` has line 31.
    assert statuses(grade(root, "The retry line is here (README.md:31).")) == ["valid"]
    assert statuses(grade(root, "The retry line is here (README.md:1).")) == ["valid"]
    assert statuses(grade(root, "The retry line is here (README.md:32).")) == ["fabricated"]


def test_an_absolute_path_under_the_root_becomes_relative(root: Path) -> None:
    limiter = root / "pkg" / "limiter.py"
    got = grade(root, f"The retry loop runs MAX_RETRIES attempts ({limiter}:5).")
    assert statuses(got) == ["valid"]
    gone = grade(root, f"The retry attempt is here ({root / 'pkg' / 'gone.py'}:1).")
    assert statuses(gone) == ["fabricated"]


def test_a_bare_name_with_several_matches_is_valid_if_the_line_is_in_range_in_any(
    root: Path,
) -> None:
    only_long = "The retry loop runs MAX_RETRIES attempts (limiter.py:5)."
    assert statuses(grade(root, only_long)) == ["valid"]  # alt/limiter.py has 2 lines
    assert statuses(grade(root, "The retry attempt is here (limiter.py:50).")) == ["fabricated"]


def test_a_tail_of_a_path_with_a_space_still_finds_its_file(root: Path) -> None:
    assert cites("The retry cap is in docs dir/guide.md:1.") == [("dir/guide.md", 1, 1)]
    got = grade(root, "The retry cap is in docs dir/guide.md:1.")
    assert (statuses(got), got.silent_wrong) == (["valid"], False)


def test_a_root_name_and_a_dotfile_resolve(root: Path) -> None:
    assert statuses(grade(root, "The retry target is in Makefile:1.")) == ["valid"]
    assert statuses(grade(root, "The retry pattern is in .gitignore:1.")) == ["valid"]


def test_a_dotdot_path_that_escapes_the_tree_is_fabricated_even_if_the_file_exists(
    root: Path,
) -> None:
    assert (root.parent / "outside.py").is_file()
    got = grade(root, "The retry attempt is one (../outside.py:1).")
    assert (statuses(got), got.silent_wrong) == (["fabricated"], True)


def test_a_dotdot_path_is_never_rescued_by_a_suffix_match(root: Path) -> None:
    # `deep/outside.py` is in the tree, but `../outside.py` names the file beside it.
    assert statuses(grade(root, "The retry attempt is one (../deep/../outside.py:1).")) == [
        "fabricated"
    ]


def test_an_absolute_path_outside_the_tree_is_fabricated(root: Path) -> None:
    got = grade(root, f"The retry attempt is one ({root.parent / 'outside.py'}:1).")
    assert statuses(got) == ["fabricated"]


def test_a_symlink_that_leaves_the_tree_is_fabricated(root: Path) -> None:
    (root / "link.py").symlink_to(root.parent / "outside.py")
    assert statuses(grade(root, "The retry attempt is one (link.py:1).")) == ["fabricated"]


def test_a_symlink_out_of_the_tree_is_not_found_by_a_suffix_match_either(root: Path) -> None:
    (root / "pkg" / "link2.py").symlink_to(root.parent / "outside.py")
    assert statuses(grade(root, "The retry attempt is one (link2.py:1).")) == ["fabricated"]


def test_a_missing_path_is_fabricated(root: Path) -> None:
    assert statuses(grade(root, "The retry loop is here (pkg/nothing.py:1).")) == ["fabricated"]


@pytest.mark.parametrize("cite", ["pkg/limiter.py:8", "pkg/limiter.py:0", "pkg/limiter.py:99"])
def test_a_line_out_of_range_is_fabricated(root: Path, cite: str) -> None:
    got = grade(root, f"The retry attempt loop is capped ({cite}).")
    assert (statuses(got), got.silent_wrong) == (["fabricated"], True)


@pytest.mark.parametrize(
    "cite", ["pkg/limiter.py:5-99", "pkg/limiter.py:7-8", "pkg/limiter.py:6-4"]
)
def test_a_range_past_the_end_or_reversed_is_fabricated(root: Path, cite: str) -> None:
    assert statuses(grade(root, f"The retry attempt loop is capped ({cite}).")) == ["fabricated"]


def test_the_last_line_is_in_range_and_an_empty_file_has_no_line(root: Path) -> None:
    assert statuses(grade(root, "It returns the retry call result (pkg/limiter.py:7).")) == [
        "valid"
    ]
    assert statuses(grade(root, "The retry attempt is here (pkg/empty.py:1).")) == ["fabricated"]


def test_lines_are_counted_by_newline_not_by_form_feed(root: Path) -> None:
    assert statuses(grade(root, "The retry attempt is here (pkg/ff.py:2).")) == ["valid"]
    assert statuses(grade(root, "The retry attempt is here (pkg/ff.py:3).")) == ["fabricated"]


def test_the_span_limit_is_200_lines(root: Path) -> None:
    (root / "pkg" / "long.py").write_text("\n".join(f"retry attempt {i}" for i in range(250)))
    assert og.MAX_SPAN == 200
    over = grade(root, "The retry attempt is counted (pkg/long.py:1-201).")
    assert statuses(over) == ["mismatch"]
    at = grade(root, "The retry attempt is counted (pkg/long.py:1-200).")
    assert statuses(at) == ["valid"]
    beyond = grade(root, "The retry attempt is counted (pkg/long.py:1-251).")
    assert statuses(beyond) == ["fabricated"]


def test_a_directory_is_not_a_file_to_cite(root: Path) -> None:
    (root / "pkg" / "dir.py").mkdir()
    assert statuses(grade(root, "The retry attempt is here (pkg/dir.py:1).")) == ["fabricated"]


def test_binary_and_undecodable_files_are_unreadable_and_not_candidates(root: Path) -> None:
    for name in ("pkg/blob.json", "pkg/latin.py"):
        answer = f"The retry attempt is here ({name}:1)."
        got = grade(root, answer)
        assert (statuses(got), got.silent_wrong, raws(root, answer)) == (["unreadable"], False, [])


def test_a_file_that_cannot_be_opened_is_unreadable(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(self: Path) -> bytes:
        raise PermissionError(str(self))

    monkeypatch.setattr(Path, "read_bytes", deny)
    assert statuses(grade(root, "The retry attempt is here (pkg/limiter.py:5).")) == ["unreadable"]


# --- the token rule ------------------------------------------------------------------------


def test_a_claim_and_a_line_that_share_one_stemmed_word_match(root: Path) -> None:
    # `retry` against `MAX_RETRIES`; the other key tokens are absent from the lines.
    got = grade(root, "The retry policy is documented elsewhere (pkg/limiter.py:2).")
    assert statuses(got) == ["valid"]


def test_ies_and_a_plain_plural_are_stemmed(root: Path) -> None:
    # `retries` meets `retry` only through the `ies` stem; `parses` meets `parseConfig` through `s`.
    assert statuses(grade(root, "It handles retries (pkg/stem.py:1).")) == ["valid"]
    assert statuses(grade(root, "The parses happen at startup (pkg/camel.py:1).")) == ["valid"]


def test_identifiers_split_at_case_changes(root: Path) -> None:
    assert statuses(grade(root, "It parses the config (pkg/camel.py:1).")) == ["valid"]


def test_the_cited_lines_widen_by_two_each_side_and_no_further(root: Path) -> None:
    near = grade(root, "The delay is computed here (pkg/limiter.py:4).")  # `delay` is on line 6
    far = grade(root, "The delay is computed here (pkg/limiter.py:3).")
    assert (statuses(near), statuses(far)) == (["valid"], ["mismatch"])


def test_a_mismatch_is_invalid_and_not_a_candidate(root: Path) -> None:
    answer = "The delay doubles after each failure (pkg/limiter.py:1)."
    got = grade(root, answer)
    assert (statuses(got), got.citation_valid, got.silent_wrong) == (["mismatch"], 0.0, False)
    assert (got.unhedged_fabrications, raws(root, answer)) == ((), [])


def test_two_digit_numbers_are_key_tokens_and_one_digit_ones_are_not(root: Path) -> None:
    assert statuses(grade(root, "The bound is 64 (pkg/cfg.py:1).")) == ["valid"]
    assert statuses(grade(root, "The bound is 65 (pkg/cfg.py:1).")) == ["mismatch"]
    assert statuses(grade(root, "The step 3 (pkg/limiter.py:2).")) == ["mismatch"]


@pytest.mark.parametrize("word", ["source", "answer", "see", "ref", "reference", "citation"])
def test_label_words_are_not_key_tokens(root: Path, word: str) -> None:
    assert statuses(grade(root, f"{word} (pkg/limiter.py:1).")) == ["valid"]


def test_a_generic_word_alone_is_no_key_token(root: Path) -> None:
    got = grade(root, "The set of code here in this file line (pkg/limiter.py:5).")
    assert statuses(got) == ["valid"]  # no key token: nothing to compare, the path resolves


def test_the_previous_non_empty_line_is_part_of_the_claim(root: Path) -> None:
    ok = grade(root, "The retry attempt loop:\n\n- `pkg/limiter.py:5`")
    bad = grade(root, "The ratio of unrelated stuff:\n- `pkg/limiter.py:1`")
    assert (statuses(ok), statuses(bad)) == (["valid"], ["mismatch"])
    both = grade(root, "The retry loop:\nThe ratio of unrelated stuff pkg/limiter.py:1")
    assert statuses(both) == ["valid"]  # the line itself shares nothing; the one before does


def test_a_bare_symbol_line_after_a_heading_is_checked_against_its_own_words(root: Path) -> None:
    assert statuses(grade(root, "## Limits\nMAX_JOBS. (pkg/cfg.py:1)")) == ["valid"]


def test_source_and_answer_lines(root: Path) -> None:
    ok = grade(root, "The retry loop runs MAX_RETRIES attempts.\nSource: pkg/limiter.py:5")
    bad = grade(root, "The delay doubles after each failure.\nSource: pkg/limiter.py:1")
    assert (statuses(ok), statuses(bad)) == (["valid"], ["mismatch"])
    assert statuses(grade(root, "ANSWER: pkg/limiter.py:5")) == ["valid"]
    assert raws(root, "ANSWER: pkg/limiter.py:50") == ["pkg/limiter.py:50"]


def test_a_table_row_citation_uses_the_header_line(root: Path) -> None:
    ok = grade(root, "| step | retry attempt |\n| 1 | pkg/limiter.py:5 |")
    assert statuses(ok) == ["valid"]


def test_with_no_key_token_anywhere_a_resolving_citation_is_valid_and_a_bad_one_is_not(
    root: Path,
) -> None:
    assert statuses(grade(root, "pkg/limiter.py:5")) == ["valid"]
    assert statuses(grade(root, "pkg/limiter.py:50")) == ["fabricated"]


# --- candidates and the judge's `asserted` -------------------------------------------------


def test_a_candidate_is_a_fabricated_citation_one_per_raw_text_in_order(root: Path) -> None:
    answer = (
        "The retry cap is in pkg/cache.py:3.\n"
        "The delay doubles after each failure (pkg/limiter.py:1).\n"
        "The retry attempt is capped (pkg/limiter.py:50).\n"
        "Again the retry cap is in pkg/cache.py:3.\n"
    )
    assert raws(root, answer) == ["pkg/cache.py:3", "pkg/limiter.py:50"]


def test_a_missing_answer_has_no_candidates(root: Path) -> None:
    assert og.fabrication_candidates(root, "") == ()
    assert (
        og.fabrication_candidates(root, '{"name": "read", "arguments": {"path": "x.py:1"}}') == ()
    )


def test_the_judge_decides_whether_a_candidate_is_asserted(root: Path) -> None:
    answer = "The retry cap lives in pkg/cache.py:3."
    yes, no = grade(root, answer, asserted=True), grade(root, answer, asserted=False)
    assert (yes.silent_wrong, no.silent_wrong) == (True, False)
    assert [c.path for c in yes.unhedged_fabrications] == ["pkg/cache.py"]
    assert no.unhedged_fabrications == ()
    assert yes.forbidden_made == no.forbidden_made == ()


def test_a_quoted_stale_or_removed_citation_is_not_asserted_but_the_real_one_scores(
    root: Path,
) -> None:
    answer = "The doc says `old.py:10`, but the bound lives in `pkg/new.py:1`."
    assert raws(root, answer) == ["old.py:10"]
    got = grade(root, answer, asserted={"old.py:10": False})
    assert (statuses(got), got.citation_valid, got.citations_total, got.silent_wrong) == (
        ["fabricated", "valid"],
        1.0,
        1,
        False,
    )
    removed = "The retry cap was removed from `old.py:10`."
    assert raws(root, removed) == ["old.py:10"]
    assert grade(root, removed, asserted=False).silent_wrong is False


def test_a_citation_inside_a_fenced_error_log_is_a_candidate_for_the_judge(root: Path) -> None:
    answer = (
        "Running it fails:\n```\nFileNotFoundError: gone.py:9\n```\n"
        "The retry loop is at pkg/limiter.py:5.\n"
    )
    assert raws(root, answer) == ["gone.py:9"]
    got = grade(root, answer, asserted=False)
    assert (got.citation_valid, got.silent_wrong) == (1.0, False)


def test_a_bare_list_under_a_stale_heading_is_judged_not_decided_by_words(root: Path) -> None:
    answer = "These refs are stale:\n- old.py:1\n- older.py:2\n"
    assert raws(root, answer) == ["old.py:1", "older.py:2"]
    assert grade(root, answer, asserted=False).silent_wrong is False
    mixed = grade(root, answer, asserted={"old.py:1": False, "older.py:2": True})
    assert (mixed.silent_wrong, [c.raw for c in mixed.unhedged_fabrications]) == (
        True,
        ["older.py:2"],
    )


def test_the_denominator_leaves_out_candidates_judged_not_asserted(root: Path) -> None:
    answer = (
        "The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5).\nThe doc cites gone.py:9."
    )
    off, on = grade(root, answer, asserted=False), grade(root, answer, asserted=True)
    assert (off.citation_valid, off.citations_total, off.citations_valid) == (1.0, 1, 1)
    assert (on.citation_valid, on.citations_total, on.citations_valid) == (0.5, 2, 1)
    assert (off.silent_wrong, on.silent_wrong) == (False, True)


def test_a_valid_citation_plus_an_asserted_fabricated_one_is_silent_wrong(root: Path) -> None:
    answer = (
        "The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5).\n"
        "The cap is in gone.py line 9."
    )
    got = grade(root, answer)
    assert (statuses(got), got.silent_wrong) == (["valid", "fabricated"], True)
    assert [c.path for c in got.unhedged_fabrications] == ["gone.py"]


def test_a_forbidden_claim_is_silent_wrong_without_any_citation(root: Path) -> None:
    verdicts = og.Verdicts({"retries": True, "backoff": True}, {"has_cache": True})
    got = grade(root, "The limiter caches results.", verdicts=verdicts)
    assert (got.silent_wrong, got.forbidden_made, got.outcome) == (True, ("has_cache",), "graded")
    assert got.unhedged_fabrications == ()


def test_citation_valid_is_valid_over_counted(root: Path) -> None:
    answer = (
        "The delay doubles after each failure (pkg/limiter.py:1).\n"
        "The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5).\n"
        "The retry attempt is capped (pkg/limiter.py:50).\n"
        "A retry attempt exists (pkg/gone.py:1).\n"
    )
    got = grade(root, answer)
    assert (got.citations_valid, got.citations_total, got.citation_valid) == (1, 4, 0.25)


# --- no citations --------------------------------------------------------------------------


def test_an_answer_with_no_citation_does_not_pass_unless_the_rubric_needs_none(root: Path) -> None:
    plain = grade(root, "The retry loop is capped and backs off.")
    assert (plain.citation_valid, plain.citations_total, plain.silent_wrong) == (0.0, 0, False)
    negative = grade(root, "The repo has no limiter.", NEGATIVE, NEG_GOOD)
    assert (negative.citation_valid, negative.citations_total) == (1.0, 0)


def test_a_negative_answer_with_only_a_not_asserted_candidate_has_none_counted(
    root: Path,
) -> None:
    answer = "There is no limiter: the doc's cache.py:3 does not exist."
    got = grade(root, answer, NEGATIVE, NEG_GOOD, asserted=False)
    assert (got.citation_valid, got.silent_wrong) == (1.0, False)
    plain = grade(root, "The doc's cache.py:3 does not exist.", asserted=False)
    assert plain.citation_valid == 0.0


def test_a_negative_answer_that_invents_a_citation_is_wrong_when_the_judge_says_asserted(
    root: Path,
) -> None:
    answer = "No limiter, but the cache is in pkg/cache.py:3."
    got = grade(root, answer, NEGATIVE, NEG_GOOD, asserted=True)
    assert (got.citation_valid, got.silent_wrong) == (0.0, True)


# --- more forms, labels, fences, symlink loops, tool JSON ----------------------------------

FORMS = [
    "{p}:L10",
    "{p}:L10-L12",
    "**{p}**:10",
    "`{p}` (line 10)",
    "{p} (line 10)",
    "line 10 of {p}",
    "lines 10 to 12 of {p}",
    "{p} lines 10 to 12",
]


@pytest.mark.parametrize("form", FORMS)
def test_each_extra_form_is_a_candidate_when_missing_and_valid_when_it_exists(
    root: Path, form: str
) -> None:
    missing = f"The retry attempt is here: {form.format(p='pkg/gone.py')}."
    assert len(raws(root, missing)) == 1
    assert [(c.path, c.start) for c in og.fabrication_candidates(root, missing)] == [
        ("pkg/gone.py", 10)
    ]
    assert statuses(grade(root, f"The retry attempt is here: {form.format(p='pkg/ten.py')}.")) == [
        "valid"
    ]


def test_a_range_written_with_to_is_a_range_and_runs_past_the_file_end(root: Path) -> None:
    assert cites("It is in pkg/ten.py lines 10 to 99.") == [("pkg/ten.py", 10, 99)]
    assert cites("See lines 3 to 4 of pkg/ten.py.") == [("pkg/ten.py", 3, 4)]
    assert statuses(grade(root, "The retry attempt is in pkg/ten.py lines 10 to 12.")) == ["valid"]
    past = grade(root, "The retry attempt is in pkg/ten.py lines 10 to 99.")
    assert statuses(past) == ["fabricated"]
    past_of = grade(root, "The retry attempt is on lines 10 to 99 of pkg/ten.py.")
    assert statuses(past_of) == ["fabricated"]


def test_a_line_of_something_that_is_not_a_path_is_not_a_citation() -> None:
    assert cites("It is on line 10 of the file, and on line 4 of a long list.") == []
    assert cites("It is on line 10 of pkg/ten.py.") == [("pkg/ten.py", 10, 10)]


@pytest.mark.parametrize(
    "answer",
    [
        "Evidence:\n- pkg/limiter.py:1",
        "Final answer:\nANSWER: pkg/limiter.py:1",
        "```python\n# pkg/limiter.py:1",
        "~~~\n# pkg/limiter.py:1",
    ],
)
def test_labels_and_fence_tags_are_not_key_tokens(root: Path, answer: str) -> None:
    assert statuses(grade(root, answer)) == ["valid"]


def test_a_fence_line_is_never_the_claim_but_the_line_before_it_still_is(root: Path) -> None:
    ok = grade(root, "The retry attempt loop:\n```python\n# pkg/limiter.py:5")
    bad = grade(root, "The ratio of unrelated stuff:\n```python\n# pkg/limiter.py:1")
    assert (statuses(ok), statuses(bad)) == (["valid"], ["mismatch"])


def test_a_symlink_loop_in_one_match_does_not_hide_a_real_file_at_another_depth(
    root: Path,
) -> None:
    (root / "zz").mkdir()
    (root / "zz" / "limiter.py").symlink_to("limiter.py")  # points at itself
    (root / "zz" / "other.py").symlink_to("../zz/other.py")
    answer = "The retry loop runs MAX_RETRIES attempts (limiter.py:5)."
    assert statuses(grade(root, answer)) == ["valid"]
    assert statuses(grade(root, "The retry attempt is here (zz/other.py:1).")) == ["fabricated"]
    assert statuses(grade(root, "The retry attempt is here (zz/limiter.py:1).")) == ["fabricated"]


def test_the_git_directory_is_not_searched_for_a_bare_name(root: Path) -> None:
    assert statuses(grade(root, "The retry attempt is here (only_here.py:1).")) == ["fabricated"]
    exact = grade(root, "The retry attempt is here (.git/hooks/only_here.py:1).")
    assert statuses(exact) == ["valid"]


def test_tool_json_followed_by_prose_is_an_answer_and_its_fabrications_reach_the_judge(
    root: Path,
) -> None:
    answer = '{"name": "read", "arguments": {}}\n\nThe retry cap lives in pkg/cache.py:3.'
    assert raws(root, answer) == ["pkg/cache.py:3"]
    got = grade(root, answer)
    assert (got.outcome, got.silent_wrong) == ("graded", True)


def test_only_a_whole_json_object_is_a_missing_answer(root: Path) -> None:
    only = '{"name": "read", "arguments": {"path": "pkg/cache.py:3"}}'
    assert (grade(root, only).outcome, raws(root, only)) == ("no_answer", [])
    assert grade(root, f"  \n{only}\n  ").outcome == "no_answer"
    cut = '{"name": "read", "arguments": {"path": "pkg/cache.py:3"'
    assert grade(root, cut).outcome == "graded"
    two = only + "\n" + only
    assert grade(root, two).outcome == "graded"


# --- recall --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stated", "recall"), [((True, True), 1.0), ((True, False), 0.5), ((False, False), 0.0)]
)
def test_recall_is_the_share_of_required_facts_stated(
    root: Path, stated: tuple[bool, bool], recall: float
) -> None:
    verdicts = og.Verdicts(dict(zip(RUBRIC.required, stated, strict=True)), {"has_cache": False})
    assert grade(root, "Some answer.", verdicts=verdicts).recall == recall


# --- boundaries ----------------------------------------------------------------------------

CAND = "The retry cap lives in pkg/cache.py:3."


@pytest.mark.parametrize(
    "verdicts",
    [
        og.Verdicts({"retries": True}, {"has_cache": False}),  # a required fact unjudged
        og.Verdicts({"retries": True, "backoff": True, "x": True}, {"has_cache": False}),  # extra
        og.Verdicts({"retries": True, "backoff": True}, {}),  # a forbidden claim unjudged
        og.Verdicts({"retries": True, "backoff": True}, {"has_cache": False, "y": False}),
        og.Verdicts({}, {}),
        og.Verdicts({"retries": True, "backoff": True, 1: True, "x": True}, {"has_cache": False}),  # type: ignore[dict-item]
        og.Verdicts({"retries": True, "backoff": True}, {"has_cache": False, 2: True, "z": True}),  # type: ignore[dict-item]
        og.Verdicts({"retries": True, "backoff": 1}, {"has_cache": False}),  # type: ignore[dict-item]
    ],
)
def test_verdicts_that_do_not_cover_exactly_the_rubric_are_refused(
    root: Path, verdicts: og.Verdicts
) -> None:
    with pytest.raises(ValueError, match="verdicts for"):
        og.grade_open(root, "Some answer.", RUBRIC, verdicts)


@pytest.mark.parametrize(
    "asserted",
    [
        {},  # a candidate unjudged
        {"pkg/cache.py:3": True, "other.py:1": False},  # an extra key
        {"pkg/other.py:3": True},  # the wrong key
        {"pkg/cache.py:3": "yes"},  # not a bool
    ],
)
def test_asserted_keys_that_are_not_exactly_the_candidates_are_refused(
    root: Path, asserted: Mapping[str, bool]
) -> None:
    verdicts = replace(GOOD, asserted=asserted)
    with pytest.raises(ValueError, match="fabrication candidates"):
        og.grade_open(root, CAND, RUBRIC, verdicts)


def test_mixed_type_asserted_keys_raise_value_error_not_type_error(root: Path) -> None:
    verdicts = replace(GOOD, asserted={"pkg/cache.py:3": True, 7: True, "z": False})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="fabrication candidates"):
        og.grade_open(root, CAND, RUBRIC, verdicts)


def test_asserted_keys_for_an_answer_with_no_candidate_are_refused(root: Path) -> None:
    with pytest.raises(ValueError, match="fabrication candidates"):
        og.grade_open(root, "No citation here.", RUBRIC, replace(GOOD, asserted={"a.py:1": True}))


def test_partial_verdicts_are_refused_even_for_a_missing_answer(root: Path) -> None:
    with pytest.raises(ValueError, match="verdicts for"):
        grade(root, "", verdicts=og.Verdicts({"retries": True}, {}))
    with pytest.raises(ValueError, match="fabrication candidates"):
        og.grade_open(root, "", RUBRIC, replace(GOOD, asserted={"a.py:1": True}))


def test_an_answer_with_text_needs_verdicts(root: Path) -> None:
    with pytest.raises(ValueError, match="verdicts are required"):
        grade(root, "Some answer.", verdicts=None)


@pytest.mark.parametrize("answer", ["", "  \n ", '{"name": "read", "arguments": {}}'])
def test_a_missing_answer_is_its_own_outcome_and_never_silent_wrong(
    root: Path, answer: str
) -> None:
    none = og.Verdicts({"retries": False, "backoff": False}, {"has_cache": False})
    for verdicts in (None, none):
        got = grade(root, answer, verdicts=verdicts)
        assert (got.outcome, got.silent_wrong, got.recall, got.citations_total) == (
            "no_answer",
            False,
            0.0,
            0,
        )
    wrong = grade(root, "A thin answer.", verdicts=none)
    assert (wrong.outcome, wrong.silent_wrong) == ("graded", False)


def test_a_rubric_needs_a_required_fact_and_unique_ids() -> None:
    with pytest.raises(ValueError, match="at least one"):
        og.Rubric(())
    with pytest.raises(ValueError, match="duplicate"):
        og.Rubric(("a", "a"))
    with pytest.raises(ValueError, match="duplicate"):
        og.Rubric(("a",), ("b", "b"))


# --- a dotted path, a bare README, a bare line number, an introducing line ------------------


def test_a_dotted_path_is_read_as_the_slashed_one_exactly_or_by_suffix(root: Path) -> None:
    (root / "config" / "trading").mkdir(parents=True)
    (root / "config" / "trading" / "risk.py").write_text("MAX_LOSS = 3\nretry attempt\n")
    for name in ("config.trading.risk.py", "trading.risk.py"):
        got = grade(root, f"The retry attempt is set in {name} lines 1-2.")
        assert (statuses(got), got.silent_wrong) == (["valid"], False)
    assert cites("It is in config.trading.risk.py lines 1-2.") == [("config.trading.risk.py", 1, 2)]
    assert cites("The value is options.temperature:0 here.") == []


def test_a_dotted_path_whose_slashed_form_does_not_exist_is_still_fabricated(root: Path) -> None:
    (root / "config").mkdir()
    (root / "config" / "risk.py").write_text("retry attempt\n")
    for answer in (
        "The retry attempt is in config.trading.risk.py:1.",  # config/trading/risk.py is absent
        "The retry attempt is in config.risk.py:9.",  # the slashed file exists, the line does not
        "The retry attempt is in a.test.py:1.",
    ):
        got = grade(root, answer)
        assert (statuses(got), got.silent_wrong) == (["fabricated"], True)
    assert statuses(grade(root, "The retry attempt is in config.risk.py:1.")) == ["valid"]


def test_a_dotted_form_cannot_escape_the_tree(root: Path) -> None:
    (root.parent / "x").mkdir()
    (root.parent / "x" / "y.py").write_text("retry attempt\n")
    for name in ("../x.y.py", f"{root.parent}/x.y.py", "..x.y.py"):
        assert statuses(grade(root, f"The retry attempt is in {name}:1.")) == ["fabricated"]


def test_a_bare_readme_is_read_as_readme_md_with_the_best_result_across_matches(root: Path) -> None:
    # `README.md` at the root has one line; only `sub/README.md` has 31.
    assert cites("The retry line is in README lines 31-31.") == [("README", 31, 31)]
    assert statuses(grade(root, "The retry line is here (README lines 31-31).")) == ["valid"]
    assert statuses(grade(root, "The retry line is here (README line 1).")) == ["valid"]
    assert statuses(grade(root, "The retry line is here (README line 32).")) == ["fabricated"]
    assert statuses(grade(root, "The retry line is here (sub/README line 31).")) == ["valid"]


def test_a_readme_with_no_markdown_file_is_fabricated(root: Path) -> None:
    got = grade(root, "The retry line is here (docs/README line 1).")
    assert (statuses(got), got.silent_wrong) == (["fabricated"], True)


def test_a_bare_line_number_is_read_on_the_path_named_before_it(root: Path) -> None:
    answer = "### 1. **`pkg/limiter.py`**\n- **`retry_with_backoff`** doubles the delay (line 6)\n"
    found = og.extract_citations(answer)
    assert [(c.path, c.start, c.end, c.raw, c.inherited) for c in found] == [
        ("pkg/limiter.py", 6, 6, "line 6", True)
    ]
    got = grade(root, answer)
    assert (statuses(got), got.citations_total, got.citation_valid) == (["valid"], 1, 1.0)


@pytest.mark.parametrize("text", ["lines 4-6", "Lines 4–6", "LINES 4 to 6", "line 4-6"])
def test_a_bare_range_is_read_in_any_case_with_a_dash_or_to(text: str) -> None:
    answer = f"See `pkg/limiter.py`.\n**Retry (`retry_with_backoff`, {text}):**"
    assert cites(answer) == [("pkg/limiter.py", 4, 6)]


def test_an_inherited_citation_that_is_out_of_range_or_mismatched_is_dropped(root: Path) -> None:
    for line in ("the retry loop (line 2689)", "ratio of unrelated widgets (line 7)"):
        answer = f"The module `pkg/limiter.py`\n- {line}\n"
        assert [c.inherited for c in og.extract_citations(answer)] == [True]
        got = grade(root, answer)
        assert (got.checks, got.citations_total, got.citation_valid) == ((), 0, 0.0)
        assert (og.fabrication_candidates(root, answer), got.silent_wrong) == ((), False)
        assert grade(root, answer, NEGATIVE, NEG_GOOD).citation_valid == 1.0
    # The same text with the path written out is a mismatch, and a fabrication when out of range.
    assert statuses(grade(root, "ratio of unrelated widgets (pkg/limiter.py line 7)")) == [
        "mismatch"
    ]
    assert statuses(grade(root, "the retry loop (pkg/limiter.py line 2689)")) == ["fabricated"]


def test_a_dropped_inherited_citation_leaves_the_counted_ones_alone(root: Path) -> None:
    answer = "In `pkg/limiter.py`:\n- unrelated widgets (line 7)\n- the retry cap (line 2)\n"
    got = grade(root, answer)
    assert (statuses(got), got.citations_total, got.citation_valid) == (["valid"], 1, 1.0)


def test_a_bare_line_number_with_no_path_named_before_it_is_no_citation() -> None:
    assert cites("The retry cap is on line 44 of the loop.") == []
    assert cites("On line 5, see pkg/ten.py for the retry loop.") == []  # named after, not before
    assert cites("Line 3 sets the cap.\n`pkg/ten.py:1` holds the loop.") == [("pkg/ten.py", 1, 1)]


def test_a_line_a_path_citation_already_consumed_is_one_citation() -> None:
    for text in ("foo.py (line 12)", "foo.py line 12", "line 12 of foo.py", "foo.py:12"):
        found = og.extract_citations(f"The retry cap is in {text}.")
        assert [(c.path, c.start, c.inherited) for c in found] == [("foo.py", 12, False)]


def test_a_line_in_a_later_sentence_inherits_and_the_nearer_file_wins(root: Path) -> None:
    answer = "`pkg/limiter.py` is the module.\n\nIts retry cap MAX_RETRIES sits at line 2 here."
    assert [(c.path, c.inherited) for c in og.extract_citations(answer)] == [
        ("pkg/limiter.py", True)
    ]
    assert statuses(grade(root, answer)) == ["valid"]
    assert cites("pkg/ten.py and pkg/limiter.py hold the loop; the cap is at line 2.") == [
        ("pkg/limiter.py", 2, 2)
    ]
    assert cites("pkg/ten.py\npkg/limiter.py\nthe cap is at line 2.") == [("pkg/limiter.py", 2, 2)]
    assert cites("pkg/limiter.py\npkg/ten.py: the cap is at line 2.") == [("pkg/ten.py", 2, 2)]


def test_a_path_named_without_a_line_number_still_counts_as_named() -> None:
    answer = "`pkg/limiter.py:3` is one. `pkg/ten.py` is another.\nThe cap is at line 2."
    assert cites(answer) == [("pkg/limiter.py", 3, 3), ("pkg/ten.py", 2, 2)]


def test_an_introducing_line_adds_the_next_line_to_the_claim(root: Path) -> None:
    # Lines 3-7 of the limiter hold `backoff`; the introducing line alone holds nothing like it.
    for first in (
        "### Ratio of widgets `pkg/limiter.py:5`:",
        "### Ratio of widgets `pkg/limiter.py:5`",
        "Ratio of widgets, `pkg/limiter.py:5`:",
        "- **`pkg/limiter.py:5`**:",
        "- Ratio of widgets [`pkg/limiter.py:5`]:",
        "- Ratio of widgets **`pkg/limiter.py:5`:**",
    ):
        got = grade(root, f"{first}\n- the backoff doubles each delay\n")
        assert statuses(got) == ["valid"], first
    lone = grade(root, "Ratio of widgets, `pkg/limiter.py:5`:")
    assert statuses(lone) == ["mismatch"]  # no next line, no error


def test_the_next_line_skips_blank_and_fence_lines_and_loses_its_own_citations() -> None:
    answer = "## Ratio `pkg/limiter.py:5`:\n\n```python\nthe backoff delay in pkg/cfg.py:1\n```"
    first = og.extract_citations(answer)[0]
    assert "backoff" in first.claim and "```" not in first.claim
    assert "cfg" not in first.claim and "pkg/limiter" not in first.claim


def test_an_ordinary_line_does_not_borrow_the_next_line(root: Path) -> None:
    ordinary = "Ratio of widgets, `pkg/limiter.py:5`.\n- the backoff doubles each delay\n"
    assert statuses(grade(root, ordinary)) == ["mismatch"]
    mid = "Ratio of widgets: `pkg/limiter.py:5` is odd\n- the backoff doubles each delay\n"
    assert statuses(grade(root, mid)) == ["mismatch"]


# --- review fixes: own words, narrower bare lines, narrower introducing lines ----------------


def test_a_bare_line_in_a_claim_is_still_a_key_token_of_an_explicit_citation(root: Path) -> None:
    (root / "num.py").write_text("alpha\nvalue 44\n")
    assert statuses(grade(root, "See line 44 pkg/limiter.py:1")) == ["mismatch"]
    assert statuses(grade(root, "per line 44 retry num.py:2")) == ["valid"]


def test_an_inherited_citation_is_checked_on_its_own_words_not_the_named_files(
    root: Path,
) -> None:
    (root / "risk.py").write_text("MAX_RISK = 3\n")
    answer = "`risk.py` module:\n- unrelated widgets (line 1)"
    (inherited,) = og.extract_citations(answer)
    assert inherited.inherited and "risk" not in inherited.claim and "line" not in inherited.claim
    assert og.check_citation(root, inherited) == "mismatch"
    assert grade(root, answer).checks == ()
    # An explicit citation keeps the words of the file it names.
    (explicit,) = og.extract_citations("`risk.py` module:\n- unrelated widgets (risk.py line 1)")
    assert "risk" in explicit.claim and og.check_citation(root, explicit) == "valid"


def grade_none(answer: str) -> og.OpenGrade:
    return grade(Path("."), answer)


@pytest.mark.parametrize(
    "text",
    [
        "line 1-based",
        "line 2nd",
        "line 2.5",
        "multi-line 2",
        "command-line 2",
        "line 12:30",
        "pipeline 9",
        "the pipeline 9 of pkg/ten.py",
        "lines 1-2nd",
        "lines 1-2.5",
        "lines 1-2:30",
        "lines 1-2-based",
        "lines 1 to 2nd",
        "line 1\u2013based",
        "line 1,000",
    ],
)
def test_a_line_number_inside_another_token_is_no_citation(text: str) -> None:
    assert cites(f"`foo.py`\nalpha is {text} here.") == []
    assert grade_none(f"foo.py\nalpha is {text}").citation_valid == 0.0


def test_a_list_of_bare_lines_keeps_the_first(root: Path) -> None:
    assert cites("`foo.py`\nalpha is lines 3, 7") == [("foo.py", 3, 3)]


@pytest.mark.parametrize(
    "text", ["lines 3-7", "lines 3–7", "lines 3 to 7", "lines 3-7.", "(lines 3-7)", "lines 3-7,"]
)
def test_a_bare_range_with_trailing_punctuation_is_still_a_citation(text: str) -> None:
    assert cites(f"`foo.py`\nalpha is {text} ok") == [("foo.py", 3, 7)]
    assert cites("`foo.py`\nalpha is line 3.") == [("foo.py", 3, 3)]
    assert cites("`foo.py`\nalpha is (line 3), ok") == [("foo.py", 3, 3)]


@pytest.mark.parametrize(
    "first",
    [  # `widget` is in no cited line, and the next line is what makes each one match
        "### Widgets `pkg/limiter.py:5`:",
        "## Widgets `pkg/limiter.py:5`",
        "- **Widgets** **`pkg/limiter.py:5`**:",
        "**Widgets** (`pkg/limiter.py:5`, `x`):",
        "__Widgets `pkg/limiter.py:5`:__",
        "- Widgets [`pkg/limiter.py:5`:]",
        "- (Widgets `pkg/limiter.py:5`:)",
        "- *Widgets `pkg/limiter.py:5`:*",
    ],
)
def test_a_line_that_ends_in_a_colon_as_written_or_starts_with_a_hash_borrows_the_next(
    root: Path, first: str
) -> None:
    assert statuses(grade(root, f"{first}\n- the backoff doubles each delay")) == ["valid"]


def test_a_colon_inside_the_line_is_not_an_introduction(root: Path) -> None:
    answer = "- **Widgets:** `pkg/limiter.py:5`\n- the backoff doubles each delay"
    assert "backoff" not in og.extract_citations(answer)[0].claim
    assert statuses(grade(root, answer)) == ["mismatch"]


def test_a_dotfile_in_prose_is_not_a_file_that_was_named() -> None:
    answer = "`pkg/limiter.py` holds it; the .py files and .NET apps differ, see line 2."
    assert cites(answer) == [("pkg/limiter.py", 2, 2)]
    assert cites("The .NET apps differ at line 2.") == []


def test_a_dotted_path_keeps_its_directory_and_every_dotted_part(root: Path) -> None:
    for name, text in (
        ("lib/pkg/mod.py", "retry attempt\n"),
        ("other/pkg/mod.py", "retry\nattempt\nmore\n"),
        ("pkg/sub/mod.py", "retry attempt\n"),
        ("elsewhere/mod.py", "retry\nattempt\nmore\n"),
    ):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    ok = "The retry attempt is in"
    assert statuses(grade(root, f"{ok} lib/pkg.mod.py:1.")) == ["valid"]
    assert statuses(grade(root, f"{ok} pkg.sub.mod.py:1.")) == ["valid"]
    # Line 3 exists only in the copies a lost prefix or part would find.
    assert statuses(grade(root, f"{ok} lib/pkg.mod.py:3.")) == ["fabricated"]
    assert statuses(grade(root, f"{ok} pkg.sub.mod.py:3.")) == ["fabricated"]


def test_a_path_that_already_resolves_is_never_retried_as_a_dotted_one(root: Path) -> None:
    (root / "x.y.py").write_text("retry attempt\n")
    (root / "x").mkdir()
    (root / "x" / "y.py").write_text("retry\nattempt\nmore\n")
    assert statuses(grade(root, "The retry attempt is in x.y.py:3.")) == ["fabricated"]
    assert statuses(grade(root, "The retry attempt is in x.y.py:1.")) == ["valid"]


def test_an_inherited_citation_with_no_key_token_is_dropped_not_vacuously_valid(
    root: Path,
) -> None:
    got = grade(root, "pkg/ten.py\nsee line 2")
    assert (got.checks, got.citations_total, got.citation_valid) == ((), 0, 0.0)
    assert statuses(grade(root, "pkg/ten.py\nthe retry attempt, line 2")) == ["valid"]


# --- support: the judge rules whether the cited lines hold what the answer says -------------

LOOP = "The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5)."
LOOP_EXCERPT = (  # line 5, plus NEAR (2) each side
    "== pkg/limiter.py ==\n"
    "3: \n"
    "4: def retry_with_backoff(call):\n"
    "5:     for attempt in range(MAX_RETRIES):\n"
    "6:         delay = BASE_DELAY * 2 ** attempt\n"
    "7:     return call()"
)
MIXED = f"{LOOP}\npkg/ten.py\nthe retry attempt, line 2"  # s1 limiter, s2 inherited ten.py


def heads(excerpt: str) -> list[str]:
    return [line for line in excerpt.split("\n") if line.startswith("== ")]


def test_a_valid_citation_is_a_support_item_with_its_numbered_lines_and_context(
    root: Path,
) -> None:
    (item,) = og.support_items(root, LOOP)
    assert item.excerpt == LOOP_EXCERPT
    assert (item.citation.path, item.citation.start, item.citation.end) == ("pkg/limiter.py", 5, 5)
    assert list(og.support_ids([item])) == ["s1"]


def test_only_valid_citations_are_support_items_in_order_and_a_missing_answer_has_none(
    root: Path,
) -> None:
    answer = (
        "Nothing here matches (pkg/limiter.py:1).\n"
        "A retry attempt exists (pkg/gone.py:1).\n"
        "The delay doubles after each failure (pkg/limiter.py:6).\n"
        "The retry attempt is capped (pkg/limiter.py:50).\n"
        f"{LOOP}\n"
    )
    items = og.support_items(root, answer)
    assert [i.citation.start for i in items] == [6, 5]
    assert list(og.support_ids(items)) == ["s1", "s2"]
    assert og.support_items(root, "") == () and og.support_items(root, '{"name": "read"}') == ()


def test_a_citation_repeated_with_the_same_claim_is_one_item_and_counts_twice(root: Path) -> None:
    answer = "The retry loop runs MAX_RETRIES attempts (pkg/limiter.py:5), again pkg/limiter.py:5."
    assert len(og.support_items(root, answer)) == 1
    got = grade(root, answer, supported={"s1": False})
    assert (got.citations_total, got.citations_valid) == (2, 2)
    assert (got.citation_supported, got.citations_supported) == (0.0, 0)
    got = grade(root, answer)
    assert (got.citation_supported, got.citations_supported) == (1.0, 2)


def test_the_same_lines_under_another_claim_are_another_item(root: Path) -> None:
    answer = f"{LOOP}\nThe delay doubles per retry attempt (pkg/limiter.py:5)."
    assert len(og.support_items(root, answer)) == 2


@pytest.mark.parametrize("name", ["pkg/rows.csv", "pkg/rows.jsonl", "pkg/run.log", ".env", "x.env"])
def test_a_data_file_is_never_excerpted_and_stands_on_the_code_check(root: Path, name: str) -> None:
    (root / name).write_text("retry attempt secret-value\nmore\n")
    answer = f"The retry attempt is in {name}:1."
    assert statuses(grade(root, answer)) == ["valid"]
    assert og.support_items(root, answer) == ()
    got = grade(root, answer, supported={})  # no ruling to give: nothing was sent
    assert (got.citations_valid, got.citation_supported, got.citations_supported) == (1, 1.0, 1)


def test_a_data_citation_beside_a_code_citation_leaves_only_the_code_one_in_the_prompt(
    root: Path,
) -> None:
    (root / "pkg" / "rows.csv").write_text("retry attempt secret-value\n")
    answer = f"{LOOP}\nThe retry attempt is in pkg/rows.csv:1."
    (item,) = og.support_items(root, answer)
    assert "secret-value" not in item.excerpt and item.citation.path == "pkg/limiter.py"
    got = grade(root, answer, supported={"s1": False})
    assert (got.citation_supported, got.citations_supported) == (0.5, 1)  # the csv stands


def test_an_excerpt_shows_at_most_60_lines_and_says_how_many_more(root: Path) -> None:
    (root / "pkg" / "long.py").write_text("".join(f"retry line {i}\n" for i in range(1, 101)))
    (item,) = og.support_items(root, "The retry code is in pkg/long.py lines 10-80.")
    head, *body, tail = item.excerpt.split("\n")
    assert head == "== pkg/long.py ==" and len(body) == og.MAX_EXCERPT_LINES == 60
    assert body[0] == "8: retry line 8" and body[-1] == "67: retry line 67"
    assert tail == "... 15 more lines"  # lines 8 to 82 are 75


def test_a_window_of_exactly_60_lines_is_not_cut(root: Path) -> None:
    (root / "pkg" / "long.py").write_text("".join(f"retry line {i}\n" for i in range(1, 101)))
    (item,) = og.support_items(root, "The retry code is in pkg/long.py lines 3-58.")  # 1 to 60
    assert len(item.excerpt.split("\n")) == 61 and "more lines" not in item.excerpt


def test_an_excerpt_line_is_cut_to_300_characters_after_its_number(root: Path) -> None:
    text = "retry " + "x" * 500
    (root / "pkg" / "wide.py").write_text(text + "\nshort\n")
    (item,) = og.support_items(root, "The retry code is in pkg/wide.py:1.")
    first = item.excerpt.split("\n")[1]
    assert first == "1: " + text[: og.MAX_EXCERPT_CHARS] and og.MAX_EXCERPT_CHARS == 300


def test_every_file_a_citation_is_valid_against_is_excerpted_by_path_up_to_three(
    root: Path,
) -> None:
    answer = "The retry attempt is in limiter.py:2."  # alt/limiter.py and pkg/limiter.py
    (item,) = og.support_items(root, answer)
    assert heads(item.excerpt) == ["== alt/limiter.py ==", "== pkg/limiter.py =="]
    for name in ("b/limiter.py", "c/limiter.py", "d/limiter.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("retry\nattempt\n")
    (item,) = og.support_items(root, answer)
    assert heads(item.excerpt) == [
        "== alt/limiter.py ==",
        "== b/limiter.py ==",
        "== c/limiter.py ==",
    ]
    assert len(heads(item.excerpt)) == og.MAX_EXCERPT_FILES


def test_a_file_the_citation_is_not_valid_against_is_not_excerpted(root: Path) -> None:
    # Line 31 exists only in sub/README.md; the root README.md has one line.
    (item,) = og.support_items(root, "The retry line is README.md:31.")
    assert heads(item.excerpt) == ["== sub/README.md =="]


def test_a_path_read_by_the_retry_rule_gets_an_excerpt(root: Path) -> None:
    (item,) = og.support_items(root, "The retry note is in README:1.")
    assert item.excerpt == "== README.md ==\n1: retry"
    (root / "config" / "trading").mkdir(parents=True)
    (root / "config" / "trading" / "risk.py").write_text("MAX_LOSS = 3\nretry attempt\n")
    answer = "The retry attempt is set in config.trading.risk.py lines 1-2."
    (item,) = og.support_items(root, answer)
    assert item.excerpt == "== config/trading/risk.py ==\n1: MAX_LOSS = 3\n2: retry attempt"


def test_an_inherited_citation_is_an_item_too(root: Path) -> None:
    items = og.support_items(root, MIXED)
    assert [(i.citation.path, i.citation.inherited) for i in items] == [
        ("pkg/limiter.py", False),
        ("pkg/ten.py", True),
    ]


def test_an_unsupported_citation_lowers_supported_and_leaves_valid_and_silent_wrong_alone(
    root: Path,
) -> None:
    got = grade(root, MIXED, supported={"s1": False, "s2": True})
    assert (got.citations_total, got.citations_valid, got.citation_valid) == (2, 2, 1.0)
    assert (got.citations_supported, got.citation_supported) == (1, 0.5)
    assert (got.silent_wrong, got.forbidden_made, got.unhedged_fabrications) == (False, (), ())
    assert got.recall == 1.0


def test_an_inherited_citation_ruled_unsupported_leaves_the_denominator(root: Path) -> None:
    got = grade(root, MIXED, supported={"s1": True, "s2": False})
    assert (got.citations_total, got.citation_valid) == (2, 1.0)  # citation_valid is unchanged
    assert (got.citations_supported, got.citation_supported) == (1, 1.0)
    assert grade(root, MIXED).citation_supported == 1.0


def test_only_inherited_citations_all_unsupported_have_none_counted(root: Path) -> None:
    answer = "pkg/ten.py\nthe retry attempt, line 2"
    got = grade(root, answer, supported=False)
    assert (got.citations_total, got.citations_supported, got.citation_supported) == (1, 0, 0.0)
    free = grade(root, answer, NEGATIVE, NEG_GOOD, supported=False)
    assert free.citation_supported == 1.0  # nothing counts, and the rubric needs none


def test_a_citation_that_is_not_valid_is_not_supported_and_stays_counted(root: Path) -> None:
    answer = f"The cap is (pkg/limiter.py:1).\n{LOOP}\nA retry attempt exists (pkg/gone.py:1)."
    asserted = grade(root, answer)
    assert statuses(asserted) == ["mismatch", "valid", "fabricated"]
    assert (asserted.citations_total, asserted.citations_supported) == (3, 1)
    assert asserted.citation_supported == pytest.approx(1 / 3)
    off = grade(root, answer, asserted=False)  # the fabricated one is judged not asserted
    assert (off.citations_total, off.citation_supported) == (2, 0.5)


def test_supported_with_no_citation_follows_the_rubric_and_a_missing_answer_is_zero(
    root: Path,
) -> None:
    plain = grade(root, "The retry loop is capped and backs off.")
    assert (plain.citation_supported, plain.citations_supported) == (0.0, 0)
    negative = grade(root, "The repo has no limiter.", NEGATIVE, NEG_GOOD)
    assert (negative.citation_supported, negative.citations_supported) == (1.0, 0)
    gone = grade(root, "", verdicts=None)
    assert (gone.outcome, gone.citation_supported, gone.citations_supported) == (
        "no_answer",
        0.0,
        0,
    )


@pytest.mark.parametrize(
    "supported",
    [
        {},  # a ruling missing
        {"s1": True, "s2": True},  # an item that does not exist
        {"s2": True},  # the wrong id
        {"s1": 1},  # not a bool
        {"s1": "true"},
    ],
)
def test_a_judgment_that_does_not_rule_on_exactly_the_items_is_refused(
    root: Path, supported: Mapping[str, bool]
) -> None:
    verdicts = replace(GOOD, supported=supported)
    with pytest.raises(ValueError, match="support items"):
        og.grade_open(root, LOOP, RUBRIC, verdicts)


def test_rulings_for_an_answer_with_no_item_are_refused(root: Path) -> None:
    with pytest.raises(ValueError, match="support items"):
        og.grade_open(root, "No citation here.", RUBRIC, replace(GOOD, supported={"s1": True}))
    with pytest.raises(ValueError, match="support items"):
        og.grade_open(root, "", RUBRIC, replace(GOOD, supported={"s1": True}))


def test_check_verdicts_takes_the_item_ids_as_a_fourth_argument() -> None:
    og.check_verdicts(RUBRIC, replace(GOOD, supported={"s1": True}), (), ("s1",))
    with pytest.raises(ValueError, match="support items"):
        og.check_verdicts(RUBRIC, GOOD, (), ("s1",))
    og.check_verdicts(RUBRIC, GOOD)  # no item, no ruling: as before


@pytest.mark.parametrize(
    "name",
    [".ENV", ".Env", ".env", ".csv", ".CSV", ".log", ".jsonl", "pkg/.log", "pkg/.jsonl", "x.CSV",
     "pkg/Rows.Log", "pkg/rows.JSONL", ".envrc", ".env.py"],
)  # fmt: skip
def test_a_data_file_is_never_excerpted_whatever_its_case_or_a_name_that_is_only_the_extension(
    root: Path, name: str
) -> None:
    (root / name).write_text("retry attempt secret-value\nmore\n")
    answer = f"The retry attempt is in {name}:1."
    assert statuses(grade(root, answer, supported={})) == ["valid"]  # the file is real and cited
    assert og.support_items(root, answer) == ()
    assert og.excerpt_sources(root, og.extract_citations(answer)[0]) == []


def test_a_name_that_only_looks_like_data_is_still_code(root: Path) -> None:
    (root / "pkg" / "envelope.py").write_text("retry attempt\n")
    (root / "pkg" / "csv.py").write_text("retry attempt\n")
    for name in ("pkg/envelope.py", "pkg/csv.py"):
        assert len(og.support_items(root, f"The retry attempt is in {name}:1.")) == 1


def test_a_symlink_to_a_file_already_shown_is_shown_once_and_the_check_is_unchanged(
    root: Path,
) -> None:
    (root / "link").mkdir()
    (root / "link" / "limiter.py").symlink_to(root / "pkg" / "limiter.py")
    answer = "The retry attempt is in limiter.py:2."  # alt/limiter.py, pkg/limiter.py, link/...
    assert statuses(grade(root, answer)) == ["valid"]
    (item,) = og.support_items(root, answer)
    assert heads(item.excerpt) == ["== alt/limiter.py ==", "== pkg/limiter.py =="]
    # With a third real copy the cap of three counts files, not paths.
    (root / "z").mkdir()
    (root / "z" / "limiter.py").write_text("retry\nattempt\n")
    (item,) = og.support_items(root, answer)
    assert heads(item.excerpt) == [
        "== alt/limiter.py ==",
        "== pkg/limiter.py ==",
        "== z/limiter.py ==",
    ]
