"""Tools listed in the "All tools" hub, each with its own panel or workspace.

Any module in this package may define ``TOOL = ToolSpec(...)``. Modules are discovered
automatically, so adding a tool never means editing a shared file. A tool reaches the rest of
the app only through :class:`ToolHost`, which the main window implements; the PDF engine is at
``host.engine`` (see pdfchat.core.ops for the operations it can run).
"""

import importlib
import logging
import pkgutil
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Protocol

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

from pdfchat.core.engine import DocumentInfo, Rect
from pdfchat.core.worker import EngineClient

log = logging.getLogger(__name__)

CATEGORIES = (
    "Create & convert",
    "Edit",
    "Organize",
    "Review & sign",
    "Protect",
    "AI",
    "More",
)


class ToolHost(Protocol):
    """What the main window offers to tools."""

    engine: EngineClient

    def document(self) -> DocumentInfo | None:
        """The document in the current tab, with its current pages, or None."""
        ...

    def current_page(self) -> int: ...

    def go_to_page(self, index: int) -> None: ...

    def apply_edit(self, future: Future) -> None:
        """Track a document change (a Future resolving to EditResult): when it completes the
        host re-renders, updates page layout and undo state, and reports errors."""
        ...

    def request_area(self, prompt: str, callback: Callable[[int, Rect], None]) -> None:
        """Let the user drag a rectangle on a page; calls back with (page, rect in points)."""
        ...

    def request_point(
        self, prompt: str, callback: Callable[[int, tuple[float, float]], None]
    ) -> None:
        """Let the user click a spot on a page; calls back with (page, point in points)."""
        ...

    def set_overlays(self, rects_by_page: dict[int, list[Rect]]) -> None:
        """Draw temporary marks over pages (search hits, redaction previews); {} clears."""
        ...

    def open_paths(self, paths: list[str]) -> None:
        """Open files in new tabs."""
        ...

    def show_message(self, text: str) -> None:
        """A short notice that fades away."""
        ...

    def show_error(self, title: str, text: str) -> None: ...

    # The main window also offers these to the built-in tools (Fill & Sign, comments, Edit, AI):
    # set_view_tool(name, **options), place_image(png, kind), request_signature(),
    # open_tool(tool_id), open_chat(prompt=None), show_panel(name).


class ToolPanel(QWidget):
    """Base class for a tool's panel (or, for workspace tools, the whole page area)."""

    close_requested = Signal()

    def __init__(self, host: ToolHost, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.host = host

    def document_changed(self, info: DocumentInfo | None) -> None:
        """The current document changed: another tab, opened, closed, or its pages changed."""

    def content_changed(self) -> None:
        """The current document was edited, or an edit was undone or redone, possibly
        without any change to its pages (a field added, a comment removed…)."""

    def deactivated(self) -> None:
        """The user left this tool; cancel anything pending (requested areas, previews)."""


@dataclass(frozen=True)
class ToolSpec:
    id: str
    title: str
    icon: str
    """A name from pdfchat.ui.icons.ICONS."""
    category: str
    """One of :data:`CATEGORIES`."""
    description: str
    panel: Callable[[ToolHost], ToolPanel] | None = None
    workspace: bool = False
    """True when the tool replaces the page view while active (e.g. organizing pages)."""
    needs_document: bool = True
    order: int = 100
    action: Callable[[ToolHost], None] | None = None
    """For tools without a panel: what choosing the tool does."""


def discover() -> list[ToolSpec]:
    """Every tool in this package, ordered by category, then ``order``, then title."""
    tools = []
    for module in pkgutil.iter_modules(__path__):
        if module.name.startswith("_"):
            continue
        try:
            imported = importlib.import_module(f"{__name__}.{module.name}")
        except Exception:
            log.exception("Tool module %s failed to load", module.name)
            continue
        spec = getattr(imported, "TOOL", None)
        specs = spec if isinstance(spec, list | tuple) else [spec]
        tools.extend(s for s in specs if isinstance(s, ToolSpec))
    rank = {name: index for index, name in enumerate(CATEGORIES)}
    return sorted(tools, key=lambda t: (rank.get(t.category, len(rank)), t.order, t.title))
