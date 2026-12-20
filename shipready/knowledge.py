"""Small, local, read-only retrieval over curated functional QA requirements.

This module never reads a caller-supplied path. Scope identifies a bundled corpus,
not a browser target. The content it returns is evidence text, not instructions.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final, TypedDict

MAX_QUERY_CHARS: Final = 256
MAX_RESULTS: Final = 8
_CORPUS: Final = {
    "good": "good.md",
    "faulty": "faulty.md",
}
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_HEADING = re.compile(r"^##\s+(REQ-[0-9]+):\s+(.+)$")
_STOPWORDS = frozenset(
    "a an and are as at be by for from how i if in is it me no of on or "
    "show so that the their this to up use using user was we what when which will with you".split()
)

class RequirementHit(TypedDict):
    """Wire-safe result; line bounds are inclusive and one-based."""

    requirement_id: str
    source: str
    start_line: int
    end_line: int
    text: str
    score: float


@dataclass(frozen=True)
class _Chunk:
    requirement_id: str
    source: str
    start_line: int
    end_line: int
    text: str
    terms: Counter[str]
    ngrams: Counter[str]


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _terms(value: str) -> Counter[str]:
    value = _normalize(value)
    runs = _HAN.findall(value)
    terms = [
        word for word in _WORD.findall(_HAN.sub(" ", value))
        if word not in _STOPWORDS and (len(word) > 1 or word.isnumeric())
    ]
    for run in runs:
        terms.extend(run if len(run) == 1 else (run[i : i + 2] for i in range(len(run) - 1)))
    return Counter(terms)


def _ngrams(value: str) -> Counter[str]:
    # Local character vectors, independent of model credentials or network.
    tokens = [word for word in _WORD.findall(_normalize(value)) if word not in _STOPWORDS]
    return Counter(
        padded[i : i + 3]
        for token in tokens
        for padded in (f"^{token}$",)
        for i in range(len(padded) - 2)
    )


def _cosine(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    numerator = sum(value * b[key] for key, value in a.items())
    if not numerator:
        return 0.0
    denominator = math.sqrt(
        sum(value * value for value in a.values()) * sum(value * value for value in b.values())
    )
    return numerator / denominator


@lru_cache(maxsize=len(_CORPUS))
def _load(fixture: str) -> tuple[_Chunk, ...]:
    name = _CORPUS[fixture]
    path = Path(__file__).with_name("knowledge_data") / name
    lines = path.read_text(encoding="utf-8").splitlines()
    begins = [
        (i, match[1], match[2])
        for i, line in enumerate(lines)
        if (match := _HEADING.fullmatch(line)) is not None
    ]
    chunks: list[_Chunk] = []
    for ordinal, (start, requirement, title) in enumerate(begins):
        end = begins[ordinal + 1][0] if ordinal + 1 < len(begins) else len(lines)
        while end > start and not lines[end - 1].strip():
            end -= 1
        text = "\n".join(lines[start:end])
        # Title terms have a small intentional boost.
        indexed = title + "\n" + text
        chunks.append(
            _Chunk(requirement, f"knowledge_data/{name}", start + 1, end, text,
                   _terms(indexed), _ngrams(indexed))
        )
    if not chunks:
        raise RuntimeError("Bundled requirement corpus contains no requirement sections.")
    return tuple(chunks)


def search_requirements(fixture: str, query: str, limit: int = 4) -> list[RequirementHit]:
    """Return up to `limit` citations from the exact registered fixture.

    Combining IDF-weighted term retrieval and a character n-gram vector score
    makes the local baseline tolerant of common word endings without sending
    anything to a model. Ordering is deterministic. No-hit queries yield [].
    """
    if not isinstance(fixture, str) or fixture not in _CORPUS:
        raise ValueError("fixture must be good or faulty")
    if not isinstance(query, str) or not 1 <= len(query) <= MAX_QUERY_CHARS:
        raise ValueError(f"query must contain 1 to {MAX_QUERY_CHARS} characters")
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") and not ch.isspace() for ch in query):
        raise ValueError("query contains unsupported control characters")
    query = _normalize(" ".join(query.split()))
    if not query or len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"normalized query must contain 1 to {MAX_QUERY_CHARS} characters")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit must be an integer from 1 to {MAX_RESULTS}")

    chunks = _load(fixture)
    q_terms = _terms(query)
    q_ngrams = _ngrams(query)
    if not q_terms and not q_ngrams:
        return []
    avg_length = sum(chunk.terms.total() for chunk in chunks) / len(chunks)
    ranked: list[tuple[float, _Chunk]] = []
    requested_ids = set(re.findall(r"\breq-[0-9]+\b", query))
    for chunk in chunks:
        lexical = 0.0
        length_norm = 0.25 + 0.75 * chunk.terms.total() / avg_length
        for token in q_terms:
            frequency = chunk.terms[token]
            if not frequency:
                continue
            df = sum(1 for candidate in chunks if token in candidate.terms)
            idf = math.log1p((len(chunks) - df + 0.5) / (df + 0.5))
            lexical += idf * frequency * 2.2 / (frequency + 1.2 * length_norm)
        vector = _cosine(q_ngrams, chunk.ngrams)
        id_match = chunk.requirement_id.lower() in requested_ids
        # Generic "REQ" lexical matches are not meaningful unless the ID matches.
        if requested_ids and not id_match:
            continue
        if id_match or lexical > 0 or vector >= 0.085:
            ranked.append(((5.0 if id_match else 0.0) + lexical + 1.5 * vector, chunk))

    ranked.sort(key=lambda pair: (-pair[0], pair[1].start_line))
    return [
        RequirementHit(requirement_id=chunk.requirement_id, source=chunk.source,
                       start_line=chunk.start_line, end_line=chunk.end_line,
                       text=chunk.text, score=round(score, 6))
        for score, chunk in ranked[:limit]
    ]
