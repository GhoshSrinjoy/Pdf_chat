"""DocumentEngine implementation on PyMuPDF (MuPDF)."""

import pymupdf

from .errors import DocumentOpenError, EngineError, InvalidPassword, PasswordRequired
from .types import DocumentInfo, OutlineItem, PageInfo, Rect, RenderedImage

MAX_RENDER_PIXELS = 64_000_000
"""Upper bound for one render (about 190 MB of RGB) so a huge page or zoom can't exhaust RAM."""

MAX_SCALE = 64.0


class PyMuPDFEngine:
    """Not thread-safe, like PyMuPDF itself: use one instance from one thread."""

    def __init__(self) -> None:
        self._docs: dict[int, pymupdf.Document] = {}
        self._next_id = 1

    def open(
        self, path: str, password: str | None = None, *, doc_id: int | None = None
    ) -> DocumentInfo:
        try:
            doc = pymupdf.open(path)
        except (RuntimeError, OSError, ValueError, pymupdf.FileNotFoundError) as exc:
            raise DocumentOpenError(str(exc)) from None
        try:
            if not doc.is_pdf:
                raise DocumentOpenError(f"Not a PDF file: {path}")
            password_protected = bool(doc.needs_pass)
            if password_protected:
                if password is None:
                    raise PasswordRequired(f"{path} is password protected")
                if not doc.authenticate(password):
                    raise InvalidPassword(f"Wrong password for {path}")
            pages = tuple(_page_info(doc.load_page(i)) for i in range(doc.page_count))
        except BaseException:
            doc.close()
            raise

        if doc_id is None:
            doc_id = self._next_id
        if doc_id in self._docs:
            self._docs.pop(doc_id).close()
        self._next_id = max(self._next_id, doc_id + 1)
        self._docs[doc_id] = doc
        return DocumentInfo(
            doc_id=doc_id,
            path=str(path),
            pages=pages,
            metadata={key: value for key, value in (doc.metadata or {}).items() if value},
            password_protected=password_protected,
            repaired=bool(doc.is_repaired),
        )

    def close(self, doc_id: int) -> None:
        doc = self._docs.pop(doc_id, None)
        if doc is not None:
            doc.close()

    def close_all(self) -> None:
        for doc_id in list(self._docs):
            self.close(doc_id)

    def render(
        self, doc_id: int, index: int, scale: float, clip: Rect | None = None
    ) -> RenderedImage:
        page = self._page(doc_id, index)
        if not 0 < scale <= MAX_SCALE:
            raise EngineError(f"Render scale must be in (0, {MAX_SCALE}], got {scale}")
        area = page.rect if clip is None else pymupdf.Rect(clip) & page.rect
        if area.is_empty:
            raise EngineError(f"Clip {clip} lies outside page {index + 1}")
        if area.width * area.height * scale * scale > MAX_RENDER_PIXELS:
            raise EngineError(f"Render of page {index + 1} at scale {scale} is too large")
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale),
            clip=None if clip is None else area,
            alpha=False,
            annots=True,
        )
        return RenderedImage(pixmap.width, pixmap.height, pixmap.stride, pixmap.samples)

    def page_text(self, doc_id: int, index: int) -> str:
        return self._page(doc_id, index).get_text("text")

    def outline(self, doc_id: int) -> list[OutlineItem]:
        return [
            OutlineItem(level, title, page - 1 if page >= 1 else None)
            for level, title, page in self._doc(doc_id).get_toc(simple=True)
        ]

    def _doc(self, doc_id: int) -> pymupdf.Document:
        try:
            return self._docs[doc_id]
        except KeyError:
            raise EngineError(f"No open document with id {doc_id}") from None

    def _page(self, doc_id: int, index: int) -> pymupdf.Page:
        doc = self._doc(doc_id)
        if not 0 <= index < doc.page_count:
            raise EngineError(f"Page index {index} is out of range (0-{doc.page_count - 1})")
        return doc.load_page(index)


def _page_info(page: pymupdf.Page) -> PageInfo:
    rect = page.rect
    return PageInfo(page.number, rect.width, rect.height, page.rotation)
