"""Embedded images and tables."""

import pymupdf

from pdfchat.core.engine.types import ImageInfo, Rect, Table

from . import OpContext, operation


@operation("images.list")
def images(ctx: OpContext, page: int | None = None) -> list[ImageInfo]:
    """Images placed on the page(s), with where they appear and their native pixel size."""
    return [
        ImageInfo(
            p.number, info["xref"], ctx.to_display(p, info["bbox"]), info["width"], info["height"]
        )
        for p in ctx.pages(page)
        for info in p.get_image_info(xrefs=True)
        if info.get("xref", 0) > 0
    ]


@operation("images.extract")
def extract_image(ctx: OpContext, xref: int) -> tuple[bytes, str]:
    """The image's original bytes and extension; images with a transparency mask become PNG."""
    data = ctx.doc.extract_image(xref)
    if not data.get("smask"):
        return data["image"], data["ext"]
    base = pymupdf.Pixmap(ctx.doc, xref)
    if base.colorspace and base.colorspace.n > 3:
        base = pymupdf.Pixmap(pymupdf.csRGB, base)
    combined = pymupdf.Pixmap(base, pymupdf.Pixmap(ctx.doc, data["smask"]))
    return combined.tobytes("png"), "png"


@operation("tables.find")
def find_tables(ctx: OpContext, page: int, clip: Rect | None = None) -> list[Table]:
    """Tables detected on a page, or only inside ``clip``; cells become text ("" when empty)."""
    p = ctx.page(page)
    # Unlike the rest of PyMuPDF, find_tables takes and returns displayed coordinates.
    options = {"clip": pymupdf.Rect(clip)} if clip else {}
    return [
        Table(
            page,
            tuple(table.bbox),
            tuple(
                tuple("" if cell is None else str(cell) for cell in row) for row in table.extract()
            ),
        )
        for table in p.find_tables(**options).tables
    ]
