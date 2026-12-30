"""spikes/m5_cite_backfill.py: the two-tree rule (C2), commit at a time, C1's uncheckable places.

Depends on: spikes/m5_cite_backfill.py, open_grade, git, tar. Every repo is synthetic.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
T1, T2 = 1_700_000_000, 1_700_100_000  # seconds: the first commit, then the move


@pytest.fixture
def mod(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setattr(sys, "path", [*sys.path])
    spec = importlib.util.spec_from_file_location(
        "m5_cite_backfill", ROOT / "spikes" / "m5_cite_backfill.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # a dataclass needs its module registered
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, when: int, *args: str) -> None:
    stamp = f"@{when} +0000"
    env = {
        "PATH": os.environ["PATH"], "HOME": str(repo), "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t", "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp,
    }  # fmt: skip
    subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, check=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """a.py defines alpha on line 3 at T1; at T2 it is renamed to b.py."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, T1, "init", "-q", "-b", "main")
    (r / "a.py").write_text("import os\n\ndef alpha():\n    return 1\n")
    _git(r, T1, "add", "a.py")
    _git(r, T1, "commit", "-q", "-m", "one")
    _git(r, T2, "mv", "a.py", "b.py")
    _git(r, T2, "commit", "-q", "-m", "move")
    return r


def test_commit_at_picks_the_commit_before_the_time(mod: ModuleType, repo: Path) -> None:
    first = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--max-parents=0", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert mod.commit_at(repo, (T1 + 10) * 1000) == first
    assert mod.commit_at(repo, (T1 - 10) * 1000) is None


def test_a_citation_valid_then_but_moved_since_counts_as_valid(
    mod: ModuleType, repo: Path, tmp_path: Path
) -> None:
    then = mod.unpack(repo, mod.commit_at(repo, (T1 + 10) * 1000), tmp_path / "cache")
    [(_, now_only)] = mod.check_answer("alpha is defined in `a.py:3`.", [repo])
    [(_, both)] = mod.check_answer("alpha is defined in `a.py:3`.", [then, repo])
    assert now_only == "fabricated"
    assert both == "valid"


def test_a_citation_wrong_in_both_trees_is_fabricated(
    mod: ModuleType, repo: Path, tmp_path: Path
) -> None:
    then = mod.unpack(repo, mod.commit_at(repo, (T1 + 10) * 1000), tmp_path / "cache")
    statuses = [
        s for _, s in mod.check_answer("alpha is in `c.py:3`; also `b.py:40`.", [then, repo])
    ]
    assert statuses == ["fabricated", "fabricated"]


def test_a_cited_line_without_the_claim_is_a_mismatch(mod: ModuleType, repo: Path) -> None:
    [(_, status)] = mod.check_answer("zebra is defined in `b.py:1`.", [repo])
    assert status == "mismatch"


def test_unpack_reuses_the_tree_and_leaves_the_repo_untouched(
    mod: ModuleType, repo: Path, tmp_path: Path
) -> None:
    commit = mod.commit_at(repo, (T2 + 10) * 1000)
    first = mod.unpack(repo, commit, tmp_path / "cache")
    assert (first / "b.py").is_file()
    assert mod.unpack(repo, commit, tmp_path / "cache") == first
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    )
    assert status.stdout == ""


def test_a_scratch_directory_is_uncheckable(mod: ModuleType, tmp_path: Path) -> None:
    answer = mod.Answer(
        "s1", "qwen3.6:27b-64k", "/tmp/dedit-x/repo", 1_800_000_000_000, "see `a.py:3`"
    )
    row, checked = mod.row_for(answer, tmp_path / "cache")
    assert row["checkable"] is False and row["worst"] == "none" and checked == []
    assert "s1" not in str(row) and len(row["id"]) == 16


def test_rows_carry_no_text(mod: ModuleType, tmp_path: Path) -> None:
    answer = mod.Answer("s2", "m", "/tmp/x", 0, "a secret sentence about `a.py:3`")
    row, _ = mod.row_for(answer, tmp_path / "cache")
    words = {"on", "off", "scratch", "repo", "dedit", "other", "none", *mod.STATUSES}
    assert all(not isinstance(v, str) or v in words or len(v) == 16 for v in row.values())
