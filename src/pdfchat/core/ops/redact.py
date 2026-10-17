"""Redaction: mark areas, find sensitive text, remove marked content for good, and sanitize.

Marks are standard Redact annotations, so marks made elsewhere are applied too. Applying them
and sanitizing remove content from the document, and also make the next in-place save rewrite
the whole file: an incremental save would keep the removed content in the earlier revision.
"""

import contextlib
import re
from collections.abc import Callable, Iterable

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Annotation, Rect

from . import OpContext, operation
from .decorate import remove_optional_content

FILLS = {"black": (0.0, 0.0, 0.0), "white": (1.0, 1.0, 1.0), "none": None}
"""Box drawn where content was removed."""

LINE_ART = {
    "covered": pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
    "touched": pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
    "none": pymupdf.PDF_REDACT_LINE_ART_NONE,
}
"""Which drawings to remove: those inside a mark, also those overlapping one, or none."""

KEPT_ANNOTATIONS = {
    pymupdf.PDF_ANNOT_LINK,
    pymupdf.PDF_ANNOT_WIDGET,
    pymupdf.PDF_ANNOT_REDACT,
    pymupdf.PDF_ANNOT_POPUP,
}
"""Annotation types that aren't comments (popups go with the comment they belong to)."""

_SPACE = r"[^\S\n]+"  # whitespace within a block; blocks are separated by newlines
_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
PATTERNS: dict[str, str] = {
    "email": r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}",
    "credit_card": r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])",
    "iban": r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b",
    "ssn": r"(?<![\d-])(?!000|666|9\d\d)\d{3}([- ])(?!00)\d{2}\1(?!0000)\d{4}(?![\d-])",
    "phone": (
        r"(?<![\w+])(?:\+\d{1,3}(?:[ .-]?\(\d{1,4}\))?(?:[ .-]?\d{1,4}){2,5}"
        r"|\(\d{2,5}\)[ .-]?\d{3,4}[ .-]?\d{3,4}|\d{3}[.-]\d{3}[.-]\d{4}|\d{3} \d{3} \d{4}"
        r"|0\d{1,4}[ /-]\d{3,8}(?:[ -]\d{2,6})?)(?!\w)"
    ),
    "date": (
        rf"(?<!\w)(?:\d{{4}}-\d{{1,2}}-\d{{1,2}}|\d{{1,2}}[/.-]\d{{1,2}}[/.-](?:\d{{4}}|\d{{2}})"
        rf"|\d{{1,2}}(?:st|nd|rd|th)?\.?{_SPACE}{_MONTH},?{_SPACE}\d{{4}}"
        rf"|{_MONTH}{_SPACE}\d{{1,2}}(?:st|nd|rd|th)?,?{_SPACE}\d{{4}})(?!\w)"
    ),
}
"""Patterns redact.find knows, in priority order when matches overlap."""


@operation("redact.mark", mutates=True, undo="custom", label="Mark for redaction")
def mark(
    ctx: OpContext,
    page: int | None = None,
    rects: list[Rect] | None = None,
    *,
    areas: dict[int, list[Rect]] | None = None,
) -> list[Annotation]:
    """Mark areas for redaction: ``rects`` on ``page``, and/or ``areas`` as {page: rects}.
    Nothing is removed until redact.apply. Returns the new marks."""
    targets = {number: list(boxes) for number, boxes in (areas or {}).items()}
    if page is not None:
        targets.setdefault(page, []).extend(rects or [])
    created: list[tuple[int, int]] = []
    marks = []
    for number in sorted(targets):
        p = ctx.page(number)
        for rect in targets[number]:
            annot = _add_mark(ctx, p, rect)
            if annot is not None:
                created.append((number, annot.xref))
                marks.append(_describe(ctx, p, annot))
    if not created:
        raise EngineError("Nothing to mark: the areas are empty or off the page")
    ctx.on_undo(lambda c: _delete_marks(c, created))
    return marks


