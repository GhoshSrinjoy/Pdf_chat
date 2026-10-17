"""Export a PDF: convert the document (or some of its pages) to Office, image and text formats."""

import re
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec
from pdfchat.ui.widgets import IconLabel


@dataclass(frozen=True)
class ExportFormat:
    key: str
    label: str
    icon: str
    extension: str
    """The file extension, or "" for formats that write a folder of files."""
    file_filter: str
    hint: str

    @property
    def operation(self) -> str:
        return f"export.{self.key}"

    @property
    def name(self) -> str:
        """The label without its file extension, e.g. "Microsoft Word"."""
        return self.label.split(" (")[0]


FORMATS = (
    ExportFormat("docx", "Microsoft Word (.docx)", "document", "docx", "Word documents (*.docx)",
                 "Editable text with headings, lists, tables and pictures."),
    ExportFormat("pptx", "PowerPoint (.pptx)", "thumbnails", "pptx",
                 "PowerPoint presentations (*.pptx)",
                 "One slide per page, with the page's text in the speaker notes."),
    ExportFormat("xlsx", "Excel spreadsheet (.xlsx)", "table", "xlsx", "Excel workbooks (*.xlsx)",
                 "Every table found on the pages, each on its own sheet."),
    ExportFormat("images", "Image (PNG, JPEG)", "image", "", "",
                 "Each page as a picture, saved into the folder you choose."),
    ExportFormat("text", "Plain text (.txt)", "text", "txt", "Text files (*.txt)",
                 "The text in reading order; pages are separated by form feeds."),
    ExportFormat("markdown", "Markdown (.md)", "note", "md", "Markdown files (*.md)",
                 "Headings, lists, emphasis, links and tables as Markdown."),
    ExportFormat("html", "Web page (.html)", "link", "html", "Web pages (*.html *.htm)",
                 "A web page that keeps each page's layout and pictures."),
    ExportFormat("rtf", "Rich Text Format (.rtf)", "annotate", "rtf", "Rich Text files (*.rtf)",
                 "Formatted text that opens in any word processor."),
)  # fmt: skip
FORMATS_BY_KEY = {fmt.key: fmt for fmt in FORMATS}
DPI_CHOICES = (72, 96, 150, 200, 300, 600)
IMAGE_TYPES = (("PNG", "png"), ("JPEG", "jpeg"))

STYLE_SHEET = Template("""
QScrollArea#exportScroll, QWidget#exportContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QLabel#rangeError { color: $error; }
QRadioButton#formatOption { padding: 5px 6px; border-radius: 7px; spacing: 8px; }
QRadioButton#formatOption:hover { background: $hover; }
QRadioButton#formatOption:checked { background: $pressed; }
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
QFrame#resultCard { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QLabel#resultTitle { color: $text; font-weight: 600; }
""")


def parse_pages(text: str, count: int) -> list[int]:
    """Zero-based indexes for page numbers like "1-3, 7, 10-" (counted from 1), in that order."""
    pages: list[int] = []
    seen: set[int] = set()
    normalized = re.sub(r"\s*[-\u2013\u2014]\s*", "-", text.strip())
    for part in filter(None, re.split(r"[,;\s]+", normalized)):
        match = re.fullmatch(r"(\d*)-(\d*)|(\d+)", part)
        if match is None or part == "-":
            raise ValueError(f"“{part}” isn't a page number or a range like 2-5")
        if match.group(3):
            first = last = int(match.group(3))
        else:
            first, last = int(match.group(1) or 1), int(match.group(2) or count)
        for number in (first, last):
            if not 1 <= number <= count:
                pages_word = "page" if count == 1 else "pages"
                raise ValueError(f"There's no page {number}: the document has {count} {pages_word}")
        step = 1 if last >= first else -1
        for number in range(first, last + step, step):
            if number not in seen:
                seen.add(number)
                pages.append(number - 1)
    if not pages:
        raise ValueError("Enter the pages to export, like 1-3, 7")
    return pages


