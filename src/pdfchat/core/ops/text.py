"""Text layout for selection, links, and full-text search."""

import pymupdf

from pdfchat.core.engine.types import Link, SearchHit, Word

from . import OpContext, operation

CONTEXT_CHARS = 140


@operation("text.words")
def words(ctx: OpContext, page: int) -> list[Word]:
    """Every word on the page in reading order, for selection and copying."""
    p = ctx.page(page)
    return [
        Word(ctx.to_display(p, (x0, y0, x1, y1)), text, block, line, number)
        for x0, y0, x1, y1, text, block, line, number in p.get_text("words", sort=False)
    ]


@operation("text.links")
def links(ctx: OpContext, page: int) -> list[Link]:
    p = ctx.page(page)
    result = []
    for link in p.get_links():
        rect = tuple(link["from"])  # PyMuPDF already reports links in displayed coordinates
        kind = link.get("kind")
        target = link.get("page", -1)
        if kind in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED) and target is not None and target >= 0:
            to = link.get("to")
            point = (to.x, to.y) if isinstance(to, pymupdf.Point) else None
            result.append(Link(rect, "page", page=target, point=point))
        elif kind == pymupdf.LINK_URI and link.get("uri"):
            result.append(Link(rect, "uri", uri=link["uri"]))
        elif kind in (pymupdf.LINK_LAUNCH, pymupdf.LINK_GOTOR):
            result.append(Link(rect, "blocked", uri=link.get("file") or link.get("uri")))
    return result


@operation("text.search")
def search(ctx: OpContext, query: str, *, max_hits: int = 2000) -> list[SearchHit]:
    """Case-insensitive matches of ``query`` across the document, with surrounding text."""
    query = query.strip()
    if not query:
        return []
    hits: list[SearchHit] = []
    for p in ctx.pages():
        for rect in p.search_for(query):
            hits.append(SearchHit(p.number, (ctx.to_display(p, rect),), _context(p, rect)))
            if len(hits) >= max_hits:
                return hits
    return hits


def _context(page: pymupdf.Page, rect: pymupdf.Rect) -> str:
    line = page.get_textbox(pymupdf.Rect(rect.x0 - 220, rect.y0, rect.x1 + 220, rect.y1))
    return " ".join(line.split())[:CONTEXT_CHARS]
