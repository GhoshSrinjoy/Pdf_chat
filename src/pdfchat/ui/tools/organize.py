"""Organize pages: every page as a thumbnail in a grid that fills the window.

Reorder pages by dragging; rotate, delete, insert, extract, replace and split them from the
toolbar or the context menu. Every change is an engine operation that goes through
``host.apply_edit``, so it can be undone.
"""

import dataclasses
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

import shiboken6
from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
    QShowEvent,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, PageInfo
from pdfchat.core.engine.types import EditResult
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec
from pdfchat.ui.tools.combine import (
    FILE_FILTER,
    ReorderableView,
    bisect_rows,
    color,
    inspect_file,
    is_supported,
    move_order,
    to_pixmap,
)

MIN_THUMB, MAX_THUMB, DEFAULT_THUMB = 96, 360, 168
"""Thumbnail sizes: the longer side of a page, in device-independent pixels."""
TOP_PAD, SIDE_PAD, LABEL_HEIGHT = 18, 16, 40
MAX_RENDERS = 3
CACHE_BYTES = 160 * 1024 * 1024
PART_PATTERN = "{name} - Part {n}"
TITLE_PATTERN = "{name} - {title}"
SHADOW = ((1, 34), (2, 18), (4, 8))
SETTINGS_KEY = "organize/thumbnailSize"


def runs(rows: list[int]) -> list[tuple[int, int]]:
    """Consecutive stretches of ``rows`` as (first, last) pairs."""
    stretches: list[tuple[int, int]] = []
    for row in sorted(set(rows)):
        if stretches and row == stretches[-1][1] + 1:
            stretches[-1] = (stretches[-1][0], row)
        else:
            stretches.append((row, row))
    return stretches


def page_list(rows: list[int]) -> str:
    """Page numbers for people: "2-4, 7"."""
    return ", ".join(
        str(first + 1) if first == last else f"{first + 1}-{last + 1}" for first, last in runs(rows)
    )


def inspect_files(
    host: ToolHost,
    paths: list[str],
    callback: Callable[[list[str], dict[str, str]], None],
    *,
    parent: QWidget | None = None,
) -> None:
    """:func:`inspect_file` for several files in turn (one password prompt at a time); calls
    back with the readable paths and the passwords they needed."""
    readable: list[str] = []
    passwords: dict[str, str] = {}

    def next_file(remaining: list[str]) -> None:
        if not remaining:
            callback(readable, passwords)
            return

        def read(details: dict | None, password: str | None) -> None:
            if details is not None:
                readable.append(remaining[0])
                if password is not None:
                    passwords[remaining[0]] = password
            next_file(remaining[1:])

        inspect_file(host, remaining[0], read, parent=parent)

    next_file(list(paths))


@dataclass(eq=False)
class _Slot:
    """A page's thumbnail; it travels with the page when pages move."""

    pixmap: QPixmap | None = None
    size: int = 0
    """The thumbnail size the pixmap was rendered for."""
    stale: bool = True
    pending: bool = False
    failed: bool = False
    used: int = 0


def _bytes(pixmap: QPixmap) -> int:
    return pixmap.width() * pixmap.height() * 4


