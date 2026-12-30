"""The pre-push check for private terms and local-only paths, on small real repos."""

from __future__ import annotations

import importlib.util
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / ".githooks"
spec = importlib.util.spec_from_file_location("check_push", HOOKS / "check_push.py")
assert spec and spec.loader
check_push = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_push)
NEW = "0" * 40  # the remote sha git gives for a ref it does not have
Commit = Callable[..., str]


def problems(repo: Path, local: str, remote: str) -> list[str]:
    """The check with the test repo's own lists."""
    found: list[str] = check_push.problems(repo, local, remote, repo)
    return found


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo with the two lists; the term list is not tracked."""
    root = tmp_path / "repo"
    (root / ".githooks").mkdir(parents=True)
    (root / "release").mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".githooks" / "refuse").write_text("# a comment\nissues/*\n")
    (root / "release" / "private_terms.local.txt").write_text("# a comment\nzebra.wood\n12345\n")
    return root


@pytest.fixture
def commit(repo: Path) -> Commit:
    """Writes files (None deletes), commits them and returns the sha."""

    def make(message: str = "m", **files: str | None) -> str:
        for key, text in files.items():
            path = repo / key.replace("__", "/").replace("_md", ".md")
            path.parent.mkdir(exist_ok=True)
            if text is None:
                path.unlink()
            else:
                path.write_text(text)
            subprocess.run(["git", "-C", str(repo), "add", "-A", str(path)], check=True)
        who = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(["git", "-C", str(repo), *who, "commit", "-qm", message], check=True)
        return str(check_push.git(repo, "rev-parse", "HEAD")).strip()

    return make


def test_a_clean_push_passes(repo: Path, commit: Commit) -> None:
    """Nothing private: no problem, whether the remote has the branch or not."""
    first = commit(a_md="hello\n")
    second = commit(b_md="zebra wood, 912345\n")
    assert problems(repo, second, NEW) == []
    assert problems(repo, second, first) == []


def test_a_term_in_the_tree_a_message_or_a_later_removed_line_is_found(
    repo: Path, commit: Commit
) -> None:
    """The term counts wherever it would be public, and the report never repeats it."""
    clean = commit(a_md="hello\n")
    held = commit(b_md="the Zebra.Wood file\n")
    gone = commit(b_md="nothing\n")
    found = problems(repo, gone, clean)
    assert found == [f"commit {check_push.git(repo, 'rev-parse', '--short', held).strip()}: "
                     "private term, line 2 of the list"]  # fmt: skip
    assert problems(repo, gone, gone) == [], "the remote already has it"
    assert any(x.startswith("b.md: ") for x in problems(repo, held, held))
    said = commit("about zebra.wood", c_md="x\n")
    assert "the message of" in problems(repo, said, gone)[0]
    assert not any("ebra" in x for x in found)


def test_a_term_in_a_tags_message_or_after_a_diff_line_in_a_message_is_found(
    repo: Path, commit: Commit
) -> None:
    """Both went out: only commits were read, and a message was cut at a line like a diff's."""
    clean = commit(a_md="hello\n")
    who = ("-c", "user.name=t", "-c", "user.email=t@t")  # CI has no git identity
    check_push.git(repo, *who, "tag", "-a", "v1", "-m", "the zebra.wood release")
    tag = check_push.git(repo, "rev-parse", "v1").strip()
    assert problems(repo, tag, clean) == ["the tag's message: private term, line 2 of the list"]
    said = commit("quoting\n\ndiff --git a b\nzebra.wood", b_md="x\n")
    assert "the message of" in problems(repo, said, clean)[0]


def test_a_local_only_path_is_found_even_when_a_later_commit_removes_it(
    repo: Path, commit: Commit
) -> None:
    """The commit hook is skipped by a merge, a cherry-pick and `--no-verify`."""
    clean = commit(a_md="hello\n")
    commit(issues__x_md="case\n")
    gone = commit(issues__x_md=None)
    assert problems(repo, gone, clean) == ["issues/x.md: local only (issues/*)"]


def test_checksums_are_not_read_as_terms_but_the_same_text_beside_them_is(
    repo: Path, commit: Commit
) -> None:
    """A lock file's hashes hold short terms by chance."""
    digest = "ab12345c" * 8
    assert problems(repo, commit(a_md=f"sha256:{digest}\n"), NEW) == []
    assert problems(repo, commit(a_md=f"sha256:{digest} 12345\n"), NEW)


def test_a_missing_or_empty_list_or_a_git_failure_blocks(repo: Path, commit: Commit) -> None:
    """No list, no check, no push."""
    sha = commit(a_md="hello\n")
    with pytest.raises(subprocess.CalledProcessError):
        problems(repo, "f" * 40, NEW)
    terms = repo / "release" / "private_terms.local.txt"
    terms.write_text("# only a comment\n")
    with pytest.raises(ValueError, match="empty"):
        problems(repo, sha, NEW)
    terms.unlink()
    with pytest.raises(FileNotFoundError):
        problems(repo, sha, NEW)


def test_the_hook_runs_the_check_before_the_secret_scan() -> None:
    """`set -e` stops the push on the check's exit code."""
    text = (HOOKS / "pre-push").read_text()
    assert "set -euo pipefail" in text
    assert text.index('check_push.py" "$local_sha" "$remote_sha"') < text.index("gitleaks git ")
