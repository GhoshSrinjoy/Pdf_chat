"""Right-hand panels for the open document: pages, bookmarks, search, comments, attachments.

Every panel takes the :class:`EngineClient`, follows the current document through
``set_document`` and asks the host to show a page with ``page_requested`` (zero-based). A hidden
panel asks the engine for nothing; it loads when it is shown. Panels that change the document
hand the Future to the host's ``apply_edit`` callback (which re-renders, tracks undo and reports
errors) and reload themselves once the change is done. Hosts call ``refresh()`` after other
edits, undo and redo.
"""

import importlib
import re
import weakref
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from string import Template

import shiboken6
from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QDate,
    QDateTime,
    QEvent,
    QItemSelectionModel,
    QLocale,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QRectF,
    Qt,
    QTime,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QPainter,
    QPixmap,
    QShowEvent,
    QTextLayout,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.icons import ICONS
from pdfchat.ui.theme import Colors, current_theme

ApplyEdit = Callable[[Future], None]
"""The host's handler for a document change: a Future that resolves to an EditResult."""

WHEEL_STEP = 40
"""Pixels one scroll-bar step moves a panel list (a wheel notch moves three)."""


def _line(body: str) -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.75" stroke-linecap="round" '
        f'stroke-linejoin="round">{body}</svg>'
    )


EXTRA_ICONS = {
    "chevron-up": _line('<path d="m6 14.5 6-6 6 6"/>'),
    "chevron-down": _line('<path d="m6 9.5 6 6 6-6"/>'),
    "paperclip": _line(
        '<path d="m16.5 7.5-7.1 7.1a1.75 1.75 0 0 0 2.5 2.5l7.4-7.4a3.5 3.5 0 0 0-5-5L6.9 12.1'
        'a5.25 5.25 0 0 0 7.4 7.4l5.2-5.2"/>'
    ),
    "open-external": _line(
        '<path d="M13.5 4.5h6v6M19.5 4.5 11 13"/>'
        '<path d="M17.5 13.5v4a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2h4"/>'
    ),
}
"""Line icons the shared icon set doesn't have, drawn in the same 24 px style."""

STYLE_SHEET = Template("""
QLabel#panelTitle { color: $text; }
QLabel#panelStatus { color: $secondary; }
QToolButton#panelButton {
    background: transparent; border: none; border-radius: 6px; padding: 4px;
}
QToolButton#panelButton:hover { background: $hover; }
QToolButton#panelButton:pressed { background: $pressed; }
QToolButton#panelPopup {
    background: transparent; border: none; border-radius: 6px; padding: 3px 4px 3px 8px;
    color: $text;
}
QToolButton#panelPopup:hover, QToolButton#panelPopup:pressed { background: $hover; }
QAbstractItemView#panelList {
    background: transparent; border: none; outline: 0; show-decoration-selected: 0;
}
""")

_RGBA = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)")


def qcolor(value: str) -> QColor:
    """A theme color token as a QColor; tokens may use style-sheet rgba() with alpha 0-255."""
    if match := _RGBA.fullmatch(value.strip()):
        red, green, blue, alpha = match.groups()
        return QColor(int(red), int(green), int(blue), 255 if alpha is None else int(alpha))
    return QColor(value)


def render_icon(name: str, size: int, color: QColor | str, ratio: float = 1.0) -> QPixmap:
    """One of the app's line icons (or :data:`EXTRA_ICONS`) drawn in ``color``."""
    svg = ICONS.get(name) or EXTRA_ICONS[name]
    color = color if isinstance(color, QColor) else qcolor(color)
    renderer = QSvgRenderer(QByteArray(svg.replace("currentColor", color.name()).encode()))
    pixels = max(1, round(size * ratio))
    pixmap = QPixmap(pixels, pixels)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def themed_icon(name: str, *, menu: bool = False) -> QIcon:
    """An icon in the theme's text color; ``menu`` adds the highlighted-item variant."""
    colors = current_theme().colors
    icon = QIcon()
    for size in (16, 18, 20, 24, 32, 36):
        icon.addPixmap(render_icon(name, size, colors.text))
        icon.addPixmap(render_icon(name, size, colors.secondary), QIcon.Mode.Disabled)
        if menu:
            icon.addPixmap(render_icon(name, size, colors.accent_text), QIcon.Mode.Active)
    return icon


def count_text(count: int, noun: str, plural: str | None = None) -> str:
    """``"1 page"``, ``"1,200 pages"``."""
    return f"{QLocale().toString(count)} {noun if count == 1 else plural or noun + 's'}"


