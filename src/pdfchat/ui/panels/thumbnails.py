"""Page thumbnails: a vertical strip of small page images, rendered only when they show."""

import weakref
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QLabel,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from pdfchat.core.engine import EngineError, PageInfo, RenderedImage
from pdfchat.core.engine.types import EditResult
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import ApplyEdit, ListView, Panel, Picker, count_text, qcolor, themed_icon
from pdfchat.ui.theme import current_theme

MAX_WIDTH, MIN_WIDTH = 128, 56
"""Thumbnail width range in pixels; within it thumbnails follow the panel's width."""
WIDTH_STEP = 8
"""Thumbnail widths snap to multiples of this, so resizing the panel rarely re-renders."""
TALLEST = 1.5
"""Tallest thumbnail, as a multiple of its width (long receipts and the like)."""
SIDE = 28
"""Room kept left and right of a thumbnail."""
SCROLLBAR = 12
"""Room kept for the scroll bar, so it showing up never changes the layout."""
TOP, GAP, BOTTOM = 10, 6, 8
RING = 4
"""Gap between a thumbnail and the ring marking the current page."""
PREFETCH = 3
"""Thumbnails rendered beyond each end of the visible ones."""
MAX_IN_FLIGHT = 2
"""Renders waiting on the engine at once; the page view shares the engine."""
MAX_SCALE = 64.0
CACHE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _Thumbnail:
    pixmap: QPixmap
    width: int
    """Device pixels it was rendered at."""
    edit: int
    """The document's edit count when it was rendered."""
    size: tuple[float, float]
    """The page size it shows; after a rotation it can't stand in until re-rendered."""

    @property
    def nbytes(self) -> int:
        return self.pixmap.width() * self.pixmap.height() * 4


class _Cache:
    """Thumbnails by (document, page); the least recently used go once over budget."""

    def __init__(self, budget: int) -> None:
        self._budget = budget
        self._items: OrderedDict[tuple[int, int], _Thumbnail] = OrderedDict()
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: tuple[int, int]) -> _Thumbnail | None:
        item = self._items.get(key)
        if item is not None:
            self._items.move_to_end(key)
        return item

    def put(self, key: tuple[int, int], item: _Thumbnail) -> None:
        self._drop(key)
        self._items[key] = item
        self._bytes += item.nbytes
        while self._bytes > self._budget and len(self._items) > 1:
            self._drop(next(iter(self._items)))

    def invalidate(self, doc_id: int, pages: tuple[PageInfo, ...], renumbered: bool) -> None:
        """Forget a document's thumbnails that no longer match its pages."""
        for key in [key for key in self._items if key[0] == doc_id]:
            index = key[1]
            gone = renumbered or index >= len(pages)
            if gone or self._items[key].size != (pages[index].width, pages[index].height):
                self._drop(key)

    def _drop(self, key: tuple[int, int]) -> None:
        item = self._items.pop(key, None)
        if item is not None:
            self._bytes -= item.nbytes


class _PageModel(QAbstractListModel):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pages: tuple[PageInfo, ...] = ()

    def set_pages(self, pages: tuple[PageInfo, ...]) -> None:
        if len(pages) == len(self.pages):  # same rows, maybe other sizes
            self.layoutAboutToBeChanged.emit()
            self.pages = pages
            self.layoutChanged.emit()
        else:
            self.beginResetModel()
            self.pages = pages
            self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self.pages)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if index.isValid() and role in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.AccessibleTextRole,
        ):
            return f"Page {index.row() + 1}"
        return None


