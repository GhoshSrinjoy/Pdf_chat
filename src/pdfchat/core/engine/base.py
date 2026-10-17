"""The operations the rest of the app needs from a PDF library."""

from typing import Protocol

from .types import DocumentInfo, OutlineItem, Rect, RenderedImage


class DocumentEngine(Protocol):
    """A PDF backend. Implementations need not be thread-safe.

    Errors are reported with the exceptions in :mod:`pdfchat.core.engine.errors`.
    """

    def open(
        self, path: str, password: str | None = None, *, doc_id: int | None = None
    ) -> DocumentInfo:
        """Open ``path``; ``doc_id`` lets the caller choose the id (it must be unused)."""
        ...

    def close(self, doc_id: int) -> None: ...

    def render(
        self, doc_id: int, index: int, scale: float, clip: Rect | None = None
    ) -> RenderedImage:
        """Rasterize page ``index`` at ``scale`` pixels per point, optionally only ``clip``."""
        ...

    def page_text(self, doc_id: int, index: int) -> str: ...

    def outline(self, doc_id: int) -> list[OutlineItem]: ...