_PDF_DATE = re.compile(
    r"(?:D:)?(\d{4})(\d\d)?(\d\d)?(\d\d)?(\d\d)?(\d\d)?\s*(?:([Zz])|([+-])(\d\d)'?(\d\d)?'?)?"
)


def parse_pdf_date(value: str) -> datetime | None:
    """A PDF date such as ``D:20240131093000+01'00'``; without a time zone it is local time."""
    match = _PDF_DATE.match(value.strip()) if value else None
    if match is None:
        return None
    year, month, day, hour, minute, second, zulu, sign, zone_hours, zone_minutes = match.groups()
    zone = None
    if zulu:
        zone = UTC
    elif sign:
        offset = timedelta(hours=int(zone_hours), minutes=int(zone_minutes or 0))
        zone = timezone(-offset if sign == "-" else offset)
    try:
        return datetime(
            int(year), int(month or 1), int(day or 1),
            int(hour or 0), int(minute or 0), int(second or 0), tzinfo=zone,
        )  # fmt: skip
    except ValueError:  # month 13, February 30th and such
        return None


def friendly_date(value: str) -> str:
    """A PDF date for a list: the time for today, the short date otherwise ("" if unknown)."""
    stamp = parse_pdf_date(value)
    if stamp is None:
        return ""
    local = stamp.astimezone()
    when = QDateTime(QDate(local.year, local.month, local.day), QTime(local.hour, local.minute))
    locale = QLocale()
    if when.date() == QDate.currentDate():
        return locale.toString(when.time(), QLocale.FormatType.ShortFormat)
    return locale.toString(when.date(), QLocale.FormatType.ShortFormat)


def full_date(value: str) -> str:
    """A PDF date with weekday and time, for tooltips ("" if unknown)."""
    stamp = parse_pdf_date(value)
    if stamp is None:
        return ""
    local = stamp.astimezone()
    when = QDateTime(
        QDate(local.year, local.month, local.day), QTime(local.hour, local.minute, local.second)
    )
    return QLocale().toString(when, QLocale.FormatType.LongFormat)


def wrap_text(text: str, font: QFont, width: int, max_lines: int) -> list[str]:
    """``text`` (whitespace collapsed) in at most ``max_lines`` lines of ``width`` pixels; when
    it doesn't fit, the last line ends with an ellipsis."""
    text = " ".join(text.split())
    if not text or width <= 0:
        return []
    layout = QTextLayout(text, font)
    spans: list[tuple[int, int]] = []
    layout.beginLayout()
    while len(spans) < max_lines:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(width)
        spans.append((line.textStart(), line.textLength()))
    layout.endLayout()
    if not spans:
        return []
    lines = [text[start : start + length].rstrip() for start, length in spans]
    last_start, last_length = spans[-1]
    if last_start + last_length < len(text):
        elided = QFontMetrics(font).elidedText(
            text[last_start:], Qt.TextElideMode.ElideRight, width
        )
        lines[-1] = elided
    return lines


HEADER, ENTRY = 0, 1
"""Row kinds in a :class:`SectionModel`."""