@operation("redact.unmark", mutates=True, undo="custom", label="Remove redaction mark")
def unmark(ctx: OpContext, marks: list[tuple[int, Rect]]) -> int:
    """Remove pending marks given as (page, rect) pairs, as redact.list reports them."""
    removed: list[tuple[int, Rect, tuple | None]] = []
    for number, rect in marks:
        p = ctx.page(number)
        annot = _find_mark(ctx, p, rect)
        if annot is not None:
            removed.append((number, ctx.to_display(p, annot.rect), _fill(annot)))
            p.delete_annot(annot)
    if not removed:
        raise EngineError("Those redaction marks no longer exist")
    ctx.on_undo(lambda c: [_add_mark(c, c.page(n), r, fill) for n, r, fill in removed])
    return len(removed)


@operation("redact.list")
def list_marks(ctx: OpContext, page: int | None = None) -> list[Annotation]:
    """Pending redaction marks, page by page."""
    return [
        _describe(ctx, p, annot)
        for p in ctx.pages(page)
        for annot in p.annots(types=(pymupdf.PDF_ANNOT_REDACT,))
    ]


@operation("redact.find")
def find(
    ctx: OpContext,
    terms: Iterable[str] = (),
    patterns: Iterable[str] = (),
    *,
    case_sensitive: bool = False,
    whole_words: bool = False,
    pages: list[int] | None = None,
    max_hits: int = 2000,
) -> list[dict]:
    """Find text to redact: literal ``terms`` and named ``patterns`` (see :data:`PATTERNS`).

    Returns dicts with "page", "rects" (one per line the match spans), "text" and "kind" (the
    pattern name, or "text" for a term), in reading order. Overlapping matches count once.
    """
    wanted = set(patterns)
    if unknown := wanted - set(PATTERNS):
        raise EngineError(f"Unknown patterns: {', '.join(sorted(unknown))}")
    searches = [(kind, re.compile(PATTERNS[kind], re.IGNORECASE if kind == "date" else 0))
                for kind in PATTERNS if kind in wanted]  # fmt: skip
    flags = 0 if case_sensitive else re.IGNORECASE
    for term in terms:
        if words := term.split():
            body = r"\s+".join(re.escape(word) for word in words)
            if whole_words:
                body = rf"(?<!\w){body}(?!\w)"
            searches.insert(0, ("text", re.compile(body, flags)))
    if not searches:
        return []
    hits: list[dict] = []
    for p in ctx.pages() if pages is None else (ctx.page(i) for i in sorted(set(pages))):
        text, boxes, lines = _page_text(p)
        taken: list[tuple[int, int]] = []
        found = []
        for kind, search in searches:
            for match in search.finditer(text):
                start, end = _validate(kind, match)
                if start >= end or any(start < e and s < end for s, e in taken):
                    continue
                taken.append((start, end))
                found.append(
                    (start, kind, text[start:end], _rects(ctx, p, boxes, lines, start, end))
                )
        for _, kind, matched, rects in sorted(found):
            hits.append({"page": p.number, "rects": rects, "text": matched, "kind": kind})
            if len(hits) >= max_hits:
                return hits
    return hits


@operation("redact.apply", mutates=True, label="Apply redactions")
def apply(ctx: OpContext, fill: str = "black", graphics: str = "covered") -> int:
    """Remove everything under every redaction mark for good and return how many marks there
    were: text, image pixels, drawings (``graphics``: see :data:`LINE_ART`), and comments, links
    and form fields overlapping a mark. Each area becomes a box of ``fill`` (see :data:`FILLS`).
    """
    if fill not in FILLS or graphics not in LINE_ART:
        raise EngineError(f"Unknown redaction options {fill!r}, {graphics!r}")
    doc = ctx.doc
    color = FILLS[fill]
    count = 0
    for p in ctx.pages():
        marks = list(p.annots(types=(pymupdf.PDF_ANNOT_REDACT,)))
        if not marks:
            continue
        areas = [pymupdf.Rect(annot.rect) for annot in marks]
        for annot in marks:
            doc.xref_set_key(annot.xref, "IC", _pdf_color(color))
        _remove_overlapping(p, areas)
        p.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
            graphics=LINE_ART[graphics],
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )
        if doc.xref_get_key(p.xref, "Thumb")[0] != "null":
            doc.xref_set_key(p.xref, "Thumb", "null")  # a thumbnail still shows the old page
        count += len(marks)
    if not count:
        raise EngineError("There are no redaction marks to apply")
    _forbid_incremental_save(doc)
    return count


