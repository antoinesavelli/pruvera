"""The public finals page: its pass marks, its counting and refusals, and the committed page.

Depends on: spikes/public_finals.py, bench.stats. The check against the private result files skips
in the public copy.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from bench.stats import wilson
from tests.helpers import needs_catalogue, needs_results

ROOT = Path(__file__).resolve().parents[1]
FINALS = ROOT / "results" / "public" / "FINALS.md"


def _spike() -> ModuleType:
    """Loads the public-finals spike module from its file path and returns it."""
    path = ROOT / "spikes" / "public_finals.py"
    spec = importlib.util.spec_from_file_location("docs_public_finals", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_pass_mark_is_the_fewest_passes_whose_wilson_low_end_reaches_the_floor() -> None:
    """The four pass marks the page prints."""
    spike = _spike()
    marks = [spike.pass_mark(n, spike.FLOOR) for n in (24, 36, 26)]
    assert [*marks, spike.pass_mark(105, spike.LOOKUP_FLOOR)] == [22, 31, 23, 101]


def test_an_overflow_line_turns_one_pass_of_the_named_case_into_a_failure() -> None:
    """Only the run the line names fails: not another repeat, case or model."""
    runs = [
        {"model": model, "issue": case, "repeat": repeat, "success": True}
        for model, case, repeat in [("m", "c-1", 1), ("m", "c-1", 2), ("m", "c-2", 1)]
    ]
    text = "a note\noverflow m c-1 1: step 25: body +1 bytes\noverflow other c-2 1: step 3\n"
    assert _spike().overflowed(runs, text) == 1
    assert [r["success"] for r in runs] == [False, True, True]


@pytest.mark.parametrize(
    "page", ["the run of made-up-case-1.", "see /mnt/somewhere", "in dir/made_up.py", "a ZebraWood"]
)
def test_the_page_check_refuses_ids_paths_and_private_terms(page: str, tmp_path: Path) -> None:
    """Each kind of leak stops the run, and the message never repeats the term."""
    (tmp_path / "release").mkdir()
    (tmp_path / "release" / "private_terms.local.txt").write_text("# comment\n\nzebrawood\n")
    with pytest.raises(SystemExit) as refused:
        _spike().check_page(page, {"made-up-case-1"}, {"dir/made_up.py"}, tmp_path)
    assert "zebrawood" not in str(refused.value).lower()


def test_the_page_check_passes_a_page_with_none_of_them(tmp_path: Path) -> None:
    """A short id inside a longer word is not that id."""
    _spike().check_page("a C10 run and made-up-case-10", {"C1", "made-up-case-1"}, set(), tmp_path)


def test_a_clustered_interval_with_no_spread_prints_n_a() -> None:
    """Every run passing gives `{n/a}`; a spread prints both ends."""
    spike = _spike()
    assert spike.score([(f"c-{i}", True) for i in range(8)]).span().endswith(" {n/a}")
    mixed = spike.score([(f"c-{i}", i < 4) for i in range(8)]).span()
    assert re.search(r"\{\d\.\d\d, \d\.\d\d\}$", mixed)


def test_every_score_on_the_page_has_the_wilson_interval_of_its_counts() -> None:
    """Each `k/n` that stands beside a range has that count's Wilson interval."""
    checked = 0
    for line in FINALS.read_text().splitlines():
        ranges = re.findall(r"\[(\d\.\d\d), (\d\.\d\d)\]", line)
        if not ranges:
            continue
        counts = re.findall(r"(?<![\w/])(\d+)/(\d+)", line)
        assert len(counts) == len(ranges), line
        for (k, n), (lo, hi) in zip(counts, ranges, strict=True):
            assert [f"{end:.2f}" for end in wilson(int(k), int(n))] == [lo, hi], line
            checked += 1
    assert checked, "the page prints its scores as k/n beside a range"


@needs_results
@needs_catalogue
def test_the_committed_page_is_what_the_generator_prints_from_the_result_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Everything above the Inputs table equals a fresh run at the committed page's date."""
    committed = FINALS.read_text()
    date = re.search(r"Generated (\d{4}-\d\d-\d\d) by", committed)
    assert date
    out = tmp_path / "FINALS.md"
    monkeypatch.setattr(sys, "argv", ["x", "--out", str(out), "--date", date[1]])
    assert _spike().main() == 0
    capsys.readouterr()
    fresh = out.read_text()
    assert fresh.split("## Inputs")[0] == committed.split("## Inputs")[0], (
        "regenerate results/public/FINALS.md"
    )
