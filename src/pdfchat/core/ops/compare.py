"""Compare two documents word by word, as Acrobat's "Compare files" does.

The whole text of both documents is diffed at once (with difflib), so text that moves to the
next page because something was inserted earlier isn't reported as changed. Pages are then
paired up by the text they share, which also copes with inserted and deleted pages. Only the
pages' own content counts: comments, stamps and form field values are left out.
"""

import bisect
import difflib
import unicodedata
from collections import Counter
from itertools import groupby, zip_longest
from typing import NamedTuple

import pymupdf
from pymupdf import mupdf

from pdfchat.core.engine.errors import DocumentOpenError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.types import Rect

from . import OpContext, operation

MAX_TEXT = 240
"""Characters of changed text quoted in a change."""
AUTOJUNK_WORDS = 5000
"""Above this many words, difflib skips very common words when looking for matches (much
faster on long documents, slightly coarser)."""


class _Word(NamedTuple):
    page: int
    rect: Rect
    text: str
    key: str
    line: tuple[int, int, int]


@operation("compare.documents")
def compare_documents(ctx: OpContext, other_path: str, password: str | None = None) -> dict:
    """Compare this document (the original) with the PDF at ``other_path`` (the revision).

    Returns ``{"pages": [...], "summary": {...}}``. ``pages`` pairs the pages of both documents
    in reading order: ``{"page": int | None, "other_page": int | None, "changes": [...]}``, where
    ``None`` means a page that exists in only one of them. Each change is a dict with ``kind``
    ("inserted": only in the revision, "deleted": only in the original, or "changed"),
    ``page``/``rects``/``text`` for the original and ``other_page``/``other_rects``/``other_text``
    for the revision; rects are displayed-page coordinates, merged per line. Text that was only
    added or only removed also has an ``anchor`` (in the original) or ``other_anchor`` (in the
    revision): a thin rect where the text would be, or None. ``summary`` counts ``inserted``,
    ``deleted``, ``changed``, ``pages_changed``, ``page_count``, ``other_page_count``,
    ``words``, ``other_words`` and says whether the two are ``identical``.
    """
    other = _open(other_path, password)
    try:
        ours = [word for page in ctx.pages() for word in _words(page)]
        theirs = [word for page in other for word in _words(page)]
        return _compare(ours, theirs, ctx.doc.page_count, other.page_count)
    finally:
        other.close()


def _compare(ours: list[_Word], theirs: list[_Word], count: int, other_count: int) -> dict:
    matcher = difflib.SequenceMatcher(
        None,
        [word.key for word in ours],
        [word.key for word in theirs],
        autojunk=len(theirs) > AUTOJUNK_WORDS,
    )
    votes: Counter[tuple[int, int]] = Counter()
    changes: list[dict] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                votes[(ours[i1 + offset].page, theirs[j1 + offset].page)] += 1
        else:
            found = _changes(ours[i1:i2], theirs[j1:j2])
            if i1 == i2:  # only added: point at the spot in the original
                _anchor(found, "", ours, i1)
            if j1 == j2:  # only removed: point at the spot in the revision
                _anchor(found, "other_", theirs, j1)
            changes.extend(found)

    per_page = Counter(word.page for word in ours)
    other_per_page = Counter(word.page for word in theirs)
    pairs = _pair_pages(votes, count, other_count, per_page, other_per_page)
    index_of = {("a", a): i for i, (a, _) in enumerate(pairs) if a is not None}
    index_of.update({("b", b): i for i, (_, b) in enumerate(pairs) if b is not None})
    grouped: list[list[dict]] = [[] for _ in pairs]
    for change in changes:  # each goes with the page pair of the text it is about
        if change["kind"] == "inserted":
            index = index_of[("b", change["other_page"])]
        else:
            index = index_of[("a", change["page"])]
        page, other_page = pairs[index]
        if change["page"] is None:
            change["page"] = page
        if change["other_page"] is None:
            change["other_page"] = other_page
        grouped[index].append(change)

    kinds = Counter(change["kind"] for change in changes)
    return {
        "pages": [
            {"page": page, "other_page": other_page, "changes": grouped[index]}
            for index, (page, other_page) in enumerate(pairs)
        ],
        "summary": {
            "inserted": kinds["inserted"],
            "deleted": kinds["deleted"],
            "changed": kinds["changed"],
            "pages_changed": sum(
                1 for (page, other_page), found in zip(pairs, grouped, strict=True)
                if found or page is None or other_page is None
            ),
            "page_count": count,
            "other_page_count": other_count,
            "words": len(ours),
            "other_words": len(theirs),
            "identical": not changes and count == other_count,
        },
    }  # fmt: skip


