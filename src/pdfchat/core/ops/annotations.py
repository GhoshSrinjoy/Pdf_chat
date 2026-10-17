"""Comments and markup: list, add, change and delete annotations."""

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Annotation, Rect

from . import OpContext, operation

TEXT_MARKUP = ("highlight", "underline", "strikeout", "squiggly")
MOVABLE = {"Text", "FreeText", "Square", "Circle", "Stamp"}
HIDDEN = {pymupdf.PDF_ANNOT_LINK, pymupdf.PDF_ANNOT_WIDGET, pymupdf.PDF_ANNOT_POPUP}
STAMPS = (
    "Approved", "AsIs", "Confidential", "Departmental", "Experimental", "Expired", "Final",
    "ForComment", "ForPublicRelease", "NotApproved", "NotForPublicRelease", "Sold", "TopSecret",
    "Draft",
)  # fmt: skip
"""PyMuPDF's built-in rubber stamps, in the order its ``stamp`` index expects."""


@operation("annots.list")
def list_annotations(ctx: OpContext, page: int | None = None) -> list[Annotation]:
    return [
        describe(ctx, p, annot)
        for p in ctx.pages(page)
        for annot in p.annots()
        if annot.type[0] not in HIDDEN
    ]


@operation("annots.add", mutates=True, undo="custom", label="Add annotation")
def add_annotation(
    ctx: OpContext,
    page: int,
    kind: str,
    *,
    rects: list[Rect] | None = None,
    rect: Rect | None = None,
    point: tuple[float, float] | None = None,
    end: tuple[float, float] | None = None,
    strokes: list[list[tuple[float, float]]] | None = None,
    text: str = "",
    color: tuple[float, float, float] | None = None,
    fill: tuple[float, float, float] | None = None,
    width: float | None = None,
    opacity: float | None = None,
    font_size: float = 12.0,
    stamp: int | None = None,
    image: bytes | None = None,
    author: str = "",
) -> Annotation:
    """Add one annotation. Which arguments matter depends on ``kind``:

    - highlight / underline / strikeout / squiggly: ``rects`` (the words or lines covered)
    - note: ``point`` and ``text``;  freetext: ``rect``, ``text``, ``font_size``
    - ink: ``strokes`` (lists of points);  rect / ellipse: ``rect``
    - line / arrow: ``point`` and ``end``
    - stamp: ``rect`` with ``image`` (PNG bytes, e.g. a signature) or ``stamp`` (an index into
      :data:`STAMPS`)
    """
    p = ctx.page(page)
    annot = _create(ctx, p, kind, rects, rect, point, end, strokes, text, font_size, stamp, image)
    if color is not None and kind != "freetext":
        annot.set_colors(stroke=color, fill=fill)
    elif fill is not None:
        annot.set_colors(fill=fill)
    if width is not None:
        annot.set_border(width=width)
    if opacity is not None:
        annot.set_opacity(opacity)
    info = {"title": author} if author else {}
    if text and kind not in ("note", "freetext"):
        info["content"] = text
    if info:
        annot.set_info(**info)
    annot.update()
    xref = annot.xref
    ctx.on_undo(lambda c: _delete(c.page(page), xref))
    return describe(ctx, p, annot)


@operation("annots.update", mutates=True, undo="custom", label="Edit annotation")
def update_annotation(
    ctx: OpContext,
    page: int,
    xref: int,
    *,
    rect: Rect | None = None,
    color: tuple[float, float, float] | None = None,
    contents: str | None = None,
    opacity: float | None = None,
) -> Annotation:
    """Move or resize (notes, text boxes, shapes, stamps), recolor, or change the comment."""
    p = ctx.page(page)
    annot = _find(p, xref)
    previous = (_display_rect(ctx, p, annot), annot.colors.get("stroke"),
                annot.info.get("content", ""), annot.opacity)  # fmt: skip
    _apply(ctx, p, annot, rect, color, contents, opacity)
    ctx.on_undo(lambda c: _restore(c, page, xref, previous))
    return describe(ctx, p, _find(p, xref))


