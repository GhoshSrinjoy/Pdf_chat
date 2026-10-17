"""Watermark, Header & footer and Bates numbering, each with a live preview of the page."""

import re
from pathlib import Path

from PySide6.QtCore import QDate, QEvent, QLocale, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, RenderedImage
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolSpec
from pdfchat.ui.tools.protect import FormPanel, hint

PREVIEW_WIDTH = 210
COLORS = (
    ("Gray", (0.5, 0.5, 0.5)),
    ("Red", (0.84, 0.1, 0.1)),
    ("Blue", (0.1, 0.32, 0.8)),
    ("Black", (0.0, 0.0, 0.0)),
)
POSITIONS = (
    ("header-left", "Top left"),
    ("header-center", "Top center"),
    ("header-right", "Top right"),
    ("footer-left", "Bottom left"),
    ("footer-center", "Bottom center"),
    ("footer-right", "Bottom right"),
)
"""Where Bates numbers go (pdfchat.core.ops.decorate.POSITIONS), as offered in the panel."""
TOKENS = (
    ("Page", "{page}", "The page number"),
    ("Total", "{pages}", "The number of pages"),
    ("Date", "{date}", "Today's date"),
    ("File", "{file}", "The file name"),
)
"""Insert buttons: title, token, tooltip."""


def parse_pages(text: str, count: int) -> list[int] | None:
    """Zero-based indexes from page numbers like "1-3, 6, 9-"; None when they don't make sense."""
    pages: set[int] = set()
    for part in text.replace(";", ",").split(","):
        if not (part := part.strip()):
            continue
        match = re.fullmatch(r"(\d*)\s*[-\u2013]\s*(\d*)|(\d+)", part)  # hyphen or en dash
        if match is None:
            return None
        first, last = (
            (int(match[3]),) * 2 if match[3] else (int(match[1] or 1), int(match[2] or count))
        )
        if not 1 <= first <= last <= count:
            return None
        pages.update(range(first - 1, last))
    return sorted(pages) or None


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


