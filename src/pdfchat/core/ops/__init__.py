"""Document operations that run inside the engine process.

Each module in this package registers functions with :func:`operation`; new modules are
discovered automatically. A document operation receives an :class:`OpContext` (the open
PyMuPDF document plus helpers) and keyword arguments; operations declared with
``needs_document=False`` receive only keyword arguments. Arguments and results must be
picklable, and no argument may be called ``name`` or ``doc_id``: ``EngineClient.run(doc_id,
name, **kwargs)`` uses those itself. Coordinates are points on the page as displayed (origin
top-left, after rotation); use the context helpers to convert to and from PyMuPDF's unrotated
page space.

Operations that change the document choose how they are undone:

- ``undo="snapshot"`` (the default): the engine copies the whole document first. Simple and
  always correct, but it serializes the file, so keep it for rare or heavy edits.
- ``undo="custom"``: the operation calls ``ctx.on_undo(fn)`` with a function that restores the
  previous state given a fresh context. Use it for frequent, small edits. Redo runs the
  operation again.
"""

import importlib
import logging
import pkgutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Literal

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Rect

UndoStrategy = Literal["snapshot", "custom"]


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Operation:
    name: str
    func: Callable
    mutates: bool
    undo: UndoStrategy
    label: str
    needs_document: bool


OPERATIONS: dict[str, Operation] = {}


def operation(
    name: str,
    *,
    mutates: bool = False,
    undo: UndoStrategy = "snapshot",
    label: str | None = None,
    needs_document: bool = True,
) -> Callable[[Callable], Callable]:
    """Register the decorated function as the engine operation ``name``."""

    def register(func: Callable) -> Callable:
        if name in OPERATIONS:
            raise ValueError(f"Operation {name!r} is registered twice")
        OPERATIONS[name] = Operation(name, func, mutates, undo, label or name, needs_document)
        return func

    return register


_loaded = False


def load_all() -> None:
    """Import every operation module once (only the engine process needs them)."""
    global _loaded
    if _loaded:
        return
    for module in pkgutil.iter_modules(__path__):
        if module.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"{__name__}.{module.name}")
        except Exception:  # one broken module must not take every operation down
            log.exception("Operation module %s failed to load", module.name)
    _loaded = True


def get_operation(name: str) -> Operation:
    load_all()
    try:
        return OPERATIONS[name]
    except KeyError:
        raise EngineError(f"Unknown operation {name!r}") from None


class OpContext:
    """What an operation works with: the document, page access and coordinate helpers."""

    def __init__(self, doc: pymupdf.Document) -> None:
        self.doc = doc
        self.undo: Callable[[OpContext], None] | None = None

    def page(self, index: int) -> pymupdf.Page:
        if not 0 <= index < self.doc.page_count:
            raise EngineError(f"Page index {index} is out of range (0-{self.doc.page_count - 1})")
        return self.doc.load_page(index)

    def pages(self, index: int | None = None) -> Iterator[pymupdf.Page]:
        """One page, or every page when ``index`` is None."""
        if index is not None:
            yield self.page(index)
            return
        for number in range(self.doc.page_count):
            yield self.doc.load_page(number)

    def on_undo(self, restore: Callable[["OpContext"], None]) -> None:
        self.undo = restore

    @staticmethod
    def to_pdf(page: pymupdf.Page, rect: Rect) -> pymupdf.Rect:
        """Displayed-page rectangle to PyMuPDF's unrotated page space."""
        return pymupdf.Rect(rect) * page.derotation_matrix

    @staticmethod
    def to_pdf_point(page: pymupdf.Page, point: tuple[float, float]) -> pymupdf.Point:
        return pymupdf.Point(point) * page.derotation_matrix

    @staticmethod
    def to_display(page: pymupdf.Page, rect) -> Rect:
        """Unrotated page-space rectangle to displayed-page coordinates."""
        r = pymupdf.Rect(rect) * page.rotation_matrix
        return (r.x0, r.y0, r.x1, r.y1)