@operation("annots.delete", mutates=True, label="Delete annotation")
def delete_annotation(ctx: OpContext, page: int, xref: int) -> None:
    _delete(ctx.page(page), xref)


def describe(ctx: OpContext, page: pymupdf.Page, annot: pymupdf.Annot) -> Annotation:
    colors = annot.colors or {}
    color = colors.get("stroke") or colors.get("fill")
    info = annot.info
    return Annotation(
        page=page.number,
        xref=annot.xref,
        kind=annot.type[1],
        rect=_display_rect(ctx, page, annot),
        color=tuple(color) if color else None,
        contents=info.get("content", ""),
        author=info.get("title", ""),
        modified=info.get("modDate", ""),
    )


def _create(ctx, p, kind, rects, rect, point, end, strokes, text, font_size, stamp, image):
    if kind in TEXT_MARKUP:
        if not rects:
            raise EngineError(f"A {kind} needs the text it covers")
        quads = [ctx.to_pdf(p, r).quad for r in rects]
        return getattr(p, f"add_{kind}_annot")(quads=quads)
    if kind == "note":
        return p.add_text_annot(ctx.to_pdf_point(p, _need(point, kind)), text, icon="Comment")
    if kind == "freetext":
        return p.add_freetext_annot(
            ctx.to_pdf(p, _need(rect, kind)), text, fontsize=font_size, rotate=p.rotation
        )
    if kind == "ink":
        if not strokes:
            raise EngineError("A drawing needs at least one stroke")
        return p.add_ink_annot([[tuple(ctx.to_pdf_point(p, xy)) for xy in s] for s in strokes])
    if kind == "rect":
        return p.add_rect_annot(ctx.to_pdf(p, _need(rect, kind)))
    if kind == "ellipse":
        return p.add_circle_annot(ctx.to_pdf(p, _need(rect, kind)))
    if kind in ("line", "arrow"):
        annot = p.add_line_annot(
            ctx.to_pdf_point(p, _need(point, kind)), ctx.to_pdf_point(p, _need(end, kind))
        )
        if kind == "arrow":
            annot.set_line_ends(pymupdf.PDF_ANNOT_LE_NONE, pymupdf.PDF_ANNOT_LE_CLOSED_ARROW)
        return annot
    if kind == "stamp":
        target = ctx.to_pdf(p, _need(rect, kind))
        return p.add_stamp_annot(target, stamp=image if image else (stamp or 0))
    raise EngineError(f"Unknown annotation kind {kind!r}")


def _restore(ctx: OpContext, page: int, xref: int, previous: tuple) -> None:
    p = ctx.page(page)  # PyMuPDF unbinds an annotation once its page object is garbage-collected
    _apply(ctx, p, _find(p, xref), *previous)


def _apply(ctx, page, annot, rect, color, contents, opacity) -> None:
    if rect is not None:
        if annot.type[1] not in MOVABLE:
            raise EngineError(f"A {annot.type[1]} annotation can't be moved")
        annot.set_rect(ctx.to_pdf(page, rect))
    if color is not None:
        annot.set_colors(stroke=color)
    if contents is not None:
        annot.set_info(content=contents)
    if opacity is not None:
        annot.set_opacity(opacity)
    annot.update()


def _display_rect(ctx: OpContext, page: pymupdf.Page, annot: pymupdf.Annot) -> Rect:
    return ctx.to_display(page, annot.rect)


def _find(page: pymupdf.Page, xref: int) -> pymupdf.Annot:
    annot = page.load_annot(xref)
    if annot is None:
        raise EngineError(f"No annotation {xref} on page {page.number + 1}")
    return annot


def _delete(page: pymupdf.Page, xref: int) -> None:
    page.delete_annot(_find(page, xref))


def _need(value, kind: str):
    if value is None:
        raise EngineError(f"Missing position for a {kind} annotation")
    return value