@operation("redact.sanitize", mutates=True, label="Sanitize document")
def sanitize(
    ctx: OpContext,
    *,
    metadata: bool = True,
    attachments: bool = True,
    javascript: bool = True,
    hidden_layers: bool = True,
    comments: bool = True,
) -> dict[str, int]:
    """Remove hidden information: document metadata and XMP (plus private application data
    and page thumbnails), attached files, JavaScript and other automatic actions, layers that
    are hidden (with their content) and comments. Returns how many items of each kind went."""
    doc = ctx.doc
    removed: dict[str, int] = {}
    if hidden_layers:
        layers = hidden_layer_xrefs(doc)
        removed["hidden_layers"] = len(layers & set(doc.get_ocgs()))
        remove_optional_content(doc, layers)
    if comments:
        removed["comments"] = _remove_annotations(ctx, lambda kind: kind not in KEPT_ANNOTATIONS)
    if attachments:
        removed["attachments"] = _remove_attachments(ctx)
    if javascript:
        removed["scripts"] = _remove_javascript(doc)
    if metadata:
        removed["metadata"] = _remove_metadata(doc)
    _forbid_incremental_save(doc)
    return removed


def hidden_layer_xrefs(doc: pymupdf.Document) -> set[int]:
    """Optional content groups that are off by default, plus membership dictionaries (OCMDs)
    that evaluate to hidden because of them."""
    groups = doc.get_ocgs()
    hidden = {xref for xref, info in groups.items() if not info["on"]}
    if not hidden:
        return set()
    policies: dict[str, Callable[[list[bool]], bool]] = {
        "/AllOn": all,
        "/AnyOff": lambda states: not all(states),
        "/AllOff": lambda states: not any(states),
    }
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "Type") != ("name", "/OCMD"):
            continue
        members = [
            int(n) for n in re.findall(r"(\d+)\s+\d+\s+R", doc.xref_get_key(xref, "OCGs")[1])
        ]
        states = [member not in hidden for member in members if member in groups]
        visible = policies.get(doc.xref_get_key(xref, "P")[1], any)
        if states and not visible(states):
            hidden.add(xref)
    return hidden


# Marks


def _add_mark(
    ctx: OpContext, page: pymupdf.Page, rect: Rect, fill: tuple | None = (0.0, 0.0, 0.0)
) -> pymupdf.Annot | None:
    area = ctx.to_pdf(page, rect).normalize() & (page.rect * page.derotation_matrix)
    if area.is_empty or area.width < 0.5 or area.height < 0.5:
        return None
    return page.add_redact_annot(area, fill=fill, cross_out=True)


def _delete_marks(ctx: OpContext, created: list[tuple[int, int]]) -> None:
    for number, xref in created:
        p = ctx.page(number)  # PyMuPDF unbinds an annotation once its page object is gone
        if (annot := p.load_annot(xref)) is not None:
            p.delete_annot(annot)


def _find_mark(ctx: OpContext, page: pymupdf.Page, rect: Rect) -> pymupdf.Annot | None:
    for annot in page.annots(types=(pymupdf.PDF_ANNOT_REDACT,)):
        if all(
            abs(a - b) < 0.5 for a, b in zip(ctx.to_display(page, annot.rect), rect, strict=True)
        ):
            return annot
    return None


def _fill(annot: pymupdf.Annot) -> tuple | None:
    fill = (annot.colors or {}).get("fill")
    return tuple(fill) if fill else None


def _describe(ctx: OpContext, page: pymupdf.Page, annot: pymupdf.Annot) -> Annotation:
    info = annot.info
    return Annotation(
        page=page.number,
        xref=annot.xref,
        kind=annot.type[1],
        rect=ctx.to_display(page, annot.rect),
        color=_fill(annot),
        contents=info.get("content", ""),
        author=info.get("title", ""),
        modified=info.get("modDate", ""),
    )


def _pdf_color(color: tuple | None) -> str:
    return "null" if color is None else f"[{' '.join(f'{c:g}' for c in color)}]"