def _changes(ours: list[_Word], theirs: list[_Word]) -> list[dict]:
    """One difference split into changes that each stay on one page of either document."""
    found = []
    mine = [list(words) for _, words in groupby(ours, key=lambda word: word.page)]
    other = [list(words) for _, words in groupby(theirs, key=lambda word: word.page)]
    for before, after in zip_longest(mine, other, fillvalue=[]):
        kind = "changed" if before and after else "deleted" if before else "inserted"
        found.append(
            {
                "kind": kind,
                "page": before[0].page if before else None,
                "rects": _line_rects(before),
                "text": _quote(before),
                "other_page": after[0].page if after else None,
                "other_rects": _line_rects(after),
                "other_text": _quote(after),
                "anchor": None,
                "other_anchor": None,
            }
        )
    return found


def _anchor(changes: list[dict], side: str, words: list[_Word], index: int) -> None:
    """Point ``changes`` at the place in one document where the other has extra text: a thin
    mark before the word that follows, or after the word before when that one ends a page."""
    if not words:
        return
    after = index > 0 and (index == len(words) or words[index].page != words[index - 1].page)
    word = words[index - 1] if after else words[index]
    x = word.rect[2] if after else word.rect[0]
    for change in changes:
        change[f"{side}page"] = word.page
        change[f"{side}anchor"] = (x - 1, word.rect[1], x + 1, word.rect[3])


def _pair_pages(
    votes: Counter, count: int, other_count: int, per_page: Counter, other_per_page: Counter
) -> list[tuple[int | None, int | None]]:
    """Pair pages in order: first the pairs that share the most text, then the pages in
    between by position; pages left over exist in only one document."""
    anchors: list[tuple[int, int]] = []
    used, other_used = set(), set()
    for (page, other_page), shared in votes.most_common():
        smaller = min(per_page[page], other_per_page[other_page])
        if shared < 2 or shared < 0.1 * smaller or page in used or other_page in other_used:
            continue
        index = bisect.bisect(anchors, (page, other_page))
        if index and anchors[index - 1][1] > other_page:
            continue
        if index < len(anchors) and anchors[index][1] < other_page:
            continue
        anchors.insert(index, (page, other_page))
        used.add(page)
        other_used.add(other_page)
    pairs: list[tuple[int | None, int | None]] = []
    last, other_last = -1, -1
    for page, other_page in [*anchors, (count, other_count)]:
        pairs.extend(zip_longest(range(last + 1, page), range(other_last + 1, other_page)))
        if page < count:
            pairs.append((page, other_page))
        last, other_last = page, other_page
    return pairs


def _words(page: pymupdf.Page) -> list[_Word]:
    try:
        found = page.get_text("words", textpage=_content_text(page), sort=False)
        matrix = pymupdf.Identity  # MuPDF already placed them on the page as displayed
    except (AttributeError, TypeError, RuntimeError):  # fall back to everything on the page
        found = page.get_text("words", sort=False)
        matrix = page.rotation_matrix
    words = []
    for x0, y0, x1, y1, text, block, line, _ in found:
        r = pymupdf.Rect(x0, y0, x1, y1) * matrix
        key = unicodedata.normalize("NFKC", text)
        words.append(
            _Word(page.number, (r.x0, r.y0, r.x1, r.y1), text, key, (page.number, block, line))
        )
    return words


def _content_text(page: pymupdf.Page) -> pymupdf.TextPage:
    """The text of the page's own content, without annotations and form fields."""
    fz_page = page.this if isinstance(page.this, mupdf.FzPage) else page.this.super()
    stext = mupdf.FzStextPage(mupdf.fz_bound_page(fz_page))
    device = mupdf.fz_new_stext_device(stext, mupdf.FzStextOptions(pymupdf.TEXTFLAGS_WORDS))
    try:
        mupdf.fz_run_page_contents(fz_page, device, mupdf.FzMatrix(), mupdf.FzCookie())
    finally:
        mupdf.fz_close_device(device)
    text = pymupdf.TextPage(stext)
    text.parent = page
    return text


def _line_rects(words: list[_Word]) -> list[Rect]:
    rects = []
    for _, group in groupby(words, key=lambda word: word.line):
        boxes = [word.rect for word in group]
        rects.append((min(b[0] for b in boxes), min(b[1] for b in boxes),
                      max(b[2] for b in boxes), max(b[3] for b in boxes)))  # fmt: skip
    return rects


def _quote(words: list[_Word]) -> str:
    text = " ".join(word.text for word in words)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1].rstrip() + "…"


def _open(path: str, password: str | None) -> pymupdf.Document:
    try:
        doc = pymupdf.open(path)
    except (RuntimeError, OSError, ValueError, pymupdf.FileNotFoundError) as exc:
        raise DocumentOpenError(f"Can't open {path}: {exc}") from None
    if not doc.is_pdf:
        doc.close()
        raise DocumentOpenError(f"Not a PDF file: {path}")
    if doc.needs_pass:
        if password is None:
            doc.close()
            raise PasswordRequired(f"{path} is password protected")
        if not doc.authenticate(password):
            doc.close()
            raise InvalidPassword(f"Wrong password for {path}")
    return doc