class DecorationPanel(FormPanel):
    """Shared parts of the decoration tools: the preview, the page choice and the buttons."""

    kind = ""
    """The decoration (watermark, header_footer or bates), as the decorate.* operations name it."""
    noun = ""
    """What the user calls it, as in "Removed the watermark from 3 pages"."""

    def __init__(self, host: ToolHost, intro: str) -> None:
        super().__init__(host, intro)
        self.present: list[str] = []
        self._ready = False  # widgets signal changes while they're being built
        self._generation = 0
        self._preview_timer = QTimer(self, singleShot=True, interval=250)
        self._preview_timer.timeout.connect(self._render_preview)
        self.preview = QLabel(objectName="preview", alignment=Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(150)
        self.preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.add(self.preview)

    def add_pages(self) -> None:
        self.section("Pages")
        self.all_pages = QRadioButton("All pages", checked=True)
        self.this_page = QRadioButton("Current page")
        self.some_pages = QRadioButton("Pages")
        self.page_list = QLineEdit(placeholderText="e.g. 1-3, 6")
        self.page_list.setClearButtonEnabled(True)
        self.page_list.textEdited.connect(lambda _text: self.some_pages.setChecked(True))
        group = QButtonGroup(self)
        for button in (self.all_pages, self.this_page, self.some_pages):
            group.addButton(button)
            button.toggled.connect(self.changed)
        self.add(self.all_pages, self.this_page)
        self.row(self.some_pages, self.page_list, stretch=False)
        self.page_list.textChanged.connect(self.changed)

    def add_buttons(self, apply_text: str, remove_text: str) -> None:
        self.column.addSpacing(10)
        self.problem = QLabel(objectName="problem", wordWrap=True)
        self.apply_button = QPushButton(apply_text, objectName="accentButton")
        self.apply_button.clicked.connect(self.apply)
        self.remove_button = QPushButton(remove_text)
        self.remove_button.clicked.connect(self.remove)
        self.add(self.problem)
        self.row(self.apply_button)
        self.row(self.remove_button)

    # What to do

    def options(self) -> dict:
        """Arguments for decorate.<kind>, minus the pages."""
        raise NotImplementedError

    def problems(self) -> str:
        if self.some_pages.isChecked() and self.selected_pages() is None:
            return "Enter page numbers like 1-3, 6."
        return ""

    def selected_pages(self) -> list[int] | None:
        """Zero-based pages to decorate; None for all pages (or unreadable page numbers)."""
        if self.this_page.isChecked():
            return [self.host.current_page()]
        if self.some_pages.isChecked() and self.info is not None:
            return parse_pages(self.page_list.text(), self.info.page_count)
        return None

    def finish(self) -> None:
        self._ready = True
        super().finish()

    def changed(self, *_args: object) -> None:
        if not self._ready:
            return
        problem = self.problems()
        self.problem.setText(problem)
        self.apply_button.setEnabled(self.info is not None and not problem)
        self.remove_button.setEnabled(self.info is not None and self.kind in self.present)
        self._preview_timer.start()

    def apply(self) -> None:
        if not self.problems():
            self.change(f"decorate.{self.kind}", self._applied, pages=self.selected_pages(),
                        **self.options())  # fmt: skip

    def _applied(self, value: object) -> None:
        self.host.show_message(self.applied_message(value))
        self.refresh()

    def applied_message(self, value: object) -> str:
        raise NotImplementedError

    def remove(self) -> None:
        self.change("decorate.remove", self._removed, kinds=[self.kind])

    def _removed(self, pages: int) -> None:
        self.host.show_message(f"Removed {self.noun} from {plural(pages, 'page')}.")
        self.refresh()

    # Panel

    def refresh(self) -> None:
        self.call("decorate.list", self._show_present, failed=lambda _exc: True)
        self.changed()

    def document_changed(self, info: DocumentInfo | None) -> None:
        super().document_changed(info)
        if info is None:
            self.preview.clear()

    def deactivated(self) -> None:
        self._preview_timer.stop()
        self._generation += 1

    def _show_present(self, present: list[str]) -> None:
        self.present = present
        self.changed()

    # Preview

    def _render_preview(self) -> None:
        if self.info is None or self.problems():
            return
        pages = self.selected_pages()
        page = self.host.current_page()
        if pages and page not in pages:
            page = pages[0]
        ratio = self.devicePixelRatioF()
        width = round(min(max(self.preview.width(), 120), PREVIEW_WIDTH) * ratio)
        self._generation += 1
        generation = self._generation
        self.call(
            "decorate.preview", lambda image: self._show_preview(image, generation, ratio),
            failed=lambda _exc: True, kind=self.kind, page=page, width=width,
            options={**self.options(), "pages": pages},
        )  # fmt: skip

    def _show_preview(self, image: RenderedImage, generation: int, ratio: float) -> None:
        if generation != self._generation:
            return  # a newer preview is on its way
        picture = QImage(
            image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
        ).copy()
        painter = QPainter(picture)  # a hairline edge, so a white page shows on any background
        edge = QColor(current_theme().colors.secondary)
        edge.setAlpha(90)
        painter.setPen(edge)
        painter.drawRect(0, 0, picture.width() - 1, picture.height() - 1)
        painter.end()
        picture.setDevicePixelRatio(ratio)
        self.preview.setPixmap(QPixmap.fromImage(picture))


class WatermarkPanel(DecorationPanel):
    kind = "watermark"
    noun = "the watermark"

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host, "Put text or a picture across the pages, over or behind them.")
        self.image_path = ""

        self.section("Watermark")
        segments = QFrame(objectName="segmented")
        segments_layout = QHBoxLayout(segments)
        segments_layout.setContentsMargins(2, 2, 2, 2)
        segments_layout.setSpacing(2)
        self.source = QButtonGroup(self)
        for index, title in enumerate(("Text", "Image")):
            button = QToolButton(text=title, checkable=True, checked=index == 0)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self.source.addButton(button, index)
            segments_layout.addWidget(button)
        self.add(segments)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._text_page())
        self.stack.addWidget(self._image_page())
        self.source.idClicked.connect(self._source_changed)
        self.add(self.stack)

        self.section("Appearance")
        self.opacity = QSlider(Qt.Orientation.Horizontal, minimum=5, maximum=100, value=30)
        self.opacity_label = QLabel()
        self.row(QLabel("Opacity"), self.opacity, self.opacity_label, stretch=False)
        self.rotation = QSpinBox(minimum=-180, maximum=180, value=45, suffix="°")
        self.row(QLabel("Rotation"), self.rotation)
        self.tiled = QCheckBox("Repeat across the page")
        self.behind = QCheckBox("Put behind the page content")
        self.add(self.tiled, self.behind)
        self.opacity.valueChanged.connect(self._opacity_changed)
        for signal in (self.rotation.valueChanged, self.tiled.toggled, self.behind.toggled):
            signal.connect(self.changed)
        self._opacity_changed(self.opacity.value())

        self.add_pages()
        self.add_buttons("Add Watermark", "Remove Watermarks")
        self.finish()

    def _text_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)
        self.text = QLineEdit("CONFIDENTIAL", placeholderText="Watermark text")
        self.text.textChanged.connect(self.changed)
        self.font_size = QSpinBox(minimum=0, maximum=300, value=0, suffix=" pt")
        self.font_size.setSpecialValueText("Fit to page")
        self.font_size.valueChanged.connect(self.changed)
        size_row = QHBoxLayout()
        size_row.addWidget(QLabel("Size"))
        size_row.addWidget(self.font_size)
        size_row.addStretch(1)
        self.colors = QButtonGroup(self)
        color_row = QHBoxLayout()
        color_row.setSpacing(2)
        color_row.addWidget(QLabel("Color"))
        for index, (name, rgb) in enumerate(COLORS):
            swatch = QToolButton(objectName="swatch", checkable=True, checked=index == 0)
            swatch.setToolTip(name)
            swatch.setIcon(_swatch_icon(rgb))
            swatch.setIconSize(QSize(18, 18))
            self.colors.addButton(swatch, index)
            color_row.addWidget(swatch)
        color_row.addStretch(1)
        self.colors.idClicked.connect(self.changed)
        layout.addWidget(self.text)
        layout.addLayout(size_row)
        layout.addLayout(color_row)
        return page

    def _image_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(6)
        choose = QPushButton("Choose Image…")
        choose.clicked.connect(self.choose_image)
        self.image_label = hint("No image chosen.")
        self.scale = QSlider(Qt.Orientation.Horizontal, minimum=5, maximum=100, value=50)
        self.scale_label = QLabel()
        self.scale.valueChanged.connect(self._scale_changed)
        scale_row = QHBoxLayout()
        scale_row.addWidget(QLabel("Width"))
        scale_row.addWidget(self.scale)
        scale_row.addWidget(self.scale_label)
        buttons = QHBoxLayout()
        buttons.addWidget(choose)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(self.image_label)
        layout.addLayout(scale_row)
        self._scale_changed(self.scale.value())
        return page

    def choose_image(self) -> None:
        start = str(Path(self.info.path).parent) if self.info is not None else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose Image", start, "Images (*.png *.jpg *.jpeg *.PNG *.JPG *.JPEG)"
        )
        if path:
            self.set_image(path)

    def set_image(self, path: str) -> None:
        self.image_path = path
        self.image_label.setText(Path(path).name)
        self.source.button(1).setChecked(True)
        self._source_changed(1)

    def _source_changed(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        self.changed()

    def _opacity_changed(self, value: int) -> None:
        self.opacity_label.setText(f"{value}%")
        self.changed()

    def _scale_changed(self, value: int) -> None:
        self.scale_label.setText(f"{value}%")
        self.changed()

    def options(self) -> dict:
        options = {
            "opacity": self.opacity.value() / 100,
            "rotation": self.rotation.value(),
            "layout": "tiled" if self.tiled.isChecked() else "center",
            "behind": self.behind.isChecked(),
        }
        if self.source.checkedId() == 1:
            return {**options, "image": self.image_path, "scale": self.scale.value() / 100}
        color = COLORS[max(self.colors.checkedId(), 0)][1]
        return {**options, "text": self.text.text(), "font_size": self.font_size.value(),
                "color": color}  # fmt: skip

    def problems(self) -> str:
        if self.source.checkedId() == 1 and not self.image_path:
            return "Choose an image for the watermark."
        if self.source.checkedId() == 0 and not self.text.text().strip():
            return "Type the watermark text."
        return super().problems()

    def applied_message(self, value: object) -> str:
        return f"Added a watermark to {plural(int(value), 'page')}."


class HeaderFooterPanel(DecorationPanel):
    kind = "header_footer"
    noun = "the header and footer"

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host, "Add page numbers, the date or any text at the top and bottom.")
        self.fields: dict[str, QLineEdit] = {}
        for row in ("header", "footer"):
            self.section(row.title())
            grid = QGridLayout()
            grid.setHorizontalSpacing(6)
            for column, where in enumerate(("Left", "Center", "Right")):
                field = QLineEdit(placeholderText=where)
                field.setClearButtonEnabled(True)
                field.textChanged.connect(self.changed)
                field.installEventFilter(self)
                self.fields[f"{row}-{where.lower()}"] = field
                grid.addWidget(field, 0, column)
            self.add(grid)
        self.fields["footer-center"].setText("Page {page} of {pages}")
        self._target = self.fields["footer-center"]
        insert = QHBoxLayout()
        insert.setSpacing(4)
        insert.addWidget(hint("Insert:"))
        for title, token, tip in TOKENS:
            button = QPushButton(title, objectName="smallButton", toolTip=f"{tip}: {token}")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _checked=False, token=token: self.insert(token))
            insert.addWidget(button)
        insert.addStretch(1)
        self.add(insert)

        self.section("Text")
        self.font_size = QSpinBox(minimum=6, maximum=48, value=10, suffix=" pt")
        self.first_number = QSpinBox(minimum=0, maximum=99999, value=1)
        self.row(QLabel("Size"), self.font_size)
        self.row(QLabel("Number pages from"), self.first_number)
        self.section("Margins")
        self.vertical = QSpinBox(minimum=0, maximum=288, value=30, suffix=" pt")
        self.sides = QSpinBox(minimum=0, maximum=288, value=36, suffix=" pt")
        self.row(QLabel("Top and bottom"), self.vertical)
        self.row(QLabel("Sides"), self.sides)
        for box in (self.font_size, self.first_number, self.vertical, self.sides):
            box.valueChanged.connect(self.changed)

        self.add_pages()
        self.add_buttons("Add Header and Footer", "Remove Headers and Footers")
        self.finish()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.FocusIn and watched in self.fields.values():
            self._target = watched
        return super().eventFilter(watched, event)

    def insert(self, token: str) -> None:
        """Type a token like {page} where the cursor was last."""
        self._target.insert(token)
        self._target.setFocus()

    def options(self) -> dict:
        texts = {where: field.text() for where, field in self.fields.items()}
        vertical, sides = self.vertical.value(), self.sides.value()
        return {
            "header": tuple(texts[f"header-{c}"] for c in ("left", "center", "right")),
            "footer": tuple(texts[f"footer-{c}"] for c in ("left", "center", "right")),
            "font_size": self.font_size.value(),
            "first_number": self.first_number.value(),
            "margins": (sides, vertical, sides, vertical),
            "date": QLocale().toString(QDate.currentDate(), QLocale.FormatType.ShortFormat),
            "file_name": Path(self.info.path).name if self.info is not None else "",
        }

    def problems(self) -> str:
        if not any(field.text().strip() for field in self.fields.values()):
            return "Type something for the header or footer."
        return super().problems()

    def applied_message(self, value: object) -> str:
        return f"Added a header and footer to {plural(int(value), 'page')}."


