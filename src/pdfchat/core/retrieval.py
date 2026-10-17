"""Keyword retrieval over a folder of PDFs, ported from the original command-line bot.

Phase 2 replaces this with SQLite full-text search plus embeddings.
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from pdfchat.core.engine import DocumentEngine, EngineError

log = logging.getLogger(__name__)

STOPWORDS = frozenset(
    """a an and are as at be but by can could did do does for from had has have how i if in
    into is it its me my of on or our should so than that the their them then there these they
    this to was we were what when where which who why will with would you your""".split()
)
_WORD = re.compile(r"\w+")


@dataclass(frozen=True, slots=True)
class Passage:
    path: Path
    page: int
    """One-based page number."""
    text: str
    score: int


def query_terms(question: str) -> list[str]:
    """Lower-cased search terms without stopwords; falls back to every word if none remain."""
    words = [word.lower() for word in _WORD.findall(question)]
    terms = [word for word in words if len(word) > 1 and word not in STOPWORDS]
    return list(dict.fromkeys(terms or words))


def relevant_text(text: str, terms: list[str], context: int = 2) -> str:
    """Lines mentioning any term plus ``context`` lines around them, overlaps merged."""
    lines = text.splitlines()
    windows: list[list[int]] = []
    for number, line in enumerate(lines):
        lowered = line.lower()
        if not any(term in lowered for term in terms):
            continue
        start, end = max(0, number - context), min(len(lines), number + context + 1)
        if windows and start <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], end)
        else:
            windows.append([start, end])
    return "\n\n".join("\n".join(lines[start:end]) for start, end in windows)


def score(text: str, terms: list[str]) -> int:
    lowered = text.lower()
    return sum(term in lowered for term in terms)


def search_folder(
    folder: Path, question: str, engine: DocumentEngine, *, top_n: int = 5
) -> list[Passage]:
    """Best-matching pages across every PDF directly inside ``folder``."""
    terms = query_terms(question)
    passages: list[Passage] = []
    pdfs = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    for path in pdfs:
        try:
            info = engine.open(str(path))
        except EngineError as exc:
            log.warning("Skipping %s: %s", path.name, exc)
            continue
        try:
            for page in info.pages:
                text = relevant_text(engine.page_text(info.doc_id, page.index), terms)
                if text:
                    passages.append(Passage(path, page.index + 1, text, score(text, terms)))
        finally:
            engine.close(info.doc_id)
    passages.sort(key=lambda p: (-p.score, p.path.name.lower(), p.page))
    return passages[:top_n]
