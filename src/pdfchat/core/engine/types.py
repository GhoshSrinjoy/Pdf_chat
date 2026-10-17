"""Plain data types shared by the engine, the worker process and the UI.

Everything here must stay picklable, because these objects cross the process boundary.
Coordinates are PDF points (1/72 inch) on the page as displayed, i.e. after its rotation.
"""

from dataclasses import dataclass

Rect = tuple[float, float, float, float]
"""``(x0, y0, x1, y1)`` with the origin at the top-left corner of the displayed page."""


@dataclass(frozen=True, slots=True)
class PageInfo:
    index: int
    width: float
    height: float
    rotation: int


@dataclass(frozen=True, slots=True)
class DocumentInfo:
    doc_id: int
    path: str
    pages: tuple[PageInfo, ...]
    metadata: dict[str, str]
    password_protected: bool
    repaired: bool

    @property
    def page_count(self) -> int:
        return len(self.pages)


@dataclass(frozen=True, slots=True)
class OutlineItem:
    level: int
    title: str
    page: int | None
    """Zero-based target page, or ``None`` when the bookmark points outside the document."""


@dataclass(frozen=True, slots=True)
class RenderedImage:
    """An opaque 8-bit RGB raster whose rows start ``stride`` bytes apart."""

    width: int
    height: int
    stride: int
    data: bytes
