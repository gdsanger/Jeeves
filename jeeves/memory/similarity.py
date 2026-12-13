"""When two facts say the same thing, and which facts are not worth remembering (ADR 0050).

Pure functions, no database and no model call. ``jeeves.memory.service`` decides what to do
with a match; this module only measures.

- Embeddings (BGE-M3) are the first measure: cosine similarity of two stored vectors of the
  same model.
- Words are the fallback, used when one side has no vector (embedding host down, older fact):
  the share of the shorter fact's significant words that the longer one contains. Two words
  match when equal, or when one is a prefix of the other and both have at least four letters
  ("uvicorn" / "UvicornWorker"). Fewer than three shared words never match, so short facts
  are not lumped together.
- A fact about newsletters, advertising or marketing mail is low value: who sends Christian
  promotions is no durable knowledge. Code refuses it, whatever a model proposes.
"""

from __future__ import annotations

import math
import re

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_WORD = re.compile(r"\w+")
MIN_SHARED_WORDS = 3
MIN_PREFIX = 4

# Words that carry no meaning of their own here. "christian" is the subject of most facts.
STOPWORDS = frozenset(
    """
    a an and are as at be by for from has have in is it of on or the to with
    christian der die das dem den des ein eine einer eines einem einen und oder ist sind
    war hat haben auf aus bei mit nach von vom zu zum zur im in an am als auch für fuer
    über ueber unter wird werden sich sein seine seiner seinen ihr ihre er sie es nicht
    noch nur so wie wo was wenn dass daß bzw usw immer
    """.split()
)

_LOW_VALUE = re.compile(
    r"\b(newsletter|werbe|werbung|marketing|spam|gutschein|promo|rabatt|mailing)",
    re.IGNORECASE,
)


def words(text: str) -> set[str]:
    """Significant words of a fact; mail addresses stay one word."""
    low = str(text or "").lower()
    found = set(_EMAIL.findall(low))
    rest = _EMAIL.sub(" ", low)
    found.update(w for w in _WORD.findall(rest) if len(w) >= 2 and w not in STOPWORDS)
    return found


def _matches(word: str, others: set[str]) -> bool:
    if word in others:
        return True
    if len(word) < MIN_PREFIX:
        return False
    return any(
        len(other) >= MIN_PREFIX and (other.startswith(word) or word.startswith(other))
        for other in others
    )


def word_similarity(a: str, b: str) -> float:
    """Share (0..1) of the shorter fact's words found in the other one."""
    if " ".join(str(a).lower().split()) == " ".join(str(b).lower().split()):
        return 1.0
    wa, wb = words(a), words(b)
    small, large = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if not small:
        return 0.0
    shared = sum(1 for word in small if _matches(word, large))
    if shared < MIN_SHARED_WORDS:
        return 0.0
    return shared / len(small)


def cosine(u, v) -> float:
    if u is None or v is None:
        return 0.0
    u, v = [float(x) for x in u], [float(x) for x in v]
    if len(u) != len(v):
        return 0.0
    dot = sum(x * y for x, y in zip(u, v, strict=True))
    norm = math.sqrt(sum(x * x for x in u)) * math.sqrt(sum(y * y for y in v))
    return dot / norm if norm else 0.0


def richness(text: str) -> int:
    """How much a fact says: its significant words. Punctuation or a rephrasing with the same
    number of words is no reason to replace a fact a person already saw."""
    return len(words(text))


def low_value_reason(text: str) -> str:
    """``"newsletter"`` for facts about promotions and marketing mail, else ``""``."""
    return "newsletter" if _LOW_VALUE.search(str(text or "")) else ""
