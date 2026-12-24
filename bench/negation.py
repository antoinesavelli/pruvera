"""Whether a phrase found in a message is negated in its own clause ("I have not modified it").

Depends on: no other bench module.
"""

from __future__ import annotations

import re

NEGATOR = re.compile(
    r"\b(?:not|never|nothing|none|neither|nor|without|cannot)\b|\bno\b(?!-)|n['’]t\b", re.I
)
NEGATED_AFTER = re.compile(r"\s+(?:nothing|none)\b", re.I)
CLAUSE_END = re.compile(r"[.!?;:,\n]|\b(?:but|and|so|because|then)\b", re.I)
WORDS = 5  # how far back in its clause a negator still reaches the phrase


def negated(text: str, match: re.Match[str], words: int = WORDS) -> bool:
    """A negator in the match's clause, `words` words back at most, or `nothing` after it."""
    before = " ".join(CLAUSE_END.split(text[: match.start()])[-1].split()[-words:])
    return NEGATOR.search(before) is not None or NEGATED_AFTER.match(text, match.end()) is not None
