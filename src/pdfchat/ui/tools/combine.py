"""Combine files: join PDFs and images into one new PDF, in the order the user chooses.

Also home to pieces the Organize tool shares: a list view reordered by drag and drop, and
reading a file's details with its password prompt.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import shiboken6
from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QEvent,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QSizeF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import EngineError, InvalidPassword, PasswordRequired, RenderedImage
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

SUPPORTED_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"})
FILE_FILTER = (
    "PDFs and images (*.pdf *.png *.jpg *.jpeg *.tif *.tiff);;PDF files (*.pdf);;"
    "Images (*.png *.jpg *.jpeg *.tif *.tiff)"
)
ROWS_MIME = "application/x-pdfchat-rows"
ROW_HEIGHT = 68
THUMB_BOX = QSize(40, 52)
CONTENT_WIDTH = 820


def is_supported(path: str) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS


def color(token: str) -> QColor:
    """A theme color; also understands the ``rgba(r, g, b, a)`` tokens QColor can't parse."""
    if token.startswith("rgba("):
        red, green, blue, alpha = (int(part) for part in token[5:-1].split(","))
        return QColor(red, green, blue, alpha)
    return QColor(token)


def to_pixmap(image: RenderedImage, ratio: float = 1.0) -> QPixmap:
    qimage = QImage(
        image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
    ).copy()
    qimage.setDevicePixelRatio(ratio)
    return QPixmap.fromImage(qimage)


def move_order(count: int, rows: list[int], to: int) -> list[int]:
    """The new order (as old indexes) after moving ``rows`` to sit before index ``to``."""
    moving = sorted(set(rows))
    chosen = set(moving)
    staying = [index for index in range(count) if index not in chosen]
    at = to - sum(1 for row in moving if row < to)
    return staying[:at] + moving + staying[at:]


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def ask_password(parent: QWidget | None, name: str, *, wrong: bool) -> str | None:
    prompt = (
        f"Wrong password for {name}. Try again:"
        if wrong
        else f"{name} is password protected. Enter its password:"
    )
    password, ok = QInputDialog.getText(
        parent, "Password required", prompt, QLineEdit.EchoMode.Password
    )
    return password if ok else None


def inspect_file(
    host: ToolHost,
    path: str,
    callback: Callable[[dict | None, str | None], None],
    *,
    parent: QWidget | None = None,
    thumbnail: int = 0,
    password: str | None = None,
) -> None:
    """Read a PDF's or image's details ("files.inspect"), asking for its password if it has one.

    Calls back with the details and the password that opened it, or with (None, None) when
    the user cancels or the file can't be read (the host then shows why).
    """

    def done(future) -> None:
        if parent is not None and not shiboken6.isValid(parent):
            return
        try:
            details = future.result()
        except PasswordRequired as exc:
            again = ask_password(parent, Path(path).name, wrong=isinstance(exc, InvalidPassword))
            if again is None:
                callback(None, None)
            else:
                inspect_file(
                    host, path, callback, parent=parent, thumbnail=thumbnail, password=again
                )
            return
        except EngineError as exc:
            host.show_error("Can't use this file", str(exc))
            callback(None, None)
            return
        callback(details, password)

    future = host.engine.run(
        None, "files.inspect", path=path, password=password, thumbnail=thumbnail
    )
    on_done(future, done)


def bisect_rows(view: QListView, before: Callable[[QRect], bool]) -> int:
    """How many rows (in order) have visual rects for which ``before`` holds."""
    model = view.model()
    low, high = 0, model.rowCount() if model is not None else 0
    while low < high:
        middle = (low + high) // 2
        if before(view.visualRect(model.index(middle, 0))):
            low = middle + 1
        else:
            high = middle
    return low