class ExportPanel(ToolPanel):
    """Choose a format and pages, then save; the conversion runs in the engine process."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._info: DocumentInfo | None = None
        self._token = 0
        self.running = False
        self._result_path = ""
        self._result_folder = ""
        self._icons: list[tuple[QWidget, str]] = []
        settings = open_settings()

        content = QWidget(objectName="exportContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(4)

        layout.addWidget(QLabel("CONVERT TO", objectName="toolSection"))
        self._formats = QButtonGroup(self)
        self.format_buttons: dict[str, QRadioButton] = {}
        for fmt in FORMATS:
            button = QRadioButton(fmt.label, objectName="formatOption")
            button.setIconSize(QSize(18, 18))
            button.setToolTip(fmt.hint)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._formats.addButton(button)
            self.format_buttons[fmt.key] = button
            self._icons.append((button, fmt.icon))
            layout.addWidget(button)
            if fmt.key == "images":
                layout.addWidget(self._image_options(settings))
        self.hint = QLabel(objectName="hint", wordWrap=True)
        layout.addSpacing(2)
        layout.addWidget(self.hint)

        layout.addSpacing(10)
        layout.addWidget(QLabel("PAGES", objectName="toolSection"))
        self._scope = QButtonGroup(self)
        self.all_pages = QRadioButton("All pages", checked=True)
        self.current_page = QRadioButton("Current page")
        self.some_pages = QRadioButton("Pages")
        self.range_edit = QLineEdit(placeholderText="e.g. 1-3, 7")
        self.range_edit.setClearButtonEnabled(True)
        self.range_edit.textEdited.connect(lambda _text: self.some_pages.setChecked(True))
        self.range_edit.returnPressed.connect(self.export)
        for button in (self.all_pages, self.current_page, self.some_pages):
            self._scope.addButton(button)
        self._scope.buttonToggled.connect(self._scope_changed)
        layout.addWidget(self.all_pages)
        layout.addWidget(self.current_page)
        some = QHBoxLayout()
        some.setSpacing(8)
        some.addWidget(self.some_pages)
        some.addWidget(self.range_edit, 1)
        layout.addLayout(some)
        self.range_error = QLabel(objectName="rangeError", wordWrap=True)
        self.range_error.hide()
        layout.addWidget(self.range_error)

        layout.addSpacing(12)
        self.export_button = QPushButton("Export…", objectName="accentButton")
        self.export_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.export_button.clicked.connect(self.export)
        layout.addWidget(self.export_button)
        self.busy = QProgressBar(textVisible=False)
        self.busy.setRange(0, 0)
        self.busy_label = QLabel(objectName="hint")
        self.busy.hide()
        self.busy_label.hide()
        layout.addSpacing(4)
        layout.addWidget(self.busy)
        layout.addWidget(self.busy_label)
        layout.addSpacing(6)
        layout.addWidget(self._result_card())
        layout.addStretch(1)

        scroll = QScrollArea(objectName="exportScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        saved = str(settings.value("export/format", "docx"))
        self.format_buttons.get(saved, self.format_buttons["docx"]).setChecked(True)
        self._formats.buttonToggled.connect(self._format_changed)
        self._format_changed()
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()

    # Public API

    def selected_format(self) -> ExportFormat:
        for key, button in self.format_buttons.items():
            if button.isChecked():
                return FORMATS_BY_KEY[key]
        return FORMATS[0]

    def select_format(self, key: str) -> None:
        self.format_buttons[key].setChecked(True)

    def selected_pages(self) -> list[int] | None:
        """The chosen pages as zero-based indexes, or None for all; ValueError if invalid."""
        if self.current_page.isChecked():
            return [self.host.current_page()]
        if self.some_pages.isChecked():
            return parse_pages(self.range_edit.text(), self._info.page_count if self._info else 0)
        return None

    def export(self) -> None:
        info = self.host.document()
        if info is None or self.running:
            return
        self._info = info
        try:
            pages = self.selected_pages()
        except ValueError as exc:
            self.range_error.setText(str(exc))
            self.range_error.show()
            self.range_edit.setFocus()
            return
        self.range_error.hide()
        fmt = self.selected_format()
        target = self._ask_target(fmt, info)
        if not target:
            return
        options: dict[str, object] = {}
        if fmt.key == "images":
            image_type = self.image_type.currentData()
            options = {
                "format": image_type,
                "dpi": self.dpi.currentData(),
                "stem": Path(info.path).stem,
            }
        self._remember()
        self._token += 1
        token = self._token
        self._set_busy(f"Exporting to {fmt.name}…")
        self.result_card.hide()
        future = self.host.engine.run(
            info.doc_id, fmt.operation, path=target, pages=pages, **options
        )
        host = self.host
        on_done(future, lambda done: self._finished(done, token, fmt, host))

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        self._info = info
        self.export_button.setEnabled(info is not None and not self.running)
        if info is not None and self.some_pages.isChecked():
            self._validate_range()

    def deactivated(self) -> None:
        self._token += 1  # a running export still finishes; only this panel stops listening

    # Building blocks

    def _image_options(self, settings) -> QWidget:
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(30, 2, 0, 4)
        row.setSpacing(6)
        self.image_type = QComboBox()
        for label, value in IMAGE_TYPES:
            self.image_type.addItem(label, value)
        self.dpi = QComboBox()
        for dpi in DPI_CHOICES:
            self.dpi.addItem(f"{dpi} dpi", dpi)
        self.image_type.setCurrentIndex(
            max(0, self.image_type.findData(settings.value("export/imageFormat", "png")))
        )
        self.dpi.setCurrentIndex(max(0, self.dpi.findData(_number(settings.value("export/dpi")))))
        self.image_type.setToolTip("PNG keeps text crisp; JPEG makes smaller files of photos")
        self.dpi.setToolTip("Resolution: 150 dpi suits screens, 300 dpi suits printing")
        row.addWidget(self.image_type, 1)
        row.addWidget(self.dpi, 1)
        self.image_options = box
        return box

    def _result_card(self) -> QFrame:
        self.result_card = QFrame(objectName="resultCard")
        layout = QVBoxLayout(self.result_card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(IconLabel("check", 18))
        self.result_label = QLabel(objectName="resultTitle", wordWrap=True)
        top.addWidget(self.result_label, 1)
        layout.addLayout(top)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.open_button = QPushButton("Open")
        self.folder_button = QPushButton("Show in Folder")
        self.open_button.clicked.connect(lambda: _open_url(self._result_path))
        self.folder_button.clicked.connect(lambda: _open_url(self._result_folder))
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.folder_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.result_card.hide()
        return self.result_card

    # Behavior

    def _ask_target(self, fmt: ExportFormat, info: DocumentInfo) -> str:
        source = Path(info.path)
        if fmt.key == "images":
            return QFileDialog.getExistingDirectory(
                self, "Choose a Folder for the Images", str(source.parent)
            )
        default = str(source.with_suffix(f".{fmt.extension}"))
        path, _ = QFileDialog.getSaveFileName(
            self, f"Export as {fmt.name}", default, fmt.file_filter
        )
        if path and not Path(path).suffix:
            path = f"{path}.{fmt.extension}"
        return path

    def _finished(self, future: Future, token: int, fmt: ExportFormat, host: ToolHost) -> None:
        if not shiboken6.isValid(self) or token != self._token:
            error = future.exception()  # the panel was closed: report through the window
            if isinstance(error, EngineError):
                _quietly(host.show_error, "Couldn't export", str(error))
            elif error is None:
                _quietly(host.show_message, f"Export to {fmt.name} finished")
            return
        self._set_busy("")
        try:
            result = future.result()
        except EngineError as exc:
            self.host.show_error("Couldn't export", str(exc))
            return
        if isinstance(result, list):
            count = len(result)
            self._result_path = ""
            self._result_folder = str(Path(result[0]).parent) if result else ""
            self.result_label.setText(f"Saved {count} image{'s' if count != 1 else ''}")
            self.open_button.hide()
        else:
            self._result_path = str(result)
            self._result_folder = str(Path(result).parent)
            self.result_label.setText(f"Saved {Path(result).name}")
            self.open_button.show()
        self.result_card.show()
        self.host.show_message(f"Exported to {fmt.name}")

    def _set_busy(self, text: str) -> None:
        busy = self.running = bool(text)
        self.busy.setVisible(busy)
        self.busy_label.setVisible(busy)
        self.busy_label.setText(text)
        self.export_button.setEnabled(not busy and self.host.document() is not None)
        self.export_button.setText("Exporting…" if busy else "Export…")
        for button in (
            *self.format_buttons.values(),
            self.all_pages,
            self.current_page,
            self.some_pages,
        ):
            button.setEnabled(not busy)
        for widget in (self.range_edit, self.image_type, self.dpi):
            widget.setEnabled(not busy)

    def _format_changed(self, *_args: object) -> None:
        fmt = self.selected_format()
        self.image_options.setVisible(fmt.key == "images")
        self.hint.setText(fmt.hint)

    def _scope_changed(self, *_args: object) -> None:
        if self.some_pages.isChecked():
            self.range_edit.setFocus()
        else:
            self.range_error.hide()

    def _validate_range(self) -> None:
        try:
            self.selected_pages()
        except ValueError as exc:
            self.range_error.setText(str(exc))
            self.range_error.show()
        else:
            self.range_error.hide()

    def _remember(self) -> None:
        settings = open_settings()
        settings.setValue("export/format", self.selected_format().key)
        settings.setValue("export/imageFormat", self.image_type.currentData())
        settings.setValue("export/dpi", self.dpi.currentData())

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        error = "#ff453a" if theme.dark else "#d70015"
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), error=error))
        for widget, icon in self._icons:
            widget.setIcon(theme.icon(icon))


def _open_url(path: str) -> None:
    if path:
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def _quietly(call, *args: object) -> None:
    """Call into the window unless it is already gone (the app is closing)."""
    with suppress(RuntimeError):
        call(*args)


def _number(value: object, default: int = 150) -> int:
    try:
        return int(str(value))
    except ValueError:
        return default


TOOL = ToolSpec(
    id="export",
    title="Export a PDF",
    icon="export",
    category="Create & convert",
    description="Convert to Word, PowerPoint, Excel, images, text, Markdown, HTML or RTF.",
    panel=ExportPanel,
    order=20,
)