class PageModel(QAbstractListModel):
    """The document's pages. Thumbnails render on demand, a few at a time, as rows are painted;
    after a change the old pictures stay on screen until fresh ones arrive."""

    def __init__(self, engine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._engine = engine
        self.doc_id: int | None = None
        self.pages: tuple[PageInfo, ...] = ()
        self.generation = 0
        """Bumped by every change; renders asked for earlier are dropped when they arrive."""
        self.thumb = DEFAULT_THUMB
        self.ratio = 1.0
        self.wanted: Callable[[int], bool] = lambda _row: True
        """Whether a row is (nearly) on screen; set by the view."""
        self._slots: list[_Slot] = []
        self._queue: list[int] = []
        self._in_flight = 0
        self._bytes = 0
        self._tick = 0
        self._pump_timer = QTimer(self, singleShot=True, interval=0)
        self._pump_timer.timeout.connect(self._pump)

    # Qt model API

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._slots)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid() or index.row() >= len(self._slots):
            return None
        row = index.row()
        if role == Qt.ItemDataRole.DisplayRole:
            return str(row + 1)  # typing a page number jumps to it
        if role == Qt.ItemDataRole.AccessibleTextRole:
            return f"Page {row + 1}"
        if role == Qt.ItemDataRole.ToolTipRole:
            page = self.page(row)
            return f"Page {row + 1}  ·  {page.width / 72:.2f} by {page.height / 72:.2f} in"
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        return (
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )

    # Pages and thumbnails

    def page(self, row: int) -> PageInfo:
        return self.pages[row] if 0 <= row < len(self.pages) else PageInfo(row, 612.0, 792.0, 0)

    def thumbnail(self, row: int) -> QPixmap | None:
        """The row's latest picture (maybe from before a change); asks for a new one if needed."""
        if not 0 <= row < len(self._slots):
            return None
        slot = self._slots[row]
        self._tick += 1
        slot.used = self._tick
        wants_render = slot.pixmap is None or slot.stale
        if wants_render and not (slot.pending or slot.failed) and self.doc_id is not None:
            slot.pending = True
            self._queue.append(row)
            self._pump_timer.start()
        return slot.pixmap

    def cached(self, row: int) -> QPixmap | None:
        return self._slots[row].pixmap if 0 <= row < len(self._slots) else None

    def is_current(self, row: int) -> bool:
        """Whether the row shows an up-to-date thumbnail."""
        slot = self._slots[row]
        return slot.pixmap is not None and not slot.stale

    def failed(self, row: int) -> bool:
        return 0 <= row < len(self._slots) and self._slots[row].failed

    def set_thumb(self, size: int, ratio: float) -> None:
        self.thumb, self.ratio = size, ratio
        for slot in self._slots:
            if slot.size < size:
                slot.stale = True

    # Changes

    def reset(self, doc_id: int | None, pages: tuple[PageInfo, ...]) -> None:
        self.beginResetModel()
        self.doc_id, self.pages = doc_id, tuple(pages)
        self._slots = [_Slot() for _ in self.pages]
        self._bytes = 0
        self._changed()
        self.endResetModel()

    def refresh(self, pages: tuple[PageInfo, ...]) -> bool:
        """Re-render every page after a change made elsewhere (undo, redo…), keeping the old
        pictures meanwhile. Returns True when the rows had to be reset."""
        pages = tuple(pages)
        for slot in self._slots:
            slot.stale, slot.failed = True, False
        if len(pages) == len(self._slots):
            self.pages = pages
            self._changed()
            if pages:
                self.dataChanged.emit(self.index(0, 0), self.index(len(pages) - 1, 0))
            return False
        self.beginResetModel()
        old = self._slots
        self._slots = [old[row] if row < len(old) else _Slot() for row in range(len(pages))]
        self.pages = pages
        self._recount()
        self._changed()
        self.endResetModel()
        return True

    def permute(self, order: list[int], pages: tuple[PageInfo, ...]) -> None:
        """Pages moved: the page at ``order[i]`` is now i-th. Selection follows the pages."""
        self.layoutAboutToBeChanged.emit()
        position = {old: new for new, old in enumerate(order)}
        persistent = self.persistentIndexList()
        self._slots = [self._slots[old] for old in order]
        self.pages = tuple(pages)
        self.changePersistentIndexList(
            persistent, [self.index(position[index.row()], 0) for index in persistent]
        )
        self._changed()
        self.layoutChanged.emit()

    def rotate(self, rows: list[int], degrees: int, pages: tuple[PageInfo, ...]) -> None:
        """Turn the old pictures right away; sharp ones follow."""
        turn = QTransform().rotate(degrees)
        for row in rows:
            slot = self._slots[row]
            if slot.pixmap is not None:
                slot.pixmap = slot.pixmap.transformed(
                    turn, Qt.TransformationMode.SmoothTransformation
                )
            slot.stale = True
        self.invalidate(rows, pages)

    def invalidate(self, rows: list[int], pages: tuple[PageInfo, ...]) -> None:
        """The content of these pages changed."""
        self.pages = tuple(pages)
        for row in rows:
            self._slots[row].stale = True
        self._changed()
        for first, last in runs(rows):
            self.dataChanged.emit(self.index(first, 0), self.index(last, 0))

    def remove(self, rows: list[int], pages: tuple[PageInfo, ...]) -> None:
        for first, last in reversed(runs(rows)):
            self.beginRemoveRows(QModelIndex(), first, last)
            del self._slots[first : last + 1]
            self.endRemoveRows()
        self.pages = tuple(pages)
        self._recount()
        self._changed()

    def insert(self, at: int, count: int, pages: tuple[PageInfo, ...]) -> None:
        self.pages = tuple(pages)
        if count > 0:
            self.beginInsertRows(QModelIndex(), at, at + count - 1)
            self._slots[at:at] = [_Slot() for _ in range(count)]
            self.endInsertRows()
        self._changed()

    # Rendering

    def _changed(self) -> None:
        """Answers to renders asked for before now are dropped, so ask again for those rows."""
        self.generation += 1
        self._queue = [row for row, slot in enumerate(self._slots) if slot.pending]
        if self._queue:
            self._pump_timer.start()

    def _pump(self) -> None:
        while self._in_flight < MAX_RENDERS and self._queue:
            row = self._queue.pop(0)
            if row >= len(self._slots) or not self._slots[row].pending:
                continue
            if not self.wanted(row):
                self._slots[row].pending = False  # scrolled away; it asks again when painted
                continue
            self._render(row)

    def _render(self, row: int) -> None:
        page = self.page(row)
        scale = min(self.thumb * self.ratio / max(page.width, page.height, 1.0), 16.0)
        generation, size = self.generation, self.thumb
        self._in_flight += 1
        future = self._engine.render(self.doc_id, row, scale)
        on_done(future, lambda done: self._rendered(done, row, generation, size))

    def _rendered(self, future: Future, row: int, generation: int, size: int) -> None:
        if not shiboken6.isValid(self):
            return
        self._in_flight -= 1
        self._pump_timer.start()
        if generation != self.generation or row >= len(self._slots):
            return
        slot = self._slots[row]
        slot.pending = False
        try:
            image = future.result()
        except EngineError:
            slot.failed, slot.stale = True, False
        else:
            self._store(slot, to_pixmap(image, self.ratio))
            slot.size, slot.failed, slot.stale = size, False, size < self.thumb
        self.dataChanged.emit(self.index(row, 0), self.index(row, 0))

    def _store(self, slot: _Slot, pixmap: QPixmap) -> None:
        if slot.pixmap is not None:
            self._bytes -= _bytes(slot.pixmap)
        slot.pixmap = pixmap
        self._bytes += _bytes(pixmap)
        if self._bytes > CACHE_BYTES:
            self._evict()

    def _evict(self) -> None:
        """Forget the least recently painted thumbnails that are off screen."""
        held = sorted((slot.used, row) for row, slot in enumerate(self._slots) if slot.pixmap)
        for _used, row in held:
            if self._bytes <= CACHE_BYTES * 3 // 4:
                break
            slot = self._slots[row]
            if not self.wanted(row):
                self._bytes -= _bytes(slot.pixmap)
                slot.pixmap, slot.stale = None, True

    def _recount(self) -> None:
        self._bytes = sum(_bytes(slot.pixmap) for slot in self._slots if slot.pixmap)