def _remove_overlapping(page: pymupdf.Page, areas: list[pymupdf.Rect]) -> None:
    """Delete comments, form fields and links that overlap the areas (unrotated page space)."""

    def overlaps(rect) -> bool:
        return any(pymupdf.Rect(rect).intersects(area) for area in areas)

    doomed = [
        a.xref for a in page.annots() if a.type[0] not in KEPT_ANNOTATIONS and overlaps(a.rect)
    ]
    for xref in doomed:
        if (annot := page.load_annot(xref)) is not None:
            page.delete_annot(annot)
    for widget in [w for w in page.widgets() if overlaps(w.rect)]:
        page.delete_widget(widget)
    for link in page.get_links():  # reported in displayed coordinates
        if overlaps(pymupdf.Rect(link["from"]) * page.derotation_matrix):
            page.delete_link(link)


def _forbid_incremental_save(doc: pymupdf.Document) -> None:
    """Make the next in-place save rewrite the file, as MuPDF does after redacting itself."""
    with contextlib.suppress(AttributeError, TypeError, RuntimeError):
        pymupdf.mupdf.pdf_specifics(doc.this).m_internal.redacted = 1


# Finding text


def _page_text(page: pymupdf.Page) -> tuple[str, list, list[int]]:
    """The page's text with each character's box (None for added separators) and line number.
    Lines of a block are joined by spaces, blocks by newlines."""
    chars: list[str] = []
    boxes: list = []
    lines: list[int] = []
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
    line_number = 0
    for block in page.get_text("rawdict", flags=flags)["blocks"]:
        if block.get("type") != 0:
            continue
        for index, line in enumerate(block["lines"]):
            if chars:
                chars.append(" " if index else "\n")
                boxes.append(None)
                lines.append(-1)
            for span in line["spans"]:
                for char in span["chars"]:
                    for c in char["c"]:
                        chars.append(c)
                        boxes.append(char["bbox"])
                        lines.append(line_number)
            line_number += 1
    return "".join(chars), boxes, lines


def _rects(
    ctx: OpContext, page: pymupdf.Page, boxes: list, lines: list[int], start: int, end: int
) -> tuple[Rect, ...]:
    """Displayed rectangles covering characters start..end, one per line."""
    per_line: dict[int, pymupdf.Rect] = {}
    for index in range(start, end):
        if boxes[index] is not None:
            box = pymupdf.Rect(boxes[index])
            line = lines[index]
            per_line[line] = per_line[line] | box if line in per_line else box
    return tuple(ctx.to_display(page, rect) for rect in per_line.values())


def _validate(kind: str, match: re.Match) -> tuple[int, int]:
    """The span of a pattern match worth reporting, or an empty span when it's a false hit."""
    start, end = match.span()
    text = match.group()
    digits = re.sub(r"\D", "", text)
    if kind == "phone":
        return (start, end) if 7 <= len(digits) <= 15 else (0, 0)
    if kind == "credit_card":
        return _longest_valid(text, start, _luhn_valid, minimum=13)
    if kind == "iban":
        return _longest_valid(text, start, _iban_valid, minimum=15)
    if kind == "date" and text[:1].isdigit():
        numbers = [int(n) for n in re.findall(r"\d+", text)]
        if len(numbers) == 3 and not _plausible_date(numbers):
            return 0, 0
    return start, end


def _longest_valid(
    text: str, offset: int, valid: Callable[[str], bool], minimum: int
) -> tuple[int, int]:
    """The longest prefix of ``text``, cut at a separator, whose characters pass ``valid``."""
    cuts = [len(text)] + [i for i in range(len(text) - 1, 0, -1) if text[i] in " -"]
    for cut in cuts:
        compact = re.sub(r"[ -]", "", text[:cut])
        if len(compact) >= minimum and valid(compact):
            return offset, offset + len(text[:cut].rstrip(" -"))
    return 0, 0


def _luhn_valid(number: str) -> bool:
    if not number.isdigit() or not 13 <= len(number) <= 19:
        return False
    total = 0
    for position, char in enumerate(reversed(number)):
        digit = int(char) * (2 if position % 2 else 1)
        total += digit - 9 if digit > 9 else digit
    return total % 10 == 0


