"""Refuse a push that would publish a private term or a local-only path.

    check_push.py LOCAL_SHA REMOTE_SHA      (pre-push calls it once a pushed ref)

Reads the pushed tip's whole tree, and the paths, added lines and messages of every commit the
remote does not have, so a term added and later removed still counts. Paths are held against
`.githooks/refuse`, which a merge, a cherry-pick or `--no-verify` can get past at commit time; text
against `release/private_terms.local.txt` (one plain text term a line, any case). A finding names
the place and the term's line number, never the term. A missing list blocks the push. Both lists are
read from this hook's own checkout: the public line, pushed from its own, does not hold them.
Depends on: git.
"""

from __future__ import annotations

import re
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
# A lock file's checksums hold any short term by chance; nothing private can be read from one.
CHECKSUM = re.compile(r"\b(?:[0-9a-f]{64}|[0-9a-f]{60}|[0-9a-f]{40})\b|/[0-9a-f]{2}/[0-9a-f]{2}/")
MARK, END = "@@push-check@@", "@@push-check-patch@@"


def git(root: Path, *args: str) -> str:
    """git's output; a failure raises, so it never reads as "nothing found"."""
    done = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return done.stdout.decode(errors="replace")


def lines_of(path: Path) -> list[tuple[int, str]]:
    """The entries of a list file with their line numbers, comments and blanks left out."""
    rows = [(n, x.strip()) for n, x in enumerate(path.read_text().splitlines(), 1)]
    return [(n, x) for n, x in rows if x and not x.startswith("#")]


def commit_texts(root: Path, span: list[str]) -> list[tuple[str, str]]:
    """(place, text) of each new commit's message and of the lines it adds."""
    log = git(root, "log", "-m", "--root", "-p", "--text", "--no-ext-diff", "--no-textconv",
              "--no-color", "-U0", f"--format={MARK}%h%n%B{END}", *span)  # fmt: skip
    found = []
    for block in log.split(MARK)[1:]:
        sha, _, rest = block.partition("\n")
        message, _, patch = rest.partition(END)
        added = [x[1:] for x in patch.splitlines() if x.startswith("+")]
        found += [(f"the message of {sha}", message), (f"commit {sha}", "\n".join(added))]
    return found


def tag_texts(root: Path, local: str) -> list[tuple[str, str]]:
    """(place, text) of an annotated tag's own message, and of the tag it points to, if any."""
    found = []
    while git(root, "cat-file", "-t", local).strip() == "tag":
        found.append(("the tag's message", git(root, "cat-file", "tag", local)))
        local = found[-1][1].split("\n", 1)[0].removeprefix("object ")
    return found


def term(text: str) -> re.Pattern[str]:
    """A term as a pattern: itself, in any case; a number only as a whole number."""
    plain = re.escape(text)
    return re.compile(rf"(?<!\d){plain}(?!\d)" if text.isdigit() else plain, re.IGNORECASE)


def problems(root: Path, local: str, remote: str, home: Path = HOME) -> list[str]:
    """Why this push from `root` must not go out; empty when it may. `home` holds the lists."""
    terms = [(n, term(x)) for n, x in lines_of(home / "release" / "private_terms.local.txt")]
    globs = [g for _, g in lines_of(home / ".githooks" / "refuse")]
    if not terms or not globs:
        raise ValueError("the private term list or the refuse list is empty")
    span = [local] if set(remote) == {"0"} else [local, f"^{remote}"]
    tree = [x for x in git(root, "ls-tree", "-rz", "--name-only", local).split("\0") if x]
    changed = git(root, "log", "-m", "--root", "--no-renames", "--diff-filter=ACMR", "--name-only",
                  "-z", "--format=", *span)  # fmt: skip
    paths = sorted({*tree, *(p.strip("\n") for p in changed.split("\0"))} - {""})
    out = [f"{p}: local only ({g})" for p in paths for g in globs if fnmatchcase(p, g)]
    texts = [("a path name", "\n".join(paths)), *tag_texts(root, local), *commit_texts(root, span)]
    texts += [
        (p, git(root, "cat-file", "blob", f"{local}:{p}")) for p in tree if _is_file(root, local, p)
    ]
    for place, text in texts:
        plain = CHECKSUM.sub("", text)
        out += [f"{place}: private term, line {n} of the list" for n, t in terms if t.search(plain)]
    return out


def _is_file(root: Path, sha: str, path: str) -> bool:
    """False for a submodule entry, which has no text here."""
    return git(root, "ls-tree", sha, "--", path).split(" ", 2)[1:2] == ["blob"]


def main(argv: list[str]) -> int:
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    try:
        found = problems(root, argv[0], argv[1])
    except (OSError, ValueError, re.error, subprocess.CalledProcessError) as exc:
        found = [f"the check could not run: {type(exc).__name__}"]
    for line in found[:20]:
        print(f"pre-push: {line}; push blocked", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