class BatesPanel(DecorationPanel):
    kind = "bates"
    noun = "the Bates numbers"

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host, "Give every page a unique number for legal and archival work.")
        self.section("Number")
        self.prefix = QLineEdit(placeholderText="Prefix, e.g. ABC")
        self.suffix = QLineEdit(placeholderText="Suffix")
        self.start = QSpinBox(minimum=0, maximum=2_000_000_000, value=1)
        self.digits = QSpinBox(minimum=1, maximum=12, value=6)
        self.row(self.prefix, self.suffix, stretch=False)
        self.row(QLabel("Start at"), self.start)
        self.row(QLabel("Digits"), self.digits)
        self.example = hint("")
        self.add(self.example)
        self.section("Placement")
        self.position = QComboBox()
        for value, title in POSITIONS:
            self.position.addItem(title, value)
        self.position.setCurrentIndex(5)
        self.font_size = QSpinBox(minimum=6, maximum=48, value=10, suffix=" pt")
        self.row(QLabel("Position"), self.position)
        self.row(QLabel("Size"), self.font_size)
        for field in (self.prefix, self.suffix):
            field.textChanged.connect(self.changed)
        for box in (self.start, self.digits, self.font_size):
            box.valueChanged.connect(self.changed)
        self.position.currentIndexChanged.connect(self.changed)

        self.add_pages()
        self.add_buttons("Add Bates Numbers", "Remove Bates Numbers")
        self.finish()

    def label(self, number: int) -> str:
        return f"{self.prefix.text()}{number:0{self.digits.value()}d}{self.suffix.text()}"

    def changed(self, *args: object) -> None:
        if self._ready and self.info is not None:
            pages = self.selected_pages()
            count = len(pages) if pages else self.info.page_count
            first = self.start.value()
            self.example.setText(f"{self.label(first)} to {self.label(first + count - 1)}")
        super().changed(*args)

    def options(self) -> dict:
        return {
            "prefix": self.prefix.text(),
            "suffix": self.suffix.text(),
            "start": self.start.value(),
            "digits": self.digits.value(),
            "position": self.position.currentData(),
            "font_size": self.font_size.value(),
        }

    def applied_message(self, value: object) -> str:
        first, last = value
        return f"Numbered pages {first} to {last}."


def _swatch_icon(rgb: tuple[float, float, float]) -> QIcon:
    pixmap = QPixmap(36, 36)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor(0, 0, 0, 40))
    painter.setBrush(QColor.fromRgbF(*rgb))
    painter.drawEllipse(2, 2, 32, 32)
    painter.end()
    return QIcon(pixmap)


TOOL = [
    ToolSpec(
        "watermark", "Watermark", "stamp", "Edit",
        "Add text or a picture across the pages, over or behind their content.",
        WatermarkPanel, order=50,
    ),
    ToolSpec(
        "header-footer", "Header & footer", "text", "Edit",
        "Add page numbers, dates and text at the top and bottom of pages.",
        HeaderFooterPanel, order=60,
    ),
    ToolSpec(
        "bates", "Bates numbering", "document", "Edit",
        "Number every page with a prefix, like ABC000001, for legal documents.",
        BatesPanel, order=70,
    ),
]  # fmt: skip