def _iban_valid(iban: str) -> bool:
    if not 15 <= len(iban) <= 34:
        return False
    rearranged = iban[4:] + iban[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


def _plausible_date(numbers: list[int]) -> bool:
    if numbers[0] > 31:  # year first
        return 1 <= numbers[1] <= 12 and 1 <= numbers[2] <= 31
    first, second = numbers[0], numbers[1]
    return 1 <= first <= 31 and 1 <= second <= 31 and min(first, second) <= 12


# Sanitizing


def _remove_annotations(ctx: OpContext, doomed: Callable[[int], bool]) -> int:
    count = 0
    for p in ctx.pages():
        for xref in [annot.xref for annot in p.annots() if doomed(annot.type[0])]:
            if (annot := p.load_annot(xref)) is not None:
                p.delete_annot(annot)
                count += 1
    return count


def _remove_attachments(ctx: OpContext) -> int:
    names = ctx.doc.embfile_names()
    for name in names:
        ctx.doc.embfile_del(name)
    files = _remove_annotations(ctx, lambda kind: kind == pymupdf.PDF_ANNOT_FILE_ATTACHMENT)
    return len(names) + files


def _remove_javascript(doc: pymupdf.Document) -> int:
    """Remove document scripts, XFA forms, JavaScript actions and every reference to them, and
    automatic (/AA) actions. Returns how many scripts and automatic actions went."""
    count = 0
    catalog = doc.pdf_catalog()
    for path in ("Names/JavaScript", "AcroForm/XFA"):
        if doc.xref_get_key(catalog, path)[0] != "null":
            _delete_key(doc, catalog, path)
            count += 1
    sources = {}
    for xref in range(1, doc.xref_length()):
        try:
            sources[xref] = doc.xref_object(xref, compressed=True)
        except Exception:
            continue
    scripts = {
        xref
        for xref, source in sources.items()
        if "/JavaScript" in source and doc.xref_get_key(xref, "S") == ("name", "/JavaScript")
    }
    for xref, source in sources.items():
        if xref in scripts:
            continue
        for key in ("AA", "OpenAction", "A", "Next"):
            if f"/{key}" not in source:
                continue
            kind, value = doc.xref_get_key(xref, key)
            if kind == "null":
                continue
            refers = any(int(n) in scripts for n in re.findall(r"(\d+)\s+\d+\s+R", value))
            if key == "AA" or refers or "/JavaScript" in value:
                doc.xref_set_key(xref, key, "null")
                if not refers:  # the scripts referred to are counted once, below
                    count += 1
    for xref in scripts:
        kind, script = doc.xref_get_key(xref, "JS")
        if kind == "xref":
            doc.update_stream(int(script.split()[0]), b"")
        doc.update_object(xref, "<<>>")
    return count + len(scripts)


def _remove_metadata(doc: pymupdf.Document) -> int:
    """Clear the information dictionary and XMP, and drop per-object metadata streams,
    private application data (/PieceInfo) and embedded page thumbnails."""
    count = sum(1 for key, value in (doc.metadata or {}).items()
                if value and key not in ("format", "encryption"))  # fmt: skip
    doc.set_metadata({})
    if doc.get_xml_metadata():
        doc.del_xml_metadata()
        count += 1
    for xref in range(1, doc.xref_length()):
        try:
            source = doc.xref_object(xref, compressed=True)
        except Exception:
            continue
        for key in ("Metadata", "PieceInfo", "Thumb"):
            if f"/{key}" in source and doc.xref_get_key(xref, key)[0] != "null":
                doc.xref_set_key(xref, key, "null")
                count += 1
    return count


def _delete_key(doc: pymupdf.Document, xref: int, path: str) -> None:
    """Delete a nested dictionary entry (PyMuPDF's xref_set_key garbles null on paths)."""
    mupdf = pymupdf.mupdf
    obj = mupdf.pdf_load_object(mupdf.pdf_specifics(doc.this), xref)
    *parents, key = path.split("/")
    for part in parents:
        obj = mupdf.pdf_dict_gets(obj, part)
        if not mupdf.pdf_is_dict(obj):
            return
    mupdf.pdf_dict_dels(obj, key)
