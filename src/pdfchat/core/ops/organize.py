"""Organizing documents: reorder pages, split a document into files, combine files into one."""

import bisect
import os
import re
import string
from pathlib import Path

import pymupdf

from pdfchat.core.engine.errors import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.types import RenderedImage

from . import OpContext, operation

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".tif", ".tiff"})
DEFAULT_PATTERN = "{name} - Part {n}"
PATTERN_FIELDS = frozenset({"name", "n", "start", "end", "title"})
_UNSAFE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"} | {f"{port}{i}" for port in ("COM", "LPT") for i in range(1, 10)}
)

Part = tuple[int, int, str]
"""First and last page (zero-based, inclusive) and a title."""


@operation("pages.reorder", mutates=True, undo="custom", label="Reorder pages")
def reorder(ctx: OpContext, order: list[int]) -> None:
    """Rearrange the pages so that the page now at ``order[i]`` ends up at position ``i``."""
    order = list(order)
    count = ctx.doc.page_count
    if sorted(order) != list(range(count)):
        raise EngineError("The new page order has to list every page exactly once")
    inverse = [0] * count
    for position, index in enumerate(order):
        inverse[index] = position
    _permute(ctx.doc, order)
    ctx.on_undo(lambda c: _permute(c.doc, inverse))


@operation("pages.split")
def split(
    ctx: OpContext,
    folder: str,
    *,
    mode: str = "every",
    every: int = 1,
    ranges: str = "",
    pattern: str = DEFAULT_PATTERN,
    stem: str = "",
    overwrite: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Write the document out as several PDFs in ``folder``; returns their paths in order.

    ``mode`` is "every" (``every`` pages per file), "ranges" (one file per range of ``ranges``,
    e.g. "1-3, 4-9, 12") or "bookmarks" (a new file at each top-level bookmark; pages before
    the first one join the first file). File names follow ``pattern``, whose fields are
    {name} (``stem``, usually the document's file name), {n} (part number), {start} and {end}
    (page numbers) and {title} (the bookmark title, otherwise the page range). Existing files
    are kept unless ``overwrite``; ``dry_run`` only works out the paths.
    """
    count = ctx.doc.page_count
    toc = ctx.doc.get_toc(simple=True)
    if mode == "every":
        parts = _every(count, every)
    elif mode == "ranges":
        parts = parse_ranges(ranges, count)
    elif mode == "bookmarks":
        parts = _at_bookmarks(toc, count)
    else:
        raise EngineError(f"Unknown split mode {mode!r}")
    base = stem or Path(ctx.doc.name or "").stem or "Document"
    paths = _part_paths(folder, pattern, base, parts, overwrite)
    if dry_run:
        return paths
    os.makedirs(folder, exist_ok=True)
    for path, (first, last, _title) in zip(paths, parts, strict=True):
        part = pymupdf.open()
        try:
            part.insert_pdf(ctx.doc, from_page=first, to_page=last)
            inside = [
                [lvl, title, page - first] for lvl, title, page in toc if first < page <= last + 1
            ]
            if inside:
                part.set_toc(_tidy_toc(inside))
            _save_atomically(part, path)
        finally:
            part.close()
    return paths


@operation("files.combine", needs_document=False)
def combine(
    paths: list[str],
    output: str,
    *,
    passwords: dict[str, str] | None = None,
    bookmarks: list[str] | None = None,
) -> tuple[str, int]:
    """Join PDFs and images (PNG, JPEG, TIFF) into a new PDF at ``output``.

    ``passwords`` unlocks encrypted PDFs by path. ``bookmarks`` gives one title per file ("" for
    none): each becomes a top-level bookmark at the file's first page, with the file's own
    bookmarks nested beneath. Returns the output path and its page count.
    """
    if not paths:
        raise EngineError("Choose at least one file to combine")
    if bookmarks is not None and len(bookmarks) != len(paths):
        raise EngineError("Give one bookmark title per file")
    passwords = passwords or {}
    out = pymupdf.open()
    try:
        toc: list[list] = []
        for index, path in enumerate(paths):
            source = open_source(path, passwords.get(path))
            try:
                start = out.page_count
                out.insert_pdf(source)
                title = bookmarks[index] if bookmarks else ""
                if title:
                    toc.append([1, title, start + 1])
                shift = 1 if title else 0
                toc.extend(
                    [level + shift, text, page + start]
                    for level, text, page in source.get_toc(simple=True)
                    if page >= 1
                )
            finally:
                source.close()
        if toc:
            out.set_toc(_tidy_toc(toc))
        page_count = out.page_count
        _save_atomically(out, output)
    finally:
        out.close()
    return output, page_count


@operation("files.inspect", needs_document=False)
def inspect(path: str, password: str | None = None, *, thumbnail: int = 0) -> dict:
    """What a file list shows about a PDF or image: ``kind`` ("pdf" or "image"), ``pages``,
    ``encrypted``, ``size`` in bytes and ``thumbnail``: when the argument is above 0, the first
    page rendered to fit a square of that many pixels (a RenderedImage), otherwise None."""
    name = Path(path).name
    doc = _open_file(path)
    try:
        encrypted = bool(doc.needs_pass)
        if doc.is_pdf:
            _unlock(doc, path, password)
        elif Path(path).suffix.lower() not in IMAGE_EXTENSIONS:
            raise EngineError(f"{name} is not a PDF or an image")
        picture = None
        if thumbnail > 0 and doc.page_count:
            page = doc.load_page(0)
            scale = min(thumbnail / max(page.rect.width, page.rect.height, 1), 4.0)
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            picture = RenderedImage(pixmap.width, pixmap.height, pixmap.stride, pixmap.samples)
        return {
            "kind": "pdf" if doc.is_pdf else "image",
            "pages": doc.page_count,
            "encrypted": encrypted,
            "size": os.path.getsize(path),
            "thumbnail": picture,
        }
    except (RuntimeError, ValueError) as exc:
        raise EngineError(f"Can't read {name}: {exc}") from None
    finally:
        doc.close()


@operation("pages.insert_files", mutates=True, undo="custom", label="Insert pages")
def insert_files(
    ctx: OpContext, paths: list[str], at: int = -1, passwords: dict[str, str] | None = None
) -> int:
    """Insert every page of the given PDFs and images before position ``at`` (-1 appends).
    Returns how many pages were inserted."""
    if not paths:
        raise EngineError("Choose the files to insert")
    passwords = passwords or {}
    sources: list[pymupdf.Document] = []
    try:
        for path in paths:  # open everything first, so a bad file changes nothing
            sources.append(open_source(path, passwords.get(path)))
        start = ctx.doc.page_count if at < 0 else min(at, ctx.doc.page_count)
        inserted = 0
        try:
            for source in sources:
                ctx.doc.insert_pdf(source, start_at=start + inserted)
                inserted += source.page_count
        except BaseException:
            _delete_range(ctx.doc, start, inserted)
            raise
    finally:
        for source in sources:
            source.close()
    ctx.on_undo(lambda c: _delete_range(c.doc, start, inserted))
    return inserted


@operation("pages.replace", mutates=True, label="Replace pages")
def replace(
    ctx: OpContext, indexes: list[int], path: str, start: int = 0, password: str | None = None
) -> int:
    """Replace the pages at ``indexes`` (in page order) with consecutive pages of another PDF or
    image, beginning with its page ``start``. Bookmarks keep pointing at the same positions.
    Returns how many pages were replaced."""
    targets = sorted(set(indexes))
    if not targets:
        raise EngineError("Choose the pages to replace")
    for index in targets:
        ctx.page(index)  # validates the index
    source = open_source(path, password)
    try:
        if start < 0 or start + len(targets) > source.page_count:
            raise EngineError(
                f"{Path(path).name} has {source.page_count} pages, too few to replace "
                f"{len(targets)} pages starting at its page {start + 1}"
            )
        toc = ctx.doc.get_toc(simple=False)
        for offset, index in enumerate(targets):
            page = start + offset
            ctx.doc.insert_pdf(source, from_page=page, to_page=page, start_at=index)
            ctx.doc.delete_page(index + 1)
        if toc:
            ctx.doc.set_toc(toc)
    finally:
        source.close()
    return len(targets)


def open_source(path: str, password: str | None = None) -> pymupdf.Document:
    """A PDF (unlocked with ``password`` when needed) or an image file, as a PDF document."""
    doc = _open_file(path)
    if doc.is_pdf:
        try:
            _unlock(doc, path, password)
        except EngineError:
            doc.close()
            raise
        return doc
    try:
        if Path(path).suffix.lower() not in IMAGE_EXTENSIONS or not doc.page_count:
            raise EngineError(f"{Path(path).name} is not a PDF or an image")
        return pymupdf.open(stream=doc.convert_to_pdf(), filetype="pdf")
    except (RuntimeError, ValueError) as exc:
        raise EngineError(f"Can't read {Path(path).name}: {exc}") from None
    finally:
        doc.close()


def parse_ranges(text: str, count: int) -> list[Part]:
    """Parse "1-3, 4-9, 12, 15-" into parts; "-5" means up to page 5, "15-" to the end."""
    parts = []
    for item in re.split(r"[,;]", text):
        item = item.strip()
        if not item:
            continue
        match = re.fullmatch(r"(\d*)\s*[-\u2013]\s*(\d*)|(\d+)", item)  # hyphen or en dash
        if match is None or (match[3] is None and not (match[1] or match[2])):
            raise EngineError(f"“{item}” is not a page range; write ranges like 1-3, 5")
        if match[3] is not None:
            first = last = int(match[3])
        else:
            first = int(match[1]) if match[1] else 1
            last = int(match[2]) if match[2] else count
        for page in (first, last):
            if not 1 <= page <= count:
                raise EngineError(f"There is no page {page}; the document has {count} pages")
        if first > last:
            raise EngineError(f"Write the range “{item}” from low to high")
        parts.append((first - 1, last - 1, _span(first - 1, last - 1)))
    if not parts:
        raise EngineError("Enter the page ranges to split into, like 1-3, 4-9")
    return parts


def _permute(doc: pymupdf.Document, order: list[int]) -> None:
    """Apply a page permutation with as few page moves as possible.

    Pages on a longest increasing run of ``order`` stay put; every other page moves right after
    its new predecessor. (``Document.select`` would take one call, but it drops form fields
    whose widgets don't name their page.)
    """
    keep = _longest_increasing(order)
    current = list(range(len(order)))
    for position, page in enumerate(order):
        if page in keep:
            continue
        here = current.index(page)
        target = current.index(order[position - 1]) + 1 if position else 0
        if here == target:
            continue
        doc.move_page(here, -1 if target == len(current) else target)  # moves before `target`
        current.pop(here)
        current.insert(target - 1 if here < target else target, page)


def _longest_increasing(values: list[int]) -> set[int]:
    """The members of one longest increasing subsequence of ``values`` (patience sorting)."""
    tails: list[int] = []
    tail_index: list[int] = []
    previous = [-1] * len(values)
    for index, value in enumerate(values):
        slot = bisect.bisect_left(tails, value)
        previous[index] = tail_index[slot - 1] if slot else -1
        if slot == len(tails):
            tails.append(value)
            tail_index.append(index)
        else:
            tails[slot] = value
            tail_index[slot] = index
    members = set()
    index = tail_index[-1] if tail_index else -1
    while index >= 0:
        members.add(values[index])
        index = previous[index]
    return members


def _delete_range(doc: pymupdf.Document, start: int, count: int) -> None:
    if count:
        doc.delete_pages(list(range(start, start + count)))


def _every(count: int, size: int) -> list[Part]:
    if size < 1:
        raise EngineError("Each part needs at least one page")
    parts = []
    for first in range(0, count, size):
        last = min(first + size, count) - 1
        parts.append((first, last, _span(first, last)))
    return parts


def _at_bookmarks(toc: list[list], count: int) -> list[Part]:
    starts: dict[int, str] = {}
    for level, title, page in toc:
        if level == 1 and 1 <= page <= count:
            starts.setdefault(page - 1, title.strip() or f"Page {page}")
    if not starts:
        raise EngineError("This document has no top-level bookmarks to split at")
    firsts = sorted(starts)
    lasts = [*(first - 1 for first in firsts[1:]), count - 1]
    return [
        (first if number else 0, last, starts[first])
        for number, (first, last) in enumerate(zip(firsts, lasts, strict=True))
    ]


def _span(first: int, last: int) -> str:
    return f"{first + 1}" if first == last else f"{first + 1}-{last + 1}"


def _part_paths(
    folder: str, pattern: str, name: str, parts: list[Part], overwrite: bool
) -> list[str]:
    try:
        fields = {field for _, field, _, _ in string.Formatter().parse(pattern) if field}
    except ValueError:
        raise EngineError("The file name pattern has an unmatched { or }") from None
    if unknown := fields - PATTERN_FIELDS:
        raise EngineError(f"The file name pattern has an unknown field {{{min(unknown)}}}")
    width = len(str(len(parts)))
    taken: set[str] = set()
    paths = []
    for number, (first, last, title) in enumerate(parts, start=1):
        try:
            text = pattern.format(
                name=name, n=f"{number:0{width}d}", start=first + 1, end=last + 1, title=title
            )
        except (ValueError, IndexError, KeyError):
            raise EngineError("The file name pattern can't be used") from None
        stem = _safe_stem(text) or _safe_stem(f"{name} - Part {number}") or f"Part {number}"
        candidate, copy = stem, 1
        while candidate.lower() in taken or (
            not overwrite and os.path.exists(os.path.join(folder, f"{candidate}.pdf"))
        ):
            copy += 1
            candidate = f"{stem} ({copy})"
        taken.add(candidate.lower())
        paths.append(os.path.join(folder, f"{candidate}.pdf"))
    return paths


def _safe_stem(text: str) -> str:
    """``text`` made usable as a file name on every platform."""
    stem = _UNSAFE_CHARS.sub("_", text)[:150].strip().rstrip(". ")
    if stem.split(".")[0].upper() in _RESERVED_NAMES:
        stem = f"_{stem}"
    return stem


def _tidy_toc(entries: list[list]) -> list[list]:
    """Bookmarks whose levels start at 1 and never skip one, as ``set_toc`` requires."""
    tidy: list[list] = []
    for level, title, page in entries:
        tidy.append([max(1, min(level, tidy[-1][0] + 1 if tidy else 1)), title, page])
    return tidy


def _open_file(path: str) -> pymupdf.Document:
    try:
        return pymupdf.open(path)
    except (RuntimeError, OSError, ValueError, pymupdf.FileNotFoundError) as exc:
        if os.path.isfile(path) and Path(path).suffix.lower() not in {".pdf", *IMAGE_EXTENSIONS}:
            raise EngineError(f"{Path(path).name} is not a PDF or an image") from None
        raise EngineError(f"Can't open {Path(path).name}: {exc}") from None


def _unlock(doc: pymupdf.Document, path: str, password: str | None) -> None:
    if not doc.needs_pass:
        return
    if password is None:
        raise PasswordRequired(f"{Path(path).name} is password protected")
    if not doc.authenticate(password):
        raise InvalidPassword(f"Wrong password for {Path(path).name}")


def _save_atomically(doc: pymupdf.Document, path: str) -> None:
    """Write through a temporary file, so a failure never leaves a half-written PDF behind."""
    temporary = f"{path}.pdfchat-saving"
    try:
        doc.save(temporary, garbage=3, deflate=True)
        os.replace(temporary, path)
    except (RuntimeError, OSError, ValueError) as exc:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise EngineError(f"Could not write {Path(path).name}: {exc}") from None