class SectionModel(QAbstractListModel):
    """Flat list rows: page headers ``(HEADER, (page, count))`` followed by their entries
    ``(ENTRY, item)``. Delegates read :attr:`rows` directly; only entries can be picked."""

    def __init__(
        self,
        describe: Callable[[object], str],
        parent: QObject | None = None,
        *,
        tooltip: Callable[[object], str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.rows: list[tuple[int, object]] = []
        self._describe = describe
        self._tooltip = tooltip

    def set_rows(self, rows: list[tuple[int, object]]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        kind, item = self.rows[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            return f"Page {item[0] + 1}" if kind == HEADER else self._describe(item)
        if role == Qt.ItemDataRole.ToolTipRole and kind == ENTRY and self._tooltip is not None:
            return self._tooltip(item)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid() or self.rows[index.row()][0] == HEADER:
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable


def grouped_rows(items: list, page_of: Callable[[object], int]) -> list[tuple[int, object]]:
    """Section rows for ``items``, which must already be in page order."""
    rows: list[tuple[int, object]] = []
    header = -1
    for item in items:
        page = page_of(item)
        if header < 0 or rows[header][1][0] != page:
            header = len(rows)
            rows.append((HEADER, (page, 0)))
        rows[header] = (HEADER, (page, rows[header][1][1] + 1))
        rows.append((ENTRY, item))
    return rows


def paint_header(
    painter: QPainter, rect: QRect, font: QFont, colors: Colors, title: str, detail: str
) -> None:
    """A section header: a semibold secondary title with a detail (a count) on the right."""
    painter.save()
    bold = QFont(font)
    bold.setWeight(QFont.Weight.DemiBold)
    painter.setFont(bold)
    painter.setPen(qcolor(colors.secondary))
    text = rect.adjusted(14, 6, -14, 0)
    painter.drawText(text, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
    painter.setFont(font)
    painter.drawText(text, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, detail)
    painter.restore()


def row_state(option: QStyleOptionViewItem, view: QWidget) -> tuple[bool, bool, bool]:
    """``(selected, focused, hovered)`` for a delegate painting a row."""
    selected = bool(option.state & QStyle.StateFlag.State_Selected)
    hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
    focused = selected and view.hasFocus() and view.isActiveWindow()
    return selected, focused, hovered


def paint_row_background(
    painter: QPainter, rect: QRect, colors: Colors, selected: bool, focused: bool, hovered: bool
) -> None:
    """Rounded selection (accent while the list has focus, gray otherwise) or hover fill."""
    if not (selected or hovered):
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    if selected:
        painter.setBrush(qcolor(colors.accent if focused else colors.pressed))
    else:
        painter.setBrush(qcolor(colors.hover))
    painter.drawRoundedRect(QRectF(rect), 7, 7)
    painter.restore()


class ListView(QListView):
    """A borderless, transparent list of variable-height rows that scrolls by pixels."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="panelList")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setUniformItemSizes(False)
        self.setMouseTracking(True)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)

    def updateGeometries(self) -> None:
        super().updateGeometries()
        self.verticalScrollBar().setSingleStep(WHEEL_STEP)  # Qt steps a whole row


class Picker(QObject):
    """Reports each row a user picks in an item view, by click, arrow keys or Return, once.

    Only selectable rows count. :meth:`set_current` moves the current row without reporting
    it, for following the host.
    """

    picked = Signal(QModelIndex)

    def __init__(self, view: QAbstractItemView) -> None:
        super().__init__(view)
        self._view = view
        self._viewport = view.viewport()
        self._pressed = QPersistentModelIndex()
        self._mouse = False
        self._quiet = False
        view.installEventFilter(self)
        self._viewport.installEventFilter(self)
        view.selectionModel().currentChanged.connect(self._current_changed)

    def set_current(
        self,
        index: QModelIndex,
        flags: QItemSelectionModel.SelectionFlag = QItemSelectionModel.SelectionFlag.ClearAndSelect,
    ) -> None:
        """Make ``index`` current (and selected, unless ``flags`` says otherwise) quietly."""
        self._quiet = True
        try:
            self._view.selectionModel().setCurrentIndex(index, flags)
        finally:
            self._quiet = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        # Look at the event type first: during teardown the view may already be gone.
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and watched is self._viewport:
            self._mouse = True
            self._pressed = QPersistentModelIndex()
            if event.button() == Qt.MouseButton.LeftButton:
                position = event.position().toPoint()
                index = self._view.indexAt(position)
                # In a tree, the branch area left of the item toggles it instead.
                if _pickable(index) and self._view.visualRect(index).contains(position):
                    self._pressed = QPersistentModelIndex(index)
        elif kind == QEvent.Type.MouseButtonRelease and watched is self._viewport:
            self._mouse = False
            pressed, self._pressed = QModelIndex(self._pressed), QPersistentModelIndex()
            if pressed.isValid() and self._view.indexAt(event.position().toPoint()) == pressed:
                self.picked.emit(pressed)
        elif kind == QEvent.Type.KeyPress and watched is self._view:
            self._mouse = False
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                current = self._view.currentIndex()
                if _pickable(current):
                    self.picked.emit(current)
                    return True
        return False

    def _current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if not (self._mouse or self._quiet) and _pickable(current):
            self.picked.emit(current)


def _pickable(index: QModelIndex) -> bool:
    return index.isValid() and bool(index.flags() & Qt.ItemFlag.ItemIsSelectable)


def tool_button(icon: str, tip: str, slot: Callable[[], None]) -> QToolButton:
    """A small borderless icon button for a panel header."""
    button = QToolButton(objectName="panelButton", toolTip=tip)
    button.setProperty("icon_name", icon)
    button.setIcon(themed_icon(icon))
    button.clicked.connect(slot)
    return button


class EmptyMessage(QWidget):
    """A centered icon, title and explanation, with an optional button."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_name = "document"
        self._action: Callable[[], Callable[[], None] | None] | None = None
        self._icon = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel(objectName="placeholderTitle", alignment=Qt.AlignmentFlag.AlignCenter)
        self.title.setWordWrap(True)
        self.text = QLabel(objectName="secondary", alignment=Qt.AlignmentFlag.AlignCenter)
        self.text.setWordWrap(True)
        self.button = QPushButton()
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.clicked.connect(self._clicked)
        self.button.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(8)
        layout.addStretch(1)
        layout.addWidget(self._icon)
        layout.addWidget(self.title)
        layout.addWidget(self.text)
        layout.addSpacing(4)
        layout.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addStretch(2)

    def show_message(
        self,
        icon: str,
        title: str,
        text: str = "",
        button: str = "",
        action: Callable[[], None] | None = None,
    ) -> None:
        self._icon_name = icon
        self.title.setText(title)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self._action = _weakly(action)
        self.button.setText(button)
        self.button.setVisible(bool(button and action))
        self.refresh_icon()

    def refresh_icon(self) -> None:
        colors = current_theme().colors
        self._icon.setPixmap(
            render_icon(self._icon_name, 30, colors.secondary, self.devicePixelRatioF())
        )

    def _clicked(self) -> None:
        if self._action is not None and (action := self._action()) is not None:
            action()


class Panel(QWidget):
    """Common ground for the panels: the document, a header, an empty state, lazy loading and
    guards against replies that arrive after the panel moved on to another document.

    Subclasses implement :meth:`reset` (forget the old document's content) and :meth:`load`
    (ask the engine for the current one's).
    """

    page_requested = Signal(int)
    """Zero-based index of a page the user picked."""
    message = Signal(str)
    """A short notice for the host to show, such as "Saved notes.txt"."""

    title = ""
    no_document = ("document", "No document", "")
    """Icon, title and text of the empty state shown while no document is open."""

    def __init__(
        self,
        engine: EngineClient,
        parent: QWidget | None = None,
        *,
        apply_edit: ApplyEdit | None = None,
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.info: DocumentInfo | None = None
        self._apply_edit = apply_edit
        self._generation = 0
        self._stale = False
        self._load_timer = QTimer(self, singleShot=True, interval=0)
        self._load_timer.timeout.connect(self._load_if_visible)

        self._heading = QLabel(self.title, objectName="panelTitle")
        font = self._heading.font()
        font.setPointSizeF(font.pointSizeF() + 1)
        font.setWeight(QFont.Weight.DemiBold)
        self._heading.setFont(font)
        self.header = QHBoxLayout()
        self.header.setContentsMargins(14, 10, 10, 6)
        self.header.setSpacing(2)
        self.header.addWidget(self._heading)
        self.header.addStretch(1)
        self.stack = QStackedWidget()
        self.empty = EmptyMessage()
        self.stack.addWidget(self.empty)
        self.empty.show_message(*self.no_document)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.addLayout(self.header)
        self._layout.addWidget(self.stack, 1)
        current_theme().changed.connect(self._theme_changed)

    @property
    def can_edit(self) -> bool:
        return self._apply_edit is not None and self.info is not None

    def set_document(self, info: DocumentInfo | None) -> None:
        """Follow the current document. The same document with other pages reloads."""
        previous, self.info = self.info, info
        if info is not None and previous is not None and info.doc_id == previous.doc_id:
            if info.pages != previous.pages:
                self.pages_changed()
            return
        self._generation += 1
        self.reset()
        if info is None:
            self.show_empty(*self.no_document)
        self._stale = info is not None
        self._load_timer.start()

    def refresh(self) -> None:
        """Reload from the engine after the document changed (edits, undo, redo)."""
        if self.info is None:
            return
        self._generation += 1
        self._stale = True
        self._load_timer.start()

    def pages_changed(self) -> None:
        """The document's pages changed (``self.info`` has the new ones)."""
        self.refresh()

    def reset(self) -> None:
        """Forget what was shown for the previous document."""

    def load(self) -> None:
        """Ask the engine for the current document's content."""

    def show_empty(
        self,
        icon: str,
        title: str,
        text: str = "",
        button: str = "",
        action: Callable[[], None] | None = None,
    ) -> None:
        self.empty.show_message(icon, title, text, button, action)
        self.stack.setCurrentWidget(self.empty)

    def later(self, future: Future, method: Callable[..., None], *args: object) -> None:
        """Call ``method(future, *args)``, a method of this panel, on the GUI thread once
        ``future`` is done, if the panel still exists by then.

        Only a weak reference to the panel waits with the future. The engine's reply thread
        may drop the last reference to a finished future, and a widget must never be destroyed
        on that thread; keep ``args`` free of references to the panel for the same reason.
        """
        on_done(future, partial(_call_method, weakref.WeakMethod(method), args))

    def request(
        self,
        future: Future,
        done: Callable[..., None],
        *args: object,
        failed: Callable[[EngineError], None] | None = None,
    ) -> None:
        """Call ``done(result, *args)``, a method of this panel, unless the panel moved on to
        another document (or reloaded) meanwhile. Errors go to ``failed``, another method, by
        default an empty state saying what went wrong."""
        weak_failed = None if failed is None else weakref.WeakMethod(failed)
        self.later(
            future, self._requested, self._generation, weakref.WeakMethod(done), weak_failed, args
        )

    def when_done(
        self, future: Future, done: Callable[..., None], failure: str, *args: object
    ) -> None:
        """Like :meth:`request` for something the user asked for: it completes even if the
        document changes meanwhile, and errors are reported under the title ``failure``."""
        self.later(future, self._completed, weakref.WeakMethod(done), failure, args)

    def edit(self, future: Future) -> None:
        """Hand a document change to the host, then reload this panel once it is done."""
        if self._apply_edit is None or self.info is None:
            return
        self._apply_edit(future)
        self.later(future, self._edited, self.info.doc_id)

    def edit_done(self, result: object) -> None:
        """A change this panel asked for succeeded; ``result`` is its EditResult."""
        self.refresh()

    def show_error(self, title: str, text: str) -> None:
        QMessageBox.warning(self.window(), title, text)

    def style_sheet(self, colors: Colors) -> str:
        return STYLE_SHEET.substitute(asdict(colors))

    def theme_changed(self) -> None:
        """Redraw anything painted with theme colors (icons, delegates)."""

    def apply_theme(self) -> None:
        self.setStyleSheet(self.style_sheet(current_theme().colors))
        self.empty.refresh_icon()
        for button in self.findChildren(QToolButton):
            if name := button.property("icon_name"):
                button.setIcon(themed_icon(name))
        self.theme_changed()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._stale:
            self._load_timer.start()

    def _load_if_visible(self) -> None:
        if self._stale and self.info is not None and self.isVisible():
            self._stale = False
            self.load()

    def _requested(
        self,
        future: Future,
        generation: int,
        done: weakref.WeakMethod,
        failed: weakref.WeakMethod | None,
        args: tuple,
    ) -> None:
        if generation != self._generation:
            return
        try:
            result = future.result()
        except EngineError as exc:
            handler = failed() if failed is not None else None
            (handler or self._load_failed)(exc)
            return
        if (handler := done()) is not None:
            handler(result, *args)

    def _completed(
        self, future: Future, done: weakref.WeakMethod, failure: str, args: tuple
    ) -> None:
        try:
            result = future.result()
        except EngineError as exc:
            self.show_error(failure, str(exc))
            return
        if (handler := done()) is not None:
            handler(result, *args)

    def _edited(self, future: Future, doc_id: int) -> None:
        if self.info is None or self.info.doc_id != doc_id:
            return
        if future.cancelled() or future.exception() is not None:
            return  # the host reports failures
        self.edit_done(future.result())

    def _load_failed(self, error: EngineError) -> None:
        self.show_empty("info", "Couldn't load this", str(error))

    def _theme_changed(self) -> None:
        if shiboken6.isValid(self):
            self.apply_theme()


def _weakly(
    action: Callable[[], None] | None,
) -> Callable[[], Callable[[], None] | None] | None:
    """A getter for ``action`` that holds a bound method only weakly (no cycle with its
    widget)."""
    if action is None:
        return None
    if hasattr(action, "__self__") and hasattr(action, "__func__"):
        return weakref.WeakMethod(action)
    return lambda: action


def _call_method(method: weakref.WeakMethod, args: tuple, future: Future) -> None:
    bound = method()
    if bound is not None and shiboken6.isValid(bound.__self__):
        bound(future, *args)


_PANELS = {
    "ThumbnailsPanel": "thumbnails",
    "BookmarksPanel": "bookmarks",
    "SearchPanel": "search",
    "CommentsPanel": "comments",
    "AttachmentsPanel": "attachments",
}


def __getattr__(name: str) -> object:
    """``from pdfchat.ui.panels import SearchPanel`` loads only that panel's module."""
    if module := _PANELS.get(name):
        return getattr(importlib.import_module(f"{__name__}.{module}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
