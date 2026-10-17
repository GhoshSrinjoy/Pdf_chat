"""Extract: find the tables, images, charts and diagrams, and text in a PDF, then copy or save
them.

Finding runs in the engine process (see pdfchat.core.ops.extract), one page per request: the
window stays responsive, progress is exact and Cancel takes effect after the current page.
Choosing a result outlines it on the page. Tables copy as tab-separated text (which pastes into
spreadsheet cells, with an HTML table beside it for word processors) and save as Excel, CSV or
Markdown; images save in the format they are stored in; figures save as PNG or SVG; text copies
or saves as plain text or Markdown.
"""

import html
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QEvent, QMargins, QMimeData, QObject, QRect, QRectF, QSize, Qt, QUrl
from PySide6.QtCore import Signal as _Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, Rect
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec
from pdfchat.ui.tools.convert import parse_pages
from pdfchat.ui.widgets import IconLabel

TABLES, IMAGES, FIGURES, TEXT = range(4)
MODES = (
    ("Tables", "Tables, ruled or borderless, to copy into a spreadsheet"),
    ("Images", "Pictures embedded in the pages"),
    ("Figures", "Charts and diagrams drawn as vector graphics"),
    ("Text", "The text of the pages in reading order"),
)
INTROS = (
    "Find tables and copy them into a spreadsheet, or save them as Excel, CSV or Markdown.",
    "Save the pictures in the PDF in their original format, or copy one.",
    "Charts and diagrams drawn as shapes aren't pictures: find them here to save as PNG or SVG.",
    "Get the text of the pages in reading order, as plain text or Markdown.",
)
NOUNS = (("table", "tables"), ("image", "images"), ("figure", "figures"), ("page", "pages"))
CURRENT, ALL, CHOSEN = range(3)
STRATEGIES = (
    ("Ruled and borderless tables", "auto"),
    ("Ruled tables only", "lines"),
    ("Borderless tables only", "text"),
)
DPI_CHOICES = (72, 150, 300, 600)
COPY_DPI = 300
"""Highest resolution a figure is copied at."""
MIN_IMAGE_SIZE = 32
"""Pixels: "Skip small images" leaves out images narrower or shorter than this."""
FORMAT_NAMES = {"jpeg": "JPEG", "jpx": "JPEG 2000", "png": "PNG"}
FORMAT_EXTENSIONS = {"jpeg": "jpg", "jpx": "jp2", "png": "png"}
TABLE_FORMATS = (
    ("xlsx", "Excel Workbook (.xlsx)…", "Excel workbooks (*.xlsx)"),
    ("csv", "CSV (.csv)…", "CSV files (*.csv)"),
    ("md", "Markdown (.md)…", "Markdown files (*.md)"),
)
RESULT = Qt.ItemDataRole.UserRole
SUBTITLE = Qt.ItemDataRole.UserRole + 1
PAGE_LABEL = Qt.ItemDataRole.UserRole + 2
TIMES = "\u00d7"
THUMB = QSize(64, 48)
ROW_HEIGHT = 60
ERROR_COLORS = ("#d70015", "#ff6961")
"""Text color for errors: light theme, dark theme."""

STYLE_SHEET = Template("""
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QLabel#extractError { color: $error; }
QListWidget#extractList {
    background: $surface; border: 1px solid $separator; border-radius: 10px; padding: 3px;
    outline: none;
}
QPlainTextEdit#extractText {
    background: $surface; color: $text; border: 1px solid $separator; border-radius: 10px;
    padding: 4px; selection-background-color: $accent; selection-color: $accent_text;
}
QPushButton#linkButton {
    border: none; background: transparent; color: $accent; padding: 2px 0px; text-align: left;
}
QPushButton#linkButton:hover { text-decoration: underline; }
QPushButton#linkButton:disabled { color: $secondary; }
QPushButton#linkButton::menu-indicator { image: none; width: 0px; }
QPushButton#smallButton { padding: 4px 10px; border-radius: 6px; }
QPushButton#smallButton::menu-indicator { image: none; width: 0px; }
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
QFrame#resultCard { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QFrame#resultCard QLabel { background: transparent; }
QLabel#resultTitle { color: $text; font-weight: 600; }
""")


def table_html(rows: list[list[str]]) -> str:
    """The table as HTML, which word processors paste as a real table."""
    cells = (
        "".join(f"<td>{html.escape(cell).replace(chr(10), '<br>')}</td>" for cell in row)
        for row in rows
    )
    body = "".join(f"<tr>{row}</tr>" for row in cells)
    return f'<table border="1" cellspacing="0" cellpadding="3">{body}</table>'


def human_size(size: int) -> str:
    """A byte count as people read it, e.g. "56 KB"."""
    for unit in ("bytes", "KB", "MB"):
        if size < 1000 or unit == "MB":
            return f"{size:,} {unit}" if unit == "bytes" else f"{size:,.0f} {unit}"
        size /= 1000
    return ""  # not reached


def _plural(count: int, nouns: tuple[str, str]) -> str:
    return f"{count:,} {nouns[0] if count == 1 else nouns[1]}"


def _qcolor(value: str) -> QColor:
    """A theme color token, including Qt style sheets' rgba(r, g, b, a) form."""
    if value.startswith("rgba("):
        red, green, blue, alpha = (int(part) for part in value[5:-1].split(","))
        return QColor(red, green, blue, alpha)
    return QColor(value)


def _quietly(call, *args: object) -> None:
    """Call into the window unless it is already gone (the app is closing)."""
    with suppress(RuntimeError):
        call(*args)


@dataclass(eq=False)
class _Job:
    """Finding things page by page."""

    mode: int
    doc_id: int
    pages: list[int]
    operation: str
    options: dict
    done: int = 0
    texts: dict[int, str] = field(default_factory=dict)


