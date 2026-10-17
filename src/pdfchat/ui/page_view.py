"""The document view: the pages in a zoomable scroll (one or two per row, continuous or one
row at a time), with text selection, links, markup and drawing tools, form filling, and the
picking tools other features ask for.

Pages render in the engine process. Small pages render whole; at high zoom only the visible
tiles render, while a lower-resolution copy of the page covers the gaps.
"""

import bisect
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field

import shiboken6
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QContextMenuEvent,
    QCursor,
    QDesktopServices,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QComboBox,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QScrollBar,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, PageInfo, Rect, RenderedImage
from pdfchat.core.engine.types import Annotation, FormField, Link, SearchHit, TextBlock, Word
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme

GAP = 14
MARGIN = 28
MIN_ZOOM, MAX_ZOOM = 0.1, 64.0
WHOLE_PAGE_PIXELS = 12_000_000
"""Pages up to this many device pixels render in one piece; bigger ones render as tiles."""
TILE = 1024
CACHE_BYTES = 384 * 1024 * 1024
SHADOW = ((1, 30), (2, 18), (4, 10), (7, 5))
LAYOUTS = ("single", "two", "cover")
PAGE_COLORS = ("normal", "night", "sepia")
PAPER = {
    "normal": QColor(255, 255, 255),
    "night": QColor(30, 30, 30),
    "sepia": QColor(247, 239, 221),
}
"""The blank page color of each page color mode, matching what the engine makes of white."""
MAX_HISTORY = 50
FLIP_PAUSE = 0.35
"""Seconds between page turns by the scroll wheel when one row of pages shows at a time."""

COLORS = {
    "highlight": (1.0, 0.84, 0.0),
    "underline": (0.0, 0.48, 1.0),
    "strikeout": (0.93, 0.18, 0.18),
    "squiggly": (0.93, 0.18, 0.18),
    "ink": (0.93, 0.18, 0.18),
    "rect": (0.93, 0.18, 0.18),
    "ellipse": (0.93, 0.18, 0.18),
    "line": (0.93, 0.18, 0.18),
    "arrow": (0.93, 0.18, 0.18),
    "freetext": (0.1, 0.1, 0.1),
    "mark": (0.0, 0.0, 0.0),
}
TEXT_MARKUP = ("highlight", "underline", "strikeout", "squiggly")
DRAG_SHAPES = (
    "rect",
    "ellipse",
    "line",
    "arrow",
    "freetext",
    "area",
    "request-area",
    "redact",
    "zoom",
)
MARKS = ("mark-x", "mark-check", "mark-dot", "mark-box", "mark-line")
MOVABLE = {"Text", "FreeText", "Square", "Circle", "Stamp"}


@dataclass
class _PageData:
    words: list[Word] | None = None
    links: list[Link] | None = None
    annots: list[Annotation] | None = None
    fields: list[FormField] | None = None
    loading: set[str] = field(default_factory=set)
    waiting: dict[str, list[Callable[[], None]]] = field(default_factory=dict)


@dataclass
class _Drag:
    kind: str
    page: int
    start: QPointF
    """Where the drag started, in page points."""
    current: QPointF
    viewport_start: QPointF
    scroll: tuple[int, int] = (0, 0)
    points: list[QPointF] = field(default_factory=list)
    annotation: Annotation | None = None
    moved: bool = False


