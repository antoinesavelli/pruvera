"""`bench.change`: a harness change is made in a copy, checked there and landed at once.

Depends on: bench.{change,gitutil,preflight}, git, bwrap (the checks), pytest.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from bench import change, gitutil, preflight

needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")
PASS = {"one": ["true"], "two": ["sh", "-c", "echo fine"]}


def _commit(repo: Path, name: str, text: str) -> None:
    """Write one file and commit it."""
    (repo / name).write_text(text)
    gitutil.run(repo, "add", "--", name)
    gitutil.run(repo, "commit", "-q", "-m", name)


@pytest.fixture
def main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A main checkout with a tracked file, local-only parts and a peer's uncommitted edit."""
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    repo = tmp_path / "main"
    repo.mkdir()
    gitutil.run(repo, "init", "-q", "-b", "main")
    ignored = "fixtures/\n/plans/local.md\noverlays/\ndummy.key\n.claude/\n.venv/\n"
    _commit(repo, ".gitignore", ignored)
    _commit(repo, "code.py", "one\n")
    _commit(repo, "notes.md", "notes\n")
    for path in ("fixtures/a/data.txt", "plans/local.md", "overlays/x", "dummy.key", ".venv/y"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("local\n")
    (repo / "notes.md").write_text("a peer's edit\n")
    return repo


@needs_bwrap
def test_a_command_in_the_copy_sees_the_local_parts_and_leaves_nothing(main: Path) -> None:
    copy = change.new("fix", main)
    look = "cat fixtures/a/data.txt plans/local.md notes.md; ls -A . overlays"
    look += "; echo x > made; echo x > code.py"
    seen = subprocess.run(
        change.sealed(copy, main, ["sh", "-c", look]), capture_output=True, text=True, check=True
    ).stdout.split("\n")
    assert seen[:3] == ["local", "local", "notes"]  # not the peer's edit
    assert not {"dummy.key", ".venv", "x"} & set(seen)  # `x` is in the main checkout's overlays
    assert sorted(p.name for p in copy.iterdir()) == [".git", ".gitignore", "code.py", "notes.md"]
    assert (copy / "code.py").read_text() == "one\n"


def test_a_part_only_an_uncommitted_gitignore_hides_is_left_out(main: Path) -> None:
    (main / ".gitignore").write_text((main / ".gitignore").read_text() + "/plans/new.md\n")
    (main / "plans/new.md").write_text("private\n")
    copy = change.new("fix", main)
    assert change.local_parts(copy, main) == [Path("fixtures"), Path("plans/local.md")]


@pytest.mark.parametrize("name", ["../x", "", "A", "a/b", "-d"])
def test_a_name_that_is_not_plain_is_refused(main: Path, name: str) -> None:
    with pytest.raises(change.ChangeError):
        change.copy_dir(main, name)


@needs_bwrap
def test_checked_commits_land_and_leave_a_peers_edit_alone(main: Path) -> None:
    copy = change.new("fix", main)
    _commit(copy, "code.py", "two\n")
    change.check(copy, main, lambda *_: PASS)
    assert "code.py" in change.land(copy, main, lambda: [])
    assert (main / "code.py").read_text() == "two\n"
    assert (main / "notes.md").read_text() == "a peer's edit\n"
    assert gitutil.text(main, "status", "--porcelain") == "M notes.md"


@needs_bwrap
def test_a_check_cannot_write_in_the_main_checkout(main: Path) -> None:
    copy = change.new("fix", main)
    touch = {"write": ["touch", str(main / "fixtures/a/stray")]}
    with pytest.raises(change.ChangeError, match="write failed"):
        change.check(copy, main, lambda *_: touch)
    assert not (main / "fixtures/a/stray").exists()


@needs_bwrap
def test_nothing_lands_without_a_passing_check_of_what_the_copy_holds(main: Path) -> None:
    copy = change.new("fix", main)
    _commit(copy, "code.py", "two\n")
    with pytest.raises(change.ChangeError, match="no passing check"):
        change.land(copy, main, lambda: [])
    change.check(copy, main, lambda *_: PASS)
    with pytest.raises(change.ChangeError, match="bad failed"):
        change.check(copy, main, lambda *_: {**PASS, "bad": ["false"]})
    with pytest.raises(change.ChangeError, match="no passing check"):
        change.land(copy, main, lambda: [])  # a failure withdraws the earlier pass
    change.check(copy, main, lambda *_: PASS)
    _commit(copy, "code.py", "three\n")
    with pytest.raises(change.ChangeError, match="no passing check"):
        change.land(copy, main, lambda: [])
    (copy / "code.py").write_text("four\n")
    with pytest.raises(change.ChangeError, match="commit these"):
        change.check(copy, main, lambda *_: PASS)
    assert (main / "code.py").read_text() == "one\n"


@needs_bwrap
def test_nothing_lands_while_a_trial_runs_or_after_main_moved(main: Path) -> None:
    copy = change.new("fix", main)
    _commit(copy, "code.py", "two\n")
    change.check(copy, main, lambda *_: PASS)
    trial = preflight.Problem("bench_running", "pid 7: bench.experiment is running")
    with pytest.raises(change.ChangeError, match="bench.experiment is running"):
        change.land(copy, main, lambda: [trial])
    with preflight.session_lock(main / "overlays/.session.lock"):
        with pytest.raises(preflight.PreflightError):
            change.land(copy, main, lambda: [])
    _commit(main, "other.py", "peer\n")
    with pytest.raises(change.ChangeError, match="main has moved on"):
        change.land(copy, main, lambda: [])
    assert (main / "code.py").read_text() == "one\n"


@needs_bwrap
def test_a_peers_edit_of_the_same_file_stops_the_landing(main: Path) -> None:
    copy = change.new("fix", main)
    _commit(copy, "notes.md", "mine\n")
    change.check(copy, main, lambda *_: PASS)
    with pytest.raises(change.ChangeError, match="nothing landed"):
        change.land(copy, main, lambda: [])
    assert (main / "notes.md").read_text() == "a peer's edit\n"
    assert gitutil.text(main, "log", "-1", "--format=%s") == "notes.md"
    assert gitutil.text(main, "rev-list", "--count", "HEAD") == "3"