class PageDelegate(QStyledItemDelegate):
    """A page in the grid: the thumbnail on a soft shadow, and its number underneath."""

    def __init__(self, grid: "PageGrid") -> None:
        super().__init__(grid)
        self.grid = grid

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return self.grid.cell

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        model: PageModel = index.model()
        row, colors = index.row(), current_theme().colors
        paper = self.grid.paper_rect(QRectF(option.rect), model.page(row))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(Qt.PenStyle.NoPen)
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            back = QColor(colors.accent)
            back.setAlpha(40)
            painter.setBrush(back if selected else color(colors.hover))
            painter.drawRoundedRect(paper.adjusted(-9, -9, 9, 9), 10, 10)
        shadow = QColor(colors.page_shadow)
        for spread, alpha in SHADOW:
            shadow.setAlpha(alpha)
            painter.setBrush(shadow)
            ring = paper.adjusted(-spread, -spread + 1, spread, spread + 1)
            painter.drawRoundedRect(ring, spread + 1, spread + 1)
        painter.setBrush(QColor("#ffffff"))
        painter.drawRect(paper)
        if (pixmap := model.thumbnail(row)) is not None:
            painter.drawPixmap(paper, pixmap, QRectF(pixmap.rect()))
        elif model.failed(row):
            painter.setPen(QColor(colors.secondary))
            painter.drawText(paper, Qt.AlignmentFlag.AlignCenter, "Can't show\nthis page")
        if selected:
            painter.setPen(QPen(QColor(colors.accent), 2.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(paper.adjusted(-3.5, -3.5, 3.5, 3.5), 4, 4)

        label, metrics = str(row + 1), QFontMetrics(option.font)
        height = metrics.height() + 4
        width = max(metrics.horizontalAdvance(label) + 16, height + 4)
        top = option.rect.top() + TOP_PAD + self.grid.thumb + 11
        pill = QRectF(option.rect.center().x() - width / 2 + 0.5, top, width, height)
        painter.setFont(option.font)
        if selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors.accent))
            painter.drawRoundedRect(pill, height / 2, height / 2)
            painter.setPen(QColor(colors.accent_text))
        else:
            painter.setPen(QColor(colors.secondary))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()