class PageView(QAbstractScrollArea):
    current_page_changed = Signal(int)
    zoom_changed = Signal(float)
    """The zoom as a fraction of actual size (1.0 = 100 %)."""
    selection_changed = Signal(bool)
    tool_changed = Signal(str)
    annotation_selected = Signal(object)
    ask_ai_requested = Signal(str)
    message = Signal(str)
    signature_needed = Signal()
    """A signature field was clicked; the host should offer a signature to place."""
    page_rendered = Signal(int)
    history_changed = Signal()
    """Back or Forward became possible or impossible."""
    display_changed = Signal()
    """The page layout, scrolling or page colors changed."""

    def __init__(
        self,
        engine: EngineClient,
        info: DocumentInfo,
        apply_edit: Callable[[Future], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.info = info
        self._apply_edit = apply_edit
        self._pages: tuple[PageInfo, ...] = info.pages
        self._fit = "width"
        self._zoom = 1.0
        self._scale = 1.0
        self._tops: list[float] = []
        self._total = QSize(0, 0)
        self._current = 0
        self._version = 0
        self._cache: OrderedDict[tuple, tuple[QPixmap, int]] = OrderedDict()
        self._cache_bytes = 0
        self._pending: set[tuple] = set()
        self._data: dict[int, _PageData] = {}
        self._tool = "select"
        self._options: dict = {}
        self._selection: tuple[tuple[int, int], tuple[int, int]] | None = None
        self._column: list[tuple[int, Word]] | None = None
        """Words picked with an Alt+drag box, a column of text, instead of a run of text."""
        self._drag: _Drag | None = None
        self._pending_link: Link | None = None
        self._overlays: dict[int, list[Rect]] = {}
        self._hits: list[SearchHit] = []
        self._current_hit: SearchHit | None = None
        self._selected: Annotation | None = None
        self._pick: tuple[str, Callable] | None = None
        self._editor: QWidget | None = None
        self._placement: bytes | None = None
        self._reserve = 0
        self._layout = "single"
        self._continuous = True
        self._page_colors = "normal"
        self._presenting = False
        self._rows: list[tuple[int, ...]] = []
        self._row_of: list[int] = []
        self._row_tops: list[float] = []
        self._row_heights: list[float] = []
        self._lefts: list[float] = []
        self._back: list[tuple[int, float]] = []
        self._forward: list[tuple[int, float]] = []
        self._flip_delta = 0
        self._flip_time = 0.0
        self.author = ""
        """The name put on new comments and markup."""
        self._auto_speed = 60.0
        """Pixels per second while scrolling automatically."""
        self._auto_carry = 0.0

        self.setFrameShape(QAbstractScrollArea.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.viewport().grabGesture(Qt.GestureType.PinchGesture)
        self.horizontalScrollBar().setSingleStep(40)
        self.verticalScrollBar().setSingleStep(40)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

        self._render_timer = QTimer(self, singleShot=True, interval=16)
        self._render_timer.timeout.connect(self._request_renders)
        self._zoom_timer = QTimer(self, singleShot=True, interval=150)
        self._zoom_timer.timeout.connect(self._schedule)
        self._auto_timer = QTimer(self, interval=16)
        self._auto_timer.timeout.connect(self._auto_step)
        current_theme().changed.connect(self.viewport().update)
        self._relayout()

    # Public API

    @property
    def pages(self) -> tuple[PageInfo, ...]:
        return self._pages

    @property
    def page_count(self) -> int:
        return len(self._pages)

    def current_page(self) -> int:
        return self._current

    def zoom(self) -> float:
        return self._zoom

    def fit_mode(self) -> str:
        return self._fit

    def tool(self) -> str:
        return self._tool

    def set_tool(self, name: str, **options: object) -> None:
        """Switch tools: select, highlight, underline, strikeout, squiggly, note, freetext, ink,
        rect, ellipse, line, arrow, eraser, area (snapshot), zoom (drag to zoom in on an
        area), signature, stamp, mark-x, mark-check, mark-dot, mark-box, mark-line."""
        self._finish_editor(commit=True)
        self._cancel_request()
        self._tool = name
        self._options = dict(options)
        self._placement = options.get("image") if name in ("signature", "stamp") else None
        if name != "select":
            self._select_annotation(None)
        self.viewport().setCursor(self._tool_cursor())
        self.tool_changed.emit(name)

    def set_pages(self, pages: tuple[PageInfo, ...]) -> None:
        """The page list changed (rotation, insert, delete…): re-layout and re-render."""
        anchor = self._current
        self._pages = pages
        self.info = DocumentInfo(
            self.info.doc_id,
            self.info.path,
            pages,
            self.info.metadata,
            self.info.password_protected,
            self.info.repaired,
        )
        self._data.clear()
        self._selection = None
        self._select_annotation(None)
        self.refresh()
        self._relayout()
        self.go_to_page(min(anchor, len(pages) - 1))
        self.current_page_changed.emit(self._current)  # the page count may have changed

    def refresh(self) -> None:
        """The document's content changed: re-render and reload per-page information."""
        self._version += 1
        self._data.clear()
        self._schedule()
        self.viewport().update()

    def go_to_page(self, index: int, point: tuple[float, float] | None = None) -> None:
        if not self._pages:
            return
        index = max(0, min(index, len(self._pages) - 1))
        if not self._continuous:
            self._set_current(index)  # shows the page's row, so the scroll below lands on it
        bar = self.verticalScrollBar()
        if point is not None:
            bar.setValue(int(self._tops[index] + point[1] * self._scale - 40))
        elif self._continuous:
            bar.setValue(int(self._row_tops[self._row_of[index]] - MARGIN / 2))
        else:
            bar.setValue(bar.minimum())
        self._set_current(index)
        self._reveal(index, point)

    def next_page(self) -> None:
        """Go to the next page, or the next spread when pages show side by side."""
        self._flip(+1)

    def previous_page(self) -> None:
        self._flip(-1, to_bottom=False)

    def set_zoom(self, zoom: float, anchor: QPointF | None = None) -> None:
        """Zoom to a fraction of actual size, keeping ``anchor`` (viewport point) still."""
        self._set_scale(self._scale_for_zoom(zoom), anchor)
        self._fit = "custom"

    def zoom_in(self) -> None:
        self.set_zoom(self._next_zoom(+1))

    def zoom_out(self) -> None:
        self.set_zoom(self._next_zoom(-1))

    def set_fit(self, mode: str) -> None:
        """``"width"``, ``"page"`` or ``"actual"`` (100 %)."""
        if mode == "actual":
            self.set_zoom(1.0)
            return
        self._fit = mode
        self._set_scale(self._fit_scale(), None, fit=mode)
        if mode == "page":
            self.go_to_page(self._current)
        self.zoom_changed.emit(self._zoom)

    def has_selection(self) -> bool:
        return self._selection is not None or bool(self._column)

    def selected_text(self) -> str:
        words = self._selected_words()
        parts: list[str] = []
        previous: tuple[int, int, int] | None = None
        for page, word in words:
            key = (page, word.block, word.line)
            if previous is not None:
                if key == previous:
                    parts.append(" ")
                elif parts[-1].endswith(("-", "­")) and word.text[:1].islower():
                    parts[-1] = parts[-1][:-1]  # a word broken across lines or pages
                else:
                    parts.append("\n\n" if page != previous[0] else "\n")
            parts.append(word.text)
            previous = key
        return "".join(parts)

    def copy_selection(self) -> None:
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text)
            self.message.emit("Copied text")

    def select_page_text(self) -> None:
        """Select every word on the current page."""
        data = self._page_data(self._current)
        if data.words:
            self._set_selection((self._current, 0), (self._current, len(data.words) - 1))
        else:
            self._load(self._current, "words", then=self.select_page_text)

    def clear_selection(self) -> None:
        self._set_selection(None, None)

    def set_search_hits(self, hits: list[SearchHit]) -> None:
        self._hits = list(hits)
        if self._current_hit not in self._hits:
            self._current_hit = None
        self.viewport().update()

    def show_hit(self, hit: SearchHit) -> None:
        self._current_hit = hit
        if not self._continuous:
            self._set_current(hit.page)
        rect = hit.rects[0]
        top = self._tops[hit.page] + rect[1] * self._scale
        bar = self.verticalScrollBar()
        if not bar.value() + 60 <= top <= bar.value() + self.viewport().height() - 60:
            bar.setValue(int(top - self.viewport().height() / 3))
        self._reveal(hit.page, (rect[0], rect[1]))
        self.viewport().update()

    def set_overlays(self, rects_by_page: dict[int, list[Rect]]) -> None:
        self._overlays = {page: list(rects) for page, rects in rects_by_page.items()}
        self.viewport().update()

    def request_area(self, prompt: str, callback: Callable[[int, Rect], None]) -> None:
        self._begin_request("request-area", prompt, callback)

    def request_point(
        self, prompt: str, callback: Callable[[int, tuple[float, float]], None]
    ) -> None:
        self._begin_request("request-point", prompt, callback)

    def place_image(self, image: bytes, kind: str = "signature") -> None:
        """Arm a one-shot placement: the next click (or drag) on a page places ``image``."""
        self.set_tool(kind, image=image)
        self.message.emit("Click on the page where it should go, or drag to size it")

    def rotate_current_page(self, degrees: int = 90) -> None:
        self._edit("pages.rotate", indexes=[self._current], degrees=degrees)

    def delete_selected_annotation(self) -> None:
        if self._selected is not None:
            annotation = self._selected
            self._select_annotation(None)
            self._edit("annots.delete", page=annotation.page, xref=annotation.xref)

    # Page display and navigation history

    def layout(self) -> str:
        return self._layout

    def continuous(self) -> bool:
        return self._continuous

    def set_layout(self, layout: str | None = None, continuous: bool | None = None) -> None:
        """Show ``"single"`` pages, ``"two"`` side by side, or two with the ``"cover"`` page
        alone; ``continuous`` scrolls through every page instead of one row at a time."""
        if layout is not None and layout not in LAYOUTS:
            raise ValueError(f"unknown layout {layout!r}")
        current = self._current
        self._layout = layout or self._layout
        if continuous is not None:
            self._continuous = continuous
        self._relayout()
        self.go_to_page(current)
        self.display_changed.emit()

    def page_colors(self) -> str:
        return self._page_colors

    def set_page_colors(self, mode: str) -> None:
        """``"normal"``, ``"night"`` (light text on dark pages) or ``"sepia"``."""
        if mode not in PAGE_COLORS:
            raise ValueError(f"unknown page colors {mode!r}")
        if mode != self._page_colors:
            self._page_colors = mode
            self.refresh()
            self.display_changed.emit()

    def set_presenting(self, presenting: bool) -> None:
        """The full-screen look: pages on black, without shadows."""
        self._presenting = presenting
        self.viewport().update()

    def auto_scrolling(self) -> bool:
        return self._auto_timer.isActive()

    def set_auto_scroll(self, on: bool) -> None:
        """Scroll down steadily; Up and Down change the speed and Escape stops."""
        if on == self._auto_timer.isActive():
            return
        if on:
            self._auto_carry = 0.0
            self._auto_timer.start()
            self.message.emit("Scrolling automatically. Up and Down change the speed, Esc stops.")
        else:
            self._auto_timer.stop()

    def can_go_back(self) -> bool:
        return bool(self._back)

    def can_go_forward(self) -> bool:
        return bool(self._forward)

    def jump_to(self, index: int, point: tuple[float, float] | None = None) -> None:
        """Go to a page and remember where the reader was, so that Back returns there."""
        if not self._pages:
            return
        if index != self._current or point is not None:
            self._back.append(self._position())
            del self._back[:-MAX_HISTORY]
            self._forward.clear()
            self.history_changed.emit()
        self.go_to_page(index, point)

    def back(self) -> None:
        if self._back:
            self._forward.append(self._position())
            self._restore_position(self._back.pop())
            self.history_changed.emit()

    def forward(self) -> None:
        if self._forward:
            self._back.append(self._position())
            self._restore_position(self._forward.pop())
            self.history_changed.emit()

    # Layout and scale

    def set_reserved_right(self, pixels: int) -> None:
        """Keep this much of the right edge free for floating controls when fitting."""
        self._reserve = pixels
        self._relayout()

    def _relayout(self) -> None:
        count = len(self._pages)
        self._current = min(self._current, max(0, count - 1))
        self._rows = _rows(count, self._layout)
        self._row_of = [0] * count
        for number, row in enumerate(self._rows):
            for index in row:
                self._row_of[index] = number
        if self._fit != "custom":
            self._scale = self._fit_scale()
        zoom = self._scale * 72 / self._dpi()
        if not math.isclose(zoom, self._zoom, rel_tol=1e-4):
            self._zoom = zoom
            self.zoom_changed.emit(zoom)
        scale = self._scale
        spread = self._layout != "single"
        widest = max((page.width for page in self._pages), default=0.0) * scale
        width = 2 * MARGIN + (2 * widest + GAP if spread else widest)
        middle = width / 2
        self._tops, self._lefts = [0.0] * count, [0.0] * count
        self._row_tops, self._row_heights = [], []
        y = float(MARGIN)
        for row in self._rows:
            height = max(self._pages[index].height for index in row) * scale
            self._row_tops.append(y)
            self._row_heights.append(height)
            for index in row:
                page = self._pages[index]
                page_width = page.width * scale
                if not spread:
                    self._lefts[index] = middle - page_width / 2
                elif self._is_left(index):
                    self._lefts[index] = middle - GAP / 2 - page_width
                else:
                    self._lefts[index] = middle + GAP / 2
                self._tops[index] = y + (height - page.height * scale) / 2
            y += height + GAP
        self._total = QSize(int(width), int(y - GAP + MARGIN))
        viewport = self.viewport().size()
        self.horizontalScrollBar().setPageStep(viewport.width())
        self.verticalScrollBar().setPageStep(viewport.height())
        self._update_ranges()
        self._schedule()
        self.viewport().update()

    def _update_ranges(self) -> None:
        """Scroll over every row, or only the current one when a row shows at a time. What
        fits in the view sits in its middle (left of the floating tools) instead of scrolling."""
        viewport = self.viewport().size()
        if self._continuous or not self._rows:
            left, right = 0.0, float(self._total.width())
            top, bottom = 0.0, float(self._total.height())
        else:
            row = self._row_of[self._current]
            pages = self._rows[row]
            left = min(self._lefts[i] for i in pages) - MARGIN
            right = max(self._lefts[i] + self._pages[i].width * self._scale for i in pages)
            right += MARGIN
            top = self._row_tops[row] - MARGIN
            bottom = self._row_tops[row] + self._row_heights[row] + MARGIN
        room = viewport.width() - self._reserve
        _set_range(self.horizontalScrollBar(), left, right, room, viewport.width())
        _set_range(self.verticalScrollBar(), top, bottom, viewport.height(), viewport.height())

    def _is_left(self, index: int) -> bool:
        """Whether a page sits on the left of its spread (the cover sits on the right)."""
        return index % 2 == (1 if self._layout == "cover" else 0)

    def _dpi(self) -> float:
        return float(self.logicalDpiX() or 96)

    def _scale_for_zoom(self, zoom: float) -> float:
        return max(MIN_ZOOM, min(zoom, MAX_ZOOM)) * self._dpi() / 72

    def _fit_scale(self) -> float:
        if not self._pages:
            return 1.0
        viewport = self.viewport().size()
        available_width = max(viewport.width() - 2 * MARGIN - self._reserve, 50)
        if self._layout != "single":
            available_width = max((available_width - GAP) / 2, 25)
        if self._fit == "page":
            current = min(self._current, len(self._pages) - 1)
            row = self._rows[self._row_of[current]] if self._rows else (current,)
            width = max(self._pages[index].width for index in row)
            height = max(self._pages[index].height for index in row)
            available_height = max(viewport.height() - 2 * MARGIN, 50)
            return min(available_width / width, available_height / height)
        return available_width / max(page.width for page in self._pages)

    def _set_scale(self, scale: float, anchor: QPointF | None, fit: str = "custom") -> None:
        """Zoom to ``scale`` keeping ``anchor`` still; ``fit`` says whether the new scale
        follows the view's size (``"width"``, ``"page"``) or stays as it is."""
        scale = max(self._scale_for_zoom(MIN_ZOOM), min(scale, self._scale_for_zoom(MAX_ZOOM)))
        if math.isclose(scale, self._scale, rel_tol=1e-4):
            return
        anchor = anchor or QPointF(self.viewport().width() / 2, self.viewport().height() / 2)
        located = self._locate(anchor)
        self._scale = scale
        self._fit = fit
        self._relayout()
        if located is not None:
            page, point = located
            x = self._page_left(page) + point.x() * scale - anchor.x()
            y = self._tops[page] + point.y() * scale - anchor.y()
            self.horizontalScrollBar().setValue(int(x))
            self.verticalScrollBar().setValue(int(y))
        self.zoom_changed.emit(self._zoom)
        self._zoom_timer.start()

    def _next_zoom(self, direction: int) -> float:
        steps = (
            0.1,
            0.25,
            0.33,
            0.5,
            0.67,
            0.75,
            0.9,
            1.0,
            1.1,
            1.25,
            1.5,
            1.75,
            2.0,
            2.5,
            3.0,
            4.0,
            5.0,
            6.0,
            8.0,
            12.0,
            16.0,
            24.0,
            32.0,
            64.0,
        )
        if direction > 0:
            return next((z for z in steps if z > self._zoom * 1.01), steps[-1])
        return next((z for z in reversed(steps) if z < self._zoom * 0.99), steps[0])

    def _page_left(self, index: int) -> float:
        return self._lefts[index]

    def _origin(self) -> QPointF:
        """Where document coordinate (0, 0) lies in the viewport."""
        return QPointF(-self.horizontalScrollBar().value(), -self.verticalScrollBar().value())

    def _page_rect(self, index: int) -> QRectF:
        """The page's rectangle in viewport coordinates."""
        origin = self._origin()
        page = self._pages[index]
        return QRectF(
            origin.x() + self._page_left(index),
            origin.y() + self._tops[index],
            page.width * self._scale,
            page.height * self._scale,
        )

    def _visible_range(self, extra: float = 0.0) -> range:
        """The pages in view; with ``extra``, also those that are nearly in view."""
        if not self._rows:
            return range(0)
        if not self._continuous:
            row = self._row_of[self._current]
            first, last = (
                (max(0, row - 1), min(len(self._rows) - 1, row + 1)) if extra else (row, row)
            )
        else:
            top = self.verticalScrollBar().value() - extra
            bottom = top + self.viewport().height() + 2 * extra
            first = max(0, bisect.bisect_right(self._row_tops, top) - 1)
            last = min(
                max(first, bisect.bisect_right(self._row_tops, bottom) - 1), len(self._rows) - 1
            )
        return range(self._rows[first][0], self._rows[last][-1] + 1)

    def _locate(self, position: QPointF) -> tuple[int, QPointF] | None:
        """The page under a viewport position and the position in that page's points."""
        for index in self._visible_range():
            rect = self._page_rect(index)
            if rect.adjusted(-GAP / 2, -GAP / 2, GAP / 2, GAP / 2).contains(position):
                return index, QPointF(
                    (position.x() - rect.x()) / self._scale,
                    (position.y() - rect.y()) / self._scale,
                )
        return None

    def _to_view(self, page: int, rect: Rect) -> QRectF:
        origin = self._page_rect(page).topLeft()
        x0, y0, x1, y1 = rect
        s = self._scale
        return QRectF(origin.x() + x0 * s, origin.y() + y0 * s, (x1 - x0) * s, (y1 - y0) * s)

    def _to_view_point(self, page: int, point: QPointF) -> QPointF:
        origin = self._page_rect(page).topLeft()
        return QPointF(origin.x() + point.x() * self._scale, origin.y() + point.y() * self._scale)

    def _scrolled(self) -> None:
        if self._continuous and self._rows:
            middle = self.verticalScrollBar().value() + self.viewport().height() / 3
            row = max(0, bisect.bisect_right(self._row_tops, middle) - 1)
            row = min(row, len(self._rows) - 1)
            if row != self._row_of[self._current]:  # keep the right-hand page of a spread
                self._set_current(self._rows[row][0])
        self._position_editor()
        self._schedule()

    def _set_current(self, index: int) -> None:
        if index != self._current and 0 <= index < len(self._pages):
            new_row = self._row_of[index] != self._row_of[self._current]
            self._current = index
            if new_row and not self._continuous:
                self._update_ranges()
                self._schedule()
                self.viewport().update()
            self.current_page_changed.emit(index)

    def _flip(self, direction: int, *, to_bottom: bool = True) -> None:
        """Go to the next or previous row of pages; going back from the top of a row shown
        on its own lands at the bottom of the previous one, like turning back a page."""
        if not self._rows:
            return
        row = self._row_of[self._current] + direction
        if 0 <= row < len(self._rows):
            self.go_to_page(self._rows[row][0])
            if direction < 0 and to_bottom and not self._continuous:
                bar = self.verticalScrollBar()
                bar.setValue(bar.maximum())

    def _reveal(self, index: int, point: tuple[float, float] | None) -> None:
        """Bring a point, or a page's row, into view sideways. Paging through single pages
        keeps the reader's sideways position, unless pages are fitted."""
        bar = self.horizontalScrollBar()
        if bar.minimum() == bar.maximum():
            return
        room = self.viewport().width() - self._reserve
        if point is not None:
            x = self._lefts[index] + point[0] * self._scale
            if not bar.value() <= x <= bar.value() + room - 40:
                bar.setValue(int(x - room / 2))
            return
        if self._layout == "single" and self._fit != "page":
            return
        pages = self._rows[self._row_of[index]]
        left = min(self._lefts[i] for i in pages)
        right = max(self._lefts[i] + self._pages[i].width * self._scale for i in pages)
        if right - left <= room:
            bar.setValue(int((left + right - room) / 2))
        elif not bar.value() <= self._lefts[index] <= bar.value() + room - 40:
            bar.setValue(int(self._lefts[index] - MARGIN / 2))

    def _center_on(self, page: int, x: float, y: float) -> None:
        """Scroll so that a point of a page is in the middle of the view."""
        room = self.viewport().width() - self._reserve
        self.horizontalScrollBar().setValue(int(self._lefts[page] + x * self._scale - room / 2))
        self.verticalScrollBar().setValue(
            int(self._tops[page] + y * self._scale - self.viewport().height() / 2)
        )

    def _position(self) -> tuple[int, float]:
        """The current page and how far down it the view starts, in points."""
        page = self._current
        return page, (self.verticalScrollBar().value() - self._tops[page]) / self._scale

    def _restore_position(self, position: tuple[int, float]) -> None:
        page, offset = position
        page = min(page, len(self._pages) - 1)
        self.go_to_page(page)
        self.verticalScrollBar().setValue(int(self._tops[page] + offset * self._scale))
        self._set_current(page)

    def _auto_step(self) -> None:
        self._auto_carry += self._auto_speed * self._auto_timer.interval() / 1000
        step = int(self._auto_carry)
        if not step:
            return
        self._auto_carry -= step
        bar = self.verticalScrollBar()
        if bar.value() < bar.maximum():
            bar.setValue(bar.value() + step)
        elif not self._continuous and self._row_of[self._current] + 1 < len(self._rows):
            self._flip(+1)
        else:
            self.set_auto_scroll(False)

    # Rendering

    def _schedule(self) -> None:
        self._render_timer.start()

    def _device_scale(self) -> float:
        return round(self._scale * self.devicePixelRatioF(), 4)

    def _request_renders(self) -> None:
        if not shiboken6.isValid(self):
            return
        scale = self._device_scale()
        visible = self._visible_range()
        nearby = self._visible_range(extra=self.viewport().height())
        for index in [*visible, *(i for i in nearby if i not in visible)]:
            page = self._pages[index]
            if page.width * page.height * scale * scale <= WHOLE_PAGE_PIXELS:
                self._request(index, scale, None)
            else:
                base = math.sqrt(WHOLE_PAGE_PIXELS / (page.width * page.height))
                self._request(index, round(base, 4), None)
                if index in visible:
                    for tile in self._visible_tiles(index, scale):
                        self._request(index, scale, tile)
        for index in self._visible_range():
            for kind in ("annots", "links", "fields"):
                self._load(index, kind)

    def _visible_tiles(self, index: int, scale: float) -> list[Rect]:
        rect = self._page_rect(index).intersected(QRectF(self.viewport().rect()))
        if rect.isEmpty():
            return []
        page_rect = self._page_rect(index)
        step = TILE / scale
        x0 = (rect.left() - page_rect.left()) / self._scale
        y0 = (rect.top() - page_rect.top()) / self._scale
        x1 = (rect.right() - page_rect.left()) / self._scale
        y1 = (rect.bottom() - page_rect.top()) / self._scale
        page = self._pages[index]
        tiles = []
        for ty in range(int(y0 // step), int(y1 // step) + 1):
            for tx in range(int(x0 // step), int(x1 // step) + 1):
                left, top = tx * step, ty * step
                if left < page.width and top < page.height:
                    tiles.append(
                        (left, top, min(left + step, page.width), min(top + step, page.height))
                    )
        return tiles

    def _request(self, index: int, scale: float, clip: Rect | None) -> None:
        key = (index, scale, clip)
        cached = self._cache.get(key)
        if (cached and cached[1] == self._version) or key in self._pending:
            return
        self._pending.add(key)
        version = self._version
        future = self.engine.render(self.info.doc_id, index, scale, clip, colors=self._page_colors)
        on_done(future, lambda done: self._rendered(done, key, version))

    def _rendered(self, future: Future, key: tuple, version: int) -> None:
        if not shiboken6.isValid(self):
            return
        self._pending.discard(key)
        try:
            image: RenderedImage = future.result()
        except EngineError:
            return
        qimage = QImage(
            image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
        ).copy()
        pixmap = QPixmap.fromImage(qimage)
        old = self._cache.pop(key, None)
        if old is not None:
            self._cache_bytes -= _bytes(old[0])
        self._cache[key] = (pixmap, version)
        self._cache_bytes += _bytes(pixmap)
        self._evict()
        self.viewport().update()
        if version != self._version:
            self._schedule()
        if key[2] is None:
            self.page_rendered.emit(key[0])

    def page_image(self, index: int) -> QImage | None:
        """The sharpest cached whole-page render, if any (used by the self-test)."""
        whole = [
            (key[1], pixmap)
            for key, (pixmap, _) in self._cache.items()
            if key[0] == index and key[2] is None
        ]
        return max(whole, key=lambda item: item[0])[1].toImage() if whole else None

    def _evict(self) -> None:
        visible = set(self._visible_range(extra=self.viewport().height()))
        for key in list(self._cache):
            if self._cache_bytes <= CACHE_BYTES:
                break
            if key[0] not in visible:
                self._cache_bytes -= _bytes(self._cache.pop(key)[0])

    def _best_pixmaps(self, index: int) -> list[tuple[QPixmap, float, Rect | None]]:
        """Cached renders of a page to draw, coarse first so sharper tiles paint over them."""
        scale = self._device_scale()
        whole = [
            (key, value) for key, value in self._cache.items() if key[0] == index and key[2] is None
        ]
        whole.sort(key=lambda item: abs(item[0][1] - scale))
        result = []
        if whole:
            (_, s, _), (pixmap, _) = whole[0]
            result.append((pixmap, s, None))
        result.extend(
            (pixmap, key[1], key[2])
            for key, (pixmap, _) in self._cache.items()
            if key[0] == index and key[2] is not None and key[1] == scale
        )
        return result

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        current = self._current
        self._relayout()
        if self._fit != "custom":
            self.go_to_page(current)
        self._position_editor()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        self.viewport().update()
        self._position_editor()
        self._schedule()

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = current_theme().colors
        painter = QPainter(self.viewport())
        painter.fillRect(
            event.rect(), QColor(0, 0, 0) if self._presenting else QColor(colors.canvas)
        )
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        for index in self._visible_range():
            self._paint_page(painter, index)
        self._paint_drag(painter)

    def _paint_page(self, painter: QPainter, index: int) -> None:
        colors = current_theme().colors
        rect = self._page_rect(index)
        painter.setPen(Qt.PenStyle.NoPen)
        shadow = QColor(0, 0, 0)
        for spread, alpha in () if self._presenting else SHADOW:
            shadow.setAlpha(alpha)
            painter.setBrush(shadow)
            painter.drawRect(rect.adjusted(-spread, -spread + 1, spread, spread + 1))
        painter.fillRect(rect, PAPER[self._page_colors])
        for pixmap, _scale, clip in self._best_pixmaps(index):
            if clip is None:
                painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
            else:
                painter.drawPixmap(self._to_view(index, clip), pixmap, QRectF(pixmap.rect()))
        data = self._data.get(index)
        if data and data.fields:
            painter.setBrush(QColor(0, 122, 255, 28))
            for form_field in data.fields:
                if form_field.kind not in ("button",) and not form_field.read_only:
                    painter.drawRect(self._to_view(index, form_field.rect))
        for hit in self._hits:
            if hit.page == index:
                color = (
                    QColor(255, 149, 0, 150)
                    if hit is self._current_hit
                    else QColor(255, 214, 10, 110)
                )
                for r in hit.rects:
                    painter.fillRect(self._to_view(index, r), color)
        for r in self._overlays.get(index, ()):
            painter.fillRect(self._to_view(index, r), QColor(255, 59, 48, 70))
            painter.setPen(QPen(QColor(255, 59, 48), 1))
            painter.drawRect(self._to_view(index, r))
            painter.setPen(Qt.PenStyle.NoPen)
        selection = QColor(colors.accent)
        selection.setAlpha(80)
        for r in self._selection_rects(index):
            painter.fillRect(self._to_view(index, r), selection)
        if self._selected is not None and self._selected.page == index:
            box = self._to_view(index, self._selected.rect).adjusted(-3, -3, 3, 3)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(colors.accent), 1.5, Qt.PenStyle.DashLine))
            painter.drawRect(box)
            if self._selected.kind in MOVABLE:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(colors.accent))
                for corner in (box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight()):
                    painter.drawEllipse(corner, 3.5, 3.5)

    def _paint_drag(self, painter: QPainter) -> None:
        drag = self._drag
        if drag is None or not drag.moved:
            return
        color = QColor(current_theme().colors.accent)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if drag.kind == "ink":
            tool_color = QColor.fromRgbF(*self._color("ink"))
            painter.setPen(
                QPen(
                    tool_color,
                    self._options.get("width", 2.0) * self._scale,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            path = QPainterPath()
            points = [self._to_view_point(drag.page, p) for p in drag.points]
            if points:
                path.moveTo(points[0])
                for point in points[1:]:
                    path.lineTo(point)
                painter.drawPath(path)
            return
        if drag.kind in ("line", "arrow"):
            painter.setPen(QPen(QColor.fromRgbF(*self._color(drag.kind)), 2))
            painter.drawLine(
                self._to_view_point(drag.page, drag.start),
                self._to_view_point(drag.page, drag.current),
            )
            return
        if drag.kind == "move" and drag.annotation is not None:
            dx = drag.current.x() - drag.start.x()
            dy = drag.current.y() - drag.start.y()
            x0, y0, x1, y1 = drag.annotation.rect
            painter.setPen(QPen(color, 1.5, Qt.PenStyle.DashLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self._to_view(drag.page, (x0 + dx, y0 + dy, x1 + dx, y1 + dy)))
            return
        if drag.kind in DRAG_SHAPES or drag.kind in ("signature", "stamp", "column"):
            rect = self._to_view(drag.page, _rect(drag.start, drag.current))
            fill = QColor(color)
            fill.setAlpha(40)
            painter.setPen(QPen(color, 1.5, Qt.PenStyle.DashLine))
            painter.setBrush(fill)
            if drag.kind == "ellipse":
                painter.drawEllipse(rect)
            else:
                painter.drawRect(rect)

    # Per-page information (words, links, annotations, form fields)

    def _page_data(self, index: int) -> _PageData:
        return self._data.setdefault(index, _PageData())

    def _load(self, index: int, kind: str, then: Callable[[], None] | None = None) -> None:
        data = self._page_data(index)
        if getattr(data, kind) is not None:
            return
        if then is not None:
            data.waiting.setdefault(kind, []).append(then)
        if kind in data.loading:
            return
        data.loading.add(kind)
        operation = {
            "words": "text.words",
            "links": "text.links",
            "annots": "annots.list",
            "fields": "forms.fields",
        }[kind]
        version = self._version
        future = self.engine.run(self.info.doc_id, operation, page=index)

        def loaded(done: Future) -> None:
            if not shiboken6.isValid(self) or version != self._version:
                return
            data.loading.discard(kind)
            try:
                setattr(data, kind, done.result())
            except EngineError:
                setattr(data, kind, [])
            self.viewport().update()
            for callback in data.waiting.pop(kind, []):
                callback()

        on_done(future, loaded)

    def _word_at(self, index: int, point: QPointF, nearest: bool = False) -> int | None:
        words = self._page_data(index).words
        if not words:
            return None
        x, y = point.x(), point.y()
        for number, word in enumerate(words):
            x0, y0, x1, y1 = word.rect
            if x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1:
                return number
        if not nearest:
            return None
        best, best_distance = None, float("inf")
        for number, word in enumerate(words):
            x0, y0, x1, y1 = word.rect
            dy = 0 if y0 <= y <= y1 else min(abs(y - y0), abs(y - y1))
            dx = 0 if x0 <= x <= x1 else min(abs(x - x0), abs(x - x1))
            distance = dy * 4 + dx
            if distance < best_distance:
                best, best_distance = number, distance
        return best

    def _link_at(self, index: int, point: QPointF) -> Link | None:
        for link in self._page_data(index).links or ():
            x0, y0, x1, y1 = link.rect
            if x0 <= point.x() <= x1 and y0 <= point.y() <= y1:
                return link
        return None

    def _annotation_at(self, index: int, point: QPointF) -> Annotation | None:
        for annotation in reversed(self._page_data(index).annots or ()):
            x0, y0, x1, y1 = annotation.rect
            if x0 - 2 <= point.x() <= x1 + 2 and y0 - 2 <= point.y() <= y1 + 2:
                return annotation
        return None

    def _field_at(self, index: int, point: QPointF) -> FormField | None:
        for form_field in self._page_data(index).fields or ():
            x0, y0, x1, y1 = form_field.rect
            if x0 <= point.x() <= x1 and y0 <= point.y() <= y1 and not form_field.read_only:
                return form_field
        return None

    # Selection

    def _set_selection(self, anchor: tuple[int, int] | None, focus: tuple[int, int] | None) -> None:
        had = self.has_selection()
        self._column = None
        self._selection = (anchor, focus) if anchor is not None and focus is not None else None
        self.viewport().update()
        if had or self._selection is not None:
            self.selection_changed.emit(self._selection is not None)

    def _selected_words(self) -> list[tuple[int, Word]]:
        if self._column:
            return self._column
        if self._selection is None:
            return []
        start, end = sorted(self._selection)
        result = []
        for page in range(start[0], end[0] + 1):
            words = self._page_data(page).words or []
            first = start[1] if page == start[0] else 0
            last = end[1] if page == end[0] else len(words) - 1
            result.extend((page, words[i]) for i in range(first, min(last, len(words) - 1) + 1))
        return result

    def _selection_rects(self, index: int) -> list[Rect]:
        if self._column:
            return _line_rects([word for page, word in self._column if page == index])
        if self._selection is None:
            return []
        start, end = sorted(self._selection)
        if not start[0] <= index <= end[0]:
            return []
        return _line_rects([w for p, w in self._selected_words() if p == index])

    # Mouse and keyboard

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()
        position = event.position()
        if event.button() == Qt.MouseButton.BackButton:
            self.back()
            return
        if event.button() == Qt.MouseButton.ForwardButton:
            self.forward()
            return
        if event.button() == Qt.MouseButton.MiddleButton:
            self._drag = _Drag("pan", -1, QPointF(), QPointF(), position, self._scroll_values())
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self._finish_editor(commit=True)
        located = self._locate(position)
        if located is None:
            self._set_selection(None, None)
            self._select_annotation(None)
            self._drag = _Drag("pan", -1, QPointF(), QPointF(), position, self._scroll_values())
            return
        page, point = located
        self._pending_link = None
        tool = self._tool
        drag = _Drag(tool, page, point, point, position, self._scroll_values(), [point])
        if tool == "select":
            drag = self._press_select(page, point, position, event)
        elif tool in TEXT_MARKUP:
            self._load(page, "words")
            word = self._word_at(page, point, nearest=True)
            drag.kind = "text"
            if word is not None:
                self._set_selection((page, word), (page, word))
        self._drag = drag

    def _press_select(
        self, page: int, point: QPointF, position: QPointF, event: QMouseEvent
    ) -> _Drag:
        drag = _Drag("text", page, point, point, position, self._scroll_values())
        if event.modifiers() & Qt.KeyboardModifier.AltModifier:
            self._load(page, "words")
            self._set_selection(None, None)
            return _Drag("column", page, point, point, position)
        form_field = self._field_at(page, point)
        if form_field is not None:
            self._activate_field(form_field)
            return _Drag("none", page, point, point, position)
        annotation = self._annotation_at(page, point)
        if annotation is not None and annotation.kind not in (
            "Highlight",
            "Underline",
            "StrikeOut",
            "Squiggly",
        ):
            self._select_annotation(annotation)
            return _Drag("move", page, point, point, position, annotation=annotation)
        self._load(page, "words")
        word = self._word_at(page, point)
        link = self._link_at(page, point)
        if link is not None and word is None:
            self._pending_link = link
            return _Drag("none", page, point, point, position)
        if annotation is not None:
            self._select_annotation(annotation)
        else:
            self._select_annotation(None)
        if word is None:
            self._pending_link = link
            self._set_selection(None, None)
            return _Drag("pan", page, point, point, position, self._scroll_values())
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier and self._selection:
            self._set_selection(self._selection[0], (page, word))
        else:
            self._set_selection((page, word), (page, word))
        self._pending_link = link
        return drag

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        position = event.position()
        drag = self._drag
        if drag is None:
            self._update_hover(position)
            return
        if not drag.moved and (position - drag.viewport_start).manhattanLength() > 3:
            drag.moved = True
            self._pending_link = None
        if drag.kind == "pan":
            delta = position - drag.viewport_start
            self.horizontalScrollBar().setValue(int(drag.scroll[0] - delta.x()))
            self.verticalScrollBar().setValue(int(drag.scroll[1] - delta.y()))
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        point = self._page_point(drag.page, position)
        drag.current = point
        if drag.kind == "text":
            located = self._locate(position)
            if located is not None:
                page, page_point = located
                self._load(page, "words")
                word = self._word_at(page, page_point, nearest=True)
                if word is not None and self._selection is not None:
                    self._set_selection(self._selection[0], (page, word))
                elif word is not None:
                    self._set_selection((page, word), (page, word))
            self._autoscroll(position)
        elif drag.kind == "ink":
            drag.points.append(point)
        self.viewport().update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        drag, self._drag = self._drag, None
        self.viewport().setCursor(self._tool_cursor())
        if drag is None:
            return
        if self._pending_link is not None and not drag.moved:
            link, self._pending_link = self._pending_link, None
            self._follow(link)
            return
        handler = {
            "text": self._finish_text,
            "ink": self._finish_ink,
            "move": self._finish_move,
            "note": self._finish_note,
            "eraser": self._finish_eraser,
            "request-point": self._finish_request_point,
            "edit-text": self._finish_edit_text,
            "column": self._finish_column,
        }.get(drag.kind)
        if handler is not None:
            handler(drag)
        elif drag.kind in DRAG_SHAPES:
            self._finish_shape(drag)
        elif drag.kind in ("signature", "stamp"):
            self._finish_placement(drag)
        elif drag.kind in MARKS:
            self._finish_mark(drag)
        self.viewport().update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self._tool != "select":
            self.mousePressEvent(event)  # quick clicks with a tool are clicks, not one double
            return
        located = self._locate(event.position())
        if located is None:
            return
        page, point = located
        annotation = self._annotation_at(page, point)
        if annotation is not None and annotation.kind in (
            "Text",
            "FreeText",
            "Square",
            "Circle",
            "Ink",
            "Line",
            "Stamp",
        ):
            self._edit_comment(annotation)
            return
        word = self._word_at(page, point)
        if word is not None:
            self._set_selection((page, word), (page, word))

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = event.angleDelta().y() / 120
            self._set_scale(self._scale * (1.1**steps), event.position())
            event.accept()
            return
        if not self._continuous and self._wheel_turns_page(event.angleDelta().y()):
            event.accept()
            return
        super().wheelEvent(event)

    def _wheel_turns_page(self, delta: int) -> bool:
        """Scrolling past the end of a row shown on its own turns the page."""
        bar = self.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() if delta < 0 else bar.value() <= bar.minimum()
        if not delta or not at_end:
            self._flip_delta = 0
            return False
        now = time.monotonic()
        if now - self._flip_time > FLIP_PAUSE:  # momentum from the last turn doesn't count
            self._flip_delta += abs(delta)
            if self._flip_delta >= 120:
                self._flip_delta = 0
                self._flip_time = now
                self._flip(+1 if delta < 0 else -1)
        return True

    def event(self, event) -> bool:
        if (
            isinstance(event, QNativeGestureEvent)
            and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture
        ):
            position = self.viewport().mapFromGlobal(event.globalPosition().toPoint())
            self._set_scale(self._scale * (1 + event.value()), QPointF(position))
            return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        bar = self.verticalScrollBar()
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        down = key == Qt.Key.Key_PageDown or (key == Qt.Key.Key_Space and not shift)
        up = key == Qt.Key.Key_PageUp or (key == Qt.Key.Key_Space and shift)
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selection()
        elif event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_page_text()
        elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self._selected is not None:
            self.delete_selected_annotation()
        elif key == Qt.Key.Key_Escape:
            if self._auto_timer.isActive():
                self.set_auto_scroll(False)
            elif self._pick is not None:
                self._cancel_request()
                self.set_tool("select")
            elif self._tool != "select":
                self.set_tool("select")
            elif self.has_selection() or self._selected is not None:
                self._set_selection(None, None)
                self._select_annotation(None)
            else:
                event.ignore()  # the window may leave full screen or read mode
        elif self._auto_timer.isActive() and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            factor = 1.25 if key == Qt.Key.Key_Down else 0.8
            self._auto_speed = max(10.0, min(self._auto_speed * factor, 2000.0))
        elif down or up:
            at_end = bar.value() >= bar.maximum() if down else bar.value() <= bar.minimum()
            if at_end and not self._continuous:
                self._flip(+1 if down else -1)
            else:
                bar.triggerAction(
                    bar.SliderAction.SliderPageStepAdd
                    if down
                    else bar.SliderAction.SliderPageStepSub
                )
        elif key == Qt.Key.Key_Home:
            self.go_to_page(0)
        elif key == Qt.Key.Key_End:
            self.go_to_page(len(self._pages) - 1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Left) and (
            self._fit == "page"
            or (not self._continuous and self.horizontalScrollBar().maximum() <= 0)
        ):
            self._flip(+1 if key == Qt.Key.Key_Right else -1, to_bottom=False)
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        position = QPointF(event.pos())
        located = self._locate(position)
        menu = QMenu(self)
        if located is not None:
            page, point = located
            annotation = self._annotation_at(page, point)
            if annotation is not None and not self.has_selection():
                self._select_annotation(annotation)
                menu.addAction("Edit Comment…", lambda: self._edit_comment(annotation))
                colors = menu.addMenu("Color")
                for name, rgb in (
                    ("Yellow", (1.0, 0.84, 0.0)),
                    ("Green", (0.2, 0.78, 0.35)),
                    ("Blue", (0.0, 0.48, 1.0)),
                    ("Pink", (1.0, 0.18, 0.57)),
                    ("Red", (0.93, 0.18, 0.18)),
                    ("Black", (0.0, 0.0, 0.0)),
                ):
                    colors.addAction(
                        name,
                        lambda rgb=rgb: self._edit(
                            "annots.update", page=annotation.page, xref=annotation.xref, color=rgb
                        ),
                    )
                menu.addSeparator()
                menu.addAction("Delete", self.delete_selected_annotation)
        if self.has_selection():
            menu.addAction("Copy", self.copy_selection)
            menu.addSeparator()
            for kind, title in (
                ("highlight", "Highlight"),
                ("underline", "Underline"),
                ("strikeout", "Strikethrough"),
            ):
                menu.addAction(title, lambda kind=kind: self._markup_selection(kind))
            menu.addAction("Add Note to Selection", self._note_on_selection)
            menu.addSeparator()
            menu.addAction(
                "Ask AI About This", lambda: self.ask_ai_requested.emit(self.selected_text())
            )
        if menu.isEmpty() and located is not None:
            if self._back:
                menu.addAction("Back", self.back)
                menu.addSeparator()
            menu.addAction("Select All Text on Page", self.select_page_text)
            menu.addAction("Rotate Page Clockwise", lambda: self.rotate_current_page(90))
            menu.addSeparator()
            menu.addAction("Fit Width", lambda: self.set_fit("width"))
            menu.addAction("Fit Page", lambda: self.set_fit("page"))
            menu.addAction("Actual Size", lambda: self.set_fit("actual"))
            menu.addAction("Zoom In on an Area", lambda: self.set_tool("zoom"))
        if not menu.isEmpty():
            menu.exec(event.globalPos())

    def _update_hover(self, position: QPointF) -> None:
        located = self._locate(position)
        cursor = self._tool_cursor()
        if located is not None and self._tool == "select":
            page, point = located
            self._load(page, "words")
            if self._field_at(page, point) or self._link_at(page, point):
                cursor = Qt.CursorShape.PointingHandCursor
            elif self._annotation_at(page, point):
                cursor = Qt.CursorShape.SizeAllCursor
            elif self._word_at(page, point) is not None:
                cursor = Qt.CursorShape.IBeamCursor
        self.viewport().setCursor(cursor)

    def _tool_cursor(self) -> QCursor:
        if self._tool == "select":
            return QCursor(Qt.CursorShape.ArrowCursor)
        if self._tool in (*TEXT_MARKUP, "edit-text"):
            return QCursor(Qt.CursorShape.IBeamCursor)
        if self._tool == "eraser":
            return QCursor(Qt.CursorShape.PointingHandCursor)
        return QCursor(Qt.CursorShape.CrossCursor)

    def _page_point(self, page: int, position: QPointF) -> QPointF:
        rect = self._page_rect(page)
        return QPointF(
            (position.x() - rect.x()) / self._scale, (position.y() - rect.y()) / self._scale
        )

    def _scroll_values(self) -> tuple[int, int]:
        return self.horizontalScrollBar().value(), self.verticalScrollBar().value()

    def _autoscroll(self, position: QPointF) -> None:
        height = self.viewport().height()
        bar = self.verticalScrollBar()
        if position.y() < 20:
            bar.setValue(bar.value() - 20)
        elif position.y() > height - 20:
            bar.setValue(bar.value() + 20)

    # Finishing gestures

    def _finish_text(self, drag: _Drag) -> None:
        if self._tool in TEXT_MARKUP and self._selection is not None:
            self._markup_selection(self._tool)

    def _finish_column(self, drag: _Drag) -> None:
        """Select the words inside the dragged box: a column of text."""
        words = self._page_data(drag.page).words
        if words is None:
            self._load(drag.page, "words", then=lambda: self._finish_column(drag))
            return
        x0, y0, x1, y1 = _rect(drag.start, drag.current)
        inside = [
            (drag.page, word)
            for word in words
            if x0 <= (word.rect[0] + word.rect[2]) / 2 <= x1
            and y0 <= (word.rect[1] + word.rect[3]) / 2 <= y1
        ]
        had = self.has_selection()
        self._selection = None
        self._column = inside or None
        self.viewport().update()
        if had or inside:
            self.selection_changed.emit(self.has_selection())

    def _markup_selection(self, kind: str) -> None:
        by_page: dict[int, list[Word]] = {}
        for page, word in self._selected_words():
            by_page.setdefault(page, []).append(word)
        for page, words in by_page.items():
            self._edit(
                "annots.add",
                page=page,
                kind=kind,
                rects=_line_rects(words),
                color=self._color(kind),
                text=" ".join(w.text for w in words)[:500],
            )
        self._set_selection(None, None)

    def _note_on_selection(self) -> None:
        words = self._selected_words()
        if not words:
            return
        page, word = words[0]
        text, ok = QInputDialog.getMultiLineText(self, "Add note", "Comment:")
        if ok:
            self._markup_selection("highlight")
            self._edit(
                "annots.add", page=page, kind="note", point=(word.rect[2], word.rect[1]), text=text
            )

    def _finish_note(self, drag: _Drag) -> None:
        text, ok = QInputDialog.getMultiLineText(self, "Add note", "Comment:")
        if ok:
            point = (drag.current.x(), drag.current.y())
            self._edit(
                "annots.add",
                page=drag.page,
                kind="note",
                point=point,
                text=text,
            )

    def _finish_ink(self, drag: _Drag) -> None:
        points = [(p.x(), p.y()) for p in _simplify(drag.points)]
        if len(points) >= 2:
            self._edit(
                "annots.add",
                page=drag.page,
                kind="ink",
                strokes=[points],
                color=self._color("ink"),
                width=self._options.get("width", 2.0),
            )

    def _finish_shape(self, drag: _Drag) -> None:
        rect = _rect(drag.start, drag.current)
        tiny = rect[2] - rect[0] < 4 and rect[3] - rect[1] < 4
        kind = drag.kind
        if kind == "request-area":
            if not tiny and self._pick is not None:
                _, callback = self._pick
                self._end_request()
                callback(drag.page, rect)
            return
        if kind == "area":
            if not tiny:
                self._snapshot(drag.page, rect)
            return
        if kind == "zoom":
            self._zoom_to_area(drag.page, rect, drag.current)
            return
        if kind == "freetext":
            if tiny:
                rect = (rect[0], rect[1], rect[0] + 180, rect[1] + 40)
            self._open_text_box(drag.page, rect)
            return
        if kind in ("line", "arrow"):
            if not tiny:
                self._edit(
                    "annots.add",
                    page=drag.page,
                    kind=kind,
                    point=(drag.start.x(), drag.start.y()),
                    end=(drag.current.x(), drag.current.y()),
                    color=self._color(kind),
                    width=self._options.get("width", 2.0),
                )
            return
        if not tiny:
            self._edit(
                "annots.add",
                page=drag.page,
                kind=kind,
                rect=rect,
                color=self._color(kind),
                width=self._options.get("width", 2.0),
            )

    def _zoom_to_area(self, page: int, rect: Rect, point: QPointF) -> None:
        """Fill the view with a dragged area, or zoom in twice as far around a click."""
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if width < 4 and height < 4:
            self._set_scale(self._scale * 2, self._to_view_point(page, point))
            return
        room = self.viewport().width() - self._reserve
        self._set_scale(
            0.95 * min(room / max(width, 1), self.viewport().height() / max(height, 1)), None
        )
        self._center_on(page, (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)

    def _finish_move(self, drag: _Drag) -> None:
        annotation = drag.annotation
        if annotation is None or not drag.moved or annotation.kind not in MOVABLE:
            return
        dx = drag.current.x() - drag.start.x()
        dy = drag.current.y() - drag.start.y()
        x0, y0, x1, y1 = annotation.rect
        self._edit(
            "annots.update",
            page=annotation.page,
            xref=annotation.xref,
            rect=(x0 + dx, y0 + dy, x1 + dx, y1 + dy),
        )

    def _finish_eraser(self, drag: _Drag) -> None:
        self._load(drag.page, "annots")
        annotation = self._annotation_at(drag.page, drag.current)
        if annotation is not None:
            self._edit("annots.delete", page=drag.page, xref=annotation.xref)

    def _finish_placement(self, drag: _Drag) -> None:
        image = self._placement
        if image is None:
            return
        rect = _rect(drag.start, drag.current)
        if rect[2] - rect[0] < 8:
            width = float(self._options.get("width_pt", 180.0))
            height = width * float(self._options.get("aspect", 0.35))
            rect = (
                drag.current.x() - width / 2,
                drag.current.y() - height / 2,
                drag.current.x() + width / 2,
                drag.current.y() + height / 2,
            )
        self._edit("annots.add", page=drag.page, kind="stamp", rect=rect, image=image)
        if not self._options.get("sticky"):
            self.set_tool("select")

    def _finish_mark(self, drag: _Drag) -> None:
        x, y = drag.current.x(), drag.current.y()
        size = float(self._options.get("size", 10.0))
        color = self._color("mark")
        page = drag.page
        if self._tool == "mark-x":
            strokes = [
                [(x - size, y - size), (x + size, y + size)],
                [(x - size, y + size), (x + size, y - size)],
            ]
            self._edit("annots.add", page=page, kind="ink", strokes=strokes, color=color, width=1.5)
        elif self._tool == "mark-check":
            strokes = [[(x - size, y), (x - size / 3, y + size * 0.8), (x + size, y - size)]]
            self._edit("annots.add", page=page, kind="ink", strokes=strokes, color=color, width=1.8)
        elif self._tool == "mark-dot":
            r = size / 3
            self._edit(
                "annots.add",
                page=page,
                kind="ellipse",
                rect=(x - r, y - r, x + r, y + r),
                color=color,
                fill=color,
            )
        elif self._tool == "mark-box":
            self._edit(
                "annots.add",
                page=page,
                kind="rect",
                rect=(x - size, y - size, x + size, y + size),
                color=color,
                width=1.2,
            )
        elif self._tool == "mark-line":
            self._edit(
                "annots.add",
                page=page,
                kind="line",
                point=(x - size * 2, y),
                end=(x + size * 2, y),
                color=color,
                width=1.2,
            )

    def _finish_request_point(self, drag: _Drag) -> None:
        if self._pick is not None:
            _, callback = self._pick
            self._end_request()
            callback(drag.page, (drag.current.x(), drag.current.y()))

    # Tools that need more input

    def _finish_edit_text(self, drag: _Drag) -> None:
        page, point = drag.page, drag.current
        version = self._version

        def loaded(done: Future) -> None:
            if not shiboken6.isValid(self) or version != self._version or done.exception():
                return
            for block in done.result():
                x0, y0, x1, y1 = block.rect
                if x0 - 2 <= point.x() <= x1 + 2 and y0 - 2 <= point.y() <= y1 + 2:
                    self._open_block_editor(block)
                    return
            self.message.emit("Click on a paragraph of text to edit it")

        on_done(self.engine.run(self.info.doc_id, "content.text_blocks", page=page), loaded)

    def _open_block_editor(self, block: TextBlock) -> None:
        editor = QPlainTextEdit(self.viewport())
        editor.setPlainText(block.text)
        font = editor.font()
        font.setPixelSize(max(8, int(block.font_size * self._scale)))
        font.setBold(block.bold)
        font.setItalic(block.italic)
        editor.setFont(font)
        red, green, blue = (round(c * 255) for c in block.color)
        editor.setStyleSheet(
            f"QPlainTextEdit {{ background: white; color: rgb({red}, {green}, {blue});"
            " border: 1.5px solid #0a84ff; border-radius: 3px; }"
        )
        editor.setProperty("target", ("edit-text", block.page, block.rect, block))
        self._show_editor(editor)

    def _open_text_box(self, page: int, rect: Rect) -> None:
        editor = QPlainTextEdit(self.viewport())
        editor.setPlaceholderText("Type here — click outside to finish")
        size = float(self._options.get("font_size", 12.0))
        font = editor.font()
        font.setPixelSize(max(8, int(size * self._scale)))
        editor.setFont(font)
        editor.setStyleSheet(
            "QPlainTextEdit { background: rgba(255,255,255,235); color: #111;"
            " border: 1.5px dashed #0a84ff; border-radius: 3px; }"
        )
        editor.setProperty("target", ("freetext", page, rect))
        self._show_editor(editor)

    def _activate_field(self, form_field: FormField) -> None:
        if form_field.kind in ("checkbox", "radio"):
            checked = form_field.value not in ("", "Off")
            if form_field.kind == "radio" and checked:
                return
            self._set_field(form_field, "Off" if checked else form_field.on_value or "Yes")
            return
        if form_field.kind == "signature":
            self.signature_needed.emit()
            return
        if form_field.kind in ("combobox", "listbox"):
            editor = QComboBox(self.viewport())
            editor.addItems(list(form_field.choices))
            if form_field.value in form_field.choices:
                editor.setCurrentText(form_field.value)
            editor.activated.connect(lambda _index: self._finish_editor(commit=True))
            editor.setProperty("target", ("field", form_field))
            self._show_editor(editor)
            editor.showPopup()
            return
        if form_field.kind == "text":
            if form_field.multiline:
                editor = QPlainTextEdit(self.viewport())
                editor.setPlainText(form_field.value)
            else:
                editor = QLineEdit(self.viewport())
                editor.setText(form_field.value)
                editor.returnPressed.connect(lambda: self._finish_editor(commit=True))
            editor.setStyleSheet("background: white; color: #111; border: 1.5px solid #0a84ff;")
            editor.setProperty("target", ("field", form_field))
            self._show_editor(editor)

    def _show_editor(self, editor: QWidget) -> None:
        self._finish_editor(commit=True)
        self._editor = editor
        editor.installEventFilter(self)
        self._position_editor()
        editor.show()
        editor.setFocus()

    def _position_editor(self) -> None:
        editor = self._editor
        if editor is None or not shiboken6.isValid(editor):
            return
        target = editor.property("target")
        if target[0] == "field":
            page, rect = target[1].page, target[1].rect
        else:
            page, rect = target[1], target[2]
        view_rect = self._to_view(page, rect).toAlignedRect()
        view_rect.setHeight(max(view_rect.height(), 24))
        editor.setGeometry(view_rect)

    def eventFilter(self, watched, event) -> bool:
        if watched is self._editor:
            ignored = (Qt.FocusReason.ActiveWindowFocusReason, Qt.FocusReason.PopupFocusReason)
            if (
                event.type() == event.Type.FocusOut
                and not isinstance(watched, QComboBox)
                and event.reason() not in ignored
            ):
                QTimer.singleShot(0, lambda: self._finish_editor(commit=True))
            elif event.type() == event.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self._finish_editor(commit=False)
                return True
        return super().eventFilter(watched, event)

    def _finish_editor(self, commit: bool) -> None:
        editor, self._editor = self._editor, None
        if editor is None or not shiboken6.isValid(editor):
            return
        target = editor.property("target")
        if isinstance(editor, QComboBox):
            value = editor.currentText()
        elif isinstance(editor, QLineEdit):
            value = editor.text()
        else:
            value = editor.toPlainText()
        editor.removeEventFilter(self)
        editor.hide()
        editor.deleteLater()
        if not commit:
            return
        if target[0] == "field":
            form_field = target[1]
            if value != form_field.value:
                self._set_field(form_field, value)
        elif target[0] == "edit-text":
            block = target[3]
            if value != block.text:
                self._edit(
                    "content.replace_text",
                    page=block.page,
                    rect=block.rect,
                    text=value,
                    font_size=block.font_size,
                    font=block.font,
                    color=block.color,
                )
        elif target[0] == "freetext" and value.strip():
            _, page, rect = target
            self._edit(
                "annots.add",
                page=page,
                kind="freetext",
                rect=rect,
                text=value,
                font_size=float(self._options.get("font_size", 12.0)),
            )
        self.setFocus()

    def _set_field(self, form_field: FormField, value: str) -> None:
        self._edit("forms.set", page=form_field.page, xref=form_field.xref, value=value)

    def _edit_comment(self, annotation: Annotation) -> None:
        text, ok = QInputDialog.getMultiLineText(self, "Comment", "Comment:", annotation.contents)
        if ok and text != annotation.contents:
            self._edit("annots.update", page=annotation.page, xref=annotation.xref, contents=text)

    def _follow(self, link: Link) -> None:
        if link.kind == "page" and link.page is not None:
            self.jump_to(link.page, link.point)
        elif link.kind == "uri" and link.uri:
            answer = QMessageBox.question(
                self, "Open link?", f"Open this link in your browser?\n\n{link.uri}"
            )
            if answer == QMessageBox.StandardButton.Yes:
                QDesktopServices.openUrl(QUrl(link.uri))
        else:
            self.message.emit("Blocked a link that tries to open a file or program")

    def _snapshot(self, page: int, rect: Rect) -> None:
        future = self.engine.render(self.info.doc_id, page, 4.0, rect)

        def copied(done: Future) -> None:
            try:
                image: RenderedImage = done.result()
            except EngineError as exc:
                self.message.emit(f"Couldn't copy that area: {exc}")
                return
            qimage = QImage(
                image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
            ).copy()
            QGuiApplication.clipboard().setImage(qimage)
            self.message.emit("Copied the selected area as an image")

        on_done(future, copied)

    def _begin_request(self, kind: str, prompt: str, callback: Callable) -> None:
        self._finish_editor(commit=True)
        previous_tool = self._tool
        self._tool = kind
        self._pick = (prompt, callback)
        self._options["return_to"] = previous_tool
        self.viewport().setCursor(QCursor(Qt.CursorShape.CrossCursor))
        self.message.emit(prompt)

    def _end_request(self) -> None:
        self._pick = None
        self._tool = self._options.pop("return_to", "select")
        self.viewport().setCursor(self._tool_cursor())

    def _cancel_request(self) -> None:
        if self._pick is not None:
            self._end_request()

    def _select_annotation(self, annotation: Annotation | None) -> None:
        if annotation != self._selected:
            self._selected = annotation
            self.annotation_selected.emit(annotation)
            self.viewport().update()

    def _color(self, kind: str) -> tuple[float, float, float]:
        return tuple(self._options.get("color") or COLORS.get(kind, (0.93, 0.18, 0.18)))

    def _edit(self, operation: str, **kwargs: object) -> None:
        if operation == "annots.add" and self.author:
            kwargs.setdefault("author", self.author)
        self._apply_edit(self.engine.run(self.info.doc_id, operation, **kwargs))


def _rows(count: int, layout: str) -> list[tuple[int, ...]]:
    """The pages of each row: one per row, or pairs, after a lone cover in "cover" layout."""
    if layout == "single":
        return [(index,) for index in range(count)]
    first = 1 if layout == "cover" else 0
    rows: list[tuple[int, ...]] = [(0,)] if first and count else []
    rows.extend(tuple(range(start, min(start + 2, count))) for start in range(first, count, 2))
    return rows


def _set_range(bar: QScrollBar, start: float, end: float, room: float, view: float) -> None:
    """Scroll over ``start``..``end`` in a view ``view`` pixels long; content that fits in
    ``room`` pixels is centered in that room instead."""
    if end - start <= room:
        value = int(start - (room - (end - start)) / 2)
        bar.setRange(value, value)
    else:
        bar.setRange(int(start), max(int(start), int(end - view)))


def _rect(a: QPointF, b: QPointF) -> Rect:
    return (min(a.x(), b.x()), min(a.y(), b.y()), max(a.x(), b.x()), max(a.y(), b.y()))


def _line_rects(words: list[Word]) -> list[Rect]:
    """Merge words that share a line into one rectangle per line."""
    lines: dict[tuple[int, int], list[float]] = {}
    order: list[tuple[int, int]] = []
    for word in words:
        key = (word.block, word.line)
        x0, y0, x1, y1 = word.rect
        if key not in lines:
            lines[key] = [x0, y0, x1, y1]
            order.append(key)
        else:
            box = lines[key]
            box[0], box[1] = min(box[0], x0), min(box[1], y0)
            box[2], box[3] = max(box[2], x1), max(box[3], y1)
    return [tuple(lines[key]) for key in order]


def _simplify(points: list[QPointF], tolerance: float = 0.6) -> list[QPointF]:
    """Drop points closer than ``tolerance`` points to the previous kept one."""
    kept: list[QPointF] = []
    for point in points:
        if not kept or (point - kept[-1]).manhattanLength() >= tolerance:
            kept.append(point)
    return kept


def _bytes(pixmap: QPixmap) -> int:
    return pixmap.width() * pixmap.height() * 4


_ = QBrush  # keeps the import list readable for future painting helpers