class _ResultDelegate(QStyledItemDelegate):
    """A result row: its preview on a white card, a title and a line of detail."""

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:
        return QSize(max(option.rect.width(), 120), ROW_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        colors = current_theme().colors
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect.adjusted(2, 1, -2, -1)
        state = option.state
        if state & QStyle.StateFlag.State_Selected:
            fill = _qcolor(colors.accent)
            fill.setAlpha(46 if current_theme().dark else 34)
        elif state & QStyle.StateFlag.State_MouseOver:
            fill = _qcolor(colors.hover)
        else:
            fill = None
        if fill is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(rect), 7, 7)
        card = QRect(
            rect.left() + 6,
            rect.top() + (rect.height() - THUMB.height()) // 2,
            THUMB.width(),
            THUMB.height(),
        )
        painter.setPen(QPen(_qcolor(colors.separator_strong), 1))
        painter.setBrush(QColor("#ffffff"))
        painter.drawRoundedRect(QRectF(card).adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        pixmap = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            size = pixmap.deviceIndependentSize().toSize()
            target = QRect(0, 0, size.width(), size.height())
            target.moveCenter(card.center())
            painter.drawPixmap(target, pixmap)
        left = card.right() + 11
        width = max(rect.right() - left - 6, 10)
        title_font = QFont(option.font)
        title_font.setWeight(QFont.Weight.DemiBold)
        title_metrics, metrics = QFontMetrics(title_font), QFontMetrics(option.font)
        top = rect.top() + (rect.height() - title_metrics.height() - 2 - metrics.height()) // 2
        title = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        subtitle = str(index.data(SUBTITLE) or "")
        page = str(index.data(PAGE_LABEL) or "")
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        title_width = width
        if page:  # the page, right-aligned on the title line
            painter.setFont(option.font)
            painter.setPen(_qcolor(colors.secondary))
            page_width = metrics.horizontalAdvance(page)
            title_width = max(width - page_width - 8, 10)
            painter.drawText(
                QRect(left, top, width, title_metrics.height()),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                page,
            )
        painter.setFont(title_font)
        painter.setPen(_qcolor(colors.text))
        painter.drawText(
            QRect(left, top, title_width, title_metrics.height()),
            flags,
            title_metrics.elidedText(title, Qt.TextElideMode.ElideRight, title_width),
        )
        painter.setFont(option.font)
        painter.setPen(_qcolor(colors.secondary))
        painter.drawText(
            QRect(left, top + title_metrics.height() + 2, width, metrics.height()),
            flags,
            metrics.elidedText(subtitle, Qt.TextElideMode.ElideRight, width),
        )
        painter.restore()


class _ResultList(QListWidget):
    """Results with previews; Ctrl+C copies the current one and Return shows it."""

    copy_requested = _Signal()
    show_requested = _Signal()

    def __init__(self, multiple: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="extractList")
        self.setItemDelegate(_ResultDelegate(self))
        mode = QAbstractItemView.SelectionMode
        self.setSelectionMode(mode.ExtendedSelection if multiple else mode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setMinimumHeight(ROW_HEIGHT * 2 + 12)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Copy) and self.currentItem() is not None:
            self.copy_requested.emit()
            event.accept()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentItem():
            self.show_requested.emit()
            event.accept()
        else:
            super().keyPressEvent(event)


class _SegmentKeys(QObject):
    """Left and Right arrows move between the segments of a segmented control."""

    def __init__(self, group: QButtonGroup) -> None:
        super().__init__(group)
        self.group = group

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and event.key() in (
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
        ):
            buttons = [b for b in self.group.buttons() if b.isEnabled()]
            if watched in buttons:
                step = -1 if event.key() == Qt.Key.Key_Left else 1
                target = buttons[(buttons.index(watched) + step) % len(buttons)]
                target.setFocus()
                target.click()
                return True
        return super().eventFilter(watched, event)


class ExtractPanel(ToolPanel):
    """Find tables, images, figures or text on chosen pages, then copy or save them."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._info: DocumentInfo | None = None
        self._job: _Job | None = None
        self._token = 0
        """Bumped to drop answers that arrive for a finished job, a closed panel or another
        document."""
        self._area_token = 0
        self._waiting_area = False
        self._busy = ""
        self._seen_digests: set[str] = set()
        self._statuses: dict[int, tuple[str, bool]] = {}
        self._text_pages: list[int] = []
        self._result_path = ""
        self._result_folder = ""
        self._icons: list[tuple[QAbstractButton, str]] = []
        self._settings = open_settings()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)
        layout.addWidget(self._mode_bar())
        self.intro = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.intro)
        layout.addSpacing(4)
        layout.addWidget(QLabel("PAGES", objectName="toolSection"))
        layout.addLayout(self._pages_row())
        self.range_error = QLabel(objectName="extractError", wordWrap=True)
        self.range_error.hide()
        layout.addWidget(self.range_error)
        layout.addSpacing(6)
        self.find_buttons: list[QPushButton] = []
        self.options = [
            self._table_options(),
            self._image_options(),
            self._figure_options(),
            self._text_options(),
        ]
        for widget in self.options:
            layout.addWidget(widget)
        layout.addWidget(self._progress_box())
        self.status = QLabel(objectName="hint", wordWrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.hide()
        layout.addWidget(self.status)
        self.table_list = _ResultList()
        self.image_list = _ResultList(multiple=True)
        self.figure_list = _ResultList()
        self.text_view = QPlainTextEdit(objectName="extractText", readOnly=True)
        self.text_view.setMinimumHeight(ROW_HEIGHT * 2 + 12)
        self.text_view.setTabChangesFocus(True)
        metrics = self.text_view.fontMetrics()
        self.text_view.setTabStopDistance(metrics.horizontalAdvance("0") * 7)
        self.lists = (self.table_list, self.image_list, self.figure_list)
        self.results: list[QWidget] = [*self.lists, self.text_view]
        for mode, results in enumerate(self.results):
            layout.addWidget(results, 1)
            results.hide()
            if isinstance(results, _ResultList):
                results.itemSelectionChanged.connect(lambda mode=mode: self._selected(mode))
                results.copy_requested.connect(self.copy)
                results.show_requested.connect(lambda mode=mode: self._show_current(mode))
                results.itemDoubleClicked.connect(lambda _item, mode=mode: self._show_current(mode))
        self.actions = [
            self._table_actions(),
            self._image_actions(),
            self._figure_actions(),
            self._text_actions(),
        ]
        for widget in self.actions:
            layout.addWidget(widget)
            widget.hide()
        layout.addWidget(self._result_card())
        layout.addStretch(0)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        saved = self._number("extract/mode", TABLES)
        self.select_mode(saved if saved in range(4) else TABLES)

    # Public API

    def mode(self) -> int:
        return self._modes.checkedId()

    def select_mode(self, mode: int) -> None:
        self._modes.button(mode).setChecked(True)
        self._mode_changed()

    @property
    def running(self) -> bool:
        """True while pages are being read, or a copy or save is under way."""
        return self._job is not None or bool(self._busy)

    def find(self) -> None:
        """Find what the current mode looks for on the chosen pages."""
        info = self.host.document()
        if info is None or self.running:
            return
        pages = self._chosen_pages(info)
        if pages is None:
            return
        mode = self.mode()
        operation, options = self._operation(mode)
        self._remember()
        self._clear(mode)
        self._token += 1
        self._job = _Job(mode, info.doc_id, pages, operation, options)
        self._set_running(True)
        self._read_next()

    def cancel(self) -> None:
        """Stop after the page being read; what was found so far stays."""
        if self._job is not None:
            self._end_job(cancelled=True)

    def draw_box(self) -> None:
        """Let the user drag a box on the page: a table is read from exactly that area, or the
        area becomes a figure to save."""
        mode = self.mode()
        if mode not in (TABLES, FIGURES) or self.host.document() is None or self.running:
            return
        self._area_token += 1
        token = self._area_token
        self._waiting_area = True
        what = "around the table" if mode == TABLES else "around the area to save"

        def chosen(page: int, rect: Rect) -> None:
            if token != self._area_token or not shiboken6.isValid(self):
                return
            self._waiting_area = False
            self._area_chosen(mode, page, rect)

        self._show_status(f"Drag a box {what} on the page. Press Esc to cancel.")
        self.host.request_area(f"Drag a box {what}", chosen)

    def copy(self) -> None:
        """Copy the current result: a table as cells, an image or figure as a picture, or the
        text."""
        mode = self.mode()
        if mode == TEXT:
            if text := self.text_view.toPlainText():
                QGuiApplication.clipboard().setText(text)
                self.host.show_message("Copied the text")
            return
        result = self.current_result(mode)
        if result is None:
            return
        if mode == TABLES:
            data = QMimeData()
            data.setText(result["tsv"])
            data.setHtml(table_html(result["rows"]))
            QGuiApplication.clipboard().setMimeData(data)
            self.host.show_message("Copied the table — paste it into a spreadsheet")
        elif mode == IMAGES:
            self._copy_picture(
                "extract.image",
                page=result["page"],
                xref=result["xref"],
                rect=result["rect"],
                width=result["width"],
                png=True,
            )
        else:
            dpi = min(self.dpi_combo.currentData(), COPY_DPI)
            self._copy_picture(
                "extract.figure_png", page=result["page"], rect=result["rect"], dpi=dpi
            )

    def current_result(self, mode: int | None = None) -> dict | None:
        mode = self.mode() if mode is None else mode
        if mode == TEXT:
            return None
        item = self.lists[mode].currentItem()
        if item is None or not item.isSelected():
            selected = self.lists[mode].selectedItems()
            item = selected[0] if selected else None
        return item.data(RESULT) if item is not None else None

    def ask_ai(self) -> None:
        """Ask the AI about the current table, sent to the chat as Markdown."""
        result = self.current_result(TABLES)
        open_chat = getattr(self.host, "open_chat", None)
        if result is None or not callable(open_chat):
            return
        open_chat(
            f"Here is a table from page {result['page'] + 1} of this document:\n\n"
            f"{result['markdown']}\n\nWhat does this table show? Point out anything notable."
        )

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        previous, self._info = self._info, info
        changed = (
            info is None
            or previous is None
            or info.doc_id != previous.doc_id
            or info.pages != previous.pages
        )
        if changed and previous is not None:  # results describe pages that are gone
            self._token += 1
            self._area_token += 1
            self._job = None
            self._busy = ""
            self._set_running(False)
            for mode in range(4):
                self._clear(mode)
            self._statuses.clear()
            self._show_status("")
            self.result_card.hide()
            self.host.set_overlays({})
        self._update_enabled()

    def content_changed(self) -> None:
        notice = "The document was edited. Find again to bring the results up to date."
        for mode, results in enumerate(self.results):
            if results.toPlainText() if mode == TEXT else results.count():
                self._show_status(notice, mode=mode)

    def deactivated(self) -> None:
        self._token += 1  # pending answers are dropped; a page being read finishes harmlessly
        self._area_token += 1
        self._job = None
        self._busy = ""
        if self._waiting_area:  # stop the page view waiting for a box
            self._waiting_area = False
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")
        self.host.set_overlays({})

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self._job is not None:
            self.cancel()
            event.accept()
            return
        super().keyPressEvent(event)

    # Building blocks

    def _mode_bar(self) -> QFrame:
        bar = QFrame(objectName="segmented")
        row = QHBoxLayout(bar)
        row.setContentsMargins(2, 2, 2, 2)
        row.setSpacing(2)
        self._modes = QButtonGroup(self)
        keys = _SegmentKeys(self._modes)
        for mode, (title, tip) in enumerate(MODES):
            button = QToolButton(text=title, checkable=True, toolTip=tip)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setAccessibleName(f"{title} mode")
            button.installEventFilter(keys)
            self._modes.addButton(button, mode)
            row.addWidget(button)
        self._modes.idClicked.connect(lambda _mode: self._mode_changed())
        return bar

    def _pages_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        self.pages_combo = QComboBox()
        self.pages_combo.addItems(["Current page", "All pages", "Pages…"])
        self.pages_combo.setAccessibleName("Pages")
        self.pages_combo.currentIndexChanged.connect(self._pages_changed)
        self.range_edit = QLineEdit(placeholderText="e.g. 1-3, 7")
        self.range_edit.setClearButtonEnabled(True)
        self.range_edit.setAccessibleName("Page numbers")
        self.range_edit.returnPressed.connect(self.find)
        self.range_edit.textEdited.connect(lambda _text: self.range_error.hide())
        self.range_edit.hide()
        row.addWidget(self.pages_combo, 1)
        row.addWidget(self.range_edit, 1)
        return row

    def _find_button(self, text: str) -> QPushButton:
        button = QPushButton(text, objectName="accentButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(self.find)
        self.find_buttons.append(button)
        return button

    def _link(self, text: str, tip: str, slot: Callable[[], None] | None = None) -> QPushButton:
        button = QPushButton(text, objectName="linkButton", toolTip=tip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if slot is not None:
            button.clicked.connect(slot)
        return button

    def _button(
        self, text: str, icon: str, tip: str, slot: Callable[[], None] | None = None
    ) -> QPushButton:
        button = QPushButton(text, objectName="smallButton", toolTip=tip)
        button.setIconSize(QSize(15, 15))
        self._icons.append((button, icon))
        if slot is not None:
            button.clicked.connect(slot)
        return button

    def _table_options(self) -> QWidget:
        box, column = _column()
        column.addWidget(QLabel("LOOK FOR", objectName="toolSection"))
        self.strategy_combo = QComboBox()
        self.strategy_combo.setAccessibleName("Kind of table")
        for label, value in STRATEGIES:
            self.strategy_combo.addItem(label, value)
        self.strategy_combo.setToolTip(
            "Ruled tables have lines between cells; borderless tables line up by their text"
        )
        saved = self._settings.value("extract/strategy", "auto")
        self.strategy_combo.setCurrentIndex(max(0, self.strategy_combo.findData(saved)))
        column.addWidget(self.strategy_combo)
        column.addSpacing(6)
        column.addWidget(self._find_button("Find Tables"))
        self.table_box_button = self._link(
            "Draw a box around a table…",
            "Drag a box around a table on the page to read exactly that area",
            self.draw_box,
        )
        column.addWidget(self.table_box_button, 0, Qt.AlignmentFlag.AlignLeft)
        return box

    def _image_options(self) -> QWidget:
        box, column = _column()
        column.addWidget(QLabel("OPTIONS", objectName="toolSection"))
        self.skip_small = QCheckBox(f"Skip small images (under {MIN_IMAGE_SIZE} px)")
        self.skip_small.setToolTip("Leave out icons, bullets and other tiny pictures")
        self.skip_repeats = QCheckBox("Skip repeated images")
        self.skip_repeats.setToolTip("List a logo or background that appears on many pages once")
        self.skip_small.setChecked(self._flag("extract/skipSmall", True))
        self.skip_repeats.setChecked(self._flag("extract/skipRepeats", True))
        column.addWidget(self.skip_small)
        column.addWidget(self.skip_repeats)
        column.addSpacing(6)
        column.addWidget(self._find_button("Find Images"))
        return box

    def _figure_options(self) -> QWidget:
        box, column = _column()
        column.addWidget(self._find_button("Find Charts and Diagrams"))
        self.figure_box_button = self._link(
            "Draw a box around any area…",
            "Drag a box on the page to save exactly that area as a picture",
            self.draw_box,
        )
        column.addWidget(self.figure_box_button, 0, Qt.AlignmentFlag.AlignLeft)
        return box

    def _text_options(self) -> QWidget:
        box, column = _column()
        column.addWidget(QLabel("FORMAT", objectName="toolSection"))
        segments = QFrame(objectName="segmented")
        row = QHBoxLayout(segments)
        row.setContentsMargins(2, 2, 2, 2)
        row.setSpacing(2)
        self._text_formats = QButtonGroup(self)
        keys = _SegmentKeys(self._text_formats)
        for index, (title, tip) in enumerate(
            (
                ("Plain Text", "Paragraphs and tab-separated table rows"),
                ("Markdown", "Headings, lists, emphasis, links and tables marked up"),
            )
        ):
            button = QToolButton(text=title, checkable=True, toolTip=tip)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.installEventFilter(keys)
            self._text_formats.addButton(button, index)
            row.addWidget(button)
        markdown = self._settings.value("extract/textFormat", "text") == "markdown"
        self._text_formats.button(1 if markdown else 0).setChecked(True)
        self._text_formats.idClicked.connect(lambda _index: self._text_format_changed())
        column.addWidget(segments)
        column.addSpacing(6)
        column.addWidget(self._find_button("Get Text"))
        return box

    def _progress_box(self) -> QWidget:
        self.progress_box = QWidget()
        column = QVBoxLayout(self.progress_box)
        column.setContentsMargins(0, 4, 0, 0)
        column.setSpacing(4)
        self.progress = QProgressBar(textVisible=False)
        column.addWidget(self.progress)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.progress_label = QLabel(objectName="hint", wordWrap=True)
        self.cancel_button = QPushButton("Cancel", objectName="smallButton")
        self.cancel_button.clicked.connect(self.cancel)
        row.addWidget(self.progress_label, 1)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignTop)
        column.addLayout(row)
        self.progress_box.hide()
        return self.progress_box

    def _table_actions(self) -> QWidget:
        box, column = _column()
        row = QHBoxLayout()
        row.setSpacing(6)
        self.copy_table_button = self._button(
            "Copy",
            "copy",
            "Copy the cells; they paste into Excel, Numbers or Google Sheets (Ctrl+C)",
            self.copy,
        )
        self.save_table_button = self._button("Save", "download", "Save this table as a file")
        menu = QMenu(self.save_table_button)
        for key, label, _filter in TABLE_FORMATS:
            menu.addAction(label, lambda key=key: self.save_table(key))
        self.save_table_button.setMenu(menu)
        self.ask_button = self._button(
            "Ask AI", "sparkles", "Ask the AI about this table in the chat", self.ask_ai
        )
        self.ask_button.setVisible(callable(getattr(self.host, "open_chat", None)))
        row.addWidget(self.copy_table_button)
        row.addWidget(self.save_table_button)
        row.addWidget(self.ask_button)
        row.addStretch(1)
        column.addLayout(row)
        self.save_all_tables_button = self._link(
            "Save all tables…", "Save every table found in one file"
        )
        menu = QMenu(self.save_all_tables_button)
        menu.addAction("Excel Workbook, a Sheet per Table…", lambda: self.save_all_tables("xlsx"))
        menu.addAction("Markdown…", lambda: self.save_all_tables("md"))
        self.save_all_tables_button.setMenu(menu)
        column.addWidget(self.save_all_tables_button, 0, Qt.AlignmentFlag.AlignLeft)
        return box

    def _image_actions(self) -> QWidget:
        box, column = _column()
        row = QHBoxLayout()
        row.setSpacing(6)
        self.copy_image_button = self._button(
            "Copy", "copy", "Copy this image to the clipboard (Ctrl+C)", self.copy
        )
        self.save_images_button = self._button(
            "Save…", "download", "Save the selected images", self.save_selected_images
        )
        row.addWidget(self.copy_image_button)
        row.addWidget(self.save_images_button)
        row.addStretch(1)
        column.addLayout(row)
        self.save_all_images_button = self._link(
            "Save all images…", "Save every image found into a folder", self.save_all_images
        )
        column.addWidget(self.save_all_images_button, 0, Qt.AlignmentFlag.AlignLeft)
        return box

    def _figure_actions(self) -> QWidget:
        box, column = _column()
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel("Save as", objectName="hint"))
        self.figure_format = QComboBox()
        self.figure_format.setAccessibleName("Picture format")
        self.figure_format.addItem("PNG", "png")
        self.figure_format.addItem("SVG", "svg")
        self.figure_format.setToolTip("PNG is a picture; SVG stays sharp at any size")
        self.figure_format.setCurrentIndex(
            max(0, self.figure_format.findData(self._settings.value("extract/figureFormat")))
        )
        self.dpi_combo = QComboBox()
        self.dpi_combo.setAccessibleName("Resolution")
        for dpi in DPI_CHOICES:
            self.dpi_combo.addItem(f"{dpi} dpi", dpi)
        self.dpi_combo.setToolTip("Resolution: 150 dpi suits screens, 300 dpi suits printing")
        saved = self._number("extract/dpi", 300)
        self.dpi_combo.setCurrentIndex(max(0, self.dpi_combo.findData(saved)))
        self.figure_format.currentIndexChanged.connect(self._figure_format_changed)
        row.addWidget(self.figure_format, 1)
        row.addWidget(self.dpi_combo, 1)
        column.addLayout(row)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.copy_figure_button = self._button(
            "Copy", "copy", "Copy this figure as a picture (Ctrl+C)", self.copy
        )
        self.save_figure_button = self._button(
            "Save…", "download", "Save this figure", self.save_figure
        )
        row.addWidget(self.copy_figure_button)
        row.addWidget(self.save_figure_button)
        row.addStretch(1)
        column.addLayout(row)
        self.save_all_figures_button = self._link(
            "Save all figures…", "Save every figure found into a folder", self.save_all_figures
        )
        column.addWidget(self.save_all_figures_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._figure_format_changed()
        return box

    def _text_actions(self) -> QWidget:
        box, column = _column()
        row = QHBoxLayout()
        row.setSpacing(6)
        self.copy_text_button = self._button("Copy", "copy", "Copy all of the text", self.copy)
        self.save_text_button = self._button(
            "Save…", "download", "Save the text as a file", self.save_text
        )
        row.addWidget(self.copy_text_button)
        row.addWidget(self.save_text_button)
        row.addStretch(1)
        column.addLayout(row)
        return box

    def _result_card(self) -> QFrame:
        self.result_card = QFrame(objectName="resultCard")
        column = QVBoxLayout(self.result_card)
        column.setContentsMargins(12, 10, 12, 10)
        column.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(IconLabel("check", 18), 0, Qt.AlignmentFlag.AlignTop)
        self.result_label = QLabel(objectName="resultTitle", wordWrap=True)
        top.addWidget(self.result_label, 1)
        column.addLayout(top)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.open_button = QPushButton("Open", objectName="smallButton")
        self.folder_button = QPushButton("Show in Folder", objectName="smallButton")
        self.open_button.clicked.connect(lambda: _open_url(self._result_path))
        self.folder_button.clicked.connect(lambda: _open_url(self._result_folder))
        row.addWidget(self.open_button)
        row.addWidget(self.folder_button)
        row.addStretch(1)
        column.addLayout(row)
        self.result_card.hide()
        return self.result_card

    # Finding

    def _operation(self, mode: int) -> tuple[str, dict]:
        if mode == TABLES:
            return "extract.tables", {"strategy": self.strategy_combo.currentData()}
        if mode == IMAGES:
            return "extract.images", {
                "min_size": MIN_IMAGE_SIZE if self.skip_small.isChecked() else 0,
                "unique": self.skip_repeats.isChecked(),
            }
        if mode == FIGURES:
            return "extract.figures", {}
        return "extract.text", {"format": self._text_format()}

    def _chosen_pages(self, info: DocumentInfo) -> list[int] | None:
        choice = self.pages_combo.currentIndex()
        if choice == CURRENT:
            return [min(max(self.host.current_page(), 0), info.page_count - 1)]
        if choice == ALL:
            return list(range(info.page_count))
        text = self.range_edit.text()
        try:
            if not text.strip():
                raise ValueError("Enter page numbers, like 1-3, 7")
            pages = parse_pages(text, info.page_count)
        except ValueError as exc:
            self.range_error.setText(str(exc))
            self.range_error.show()
            self.range_edit.setFocus()
            return None
        self.range_error.hide()
        return pages

    def _for_job(self, job: _Job, method: Callable[[Future], None]) -> Callable[[Future], None]:
        def deliver(future: Future) -> None:
            if shiboken6.isValid(self) and self._job is job:
                method(future)

        return deliver

    def _read_next(self) -> None:
        job = self._job
        total = len(job.pages)
        if job.done >= total:
            self._end_job()
            return
        page = job.pages[job.done]
        if total > 1:
            self.progress.setRange(0, total)
            self.progress.setValue(job.done)
            self.progress_label.setText(f"Reading page {page + 1} ({job.done + 1} of {total})…")
        else:
            self.progress.setRange(0, 0)
            self.progress_label.setText(f"Reading page {page + 1}…")
        future = self.host.engine.run(job.doc_id, job.operation, pages=[page], **job.options)
        on_done(future, self._for_job(job, lambda done: self._page_read(job, page, done)))

    def _page_read(self, job: _Job, page: int, future: Future) -> None:
        try:
            found = future.result()
        except EngineError as exc:
            self._end_job(error=f"Couldn't read page {page + 1}: {exc}")
            return
        if job.mode == TEXT:
            job.texts[page] = found
        else:
            for result in found:
                self._add_result(job.mode, result)
        job.done += 1
        self._read_next()

    def _add_result(self, mode: int, result: dict) -> QListWidgetItem | None:
        page = result["page"] + 1
        if mode == TABLES:
            rows, columns = len(result["rows"]), max(len(row) for row in result["rows"])
            title = f"Table {self.table_list.count() + 1}"
            rows_text = _plural(rows, ("row", "rows"))
            columns_text = _plural(columns, ("column", "columns"))
            subtitle = f"{rows_text} {TIMES} {columns_text}"
            tip = f"A table of {rows_text} and {columns_text} on page {page}"
        elif mode == IMAGES:
            if self.skip_repeats.isChecked() and result["digest"] in self._seen_digests:
                return None
            self._seen_digests.add(result["digest"])
            name = FORMAT_NAMES.get(result["format"], result["format"].upper())
            title = f"{name} image"
            stored = result.get("stored") or 0
            subtitle = f"{result['width']:,} {TIMES} {result['height']:,}" + (
                f" · {human_size(stored)}" if stored else ""
            )
            tip = (
                f"{name} image of {result['width']:,} {TIMES} {result['height']:,} pixels "
                f"on page {page}"
            )
        else:
            title = f"Figure {self.figure_list.count() + 1}"
            subtitle = "Your box" if result.get("number") == 0 else "Chart or diagram"
            tip = f"{subtitle} on page {page}"
        item = QListWidgetItem(title)
        item.setData(RESULT, result)
        item.setData(SUBTITLE, subtitle)
        item.setData(PAGE_LABEL, f"Page {page}")
        item.setToolTip(tip)
        if thumbnail := self._thumbnail(result.get("preview") or b""):
            item.setData(Qt.ItemDataRole.DecorationRole, thumbnail)
        self.lists[mode].addItem(item)
        self._update_visibility()
        return item

    def _end_job(self, *, cancelled: bool = False, error: str = "") -> None:
        job, self._job = self._job, None
        self._token += 1
        self._set_running(False)
        if job is None:
            return
        if job.mode == TEXT:
            self._text_pages = [page for page in job.pages if page in job.texts]
            texts = (job.texts[page].strip() for page in self._text_pages)
            self.text_view.setPlainText("\n\n".join(text for text in texts if text))
        if error:
            self._show_status(error, error=True, mode=job.mode)
        else:
            self._show_status(self._summary(job, cancelled), mode=job.mode)
        self._update_visibility()

    def _summary(self, job: _Job, cancelled: bool) -> str:
        read = job.done
        searched = (
            f"on page {job.pages[0] + 1}"
            if len(job.pages) == 1
            else f"in {_plural(read, NOUNS[TEXT])}"
        )
        if job.mode == TEXT:
            text = self.text_view.toPlainText()
            if not text.strip():
                return "No text was found. Scanned pages need Scan & OCR first."
            words = len(text.split())
            summary = f"{_plural(words, ('word', 'words'))} from {_plural(read, NOUNS[TEXT])}"
        else:
            results = self.lists[job.mode]
            pages = sorted(
                {results.item(row).data(RESULT)["page"] for row in range(results.count())}
            )
            if pages:
                where = f"on page {pages[0] + 1}" if len(pages) == 1 else f"on {len(pages)} pages"
                summary = f"{_plural(results.count(), NOUNS[job.mode])} {where}"
            elif job.mode == TABLES:
                summary = (
                    f"No tables were found {searched}. Try another kind of table, or draw a box "
                    "around one."
                )
            elif job.mode == IMAGES:
                summary = f"No images were found {searched}."
            else:
                summary = (
                    f"No charts or diagrams were found {searched}. You can draw a box around any "
                    "area."
                )
        return f"Stopped. {summary}" if cancelled else summary

    # Drawn boxes

    def _area_chosen(self, mode: int, page: int, rect: Rect) -> None:
        info = self.host.document()
        if info is None:
            return
        if mode == FIGURES:
            result = {"page": page, "number": 0, "rect": tuple(rect), "preview": b""}
            item = self._add_result(mode, result)
            self._show_status("Added your box to the figures.", mode=FIGURES)
            self._select(mode, item)
            width, height = max(rect[2] - rect[0], 1), max(rect[3] - rect[1], 1)
            dpi = round(min(max(72 * min(240 / width, 240 / height, 2.0), 36), 600))
            future = self.host.engine.run(
                info.doc_id, "extract.figure_png", page=page, rect=tuple(rect), dpi=dpi
            )
            on_done(future, lambda done: self._box_preview(done, item, info.doc_id))
            return
        if self.running:  # the box came while pages were being read
            self._show_status("Wait until the search ends, then draw the box again.", mode=TABLES)
            return
        self._start_busy("Reading the table in your box…")
        token = self._token
        future = self.host.engine.run(info.doc_id, "extract.tables", pages=[page], area=tuple(rect))
        on_done(future, lambda done: self._box_table(done, token))

    def _box_table(self, future: Future, token: int) -> None:
        if not shiboken6.isValid(self) or token != self._token:
            return
        self._end_busy()
        try:
            found = future.result()
        except EngineError as exc:
            self._show_status(f"Couldn't read the table: {exc}", error=True, mode=TABLES)
            return
        if not found:
            self._show_status("There's no text in that box to make a table from.", mode=TABLES)
            return
        item = self._add_result(TABLES, found[0])
        self._show_status("Read the table in your box.", mode=TABLES)
        self._select(TABLES, item)

    def _box_preview(self, future: Future, item: QListWidgetItem, doc_id: int) -> None:
        if not shiboken6.isValid(self) or not shiboken6.isValid(item):
            return  # the panel closed, or the results were cleared
        if self._info is None or self._info.doc_id != doc_id or future.exception() is not None:
            return
        if thumbnail := self._thumbnail(future.result()):
            item.setData(Qt.ItemDataRole.DecorationRole, thumbnail)

    # Copying and saving

    def _copy_picture(self, operation: str, **options: object) -> None:
        info = self.host.document()
        if info is None or self.running:
            return
        self._start_busy("Copying…")
        token = self._token
        future = self.host.engine.run(info.doc_id, operation, **options)

        def copied(done: Future) -> None:
            if not shiboken6.isValid(self) or token != self._token:
                return
            self._end_busy()
            try:
                result = done.result()
            except EngineError as exc:
                self.host.show_error("Couldn't copy", str(exc))
                return
            data = result[0] if isinstance(result, tuple) else result
            image = QImage.fromData(data)
            if image.isNull():
                self.host.show_error("Couldn't copy", "The picture couldn't be read.")
                return
            QGuiApplication.clipboard().setImage(image)
            self.host.show_message("Copied the picture")

        on_done(future, copied)

    def save_table(self, kind: str) -> None:
        """Save the current table as ``kind`` ("xlsx", "csv" or "md")."""
        result = self.current_result(TABLES)
        if result is None:
            return
        name = f"{self._stem()} page {result['page'] + 1} table"
        path = self._ask_file(f"Save Table as {_format_name(kind)}", name, kind)
        if path:
            table = {"rows": result["rows"], "merges": result["merges"], "title": name}
            self._save("extract.save_tables", None, path=path, tables=[table], format=kind)

    def save_all_tables(self, kind: str) -> None:
        """Save every table found in one file: an Excel sheet each, or Markdown sections."""
        tables = []
        for row in range(self.table_list.count()):
            result = self.table_list.item(row).data(RESULT)
            title = f"Page {result['page'] + 1} {self.table_list.item(row).text().lower()}"
            tables.append({"rows": result["rows"], "merges": result["merges"], "title": title})
        if not tables:
            return
        title = f"Save All Tables as {_format_name(kind)}"
        path = self._ask_file(title, f"{self._stem()} tables", kind)
        if path:
            self._save("extract.save_tables", None, path=path, tables=tables, format=kind)

    def save_selected_images(self) -> None:
        """Save the selected image as a file, or several into a folder."""
        items = self.image_list.selectedItems() or [self.image_list.currentItem()]
        results = [item.data(RESULT) for item in items if item is not None]
        info = self.host.document()
        if len(results) != 1 or info is None:
            self._save_images(results)
            return
        result = results[0]
        ext = FORMAT_EXTENSIONS.get(result["format"], "png")
        name = f"{self._stem()}-p{result['page'] + 1}-{result['number']}"
        file_filter = f"{FORMAT_NAMES.get(result['format'], 'PNG')} images (*.{ext})"
        path = self._ask_file("Save Image", name, ext, file_filter)
        if path:
            options = {key: result[key] for key in ("page", "xref", "rect", "width")}
            self._save("extract.save_image", info.doc_id, path=path, **options)

    def save_all_images(self) -> None:
        results = [self.image_list.item(row).data(RESULT) for row in range(self.image_list.count())]
        self._save_images(results)

    def _save_images(self, results: list[dict]) -> None:
        info = self.host.document()
        if not results or info is None:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a Folder for the Images", str(Path(info.path).parent)
        )
        if not folder:
            return
        images = [
            {key: value for key, value in item.items() if key != "preview"} for item in results
        ]
        self._save(
            "extract.save_images", info.doc_id, folder=folder, images=images, stem=self._stem()
        )

    def save_figure(self) -> None:
        result = self.current_result(FIGURES)
        if result is None:
            return
        kind = self.figure_format.currentData()
        name = f"{self._stem()} page {result['page'] + 1} figure"
        path = self._ask_file("Save Figure", name, kind, f"{kind.upper()} files (*.{kind})")
        info = self.host.document()
        if path and info is not None:
            self._remember()
            self._save(
                "extract.save_figure", info.doc_id, path=path, page=result["page"],
                rect=result["rect"], dpi=self.dpi_combo.currentData(),
            )  # fmt: skip

    def save_all_figures(self) -> None:
        info = self.host.document()
        count = self.figure_list.count()
        if not count or info is None or self.running:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "Choose a Folder for the Figures", str(Path(info.path).parent)
        )
        if not folder:
            return
        self._remember()
        kind = self.figure_format.currentData()
        dpi = self.dpi_combo.currentData()
        results = [self.figure_list.item(row).data(RESULT) for row in range(count)]
        targets = _numbered(Path(folder), self._stem(), results, kind)
        self._start_busy(f"Saving {_plural(count, NOUNS[FIGURES])}…")
        token = self._token
        written: list[str] = []

        def save_next() -> None:
            if not shiboken6.isValid(self) or token != self._token:
                return
            if len(written) == len(results):
                self._end_busy()
                self._show_result(written, folder)
                return
            result, target = results[len(written)], targets[len(written)]
            future = self.host.engine.run(
                info.doc_id, "extract.save_figure", path=target, page=result["page"],
                rect=result["rect"], dpi=dpi,
            )  # fmt: skip
            on_done(future, saved)

        def saved(done: Future) -> None:
            if not shiboken6.isValid(self) or token != self._token:
                return
            try:
                written.append(done.result())
            except EngineError as exc:
                self._end_busy()
                self.host.show_error("Couldn't save the figures", str(exc))
                return
            save_next()

        save_next()

    def save_text(self) -> None:
        text = self.text_view.toPlainText()
        if not text:
            return
        kind = "md" if self._text_format() == "markdown" else "txt"
        file_filter = "Markdown files (*.md)" if kind == "md" else "Text files (*.txt)"
        path = self._ask_file("Save Text", self._stem(), kind, file_filter)
        if path:
            self._save("extract.save_text", None, path=path, text=text)

    def _ask_file(self, title: str, name: str, ext: str, file_filter: str = "") -> str:
        info = self.host.document()
        folder = Path(info.path).parent if info is not None else Path.home()
        if not file_filter:
            file_filter = next(f for key, _label, f in TABLE_FORMATS if key == ext)
        path, _ = QFileDialog.getSaveFileName(
            self, title, str(folder / f"{name}.{ext}"), file_filter
        )
        if path and not Path(path).suffix:
            path = f"{path}.{ext}"
        return path

    def _save(self, operation: str, doc_id: int | None, **options: object) -> None:
        """Run a save in the engine: ``doc_id`` is the document it reads from, None for saves
        that only write what the panel holds. The engine returns the file or files written."""
        if self.running:
            return
        self._start_busy("Saving…")
        token = self._token
        host = self.host
        future = host.engine.run(doc_id, operation, **options)

        def saved(done: Future) -> None:
            if not shiboken6.isValid(self) or token != self._token:
                error = done.exception()  # the panel was closed: report through the window
                if isinstance(error, EngineError):
                    _quietly(host.show_error, "Couldn't save", str(error))
                return
            self._end_busy()
            try:
                result = done.result()
            except EngineError as exc:
                self.host.show_error("Couldn't save", str(exc))
                return
            if isinstance(result, list):
                self._show_result(result, str(options.get("folder", "")))
            else:
                self._show_result([str(result)], str(Path(result).parent))

        on_done(future, saved)

    def _show_result(self, paths: list[str], folder: str) -> None:
        count = len(paths)
        if count == 1:
            self._result_path = paths[0]
            self.result_label.setText(f"Saved {Path(paths[0]).name}")
        else:
            self._result_path = ""
            self.result_label.setText(f"Saved {count:,} files")
        self._result_folder = folder
        self.open_button.setVisible(count == 1)
        self.result_card.show()
        self.host.show_message(self.result_label.text())

    # State

    def _clear(self, mode: int) -> None:
        if mode == TEXT:
            self.text_view.clear()
            self._text_pages = []
        else:
            self.lists[mode].clear()
            if mode == IMAGES:
                self._seen_digests.clear()
        if mode == self.mode():
            self.host.set_overlays({})
        self.result_card.hide()
        self._update_visibility()

    def _select(self, mode: int, item: QListWidgetItem | None) -> None:
        if item is not None:
            results = self.lists[mode]
            results.setCurrentItem(item)
            results.scrollToItem(item)
            results.setFocus()

    def _selected(self, mode: int) -> None:
        if mode != self.mode():
            return
        results = self.lists[mode]
        marks: dict[int, list[Rect]] = {}
        for item in results.selectedItems():
            result = item.data(RESULT)
            marks.setdefault(result["page"], []).append(tuple(result["rect"]))
        self.host.set_overlays(marks)
        current = results.currentItem()
        if current is not None and current.isSelected():
            page = current.data(RESULT)["page"]
            if page != self.host.current_page():
                self.host.go_to_page(page)
        self._update_enabled()

    def _show_current(self, mode: int) -> None:
        item = self.lists[mode].currentItem()
        if item is not None:
            self.host.go_to_page(item.data(RESULT)["page"])

    def _mode_changed(self) -> None:
        mode = self.mode()
        self.intro.setText(INTROS[mode])
        for index, widget in enumerate(self.options):
            widget.setVisible(index == mode)
        text, error = self._statuses.get(mode, ("", False))
        self._show_status(text, error=error)
        self.result_card.hide()
        self._update_visibility()
        if mode == TEXT:
            self.host.set_overlays({})
        else:
            self._selected(mode)
        self._settings.setValue("extract/mode", mode)

    def _pages_changed(self, choice: int) -> None:
        self.range_edit.setVisible(choice == CHOSEN)
        self.range_error.hide()
        if choice == CHOSEN:
            self.range_edit.setFocus()

    def _text_format(self) -> str:
        return "markdown" if self._text_formats.checkedId() == 1 else "text"

    def _text_format_changed(self) -> None:
        self._settings.setValue("extract/textFormat", self._text_format())
        if self.text_view.toPlainText() and not self.running and self._text_pages:
            info = self.host.document()  # read the same pages again in the other format
            if info is not None:
                self._token += 1
                operation, options = self._operation(TEXT)
                self._job = _Job(TEXT, info.doc_id, list(self._text_pages), operation, options)
                self.text_view.clear()
                self._set_running(True)
                self._read_next()

    def _figure_format_changed(self, *_args: object) -> None:
        self.dpi_combo.setVisible(self.figure_format.currentData() == "png")

    def _set_running(self, running: bool) -> None:
        self.progress_box.setVisible(running)
        self.cancel_button.setVisible(running and self._job is not None)
        if running:
            self.status.hide()
            self.result_card.hide()
        self._update_enabled()

    def _start_busy(self, text: str) -> None:
        self._busy = text
        self.progress.setRange(0, 0)
        self.progress_label.setText(text)
        self._set_running(True)

    def _end_busy(self) -> None:
        self._busy = ""
        self._set_running(False)

    def _update_visibility(self) -> None:
        mode = self.mode()
        for index, results in enumerate(self.results):
            has = (
                bool(self.text_view.toPlainText())
                if index == TEXT
                else self.lists[index].count() > 0
            )
            results.setVisible(index == mode and has)
            self.actions[index].setVisible(index == mode and has)
        self._update_enabled()

    def _update_enabled(self) -> None:
        ready = self._info is not None and not self.running
        for button in self.find_buttons:
            button.setEnabled(ready)
        for button in (self.table_box_button, self.figure_box_button):
            button.setEnabled(ready)
        for button in self._modes.buttons():
            button.setEnabled(self._job is None or self._modes.id(button) == self._job.mode)
        for widget in (self.pages_combo, self.range_edit, self.strategy_combo, self.skip_small,
                       self.skip_repeats, *self._text_formats.buttons()):  # fmt: skip
            widget.setEnabled(self._job is None)
        chosen = {mode: self.current_result(mode) is not None for mode in (TABLES, IMAGES, FIGURES)}
        for button in (self.copy_table_button, self.save_table_button, self.ask_button):
            button.setEnabled(chosen[TABLES] and not self.running)
        self.copy_image_button.setEnabled(chosen[IMAGES] and not self.running)
        self.save_images_button.setEnabled(chosen[IMAGES] and not self.running)
        self.copy_figure_button.setEnabled(chosen[FIGURES] and not self.running)
        self.save_figure_button.setEnabled(chosen[FIGURES] and not self.running)
        for button in (self.save_all_tables_button, self.save_all_images_button,
                       self.save_all_figures_button, self.copy_text_button,
                       self.save_text_button):  # fmt: skip
            button.setEnabled(not self.running)

    def _show_status(self, text: str, *, error: bool = False, mode: int | None = None) -> None:
        """Show a line about the results of ``mode`` (the current one by default); each mode
        keeps its own, shown again when the mode is chosen."""
        mode = self.mode() if mode is None else mode
        self._statuses[mode] = (text, error)
        if mode != self.mode():
            return
        self.status.setObjectName("extractError" if error else "hint")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        self.status.setText(text)
        self.status.setVisible(bool(text))

    def _thumbnail(self, data: bytes) -> QPixmap | None:
        image = QImage.fromData(data) if data else QImage()
        if image.isNull():
            return None
        ratio = max(self.devicePixelRatioF(), 1.0)
        box = THUMB.shrunkBy(QMargins(3, 3, 3, 3)) * ratio
        scaled = image.scaled(
            box, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        pixmap = QPixmap.fromImage(scaled)
        pixmap.setDevicePixelRatio(ratio)
        return pixmap

    def _stem(self) -> str:
        info = self.host.document() or self._info
        return Path(info.path).stem if info is not None and info.path else "Document"

    def _remember(self) -> None:
        settings = self._settings
        settings.setValue("extract/strategy", self.strategy_combo.currentData())
        settings.setValue("extract/skipSmall", self.skip_small.isChecked())
        settings.setValue("extract/skipRepeats", self.skip_repeats.isChecked())
        settings.setValue("extract/figureFormat", self.figure_format.currentData())
        settings.setValue("extract/dpi", self.dpi_combo.currentData())

    def _flag(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        return value if isinstance(value, bool) else str(value).lower() == "true"

    def _number(self, key: str, default: int) -> int:
        try:
            return int(str(self._settings.value(key, default)))
        except ValueError:
            return default

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        error = ERROR_COLORS[1] if theme.dark else ERROR_COLORS[0]
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), error=error))
        for button, icon in self._icons:
            button.setIcon(theme.icon(icon))
        for results in self.lists:
            results.viewport().update()


def _column() -> tuple[QWidget, QVBoxLayout]:
    box = QWidget()
    column = QVBoxLayout(box)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(6)
    return box, column


def _format_name(kind: str) -> str:
    return {"xlsx": "Excel", "csv": "CSV", "md": "Markdown"}.get(kind, kind.upper())


def _numbered(folder: Path, stem: str, results: list[dict], ext: str) -> list[str]:
    """File names like "report-p03-figure-1.png" that don't replace existing files."""
    digits = len(str(max(result["page"] for result in results) + 1))
    names: list[str] = []
    for index, result in enumerate(results, 1):
        base = f"{stem}-p{result['page'] + 1:0{digits}}-figure-{index}"
        target, number = folder / f"{base}.{ext}", 1
        while target.exists() or str(target) in names:
            number += 1
            target = folder / f"{base}-{number}.{ext}"
        names.append(str(target))
    return names


def _open_url(path: str) -> None:
    if path:
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))


TOOL = ToolSpec(
    id="extract",
    title="Extract tables, images and text",
    icon="extract",
    category="Create & convert",
    description="Copy or save the tables, pictures, charts and text in a PDF.",
    panel=ExtractPanel,
    order=25,
)