class _ThumbnailDelegate(QStyledItemDelegate):
    """Paints a page: the thumbnail (or blank paper while it renders) and its number."""

    def __init__(self, panel: "ThumbnailsPanel") -> None:
        super().__init__(panel)
        self._panel = weakref.proxy(panel)  # no cycle: panels must be freed by refcount

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        panel = self._panel
        size = panel.thumbnail_size(panel.pages[index.row()])
        label = option.fontMetrics.height() + 4
        return QSize(panel.view.viewport().width(), TOP + size.height() + GAP + label + BOTTOM)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        panel = self._panel
        row = index.row()
        if row >= len(panel.pages):
            return
        theme = current_theme()
        colors = theme.colors
        rect = option.rect
        size = panel.thumbnail_size(panel.pages[row])
        thumb = QRectF(
            rect.x() + (rect.width() - size.width()) // 2,
            rect.y() + TOP,
            size.width(),
            size.height(),
        )
        metrics = option.fontMetrics
        text = str(row + 1)
        label_width = max(metrics.horizontalAdvance(text) + 14, metrics.height() + 4)
        label = QRectF(
            rect.x() + (rect.width() - label_width) / 2,
            thumb.bottom() + GAP,
            label_width,
            metrics.height() + 4,
        )
        current = row == panel.current_page
        selected = bool(option.state & QStyle.StateFlag.State_Selected)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(Qt.PenStyle.NoPen)
        if selected and not current:  # also picked, with Shift or Ctrl
            painter.setBrush(qcolor(colors.pressed))
            painter.drawRoundedRect(thumb.united(label).adjusted(-9, -7, 9, 4), 8, 8)
        painter.setBrush(QColor(0, 0, 0, 80 if theme.dark else 22))  # a soft edge under the paper
        painter.drawRoundedRect(thumb.adjusted(-1, 0, 1, 1.5), 2, 2)
        pixmap = panel.pixmap(row)
        if pixmap is None:
            painter.fillRect(thumb, QColor("white"))
        else:
            painter.drawPixmap(thumb, pixmap, QRectF(pixmap.rect()))
        painter.setPen(QPen(qcolor(colors.separator_strong), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(thumb.adjusted(0.5, 0.5, -0.5, -0.5))
        if current:
            painter.setPen(QPen(qcolor(colors.accent), 2.5))
            painter.drawRoundedRect(thumb.adjusted(-RING, -RING, RING, RING), 5, 5)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(colors.accent))
            painter.drawRoundedRect(label, label.height() / 2, label.height() / 2)
            painter.setPen(qcolor(colors.accent_text))
        else:
            painter.setPen(qcolor(colors.secondary))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class ThumbnailsPanel(Panel):
    """Thumbnails of every page, the current one ringed in the accent color.

    Only thumbnails that scroll into view are rendered, a couple at a time, at a small scale;
    they stay cached per document. Click a page or use the arrow keys to go to it. With
    ``apply_edit``, a context menu (and the Delete key) rotates, deletes, inserts and extracts
    pages; Shift and Ctrl pick several.
    """

    title = "Pages"
    no_document = ("thumbnails", "No document", "Open a PDF to see its pages here.")

    def __init__(
        self,
        engine: EngineClient,
        parent: QWidget | None = None,
        *,
        apply_edit: ApplyEdit | None = None,
    ) -> None:
        super().__init__(engine, parent, apply_edit=apply_edit)
        self._current = 0
        self._cache = _Cache(CACHE_BYTES)
        self._edits: dict[int, int] = {}
        self._in_flight: set[tuple[int, int]] = set()
        self._failed: set[tuple[int, int, int, int]] = set()
        self._queue: list[int] = []
        self._count = QLabel(objectName="panelStatus")
        self.header.addWidget(self._count)

        self._model = _PageModel(self)
        self.view = ListView()
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setMouseTracking(False)
        self.view.setModel(self._model)
        self.view.setItemDelegate(_ThumbnailDelegate(self))
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._menu_requested)
        self.view.verticalScrollBar().valueChanged.connect(self._schedule)
        self._viewport = self.view.viewport()
        self.view.installEventFilter(self)
        self._viewport.installEventFilter(self)
        self._picker = Picker(self.view)
        self._picker.picked.connect(self._picked)
        self.stack.addWidget(self.view)
        self.setFocusProxy(self.view)

        # Throttles render requests while the list scrolls or resizes.
        self._render_timer = QTimer(self, singleShot=True, interval=30)
        self._render_timer.timeout.connect(self._render_visible)
        self.apply_theme()

    @property
    def pages(self) -> tuple[PageInfo, ...]:
        return self._model.pages

    @property
    def current_page(self) -> int:
        return self._current

    def set_current_page(self, index: int) -> None:
        """Highlight the page the host shows and scroll it into view (no page_requested)."""
        if not 0 <= index < len(self.pages):
            return
        previous, self._current = self._current, index
        self._reveal(index)  # before Qt's own scroll-to-current, which only nudges
        self._picker.set_current(self._model.index(index))
        self._update_row(previous)
        self._update_row(index)

    def selected_pages(self) -> list[int]:
        return sorted(index.row() for index in self.view.selectionModel().selectedIndexes())

    def refresh(self, pages: tuple[PageInfo, ...] | None = None) -> None:
        """Re-render after the document changed; pass the new ``pages`` (an EditResult's) to
        save asking the engine for them."""
        if self.info is None:
            return
        if pages is None:
            self.request(self.engine.pages(self.info.doc_id), self._update_pages)
        else:
            self._update_pages(pages)

    def rotate_pages(self, pages: list[int], degrees: int) -> None:
        """Turn pages clockwise by ``degrees`` (a multiple of 90; negative turns left)."""
        if self.can_edit and pages:
            self.edit(
                self.engine.run(
                    self.info.doc_id, "pages.rotate", indexes=list(pages), degrees=degrees
                )
            )

    def delete_pages(self, pages: list[int]) -> None:
        if self.can_edit and pages and len(set(pages)) < len(self.pages):
            self.edit(self.engine.run(self.info.doc_id, "pages.delete", indexes=list(pages)))

    def insert_blank_page(self, at: int) -> None:
        """A blank page before position ``at`` (so ``page + 1`` inserts after ``page``)."""
        if self.can_edit:
            self.edit(self.engine.run(self.info.doc_id, "pages.insert_blank", at=at))

    def extract_pages(self, pages: list[int], path: str | None = None) -> None:
        """Save copies of ``pages`` as a new PDF, asking where unless ``path`` is given."""
        if self.info is None or not pages:
            return
        if path is None:
            path = self._ask_extract_path(pages)
            if not path:
                return
        future = self.engine.run(self.info.doc_id, "pages.extract", indexes=list(pages), path=path)
        self.when_done(future, self._extracted, "Couldn't extract pages", len(pages))

    def thumbnail_size(self, page: PageInfo) -> QSize:
        """The page's thumbnail in logical pixels, fitted to the panel's width."""
        available = self.view.width() - 2 * SIDE - SCROLLBAR
        box = max(MIN_WIDTH, min(MAX_WIDTH, available // WIDTH_STEP * WIDTH_STEP))
        if page.width <= 0 or page.height <= 0:
            return QSize(box, box)
        scale = min(box / page.width, box * TALLEST / page.height)
        return QSize(max(1, round(page.width * scale)), max(1, round(page.height * scale)))

    def pixmap(self, row: int) -> QPixmap | None:
        """The rendered thumbnail to show for ``row``, possibly from before an edit."""
        if self.info is None:
            return None
        item = self._cache.get((self.info.doc_id, row))
        page = self.pages[row]
        if item is None or item.size != (page.width, page.height):
            return None
        return item.pixmap

    # Panel hooks

    def reset(self) -> None:
        self._queue.clear()
        self._failed.clear()
        self._current = 0
        pages = self.info.pages if self.info is not None else ()
        self._model.set_pages(pages)
        self._update_count()
        if self.info is None:
            return
        if not pages:
            self.show_empty("thumbnails", "No pages", "This document has no pages.")
            return
        self._picker.set_current(self._model.index(0))
        self.view.scrollToTop()
        self.stack.setCurrentWidget(self.view)

    def load(self) -> None:
        self._reveal(self._current)
        self._schedule()

    def pages_changed(self) -> None:
        self.refresh(self.info.pages)

    def edit_done(self, result: object) -> None:
        if isinstance(result, EditResult):
            self.refresh(result.pages)

    def theme_changed(self) -> None:
        self.view.viewport().update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()  # checked first: during teardown the view may already be gone
        if kind in (QEvent.Type.Resize, QEvent.Type.Show) and watched is self._viewport:
            self._schedule()
        elif (
            kind == QEvent.Type.KeyPress
            and watched is self.view
            and event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
            and self.can_edit
        ):
            self.delete_pages(self.selected_pages())
            return True
        return False

    # Rendering

    def _schedule(self, *_args: object) -> None:
        if not self._render_timer.isActive():
            self._render_timer.start()

    def _render_visible(self) -> None:
        if self.info is None or not self.pages or not self.view.isVisible():
            return
        visible = self._visible_rows()
        if not visible:
            return
        first, last, count = visible[0], visible[-1], len(self.pages)
        wanted = [
            *visible,
            *range(last + 1, min(count, last + 1 + PREFETCH)),
            *range(first - 1, max(-1, first - 1 - PREFETCH), -1),
        ]
        self._queue = [row for row in wanted if self._needs_render(row)]
        self._pump()

    def _visible_rows(self) -> list[int]:
        self.view.executeDelayedItemsLayout()
        viewport = self.view.viewport()
        top = self.view.indexAt(QPoint(viewport.width() // 2, 0))
        if not top.isValid():
            return []
        rows = []
        for row in range(top.row(), len(self.pages)):
            if self.view.visualRect(self._model.index(row)).top() >= viewport.height():
                break
            rows.append(row)
        return rows

    def _needs_render(self, row: int) -> bool:
        doc_id = self.info.doc_id
        if (doc_id, row) in self._in_flight:
            return False
        width, edit = self._target_width(row), self._edits.get(doc_id, 0)
        if (doc_id, row, edit, width) in self._failed:
            return False
        item = self._cache.get((doc_id, row))
        return item is None or item.edit != edit or item.width != width

    def _pump(self) -> None:
        while self._queue and len(self._in_flight) < MAX_IN_FLIGHT:
            row = self._queue.pop(0)
            if row < len(self.pages) and self._needs_render(row):
                self._start(row)

    def _start(self, row: int) -> None:
        doc_id = self.info.doc_id
        page = self.pages[row]
        width = self._target_width(row)
        self._in_flight.add((doc_id, row))
        future = self.engine.render(doc_id, row, min(width / page.width, MAX_SCALE))
        edit = self._edits.get(doc_id, 0)
        size = (page.width, page.height)
        self.later(future, self._rendered, doc_id, row, edit, width, self._ratio(), size)

    def _rendered(
        self,
        future: Future,
        doc_id: int,
        row: int,
        edit: int,
        width: int,
        ratio: float,
        size: tuple[float, float],
    ) -> None:
        self._in_flight.discard((doc_id, row))
        try:
            image: RenderedImage = future.result()
        except EngineError:
            self._failed.add((doc_id, row, edit, width))
        else:
            if self._edits.get(doc_id, 0) == edit:
                self._cache.put(
                    (doc_id, row), _Thumbnail(_to_pixmap(image, ratio), width, edit, size)
                )
                if self.info is not None and self.info.doc_id == doc_id:
                    self._update_row(row)
        self._pump()
        if not self._queue:
            self._schedule()  # pages that scrolled into view meanwhile

    def _target_width(self, row: int) -> int:
        return max(1, round(self.thumbnail_size(self.pages[row]).width() * self._ratio()))

    def _ratio(self) -> float:
        return self.view.viewport().devicePixelRatioF()

    # Helpers

    def _extracted(self, saved: str, count: int) -> None:
        self.message.emit(f"Saved {count_text(count, 'page')} to {Path(saved).name}")

    def _update_pages(self, pages: tuple[PageInfo, ...]) -> None:
        doc_id = self.info.doc_id
        renumbered = len(pages) != len(self.pages)
        self.info = replace(self.info, pages=pages)
        self._edits[doc_id] = self._edits.get(doc_id, 0) + 1
        self._cache.invalidate(doc_id, pages, renumbered)
        self._queue.clear()
        scroll = self.view.verticalScrollBar().value()
        self._model.set_pages(pages)
        self.view.executeDelayedItemsLayout()
        self.view.verticalScrollBar().setValue(scroll)
        self._update_count()
        if not pages:
            self.show_empty("thumbnails", "No pages", "This document has no pages.")
            return
        self._current = min(self._current, len(pages) - 1)
        self._picker.set_current(self._model.index(self._current))
        self.stack.setCurrentWidget(self.view)
        self.view.viewport().update()
        self._schedule()

    def _reveal(self, row: int) -> None:
        """Scroll ``row`` into view: just enough when it is close, centered after a jump."""
        if not 0 <= row < len(self.pages):
            return
        self.view.executeDelayedItemsLayout()
        index = self._model.index(row)
        rect = self.view.visualRect(index)
        viewport = self.view.viewport().rect()
        if viewport.contains(rect):
            return
        near = rect.bottom() > -viewport.height() and rect.top() < 2 * viewport.height()
        hint = QAbstractItemView.ScrollHint
        self.view.scrollTo(index, hint.EnsureVisible if near else hint.PositionAtCenter)

    def _update_row(self, row: int) -> None:
        if 0 <= row < len(self.pages):
            self.view.update(self._model.index(row))

    def _update_count(self) -> None:
        self._count.setText(count_text(len(self.pages), "page") if self.info else "")

    def _picked(self, index: QModelIndex) -> None:
        previous, self._current = self._current, index.row()
        self._update_row(previous)
        self._update_row(self._current)
        self.page_requested.emit(self._current)

    def _menu_requested(self, position: QPoint) -> None:
        index = self.view.indexAt(position)
        if not self.can_edit or not index.isValid():
            return
        pages = self.selected_pages()
        if index.row() not in pages:
            self.view.selectionModel().select(
                index, self.view.selectionModel().SelectionFlag.ClearAndSelect
            )
            pages = [index.row()]
        menu = self.page_menu(pages, index.row())
        menu.exec(self.view.viewport().mapToGlobal(position))
        menu.deleteLater()

    def page_menu(self, pages: list[int], clicked: int) -> QMenu:
        """The context menu for ``pages`` (right-clicked on ``clicked``)."""
        menu = QMenu(self)
        noun = f"{len(pages)} Pages" if len(pages) > 1 else "Page"
        menu.addAction(
            themed_icon("rotate-left", menu=True),
            "Rotate Left",
            lambda: self.rotate_pages(pages, -90),
        )
        menu.addAction(
            themed_icon("rotate-right", menu=True),
            "Rotate Right",
            lambda: self.rotate_pages(pages, 90),
        )
        menu.addSeparator()
        menu.addAction(
            themed_icon("insert", menu=True),
            "Insert Blank Page After",
            lambda: self.insert_blank_page(clicked + 1),
        )
        menu.addAction(
            themed_icon("extract", menu=True), f"Extract {noun}…", lambda: self.extract_pages(pages)
        )
        menu.addSeparator()
        delete = menu.addAction(
            themed_icon("trash", menu=True), f"Delete {noun}", lambda: self.delete_pages(pages)
        )
        delete.setEnabled(len(pages) < len(self.pages))
        return menu

    def _ask_extract_path(self, pages: list[int]) -> str:
        stem = Path(self.info.path).stem
        numbers = sorted(page + 1 for page in pages)
        if len(numbers) == 1:
            suggestion = f"{stem} - page {numbers[0]}.pdf"
        else:
            suggestion = f"{stem} - pages {numbers[0]}-{numbers[-1]}.pdf"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Extract Pages",
            str(Path(self.info.path).with_name(suggestion)),
            "PDF files (*.pdf)",
        )
        if path and not path.lower().endswith(".pdf"):
            path += ".pdf"
        return path


def _to_pixmap(image: RenderedImage, ratio: float) -> QPixmap:
    qimage = QImage(
        image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
    ).copy()  # QImage only borrows the bytes
    pixmap = QPixmap.fromImage(qimage)
    pixmap.setDevicePixelRatio(ratio)
    return pixmap