class PageGrid(ReorderableView):
    """Thumbnails laid out in rows that fill the width; drag them to reorder."""

    zoom_requested = Signal(int)
    """+1 or -1 from Ctrl + mouse wheel."""

    def __init__(self, model: PageModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pageGrid")
        self.thumb = DEFAULT_THUMB
        self.cell = QSize(DEFAULT_THUMB + 2 * SIDE_PAD, DEFAULT_THUMB + TOP_PAD + LABEL_HEIGHT)
        self.empty_text = ""
        self.setViewMode(QListView.ViewMode.ListMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        self.setUniformItemSizes(True)
        self.setSelectionRectVisible(True)
        self.setModel(model)
        self.setItemDelegate(PageDelegate(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalScrollBar().setSingleStep(32)
        model.wanted = self.row_wanted

    def set_thumb(self, size: int) -> None:
        """Change the thumbnail size, keeping the top-left page in view."""
        anchor = self.indexAt(QPoint(self.cell.width() // 2, self.cell.height() // 2))
        self.thumb = size
        self._fit_cells()
        self.doItemsLayout()
        if anchor.isValid():
            self.scrollTo(anchor, QAbstractItemView.ScrollHint.PositionAtTop)
        self.viewport().update()

    def paper_rect(self, cell: QRectF, page: PageInfo) -> QRectF:
        """Where the page sits in its cell: scaled to the thumbnail size, on a shared baseline."""
        scale = self.thumb / max(page.width, page.height, 1.0)
        width, height = max(page.width * scale, 2.0), max(page.height * scale, 2.0)
        bottom = cell.top() + TOP_PAD + self.thumb
        return QRectF(round(cell.center().x() - width / 2), round(bottom - height), width, height)

    def row_wanted(self, row: int) -> bool:
        view = self.viewport().rect()
        margin = view.height() // 2
        rect = self.visualRect(self.model().index(row, 0))
        return rect.intersects(view.adjusted(0, -margin, 0, margin))

    def drop_index(self, pos: QPoint) -> int:
        return bisect_rows(
            self,
            lambda rect: (
                rect.bottom() < pos.y() or (rect.top() <= pos.y() and rect.center().x() < pos.x())
            ),
        )

    def marker_rect(self, index: int, pos: QPoint) -> QRect:
        model = self.model()
        count = model.rowCount()
        if not count:
            return QRect()
        if index < count:
            cell = self.visualRect(model.index(index, 0))
            if index == 0 or cell.top() <= pos.y() <= cell.bottom():
                return QRect(cell.left() - 2, cell.top() + TOP_PAD - 8, 4, self.thumb + 16)
        cell = self.visualRect(model.index(index - 1, 0))
        return QRect(cell.right() - 1, cell.top() + TOP_PAD - 8, 4, self.thumb + 16)

    def drag_pixmap(self, rows: list[int]) -> QPixmap:
        """A small stack of the dragged pages, with a count badge for more than one."""
        model: PageModel = self.model()
        ratio = self.devicePixelRatioF()
        size = min(self.thumb, 120)
        extent = size + 34
        canvas = QPixmap(round(extent * ratio), round(extent * ratio))
        canvas.setDevicePixelRatio(ratio)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        shown = rows[:3]
        for depth in reversed(range(len(shown))):
            page = model.page(shown[depth])
            scale = size / max(page.width, page.height, 1.0)
            width, height = page.width * scale, page.height * scale
            offset = 6 + depth * 7
            paper = QRectF(offset + (size - width) / 2, offset + (size - height) / 2, width, height)
            painter.setPen(QColor(0, 0, 0, 70))
            painter.setBrush(QColor("#ffffff"))
            painter.drawRect(paper)
            if (pixmap := model.cached(shown[depth])) is not None:
                painter.drawPixmap(paper, pixmap, QRectF(pixmap.rect()))
        if len(rows) > 1:
            colors = current_theme().colors
            font = QFont(self.font())
            font.setWeight(QFont.Weight.Bold)
            text = str(len(rows))
            width = max(22, QFontMetrics(font).horizontalAdvance(text) + 12)
            badge = QRectF(extent - width - 2, 2, width, 22)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors.accent))
            painter.drawRoundedRect(badge, 11, 11)
            painter.setFont(font)
            painter.setPen(QColor(colors.accent_text))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
        painter.end()
        return canvas

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._fit_cells()
        super().resizeEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if delta := event.angleDelta().y():
                self.zoom_requested.emit(1 if delta > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.empty_text and not self.model().rowCount():
            painter = QPainter(self.viewport())
            painter.setPen(QColor(current_theme().colors.secondary))
            painter.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter, self.empty_text)

    def _fit_cells(self) -> None:
        """Spread the columns evenly over the width (the layout wraps at width - 1)."""
        bar = self.verticalScrollBar()
        extent = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent, None, bar)
        available = self.maximumViewportSize().width() - extent - 1
        smallest = self.thumb + 2 * SIDE_PAD
        columns = max(1, available // smallest)
        self.cell = QSize(max(smallest, available // columns), self.thumb + TOP_PAD + LABEL_HEIGHT)


class OrganizePanel(ToolPanel):
    """The Organize pages workspace."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self.setObjectName("organizePanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._doc: DocumentInfo | None = None
        self._busy = False
        self._echo: tuple[PageInfo, ...] | None = None
        self._icons: list[tuple[QAction | QToolButton, str]] = []
        self._settings = open_settings()
        self._model = PageModel(host.engine, self)
        self.grid = PageGrid(self._model)
        self._status = QLabel(objectName="organizeStatus", alignment=Qt.AlignmentFlag.AlignCenter)
        self._zoom_timer = QTimer(self, singleShot=True, interval=180)
        self._zoom_timer.timeout.connect(self._apply_zoom)
        self._labelled_width = 0

        self._bar = self._build_toolbar()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._bar)
        layout.addWidget(self.grid, 1)
        layout.addWidget(self._status)

        grid = self.grid
        grid.rows_dropped.connect(self.move_pages)
        grid.files_dropped.connect(self.insert_files)
        grid.delete_requested.connect(self.delete_selected)
        grid.doubleClicked.connect(self._open_page)
        grid.customContextMenuRequested.connect(self._context_menu)
        grid.zoom_requested.connect(lambda step: self.set_thumbnail_size(grid.thumb + 24 * step))
        grid.selectionModel().selectionChanged.connect(self._update)
        for signal in (self._model.rowsInserted, self._model.rowsRemoved, self._model.modelReset):
            signal.connect(self._update)

        try:
            size = int(self._settings.value(SETTINGS_KEY, DEFAULT_THUMB))
        except (TypeError, ValueError):
            size = DEFAULT_THUMB
        self.set_thumbnail_size(size)
        current_theme().changed.connect(self._restyle)
        self._restyle()
        self._update()

    # ToolPanel

    def document_changed(self, info: DocumentInfo | None) -> None:
        if info is None:
            self._doc, self._echo = None, None
            self._model.reset(None, ())
            self._update()
            return
        if self._doc is None or info.doc_id != self._doc.doc_id:
            self._doc, self._echo = info, None
            self._model.reset(info.doc_id, info.pages)
            if info.page_count:
                self.grid.select_rows([min(max(self.host.current_page(), 0), info.page_count - 1)])
            self._update()
            return
        self._doc = info
        echo, self._echo = self._echo, None
        if echo != info.pages:  # not just the host repeating an edit made here
            self._refresh(info.pages)

    # Selection and view

    @property
    def busy(self) -> bool:
        """True while a change is on its way to the engine (new changes wait for it)."""
        return self._busy

    def selected_pages(self) -> list[int]:
        return self.grid.selected_rows()

    def select_pages(self, rows: list[int]) -> None:
        self.grid.select_rows(rows)

    @property
    def thumbnail_size(self) -> int:
        return self.grid.thumb

    def set_thumbnail_size(self, size: int) -> None:
        size = max(MIN_THUMB, min(MAX_THUMB, int(size)))
        self._slider.blockSignals(True)
        self._slider.setValue(size)
        self._slider.blockSignals(False)
        if size != self.grid.thumb:
            self.grid.set_thumb(size)
        self._zoom_timer.start()

    # Changes (each one an engine operation tracked by the host)

    def rotate_selected(self, degrees: int) -> None:
        self.rotate_pages(self.selected_pages(), degrees)

    def rotate_pages(self, rows: list[int], degrees: int) -> None:
        if rows:
            self._edit(
                "pages.rotate",
                lambda result: self._model.rotate(rows, degrees, result.pages),
                indexes=rows,
                degrees=degrees,
            )

    def delete_selected(self) -> None:
        self.delete_pages(self.selected_pages())

    def delete_pages(self, rows: list[int]) -> None:
        if not rows:
            return
        if len(set(rows)) >= self._model.rowCount():
            self.host.show_error("Can't delete every page", "A document needs at least one page.")
            return

        def deleted(result: EditResult) -> None:
            self._model.remove(rows, result.pages)
            self.grid.select_rows([min(min(rows), len(result.pages) - 1)])

        self._edit("pages.delete", deleted, indexes=rows)

    def move_pages(self, rows: list[int], to: int) -> None:
        """Move ``rows`` to sit before page ``to`` (the page count moves them to the end)."""
        order = move_order(self._model.rowCount(), rows, to)
        if order != list(range(len(order))):
            self.reorder(order)

    def reorder(self, order: list[int]) -> None:
        """Put the page at ``order[i]`` in position i."""
        self._edit(
            "pages.reorder", lambda result: self._model.permute(order, result.pages), order=order
        )

    def insert_blank(self, at: int | None = None) -> None:
        at = self._insert_position() if at is None else at
        self._edit("pages.insert_blank", lambda result: self._inserted(at, 1, result), at=at)

    def insert_from_file(self, at: int | None = None) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Insert pages", self._folder(), FILE_FILTER)
        if paths:
            self.insert_files(paths, self._insert_position() if at is None else at)

    def insert_files(self, paths: list[str], at: int | None = None) -> None:
        """Insert PDFs and images before page ``at`` (default: after the selection)."""
        usable = [path for path in paths if is_supported(path)]
        if self._doc is None or self._busy or not usable:
            return
        at = self._insert_position() if at is None else at

        def ready(readable: list[str], passwords: dict[str, str]) -> None:
            if readable and shiboken6.isValid(self):
                self._edit(
                    "pages.insert_files",
                    lambda result: self._inserted(at, int(result.value), result),
                    paths=readable,
                    at=at,
                    passwords=passwords,
                )

        inspect_files(self.host, usable, ready, parent=self)

    def extract_selected(self) -> None:
        rows = self.selected_pages()
        if not rows or self._doc is None:
            return
        dialog = ExtractDialog(
            len(rows), can_delete=len(rows) < self._model.rowCount(), parent=self
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        source = Path(self._doc.path)
        if dialog.separate_box.isChecked():
            folder = QFileDialog.getExistingDirectory(self, "Save the pages in", str(source.parent))
            if folder:
                self.extract_pages(rows, folder=folder, delete_after=dialog.delete_box.isChecked())
            return
        pages = f"page {rows[0] + 1}" if len(rows) == 1 else f"pages {page_list(rows)}"
        default = source.with_name(f"{source.stem} ({pages}).pdf")
        path, _ = QFileDialog.getSaveFileName(self, "Extract pages", str(default), "PDF (*.pdf)")
        if path:
            self.extract_pages(rows, path, delete_after=dialog.delete_box.isChecked())

    def extract_pages(
        self,
        rows: list[int],
        path: str | None = None,
        *,
        folder: str | None = None,
        delete_after: bool = False,
    ) -> None:
        """Save pages as a new PDF at ``path``, or one PDF per page in ``folder``."""
        if self._doc is None or not rows:
            return
        if folder is not None:
            future = self.host.engine.run(
                self._doc.doc_id,
                "pages.split",
                folder=folder,
                mode="ranges",
                ranges=", ".join(str(row + 1) for row in rows),
                pattern="{name} - Page {start}",
                stem=Path(self._doc.path).stem,
            )
        else:
            future = self.host.engine.run(
                self._doc.doc_id, "pages.extract", indexes=rows, path=path
            )
        on_done(future, lambda done: self._extracted(done, rows, delete_after))

    def replace_selected(self) -> None:
        rows = self.selected_pages()
        if not rows:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Replace pages", self._folder(), FILE_FILTER)
        if path:
            inspect_file(
                self.host,
                path,
                lambda details, password: self._choose_replacement(rows, path, details, password),
                parent=self,
            )

    def replace_pages(
        self, rows: list[int], path: str, *, start: int = 0, password: str | None = None
    ) -> None:
        """Replace the pages at ``rows`` with pages of another file, from its page ``start``."""
        if rows:
            self._edit(
                "pages.replace",
                lambda result: self._model.invalidate(rows, result.pages),
                indexes=rows,
                path=path,
                start=start,
                password=password,
            )

    def split_dialog(self) -> None:
        if self._doc is None:
            return
        dialog = SplitDialog(self.host, self._doc, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.split_document(**dialog.options())

    def split_document(self, **options: object) -> Future | None:
        """Run "pages.split" (see pdfchat.core.ops.organize) on the document as it is now."""
        if self._doc is None:
            return None
        options.setdefault("stem", Path(self._doc.path).stem)
        future = self.host.engine.run(self._doc.doc_id, "pages.split", **options)
        on_done(future, self._split_done)
        return future

    # Internals

    def _edit(self, operation: str, apply: Callable[[EditResult], None], **kwargs: object) -> None:
        """Run a document change; ``apply`` updates the grid from its result.

        Our callback is registered before the host's, so the grid is already up to date when the
        host passes the same pages back through document_changed.
        """
        if self._doc is None or self._busy:
            return
        doc_id = self._doc.doc_id
        future = self.host.engine.run(doc_id, operation, **kwargs)
        self._busy = True
        self._update()
        on_done(future, lambda done: self._edited(done, doc_id, apply))
        self.host.apply_edit(future)

    def _edited(self, future: Future, doc_id: int, apply: Callable[[EditResult], None]) -> None:
        if not shiboken6.isValid(self):
            return
        self._busy = False
        result = None if future.cancelled() or future.exception() else future.result()
        if isinstance(result, EditResult) and self._doc is not None and self._doc.doc_id == doc_id:
            self._doc = dataclasses.replace(self._doc, pages=result.pages)
            apply(result)
            self._echo = result.pages
            QTimer.singleShot(0, self._forget_echo)  # the host repeats it right away, if at all
        self._update()

    def _forget_echo(self) -> None:
        self._echo = None

    def _refresh(self, pages: tuple[PageInfo, ...]) -> None:
        rows = self.grid.selected_rows()
        scroll = self.grid.verticalScrollBar().value()
        if self._model.refresh(pages):
            kept = [row for row in rows if row < len(pages)]
            if rows and pages and not kept:
                kept = [len(pages) - 1]
            self.grid.select_rows(kept, scroll=False)
            self.grid.doItemsLayout()
            self.grid.verticalScrollBar().setValue(scroll)
        self._update()

    def _inserted(self, at: int, count: int, result: EditResult) -> None:
        self._model.insert(at, count, result.pages)
        self.grid.select_rows(list(range(at, at + count)))

    def _insert_position(self) -> int:
        rows = self.selected_pages()
        return max(rows) + 1 if rows else self._model.rowCount()

    def _extracted(self, future: Future, rows: list[int], delete_after: bool) -> None:
        if not shiboken6.isValid(self):
            return
        try:
            saved = future.result()
        except EngineError as exc:
            self.host.show_error("Couldn't extract the pages", str(exc))
            return
        if isinstance(saved, list):
            self.host.show_message(f"Saved {len(saved)} pages in {Path(saved[0]).parent.name}")
        else:
            what = f"page {rows[0] + 1}" if len(rows) == 1 else f"{len(rows)} pages"
            self.host.show_message(f"Saved {what} as {Path(saved).name}")
        if delete_after:
            self.delete_pages(rows)

    def _choose_replacement(
        self, rows: list[int], path: str, details: dict | None, password: str | None
    ) -> None:
        if details is None or not shiboken6.isValid(self):
            return
        name, available, needed = Path(path).name, details["pages"], len(rows)
        if available < needed:
            self.host.show_error(
                "Not enough pages",
                f"{name} has {available} page{'s' * (available != 1)}, but {needed} pages are "
                "selected.",
            )
            return
        start = 1
        if available > needed:
            prompt = (
                f"Replace {needed} selected page{'s' * (needed != 1)} with pages of {name},\n"
                "starting at its page:"
            )
            start, ok = QInputDialog.getInt(
                self, "Replace pages", prompt, 1, 1, available - needed + 1
            )
            if not ok:
                return
        self.replace_pages(rows, path, start=start - 1, password=password)

    def _split_done(self, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        try:
            paths = future.result()
        except EngineError as exc:
            self.host.show_error("Couldn't split the document", str(exc))
            return
        if paths:
            self.host.show_message(f"Split into {len(paths)} files in {Path(paths[0]).parent.name}")

    def _open_page(self, index: QModelIndex) -> None:
        if index.isValid():
            self.host.go_to_page(index.row())
            self.close_requested.emit()

    def _context_menu(self, pos: QPoint) -> None:
        index = self.grid.indexAt(pos)
        menu = QMenu(self)
        if index.isValid():
            row = index.row()
            if not self.grid.selectionModel().isSelected(index):
                self.grid.select_rows([row], scroll=False)
            for action in (self.rotate_left_action, self.rotate_right_action, self.delete_action):
                menu.addAction(action)
            menu.addSeparator()
            menu.addAction("Insert Blank Page Before", lambda: self.insert_blank(row))
            menu.addAction("Insert Blank Page After", lambda: self.insert_blank(row + 1))
            menu.addAction("Insert Pages From File…", lambda: self.insert_from_file(row + 1))
            menu.addSeparator()
            menu.addAction(self.extract_action)
            menu.addAction(self.replace_action)
        else:
            end = self._model.rowCount()
            menu.addAction("Insert Blank Page", lambda: self.insert_blank(end))
            menu.addAction("Insert Pages From File…", lambda: self.insert_from_file(end))
        menu.addSeparator()
        menu.addAction("Select All", self.grid.selectAll)
        menu.setEnabled(not self._busy)
        menu.exec(self.grid.viewport().mapToGlobal(pos))

    def _build_toolbar(self) -> QToolBar:
        bar = QToolBar(objectName="organizeBar")
        bar.setIconSize(QSize(18, 18))
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        bar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        bar.addWidget(QLabel("Organize Pages", objectName="organizeTitle"))
        bar.addSeparator()

        def action(text: str, icon: str, tip: str, slot: Callable[[], None]) -> QAction:
            created = QAction(text, self)
            created.setToolTip(tip)
            created.triggered.connect(slot)
            bar.addAction(created)
            self._icons.append((created, icon))
            return created

        self.rotate_left_action = action(
            "Rotate Left",
            "rotate-left",
            "Rotate the selected pages counterclockwise",
            lambda: self.rotate_selected(-90),
        )
        self.rotate_right_action = action(
            "Rotate Right",
            "rotate-right",
            "Rotate the selected pages clockwise",
            lambda: self.rotate_selected(90),
        )
        self.delete_action = action(
            "Delete", "trash", "Delete the selected pages (Delete)", self.delete_selected
        )
        bar.addSeparator()
        self.insert_menu = QMenu(self)
        self.insert_blank_action = self.insert_menu.addAction(
            "Blank Page", lambda: self.insert_blank()
        )
        self.insert_file_action = self.insert_menu.addAction(
            "Pages From File…", lambda: self.insert_from_file()
        )
        self.insert_button = QToolButton(text="Insert", toolTip="Insert pages after the selection")
        self.insert_button.setMenu(self.insert_menu)
        self.insert_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.insert_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._icons.append((self.insert_button, "insert"))
        bar.addWidget(self.insert_button)
        self.extract_action = action(
            "Extract…", "extract", "Save the selected pages as a new PDF", self.extract_selected
        )
        self.replace_action = action(
            "Replace…",
            "copy",
            "Replace the selected pages with pages from another file",
            self.replace_selected,
        )
        self.split_action = action(
            "Split…", "split", "Split this document into several PDFs", self.split_dialog
        )

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)
        smaller = QToolButton(toolTip="Smaller thumbnails")
        smaller.clicked.connect(lambda: self.set_thumbnail_size(self.grid.thumb - 24))
        larger = QToolButton(toolTip="Larger thumbnails")
        larger.clicked.connect(lambda: self.set_thumbnail_size(self.grid.thumb + 24))
        self._slider = QSlider(Qt.Orientation.Horizontal, minimum=MIN_THUMB, maximum=MAX_THUMB)
        self._slider.setFixedWidth(120)
        self._slider.setToolTip("Thumbnail size")
        self._slider.valueChanged.connect(self.set_thumbnail_size)
        self._icons += [(smaller, "zoom-out"), (larger, "zoom-in")]
        for widget in (smaller, self._slider, larger):
            bar.addWidget(widget)
        gap = QWidget()
        gap.setFixedWidth(10)
        bar.addWidget(gap)
        self.done_button = QPushButton("Done", objectName="accentButton")
        self.done_button.setToolTip("Back to the document")
        self.done_button.clicked.connect(self.close_requested)
        bar.addWidget(self.done_button)
        return bar

    def _apply_zoom(self) -> None:
        self._model.set_thumb(self.grid.thumb, self.devicePixelRatioF())
        self._settings.setValue(SETTINGS_KEY, self.grid.thumb)
        self.grid.viewport().update()

    def _folder(self) -> str:
        return str(Path(self._doc.path).parent) if self._doc is not None else str(Path.home())

    def _update(self, *_args: object) -> None:
        if not shiboken6.isValid(self):
            return
        rows = self.grid.selected_rows()
        count = self._model.rowCount()
        ready = self._doc is not None and not self._busy
        chosen = ready and bool(rows)
        for item in (self.rotate_left_action, self.rotate_right_action, self.extract_action):
            item.setEnabled(chosen)
        self.replace_action.setEnabled(chosen)
        self.delete_action.setEnabled(chosen and len(rows) < count)
        self.insert_button.setEnabled(ready)
        self.split_action.setEnabled(ready and count > 0)
        self.grid.empty_text = "" if self._doc is not None else "Open a PDF to organize its pages"
        if self._doc is None:
            self._status.setText("")
        elif rows:
            self._status.setText(f"{len(rows)} of {count} pages selected")
        else:
            self._status.setText(f"{count} page{'s' * (count != 1)}")

    def _restyle(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        colors = theme.colors
        self.setStyleSheet(
            f"QWidget#organizePanel {{ background: {colors.canvas}; }}"
            f" QToolBar#organizeBar {{ background: {colors.window}; border: none;"
            f" border-bottom: 1px solid {colors.separator}; padding: 6px 10px; spacing: 4px; }}"
            f" QLabel#organizeTitle {{ font-weight: 600; color: {colors.text}; padding: 0 8px; }}"
            f" QListView#pageGrid {{ background: {colors.canvas}; border: none; }}"
            f" QLabel#organizeStatus {{ color: {colors.secondary}; background: {colors.canvas};"
            f" padding: 5px; }}"
        )
        for item, icon in self._icons:
            item.setIcon(theme.icon(icon))
        self.grid.viewport().update()

    def _fit_toolbar(self) -> None:
        """Labels beside the toolbar icons when there is room, icons alone otherwise."""
        labelled = self._bar.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        if labelled:
            self._labelled_width = self._bar.sizeHint().width()
        compact = self.width() < self._labelled_width
        if compact == labelled:
            style = (
                Qt.ToolButtonStyle.ToolButtonIconOnly
                if compact
                else Qt.ToolButtonStyle.ToolButtonTextBesideIcon
            )
            self._bar.setToolButtonStyle(style)
            self.insert_button.setToolButtonStyle(style)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_toolbar()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.grid.setFocus()
        self._fit_toolbar()
        if self.devicePixelRatioF() != self._model.ratio:
            self._apply_zoom()


class ExtractDialog(QDialog):
    def __init__(self, count: int, *, can_delete: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Extract pages")
        pages = "1 page" if count == 1 else f"{count} pages"
        self.delete_box = QCheckBox("Delete the pages from this document afterwards")
        self.delete_box.setEnabled(can_delete)
        self.separate_box = QCheckBox("Save each page as its own file")
        self.separate_box.setEnabled(count > 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Extract…")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(QLabel(f"Save {pages} as a new PDF."))
        layout.addWidget(self.delete_box)
        layout.addWidget(self.separate_box)
        layout.addSpacing(6)
        layout.addWidget(buttons)


class SplitDialog(QDialog):
    """How to split, where the files go and how they're named, with a live preview."""

    def __init__(self, host: ToolHost, info: DocumentInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Split document")
        self.setMinimumWidth(480)
        self._host, self._info = host, info
        self._serial = 0
        self._pattern_edited = False
        count = max(1, info.page_count)

        self.every_button = QRadioButton("Every", checked=True)
        self.every_spin = QSpinBox(minimum=1, maximum=count, value=min(2, count))
        self.every_spin.setSuffix(" pages" if count > 1 else " page")
        self.ranges_button = QRadioButton("Page ranges")
        self.ranges_edit = QLineEdit(placeholderText="For example 1-3, 4-9, 10-")
        self.bookmarks_button = QRadioButton("At each top-level bookmark")
        self.bookmarks_button.setEnabled(False)
        self.bookmarks_button.setToolTip("Checking bookmarks…")
        self._modes = QButtonGroup(self)
        for button in (self.every_button, self.ranges_button, self.bookmarks_button):
            self._modes.addButton(button)
        self.folder_edit = QLineEdit(str(Path(info.path).parent))
        browse = QPushButton("Choose…")
        browse.clicked.connect(self._choose_folder)
        self.pattern_edit = QLineEdit(PART_PATTERN)
        self.pattern_edit.textEdited.connect(lambda _text: setattr(self, "_pattern_edited", True))
        fields = QLabel(
            "{name} file name  ·  {n} part number  ·  {start} {end} pages  ·  {title} bookmark",
            objectName="secondary",
        )
        self.preview = QLabel(objectName="secondary", wordWrap=True)
        self.preview.setMinimumHeight(36)
        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.split_button = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.split_button.setText("Split")
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.addWidget(QLabel("Split:"), 0, 0)
        grid.addWidget(self.every_button, 0, 1)
        grid.addWidget(self.every_spin, 0, 2)
        grid.addWidget(self.ranges_button, 1, 1)
        grid.addWidget(self.ranges_edit, 1, 2)
        grid.addWidget(self.bookmarks_button, 2, 1, 1, 2)
        grid.addWidget(QLabel("Save in:"), 3, 0)
        folder = QHBoxLayout()
        folder.addWidget(self.folder_edit, 1)
        folder.addWidget(browse)
        grid.addLayout(folder, 3, 1, 1, 2)
        grid.addWidget(QLabel("File names:"), 4, 0)
        grid.addWidget(self.pattern_edit, 4, 1, 1, 2)
        grid.addWidget(fields, 5, 1, 1, 2)
        grid.setColumnStretch(2, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(grid)
        layout.addWidget(self.preview)
        layout.addWidget(self._buttons)

        self._timer = QTimer(self, singleShot=True, interval=200)
        self._timer.timeout.connect(self._preview)
        self._modes.buttonToggled.connect(self._mode_changed)
        for edit in (self.ranges_edit, self.folder_edit, self.pattern_edit):
            edit.textChanged.connect(self._schedule)
        self.every_spin.valueChanged.connect(self._schedule)
        on_done(host.engine.outline(info.doc_id), self._outline_ready)
        self._mode_changed()

    def mode(self) -> str:
        if self.ranges_button.isChecked():
            return "ranges"
        return "bookmarks" if self.bookmarks_button.isChecked() else "every"

    def options(self) -> dict:
        """Keyword arguments for "pages.split"."""
        return {
            "folder": self.folder_edit.text().strip(),
            "mode": self.mode(),
            "every": self.every_spin.value(),
            "ranges": self.ranges_edit.text(),
            "pattern": self.pattern_edit.text().strip() or PART_PATTERN,
            "stem": Path(self._info.path).stem,
        }

    def _mode_changed(self, *_args: object) -> None:
        mode = self.mode()
        self.every_spin.setEnabled(mode == "every")
        self.ranges_edit.setEnabled(mode == "ranges")
        if mode == "ranges":
            self.ranges_edit.setFocus()
        if not self._pattern_edited:
            self.pattern_edit.setText(TITLE_PATTERN if mode == "bookmarks" else PART_PATTERN)
        self._schedule()

    def _schedule(self, *_args: object) -> None:
        self.split_button.setEnabled(False)
        self._timer.start()

    def _preview(self) -> None:
        self._serial += 1
        serial, options = self._serial, self.options()
        if not options["folder"]:
            self._show("Choose a folder for the new files.", ok=False)
            return
        future = self._host.engine.run(self._info.doc_id, "pages.split", dry_run=True, **options)
        on_done(future, lambda done: self._previewed(done, serial))

    def _previewed(self, future: Future, serial: int) -> None:
        if not shiboken6.isValid(self) or serial != self._serial:
            return
        try:
            paths = future.result()
        except EngineError as exc:
            self._show(str(exc), ok=False)
            return
        names = [Path(path).name for path in paths]
        listed = ", ".join(names[:3]) + (", …" if len(names) > 3 else "")
        self._show(f"Creates {len(names)} file{'s' * (len(names) != 1)}: {listed}", ok=True)

    def _show(self, text: str, *, ok: bool) -> None:
        self.preview.setText(text)
        red = "#ff453a" if current_theme().dark else "#d70015"
        self.preview.setStyleSheet("" if ok else f"color: {red};")
        self.split_button.setEnabled(ok)

    def _outline_ready(self, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        items = [] if future.cancelled() or future.exception() else future.result()
        usable = any(item.level == 1 and item.page is not None for item in items)
        self.bookmarks_button.setEnabled(usable)
        self.bookmarks_button.setToolTip("" if usable else "This document has no bookmarks")

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Save the files in", self.folder_edit.text()
        )
        if folder:
            self.folder_edit.setText(folder)


TOOL = ToolSpec(
    id="organize",
    title="Organize pages",
    icon="thumbnails",
    category="Organize",
    description="Reorder, rotate, insert, delete, extract, replace and split pages.",
    panel=OrganizePanel,
    workspace=True,
    order=10,
)
