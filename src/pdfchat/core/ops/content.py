"""Editing the page content itself: replacing a paragraph's text in place."""

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Rect, TextBlock

from . import OpContext, operation

BOLD, ITALIC, SERIF, MONO = 16, 2, 4, 8
"""PyMuPDF span flag bits."""


@operation("content.text_blocks")
def text_blocks(ctx: OpContext, page: int) -> list[TextBlock]:
    p = ctx.page(page)
    blocks = []
    for block in p.get_text("dict")["blocks"]:
        if block.get("type") != 0 or not block.get("lines"):
            continue
        spans = [span for line in block["lines"] for span in line["spans"] if span["text"].strip()]
        if not spans:
            continue
        text = "\n".join(
            "".join(span["text"] for span in line["spans"]).rstrip() for line in block["lines"]
        )
        first = spans[0]
        rgb = first["color"]
        blocks.append(
            TextBlock(
                page=page,
                rect=ctx.to_display(p, block["bbox"]),
                text=text,
                font_size=round(first["size"], 1),
                font=_base14(first["font"], first["flags"]),
                color=((rgb >> 16 & 255) / 255, (rgb >> 8 & 255) / 255, (rgb & 255) / 255),
                bold=bool(first["flags"] & BOLD) or "bold" in first["font"].lower(),
                italic=bool(first["flags"] & ITALIC) or "italic" in first["font"].lower(),
            )
        )
    return blocks


@operation("content.replace_text", mutates=True, label="Edit text")
def replace_text(
    ctx: OpContext,
    page: int,
    rect: Rect,
    text: str,
    *,
    font_size: float = 11.0,
    font: str = "helv",
    color: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> float:
    """Remove the text inside ``rect`` (images and drawings stay) and write ``text`` there.

    The size shrinks until the text fits; returns the size used.
    """
    p = ctx.page(page)
    area = ctx.to_pdf(p, rect)
    p.add_redact_annot(area, fill=False)
    p.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_NONE, graphics=pymupdf.PDF_REDACT_LINE_ART_NONE
    )
    if not text.strip():
        return font_size
    box = pymupdf.Rect(area.x0, area.y0, area.x1 + 2, area.y1 + font_size)
    size = font_size
    while size >= 4:
        if (
            p.insert_textbox(
                box, text, fontsize=size, fontname=font, color=color, rotate=p.rotation
            )
            >= 0
        ):
            return size
        size -= 0.5
    raise EngineError("The new text doesn't fit in that area, even at a tiny size")


def _base14(name: str, flags: int) -> str:
    """The closest built-in PDF font to a span's font."""
    lowered = name.lower()
    bold = bool(flags & BOLD) or "bold" in lowered
    italic = bool(flags & ITALIC) or "italic" in lowered or "oblique" in lowered
    if flags & MONO or "courier" in lowered or "mono" in lowered:
        family = ("cour", "cobo", "coit", "cobi")
    elif flags & SERIF or "times" in lowered or ("serif" in lowered and "sans" not in lowered):
        family = ("tiro", "tibo", "tiit", "tibi")
    else:
        family = ("helv", "hebo", "heit", "hebi")
    return family[bold * 1 + italic * 2]