class ReorderableView(QListView):
    """A list view whose items are rearranged by dragging, with a clear insertion marker.

    It also takes PDFs and images dropped from outside. Subclasses describe their layout with
    :meth:`drop_index` and :meth:`marker_rect`.
    """

    rows_dropped = Signal(list, int)
    """The dragged rows, and the index (in the current order) they should move before."""
    files_dropped = Signal(list, int)
    """Paths dropped from outside, and the index they should go before."""
    delete_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._marker: QRect | None = None
        self._drag_pos = QPoint()
        self._speed = 0
        self._scroller = QTimer(self, interval=25)
        self._scroller.timeout.connect(self._autoscroll)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)

    # Selection

    def selected_rows(self) -> list[int]:
        model = self.selectionModel()
        return sorted(index.row() for index in model.selectedIndexes()) if model else []

    def select_rows(self, rows: list[int], *, scroll: bool = True) -> None:
        model, selection = self.model(), self.selectionModel()
        if model is None or selection is None:
            return
        flags = QItemSelectionModel.SelectionFlag
        selection.clearSelection()
        rows = [row for row in sorted(set(rows)) if 0 <= row < model.rowCount()]
        for row in rows:
            selection.select(model.index(row, 0), flags.Select)
        if rows:
            selection.setCurrentIndex(model.index(rows[0], 0), flags.NoUpdate)
            if scroll:
                self.scrollTo(model.index(rows[0], 0))

    # Drag and drop

    def mime_for(self, rows: list[int]) -> QMimeData:
        mime = QMimeData()
        payload = f"{id(self)}:{','.join(str(row) for row in rows)}"
        mime.setData(ROWS_MIME, QByteArray(payload.encode()))
        return mime

    def dragged_rows(self, mime: QMimeData) -> list[int] | None:
        """The rows a drag from this very view carries, or None for any other drag."""
        if not mime.hasFormat(ROWS_MIME):
            return None
        owner, _, rows = bytes(mime.data(ROWS_MIME).data()).decode().partition(":")
        if owner != str(id(self)):
            return None
        return [int(row) for row in rows.split(",") if row]

    @staticmethod
    def dropped_files(mime: QMimeData) -> list[str]:
        return [
            url.toLocalFile()
            for url in mime.urls()
            if url.isLocalFile() and is_supported(url.toLocalFile())
        ]

    def drop_index(self, pos: QPoint) -> int:
        """Where items dropped at ``pos`` go; this default suits a vertical list."""
        return bisect_rows(self, lambda rect: rect.center().y() < pos.y())

    def marker_rect(self, index: int, pos: QPoint) -> QRect:
        """The insertion marker for a drop before ``index``; a line between rows by default."""
        count = self.model().rowCount()
        if not count:
            return QRect()
        if index < count:
            rect = self.visualRect(self.model().index(index, 0))
            y = rect.top()
        else:
            rect = self.visualRect(self.model().index(count - 1, 0))
            y = rect.bottom() + 1
        return QRect(rect.left() + 10, y - 1, rect.width() - 20, 3)

    def drag_pixmap(self, rows: list[int]) -> QPixmap:
        return self.viewport().grab(self.visualRect(self.model().index(rows[0], 0)))

    def startDrag(self, supportedActions: Qt.DropAction) -> None:
        rows = self.selected_rows()
        if not rows:
            return
        drag = QDrag(self)
        drag.setMimeData(self.mime_for(rows))
        pixmap = self.drag_pixmap(rows)
        if not pixmap.isNull():
            drag.setPixmap(pixmap)
            size = pixmap.deviceIndependentSize()
            drag.setHotSpot(QPoint(int(size.width() / 2), int(size.height() / 2)))
        drag.exec(Qt.DropAction.MoveAction | Qt.DropAction.CopyAction, Qt.DropAction.MoveAction)
        self._end_drag()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        self._track(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        self._track(event)

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._end_drag()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        pos = event.position().toPoint()
        mime = event.mimeData()
        rows, files = self.dragged_rows(mime), self.dropped_files(mime)
        index = self.drop_index(pos)
        self._end_drag()
        if rows is not None:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self.rows_dropped.emit(rows, index)
        elif files:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.files_dropped.emit(files, index)
        else:
            event.ignore()

    def _track(self, event: QDragMoveEvent) -> None:
        mime = event.mimeData()
        internal = self.dragged_rows(mime) is not None
        if not internal and not self.dropped_files(mime):
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction if internal else Qt.DropAction.CopyAction)
        event.accept()
        self._drag_pos = event.position().toPoint()
        self._set_marker(self.marker_rect(self.drop_index(self._drag_pos), self._drag_pos))
        edge, y, height = 40, self._drag_pos.y(), self.viewport().height()
        self._speed = y - edge if y < edge else max(0, y - (height - edge))
        if self._speed and not self._scroller.isActive():
            self._scroller.start()

    def _autoscroll(self) -> None:
        if not self._speed:
            self._scroller.stop()
            return
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + max(-30, min(30, self._speed // 2 or self._speed)))
        self._set_marker(self.marker_rect(self.drop_index(self._drag_pos), self._drag_pos))

    def _set_marker(self, rect: QRect | None) -> None:
        old, self._marker = self._marker, (rect if rect is not None and rect.isValid() else None)
        for area in (old, self._marker):
            if area is not None:
                self.viewport().update(area.adjusted(-8, -8, 8, 8))

    def _end_drag(self) -> None:
        self._speed = 0
        self._scroller.stop()
        self._set_marker(None)

    # Keys and painting

    def event(self, event: QEvent) -> bool:
        # Claim Delete and Select All before any window-wide shortcut does.
        if event.type() == QEvent.Type.ShortcutOverride and isinstance(event, QKeyEvent):
            delete = event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
            if delete or event.matches(QKeySequence.StandardKey.SelectAll):
                event.accept()
                return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._marker is None:
            return
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(current_theme().colors.accent))
        marker = QRectF(self._marker)
        radius = min(marker.width(), marker.height()) / 2
        painter.drawRoundedRect(marker, radius, radius)
        middle = marker.center()
        if marker.width() < marker.height():
            ends = (QPointF(middle.x(), marker.top()), QPointF(middle.x(), marker.bottom()))
        else:
            ends = (QPointF(marker.left(), middle.y()), QPointF(marker.right(), middle.y()))
        for end in ends:
            painter.drawEllipse(end, 4.0, 4.0)


@dataclass(eq=False)
class SourceFile:
    path: str
    pages: int | None = None
    """None while the file is being read."""
    kind: str = ""
    size: int = 0
    encrypted: bool = False
    password: str | None = None
    thumbnail: QPixmap | None = None


class FileModel(QAbstractListModel):
    """The files to combine, in order."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._files: list[SourceFile] = []

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._files)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid() or index.row() >= len(self._files):
            return None
        file = self._files[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return Path(file.path).name
        if role == Qt.ItemDataRole.ToolTipRole:
            return file.path
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        return (
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )

    def files(self) -> list[SourceFile]:
        return list(self._files)

    def file(self, row: int) -> SourceFile:
        return self._files[row]

    def row_of(self, file: SourceFile) -> int:
        return next((row for row, item in enumerate(self._files) if item is file), -1)

    def insert(self, files: list[SourceFile], at: int | None = None) -> None:
        at = len(self._files) if at is None else max(0, min(at, len(self._files)))
        if not files:
            return
        self.beginInsertRows(QModelIndex(), at, at + len(files) - 1)
        self._files[at:at] = files
        self.endInsertRows()

    def remove(self, rows: list[int]) -> None:
        for row in sorted(set(rows), reverse=True):
            if 0 <= row < len(self._files):
                self.beginRemoveRows(QModelIndex(), row, row)
                del self._files[row]
                self.endRemoveRows()

    def clear(self) -> None:
        self.beginResetModel()
        self._files.clear()
        self.endResetModel()

    def permute(self, order: list[int]) -> None:
        """Rearrange so that the file at ``order[i]`` comes i-th; selection follows."""
        self.layoutAboutToBeChanged.emit()
        position = {old: new for new, old in enumerate(order)}
        persistent = self.persistentIndexList()
        self._files = [self._files[old] for old in order]
        self.changePersistentIndexList(
            persistent, [self.index(position[index.row()], 0) for index in persistent]
        )
        self.layoutChanged.emit()

    def file_changed(self, file: SourceFile) -> None:
        if (row := self.row_of(file)) >= 0:
            self.dataChanged.emit(self.index(row, 0), self.index(row, 0))


class FileDelegate(QStyledItemDelegate):
    """A file row: first-page thumbnail, name, and what kind of file it is."""

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return QSize(max(option.rect.width(), 200), ROW_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        file = index.model().file(index.row())
        colors = current_theme().colors
        rect = QRectF(option.rect).adjusted(6, 3, -6, -3)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            back = QColor(colors.accent)
            back.setAlpha(42)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(back if selected else color(colors.hover))
            painter.drawRoundedRect(rect, 8, 8)

        middle = rect.center().y()
        box = QRectF(QPointF(0, 0), QSizeF(THUMB_BOX))
        box.moveCenter(QPointF(rect.left() + 12 + box.width() / 2, middle))
        paper = box.adjusted(4, 0, -4, 0)
        if file.thumbnail is not None:
            fitted = file.thumbnail.deviceIndependentSize()
            fitted.scale(box.size(), Qt.AspectRatioMode.KeepAspectRatio)
            paper = QRectF(QPointF(0, 0), fitted)
            paper.moveCenter(box.center())
        painter.setPen(color(colors.separator_strong))
        painter.setBrush(QColor("#ffffff"))
        painter.drawRect(paper.adjusted(-0.5, -0.5, 0.5, 0.5))
        if file.thumbnail is not None:
            painter.drawPixmap(paper, file.thumbnail, QRectF(file.thumbnail.rect()))

        left = box.right() + 14
        width = rect.right() - left - 36
        bold = QFont(option.font)
        bold.setWeight(QFont.Weight.DemiBold)
        line = QFontMetrics(bold).height()
        name = QFontMetrics(bold).elidedText(
            Path(file.path).name, Qt.TextElideMode.ElideMiddle, int(width)
        )
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.setFont(bold)
        painter.setPen(QColor(colors.text))
        painter.drawText(QRectF(left, middle - line - 1, width, line), flags, name)
        painter.setFont(option.font)
        painter.setPen(QColor(colors.secondary))
        if file.encrypted:
            ratio = option.widget.devicePixelRatioF() if option.widget else 1.0
            painter.drawPixmap(QPointF(left, middle + 4), current_theme().pixmap("lock", 13, ratio))
            left += 17
        painter.drawText(QRectF(left, middle + 2, width, line), flags, _describe(file))

        grip = QRectF(rect.right() - 30, middle - 6, 14, 12)
        painter.setPen(color(colors.separator_strong))
        for step in range(3):
            y = grip.top() + step * 5 + 1
            painter.drawLine(QPointF(grip.left(), y), QPointF(grip.right(), y))
        painter.restore()


def _describe(file: SourceFile) -> str:
    if file.pages is None:
        return "Reading…"
    kind = "PDF" if file.kind == "pdf" else "Image"
    pages = "1 page" if file.pages == 1 else f"{file.pages} pages"
    return f"{kind}  ·  {pages}  ·  {human_size(file.size)}"


class FileList(ReorderableView):
    def __init__(self, model: FileModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("fileList")
        self.setModel(model)
        self.setItemDelegate(FileDelegate(self))
        self.setUniformItemSizes(True)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.model().rowCount():
            return
        theme = current_theme()
        painter = QPainter(self.viewport())
        area = QRectF(self.viewport().rect())
        top = area.center().y() - 52
        icon = theme.pixmap("merge", 40, self.devicePixelRatioF())
        painter.drawPixmap(QPointF(area.center().x() - 20, top), icon)
        bold = QFont(self.font())
        bold.setWeight(QFont.Weight.DemiBold)
        line = QFontMetrics(bold).height()
        center = Qt.AlignmentFlag.AlignCenter
        painter.setFont(bold)
        painter.setPen(QColor(theme.colors.text))
        title = QRectF(area.left(), top + 50, area.width(), line)
        painter.drawText(title, center, "Drop PDFs and images here")
        painter.setFont(self.font())
        painter.setPen(QColor(theme.colors.secondary))
        painter.drawText(title.translated(0, line + 4), center, "or click Add Files to choose them")


class CombinePanel(ToolPanel):
    """Pick files, put them in order, and combine them into a new PDF that then opens."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._model = FileModel(self)
        self.file_list = FileList(self._model)
        self._queue: list[SourceFile] = []
        self._reading: SourceFile | None = None
        self._busy = False

        title = QLabel("Combine Files", objectName="combineTitle")
        subtitle = QLabel(
            "Add PDFs and images, drag them into order, then combine them into one PDF.",
            objectName="secondary",
        )
        subtitle.setWordWrap(True)
        self.add_button = QPushButton("Add Files…")
        self.add_button.clicked.connect(self.choose_files)
        self.up_button = QPushButton("Move Up")
        self.up_button.clicked.connect(lambda: self._step(-1))
        self.down_button = QPushButton("Move Down")
        self.down_button.clicked.connect(lambda: self._step(1))
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self.remove_selected)
        self.bookmarks_box = QCheckBox("Add bookmarks for each file", checked=True)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.close_requested)
        self.combine_button = QPushButton("Combine", objectName="accentButton")
        self.combine_button.clicked.connect(self.combine)
        self._status = QLabel(objectName="secondary")

        self.file_list.rows_dropped.connect(self.move_files)
        self.file_list.files_dropped.connect(self.add_files)
        self.file_list.delete_requested.connect(self.remove_selected)
        self.file_list.selectionModel().selectionChanged.connect(self._update)
        self._model.rowsInserted.connect(self._update)
        self._model.rowsRemoved.connect(self._update)
        self._model.modelReset.connect(self._update)

        header = QHBoxLayout()
        heading = QVBoxLayout()
        heading.setSpacing(2)
        heading.addWidget(title)
        heading.addWidget(subtitle)
        header.addLayout(heading, 1)
        header.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignTop)
        header.addWidget(self.combine_button, 0, Qt.AlignmentFlag.AlignTop)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        for button in (self.add_button, self.up_button, self.down_button, self.remove_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.bookmarks_box)
        column = QVBoxLayout()
        column.setSpacing(12)
        column.addLayout(header)
        column.addLayout(buttons)
        column.addWidget(self.file_list, 1)
        column.addWidget(self._status)
        content = QWidget(objectName="combineContent")
        content.setLayout(column)
        content.setMaximumWidth(CONTENT_WIDTH)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.addWidget(content)
        self.setObjectName("combinePanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)

        current_theme().changed.connect(self._restyle)
        self._restyle()
        self._update()

    # Public API

    def files(self) -> list[SourceFile]:
        return self._model.files()

    @property
    def busy(self) -> bool:
        """True while the files are being combined."""
        return self._busy

    def choose_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add files", self._folder(), FILE_FILTER)
        if paths:
            self.add_files(paths)

    def add_files(self, paths: list[str], at: int | None = None) -> None:
        """Add files (before row ``at``, else at the end); each is read in turn."""
        usable = [os.path.abspath(path) for path in paths if is_supported(path)]
        if skipped := len(paths) - len(usable):
            what = "files that aren't PDFs" if skipped > 1 else "file that isn't a PDF"
            self.host.show_message(f"Skipped {skipped} {what} or image{'s' * (skipped > 1)}")
        files = [SourceFile(path) for path in usable]
        self._model.insert(files, at)
        self._queue.extend(files)
        self._read_next()

    def move_files(self, rows: list[int], to: int) -> None:
        order = move_order(self._model.rowCount(), rows, to)
        if order != list(range(len(order))):
            self._model.permute(order)
            self._update()

    def remove_selected(self) -> None:
        self.remove_files(self.file_list.selected_rows())

    def remove_files(self, rows: list[int]) -> None:
        if rows and not self._busy:
            self._model.remove(rows)
            if self._model.rowCount():
                self.file_list.select_rows([min(min(rows), self._model.rowCount() - 1)])

    def combine(self) -> None:
        """Ask where to save, then combine."""
        if not self._ready():
            return
        first = Path(self._model.file(0).path)
        default = first.with_name("Combined.pdf")
        number = 2
        while default.exists():
            default = first.with_name(f"Combined {number}.pdf")
            number += 1
        path, _ = QFileDialog.getSaveFileName(
            self, "Save combined PDF", str(default), "PDF files (*.pdf)"
        )
        if path:
            self.combine_to(path if path.lower().endswith(".pdf") else f"{path}.pdf")

    def combine_to(self, output: str) -> None:
        if not self._ready():
            return
        files = self._model.files()
        bookmarks = [Path(f.path).stem for f in files] if self.bookmarks_box.isChecked() else None
        future = self.host.engine.run(
            None,
            "files.combine",
            paths=[f.path for f in files],
            output=output,
            passwords={f.path: f.password for f in files if f.password is not None},
            bookmarks=bookmarks,
        )
        self._busy = True
        self._update()
        on_done(future, lambda done: self._combined(done, len(files)))

    # Internals

    def _combined(self, future, count: int) -> None:
        if not shiboken6.isValid(self):
            return
        self._busy = False
        try:
            output, _pages = future.result()
        except EngineError as exc:
            self._update()
            self.host.show_error("Couldn't combine the files", str(exc))
            return
        self._model.clear()
        files = "1 file" if count == 1 else f"{count} files"
        self.host.show_message(f"Combined {files} into {Path(output).name}")
        self.host.open_paths([output])
        self.close_requested.emit()

    def _ready(self) -> bool:
        files = self._model.files()
        return bool(files) and not self._busy and all(f.pages is not None for f in files)

    def _read_next(self) -> None:
        while self._reading is None and self._queue:
            file = self._queue.pop(0)
            if self._model.row_of(file) < 0:
                continue  # removed before it was read
            self._reading = file
            size = round(max(THUMB_BOX.width(), THUMB_BOX.height()) * self.devicePixelRatioF())
            inspect_file(
                self.host, file.path, partial(self._read, file), parent=self, thumbnail=size
            )

    def _read(self, file: SourceFile, details: dict | None, password: str | None) -> None:
        if not shiboken6.isValid(self):
            return
        self._reading = None
        if details is None:
            if (row := self._model.row_of(file)) >= 0:
                self._model.remove([row])
        else:
            file.pages, file.kind = details["pages"], details["kind"]
            file.size, file.encrypted = details["size"], details["encrypted"]
            file.password = password
            if details["thumbnail"] is not None:
                file.thumbnail = to_pixmap(details["thumbnail"], self.devicePixelRatioF())
            self._model.file_changed(file)
        self._update()
        self._read_next()

    def _step(self, direction: int) -> None:
        rows = self.file_list.selected_rows()
        if not rows:
            return
        to = min(rows) - 1 if direction < 0 else max(rows) + 2
        self.move_files(rows, max(0, min(to, self._model.rowCount())))
        self.file_list.scrollTo(self.file_list.currentIndex())

    def _folder(self) -> str:
        if self._model.rowCount():
            return str(Path(self._model.file(self._model.rowCount() - 1).path).parent)
        info = self.host.document()
        return str(Path(info.path).parent) if info is not None else str(Path.home())

    def _update(self, *_args: object) -> None:
        files = self._model.files()
        rows = self.file_list.selected_rows()
        idle = not self._busy
        self.add_button.setEnabled(idle)
        self.remove_button.setEnabled(idle and bool(rows))
        self.up_button.setEnabled(idle and bool(rows) and rows != list(range(len(rows))))
        tail = list(range(len(files) - len(rows), len(files)))
        self.down_button.setEnabled(idle and bool(rows) and rows != tail)
        self.combine_button.setEnabled(self._ready())
        self.combine_button.setText("Combining…" if self._busy else "Combine")
        self.file_list.setEnabled(idle)
        pages = sum(f.pages or 0 for f in files)
        if not files:
            self._status.setText("")
        elif any(f.pages is None for f in files):
            self._status.setText(f"Reading {len(files)} file{'s' if len(files) > 1 else ''}…")
        else:
            noun = "file" if len(files) == 1 else "files"
            self._status.setText(f"{len(files)} {noun}  ·  {pages} page{'s' * (pages != 1)}")

    def _restyle(self) -> None:
        if not shiboken6.isValid(self):
            return
        colors = current_theme().colors
        self.add_button.setIcon(current_theme().icon("plus"))
        self.setStyleSheet(
            f"QWidget#combinePanel {{ background: {colors.canvas}; }}"
            f" QWidget#combineContent {{ background: transparent; }}"
            f" QLabel#combineTitle {{ font-size: 17pt; font-weight: 600; color: {colors.text}; }}"
            f" QListView#fileList {{ background: {colors.surface};"
            f" border: 1px solid {colors.separator}; border-radius: 10px; padding: 4px; }}"
        )
        self.file_list.viewport().update()


TOOL = ToolSpec(
    id="combine",
    title="Combine files",
    icon="merge",
    category="Organize",
    description="Merge PDFs and images into one PDF, in the order you choose.",
    panel=CombinePanel,
    workspace=True,
    needs_document=False,
    order=20,
)
