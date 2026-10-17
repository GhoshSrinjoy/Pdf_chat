"""Page management: rotate, move, delete, insert and extract pages."""

import pymupdf

from pdfchat.core.engine.errors import EngineError, InvalidPassword, PasswordRequired

from . import OpContext, operation


@operation("pages.rotate", mutates=True, undo="custom", label="Rotate pages")
def rotate(ctx: OpContext, indexes: list[int], degrees: int) -> None:
    if degrees % 90:
        raise EngineError("Pages rotate in steps of 90 degrees")
    _turn(ctx, indexes, degrees)
    ctx.on_undo(lambda c: _turn(c, indexes, -degrees))


@operation("pages.move", mutates=True, undo="custom", label="Move page")
def move(ctx: OpContext, index: int, to: int) -> None:
    """Move page ``index`` so that it ends up at position ``to``."""
    count = ctx.doc.page_count
    if not (0 <= index < count and 0 <= to < count):
        raise EngineError(f"Can't move page {index + 1} to position {to + 1}")
    _move(ctx.doc, index, to)
    ctx.on_undo(lambda c: _move(c.doc, to, index))


@operation("pages.delete", mutates=True, label="Delete pages")
def delete(ctx: OpContext, indexes: list[int]) -> None:
    doomed = sorted(set(indexes))
    if len(doomed) >= ctx.doc.page_count:
        raise EngineError("A document has to keep at least one page")
    for index in doomed:
        ctx.page(index)  # validates the index
    ctx.doc.delete_pages(doomed)


@operation("pages.insert_file", mutates=True, undo="custom", label="Insert pages")
def insert_file(ctx: OpContext, path: str, at: int = -1, password: str | None = None) -> int:
    """Insert every page of another PDF before position ``at`` (-1 appends). Returns the count."""
    source = _open_source(path, password)
    count = source.page_count
    start = ctx.doc.page_count if at < 0 else min(at, ctx.doc.page_count)
    ctx.doc.insert_pdf(source, start_at=start)
    source.close()
    ctx.on_undo(lambda c: c.doc.delete_pages(list(range(start, start + count))))
    return count


@operation("pages.insert_blank", mutates=True, undo="custom", label="Insert blank page")
def insert_blank(ctx: OpContext, at: int = -1) -> None:
    """A blank page the size of its neighbor, before position ``at`` (-1 appends)."""
    count = ctx.doc.page_count
    position = count if at < 0 else min(at, count)
    neighbor = ctx.page(min(position, count - 1)).rect
    ctx.doc.new_page(position, width=neighbor.width, height=neighbor.height)
    ctx.on_undo(lambda c: c.doc.delete_page(position))


@operation("pages.extract")
def extract(ctx: OpContext, indexes: list[int], path: str) -> str:
    """Save the given pages, in that order, as a new PDF."""
    out = pymupdf.open()
    for index in indexes:
        ctx.page(index)
        out.insert_pdf(ctx.doc, from_page=index, to_page=index)
    out.save(path, garbage=3, deflate=True)
    out.close()
    return path


def _turn(ctx: OpContext, indexes: list[int], degrees: int) -> None:
    for index in indexes:
        page = ctx.page(index)
        page.set_rotation((page.rotation + degrees) % 360)


def _move(doc: pymupdf.Document, index: int, to: int) -> None:
    if index == to:
        return
    # PyMuPDF inserts "before" its target; moving forward means targeting the page after `to`.
    target = to + 1 if to > index else to
    doc.move_page(index, -1 if target >= doc.page_count else target)


def _open_source(path: str, password: str | None) -> pymupdf.Document:
    try:
        source = pymupdf.open(path)
    except (RuntimeError, OSError, ValueError) as exc:
        raise EngineError(f"Can't open {path}: {exc}") from None
    if not source.is_pdf:
        source.close()
        raise EngineError(f"Not a PDF file: {path}")
    if source.needs_pass:
        if password is None:
            source.close()
            raise PasswordRequired(f"{path} is password protected")
        if not source.authenticate(password):
            source.close()
            raise InvalidPassword(f"Wrong password for {path}")
    return source
