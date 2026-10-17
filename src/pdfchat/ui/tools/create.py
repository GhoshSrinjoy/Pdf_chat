"""Create a PDF: from images, from a text or Markdown file, or with blank pages."""

from concurrent.futures import Future
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QSize, QStandardPaths, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QImageReader,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

IMAGE_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".jp2",
    ".jpx",
    ".svg",
)
"""Images the engine (MuPDF) can turn into pages."""
IMAGE_FILTER = "Images (" + " ".join(f"*{ext}" for ext in IMAGE_EXTENSIONS) + ");;All files (*)"
TEXT_FILTER = "Text and Markdown (*.txt *.md *.markdown *.text *.log);;All files (*)"
MODES = (("images", "Images"), ("blank", "Blank"), ("text", "Text File"))
OPERATIONS = {"images": "create.from_images", "blank": "create.blank", "text": "create.from_text"}
IMAGE_SIZES = (("Fit to image", "fit"), ("A4", "a4"), ("Letter", "letter"), ("Legal", "legal"))
PAPER_SIZES = (
    ("Letter", "letter"),
    ("A4", "a4"),
    ("Legal", "legal"),
    ("Tabloid", "tabloid"),
    ("A3", "a3"),
    ("A5", "a5"),
)
MARGINS = (
    ("No margins", 0.0),
    ("Narrow (0.25 in)", 18.0),
    ("Normal (0.5 in)", 36.0),
    ("Wide (1 in)", 72.0),
)
FONTS = (("Sans serif", "sans"), ("Serif", "serif"), ("Monospaced", "mono"))
THUMBNAIL = QSize(36, 36)

STYLE_SHEET = Template("""
QScrollArea#createScroll, QWidget#createContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QLabel#fileName { color: $text; }
QListWidget#imageList {
    background: $surface; border: 1px solid $separator; border-radius: 8px; padding: 3px;
    outline: none;
}
QListWidget#imageList::item { border-radius: 6px; padding: 2px; color: $text; }
QListWidget#imageList::item:selected { background: $pressed; color: $text; }
QToolButton#listButton { background: transparent; border: none; border-radius: 6px; padding: 4px; }
QToolButton#listButton:hover { background: $hover; }
QToolButton#listButton:disabled { background: transparent; }
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
""")


def is_image(path: str) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTENSIONS


def thumbnail(path: str) -> QIcon | None:
    """A small picture of an image file, read at reduced size; None if Qt can't read it."""
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and not size.isEmpty():
        reader.setScaledSize(size.scaled(THUMBNAIL * 2, Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        return None
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(2.0)
    return QIcon(pixmap)


class ImageList(QListWidget):
    """Image files in page order: drag to reorder, drop files from outside to add them."""

    files_dropped = Signal(list)
    delete_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="imageList")
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setIconSize(THUMBNAIL)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setMinimumHeight(170)
        self.setAcceptDrops(True)

    def paths(self) -> list[str]:
        return [self.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.count())]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_requested.emit()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.count():
            return
        painter = QPainter(self.viewport())
        painter.setPen(QColor(current_theme().colors.secondary))
        painter.drawText(
            self.viewport().rect().adjusted(12, 0, -12, 0),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            "Add images, or drop them here",
        )


