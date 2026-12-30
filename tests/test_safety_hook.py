"""The commit-msg hook: a safety test changes only in its own commit, with the owner's approval.

Depends on: .githooks/commit-msg and .githooks/safety-tests; git.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / ".githooks"
_loader = importlib.machinery.SourceFileLoader("commit_msg_hook", str(HOOKS / "commit-msg"))
_spec = importlib.util.spec_from_loader("commit_msg_hook", _loader)
assert _spec is not None
hook = importlib.util.module_from_spec(_spec)
_loader.exec_module(hook)

GATE = "tests/test_gate.py"
STRICT = "def test_a():\n    assert cleared == 0\n"
LOOSE = STRICT.replace("== 0", "<= 2")
APPROVED = "tests: loosen\n\nSafety-Test-Approved: owner, 'set it', 2026-12-27"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with the real hook installed and one strict safety test committed."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    (tmp_path / ".githooks").mkdir()
    for name in ("commit-msg", "safety-tests"):
        shutil.copy(HOOKS / name, tmp_path / ".githooks" / name)
    for args in (
        ("init", "-q"),
        ("config", "user.name", "t"),
        ("config", "user.email", "t@example.invalid"),
        ("config", "core.hooksPath", ".githooks"),
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    assert _commit(tmp_path, "init", {GATE: STRICT, "bench/gate.py": "x = 1\n"}).returncode == 0
    return tmp_path


def _commit(repo: Path, message: str, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    return subprocess.run(
        ["git", "commit", "-qm", message], cwd=repo, capture_output=True, text=True
    )


def test_a_safety_test_loosened_inside_another_change_is_refused(
    repo: Path,
) -> None:
    done = _commit(repo, APPROVED, {GATE: LOOSE, "bench/gate.py": "x = 2\n"})
    assert done.returncode == 1 and "commit of its own" in done.stderr


def test_a_safety_test_changed_alone_needs_the_approval_line(repo: Path) -> None:
    done = _commit(repo, "tests: loosen", {GATE: LOOSE})
    assert done.returncode == 1 and "ask the owner" in done.stderr
    assert _commit(repo, APPROVED, {}).returncode == 0


def test_adding_a_test_is_free_but_adding_a_skip_is_not(repo: Path) -> None:
    more = STRICT + "\n\ndef test_b():\n    assert True\n"
    assert _commit(repo, "feat", {GATE: more, "bench/gate.py": "x = 3\n"}).returncode == 0
    assert _commit(repo, "fix", {GATE: "import pytest\npytest.skip()\n" + more}).returncode == 1


def test_the_list_of_safety_tests_is_protected_too(repo: Path) -> None:
    assert _commit(repo, "tidy", {".githooks/safety-tests": "# none\n"}).returncode == 1


def test_every_listed_safety_test_exists() -> None:
    listed = hook.protected((HOOKS / "safety-tests").read_text(encoding="utf-8"))
    assert [path for path in sorted(listed) if not (ROOT / path).is_file()] == []


def test_no_commit_since_the_hook_arrived_got_round_it() -> None:
    """Catches --no-verify: every later commit that touches a safety test follows the same rule."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout, so there is no history to read")
    born = hook.git(
        ROOT, "log", "--diff-filter=A", "--format=%H", "--", ".githooks/commit-msg"
    ).split()
    if not born:
        pytest.skip("the hook is not committed in this history")
    safety = hook.protected((HOOKS / "safety-tests").read_text(encoding="utf-8"))
    later = hook.git(
        ROOT, "log", "--no-merges", "--format=%H", f"{born[-1]}..HEAD", "--", *sorted(safety)
    )
    bad = {}
    for sha in later.split():
        message = hook.git(ROOT, "log", "-1", "--format=%B", sha)
        why = hook.refusal(ROOT, ["diff", f"{sha}~1", sha], message, safety)
        if why:
            bad[sha[:8]] = why
    assert bad == {}
