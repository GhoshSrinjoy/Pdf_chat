"""Adding and removing links."""

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Rect

from . import OpContext, operation


@operation("links.add", mutates=True, undo="custom", label="Add link")
def add_link(
    ctx: OpContext,
    page: int,
    rect: Rect,
    *,
    uri: str | None = None,
    target_page: int | None = None,
) -> None:
    """A clickable area that opens ``uri`` or jumps to ``target_page`` (zero-based)."""
    p = ctx.page(page)
    if uri:
        link = {"kind": pymupdf.LINK_URI, "uri": uri}
    elif target_page is not None:
        ctx.page(target_page)
        link = {"kind": pymupdf.LINK_GOTO, "page": target_page, "to": pymupdf.Point(0, 0)}
    else:
        raise EngineError("A link needs a web address or a page to go to")
    link["from"] = pymupdf.Rect(rect)  # links take displayed-page coordinates
    before = {item.get("xref") for item in p.get_links()}
    p.insert_link(link)
    added = [item for item in ctx.page(page).get_links() if item.get("xref") not in before]
    xref = added[0]["xref"] if added else None
    ctx.on_undo(lambda c: _remove(c, page, xref))


def _remove(ctx: OpContext, page: int, xref: int | None) -> None:
    p = ctx.page(page)
    for link in p.get_links():
        if link.get("xref") == xref:
            p.delete_link(link)
            return