class CreatePanel(ToolPanel):
    """Make a new PDF from images, a text file or blank pages, then open it in a new tab."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._token = 0
        self.running = False
        self._text_source = ""
        self._icons: list[tuple[QToolButton, str]] = []
        self._pending: list[QListWidgetItem] = []

        content = QWidget(objectName="createContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)

        segments = QFrame(objectName="segmented")
        segments_layout = QHBoxLayout(segments)
        segments_layout.setContentsMargins(2, 2, 2, 2)
        segments_layout.setSpacing(2)
        self._modes = QButtonGroup(self)
        self.mode_buttons: dict[str, QToolButton] = {}
        for index, (key, title) in enumerate(MODES):
            button = QToolButton(text=title, checkable=True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self._modes.addButton(button, index)
            self.mode_buttons[key] = button
            segments_layout.addWidget(button)
        self._pages = [self._images_page(), self._blank_page(), self._text_page()]
        self._modes.idToggled.connect(self._mode_toggled)
        layout.addWidget(segments)
        layout.addSpacing(4)
        for page in self._pages:
            layout.addWidget(page)

        layout.addSpacing(10)
        self.create_button = QPushButton("Create PDF…", objectName="accentButton")
        self.create_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.create_button.clicked.connect(self.create)
        layout.addWidget(self.create_button)
        self.busy = QProgressBar(textVisible=False)
        self.busy.setRange(0, 0)
        self.busy_label = QLabel("Creating the PDF…", objectName="hint")
        self.busy.hide()
        self.busy_label.hide()
        layout.addWidget(self.busy)
        layout.addWidget(self.busy_label)
        layout.addStretch(1)

        scroll = QScrollArea(objectName="createScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        saved = str(open_settings().value("create/mode", "images"))
        self.select_mode(saved if saved in self.mode_buttons else "images")
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()

    # Public API

    def mode(self) -> str:
        return MODES[max(0, self._modes.checkedId())][0]

    def select_mode(self, key: str) -> None:
        self.mode_buttons[key].setChecked(True)

    def add_images(self, paths: list[str]) -> None:
        """Append image files to the list; other files are skipped with a notice."""
        skipped = [Path(path).name for path in paths if not is_image(path)]
        idle = not self._pending
        for path in (path for path in paths if is_image(path)):
            item = QListWidgetItem(current_theme().icon("image"), Path(path).name)
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(path)
            item.setSizeHint(QSize(0, THUMBNAIL.height() + 8))
            self.image_list.addItem(item)
            self._pending.append(item)
        if idle and self._pending:
            QTimer.singleShot(0, self._load_thumbnail)
        if skipped:
            self.host.show_message(f"Skipped {', '.join(skipped)}: not an image")
        self._update_buttons()

    def image_paths(self) -> list[str]:
        return self.image_list.paths()

    def move_selected(self, step: int) -> None:
        """Move the selected images up (negative) or down (positive) by one place."""
        rows = sorted(index.row() for index in self.image_list.selectedIndexes())
        if not rows:
            return
        count = self.image_list.count()
        if (step < 0 and rows[0] == 0) or (step > 0 and rows[-1] == count - 1):
            return
        for row in rows if step < 0 else reversed(rows):
            item = self.image_list.takeItem(row)
            self.image_list.insertItem(row + step, item)
        self.image_list.clearSelection()
        for row in rows:
            self.image_list.item(row + step).setSelected(True)
        self.image_list.setCurrentRow(rows[0] + step)

    def remove_selected(self) -> None:
        for row in sorted(
            (index.row() for index in self.image_list.selectedIndexes()), reverse=True
        ):
            self.image_list.takeItem(row)
        self._update_buttons()

    def set_text_source(self, path: str) -> None:
        self._text_source = path
        self.file_label.setText(Path(path).name if path else "No file chosen")
        self.file_label.setToolTip(path)
        self._update_buttons()

    def create(self) -> None:
        if self.running:
            return
        mode = self.mode()
        if mode == "images" and not self.image_paths():
            self.add_images_dialog()
            if not self.image_paths():
                return
        if mode == "text" and not self._text_source:
            self.choose_text_file()
            if not self._text_source:
                return
        target = self._ask_target(mode)
        if not target:
            return
        if mode == "images":
            arguments = {
                "paths": self.image_paths(),
                "page_size": self.image_size.currentData(),
                "margin": self.margins.currentData(),
            }
        elif mode == "blank":
            arguments = {
                "page_size": self.paper_size.currentData(),
                "count": self.count.value(),
                "landscape": self.orientation.currentIndex() == 1,
            }
        else:
            arguments = {
                "source": self._text_source,
                "font": self.font_box.currentData(),
                "font_size": float(self.font_size.value()),
                "page_size": self.text_size.currentData(),
            }
        open_settings().setValue("create/mode", mode)
        self._token += 1
        token = self._token
        self._set_busy(True)
        future = self.host.engine.run(None, OPERATIONS[mode], path=target, **arguments)
        host = self.host
        on_done(future, lambda done: self._finished(done, token, host))

    def add_images_dialog(self) -> None:
        start = str(Path(self.image_paths()[-1]).parent) if self.image_paths() else ""
        paths, _ = QFileDialog.getOpenFileNames(self, "Add Images", start, IMAGE_FILTER)
        if paths:
            self.add_images(paths)

    def choose_text_file(self) -> None:
        start = str(Path(self._text_source).parent) if self._text_source else ""
        path, _ = QFileDialog.getOpenFileName(self, "Choose a Text File", start, TEXT_FILTER)
        if path:
            self.set_text_source(path)

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        """Nothing to do: new documents don't depend on the open one."""

    def deactivated(self) -> None:
        self._token += 1  # a running job still finishes and opens; the panel stops listening

    # Pages

    def _images_page(self) -> QWidget:
        page, layout = _page()
        layout.addWidget(QLabel("IMAGES", objectName="toolSection"))
        self.image_list = ImageList()
        self.image_list.files_dropped.connect(self.add_images)
        self.image_list.delete_requested.connect(self.remove_selected)
        self.image_list.itemSelectionChanged.connect(self._update_buttons)
        self.image_list.model().rowsMoved.connect(self._update_buttons)
        layout.addWidget(self.image_list)
        row = QHBoxLayout()
        row.setSpacing(2)
        self.add_button = QPushButton("Add Images…")
        self.add_button.clicked.connect(self.add_images_dialog)
        row.addWidget(self.add_button)
        row.addStretch(1)
        self.up_button = self._list_button("Move up", lambda: self.move_selected(-1))
        self.up_button.setArrowType(Qt.ArrowType.UpArrow)
        self.down_button = self._list_button("Move down", lambda: self.move_selected(1))
        self.down_button.setArrowType(Qt.ArrowType.DownArrow)
        self.remove_button = self._list_button("Remove", self.remove_selected)
        self._icons.append((self.remove_button, "trash"))
        for button in (self.up_button, self.down_button, self.remove_button):
            row.addWidget(button)
        layout.addLayout(row)
        _section(layout, "PAGE SIZE")
        self.image_size = _combo(IMAGE_SIZES)
        layout.addWidget(self.image_size)
        _section(layout, "MARGINS")
        self.margins = _combo(MARGINS)
        layout.addWidget(self.margins)
        layout.addWidget(_hint("Each image becomes a page, in this order. Drag to reorder."))
        return page

    def _blank_page(self) -> QWidget:
        page, layout = _page()
        layout.addWidget(QLabel("PAGE SIZE", objectName="toolSection"))
        self.paper_size = _combo(PAPER_SIZES)
        layout.addWidget(self.paper_size)
        _section(layout, "ORIENTATION")
        self.orientation = QComboBox()
        self.orientation.addItems(["Portrait", "Landscape"])
        layout.addWidget(self.orientation)
        _section(layout, "NUMBER OF PAGES")
        self.count = QSpinBox(minimum=1, maximum=999, value=1)
        layout.addWidget(self.count)
        layout.addWidget(_hint("A new document with empty pages, ready for text and drawings."))
        return page

    def _text_page(self) -> QWidget:
        page, layout = _page()
        layout.addWidget(QLabel("FILE", objectName="toolSection"))
        self.file_label = QLabel("No file chosen", objectName="fileName")
        self.file_label.setWordWrap(True)
        choose = QPushButton("Choose File…")
        choose.clicked.connect(self.choose_text_file)
        layout.addWidget(self.file_label)
        layout.addWidget(choose, alignment=Qt.AlignmentFlag.AlignLeft)
        _section(layout, "FONT")
        fonts = QHBoxLayout()
        fonts.setSpacing(6)
        self.font_box = _combo(FONTS)
        self.font_size = QSpinBox(minimum=6, maximum=36, value=11, suffix=" pt")
        fonts.addWidget(self.font_box, 1)
        fonts.addWidget(self.font_size)
        layout.addLayout(fonts)
        _section(layout, "PAGE SIZE")
        self.text_size = _combo(PAPER_SIZES)
        layout.addWidget(self.text_size)
        hint = "Plain text keeps its line breaks. Markdown keeps headings, lists, tables and code."
        layout.addWidget(_hint(hint))
        return page

    # Behavior

    def _ask_target(self, mode: str) -> str:
        if mode == "images":
            first = Path(self.image_paths()[0])
            default = str(first.with_suffix(".pdf"))
        elif mode == "text":
            default = str(Path(self._text_source).with_suffix(".pdf"))
        else:
            folder = QStandardPaths.writableLocation(
                QStandardPaths.StandardLocation.DocumentsLocation
            )
            default = str(Path(folder or Path.home()) / "Untitled.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, "Save the New PDF", default, "PDF files (*.pdf)"
        )
        if path and Path(path).suffix.lower() != ".pdf":
            path = f"{path}.pdf"
        return path

    def _finished(self, future: Future, token: int, host: ToolHost) -> None:
        if shiboken6.isValid(self) and token == self._token:
            self._set_busy(False)
        with suppress(RuntimeError):  # the window may be closing
            try:
                path = future.result()
            except EngineError as exc:
                host.show_error("Couldn't create the PDF", str(exc))
                return
            host.open_paths([path])
            host.show_message(f"Created {Path(path).name}")

    def _load_thumbnail(self) -> None:
        """Replace one placeholder icon with the image's thumbnail, then schedule the next."""
        if not shiboken6.isValid(self) or not self._pending:
            return
        item = self._pending.pop(0)
        if self.image_list.row(item) >= 0 and (
            icon := thumbnail(item.data(Qt.ItemDataRole.UserRole))
        ):
            item.setIcon(icon)
        if self._pending:
            QTimer.singleShot(0, self._load_thumbnail)

    def _set_busy(self, busy: bool) -> None:
        self.running = busy
        self.busy.setVisible(busy)
        self.busy_label.setVisible(busy)
        self.create_button.setText("Creating…" if busy else "Create PDF…")
        for page in self._pages:
            page.setEnabled(not busy)
        for button in self.mode_buttons.values():
            button.setEnabled(not busy)
        self._update_buttons()

    def _mode_toggled(self, index: int, checked: bool) -> None:
        if not checked:
            return
        for number, page in enumerate(self._pages):
            page.setVisible(number == index)
        self._update_buttons()

    def _update_buttons(self, *_args: object) -> None:
        if not hasattr(self, "create_button"):
            return  # still building the panel
        selected = bool(self.image_list.selectedIndexes())
        self.up_button.setEnabled(selected)
        self.down_button.setEnabled(selected)
        self.remove_button.setEnabled(selected)
        self.create_button.setEnabled(not self.running)

    @staticmethod
    def _list_button(tip: str, slot) -> QToolButton:
        button = QToolButton(objectName="listButton", toolTip=tip)
        button.setIconSize(QSize(16, 16))
        button.clicked.connect(slot)
        return button

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors)))
        for button, icon in self._icons:
            button.setIcon(theme.icon(icon))
        self.image_list.viewport().update()


def _page() -> tuple[QWidget, QVBoxLayout]:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    return page, layout


def _section(layout: QVBoxLayout, title: str) -> None:
    layout.addSpacing(6)
    layout.addWidget(QLabel(title, objectName="toolSection"))


def _combo(choices: tuple) -> QComboBox:
    box = QComboBox()
    for label, value in choices:
        box.addItem(label, value)
    return box


def _hint(text: str) -> QLabel:
    label = QLabel(text, objectName="hint")
    label.setWordWrap(True)
    return label


TOOL = ToolSpec(
    id="create",
    title="Create a PDF",
    icon="insert",
    category="Create & convert",
    description="Make a new PDF from images, a text or Markdown file, or blank pages.",
    panel=CreatePanel,
    needs_document=False,
    order=10,
)
