"""Stamps: the standard rubber stamps, a dynamic stamp with your name and the date, and stamps
made from your own images."""

import getpass
import hashlib
import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QLocale, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QIcon, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, Rect
from pdfchat.core.paths import data_dir
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

STAMPS = (
    "Approved", "AsIs", "Confidential", "Departmental", "Experimental", "Expired", "Final",
    "ForComment", "ForPublicRelease", "NotApproved", "NotForPublicRelease", "Sold", "TopSecret",
    "Draft",
)  # fmt: skip
"""The engine's built-in stamps in the order of their ``stamp`` index. This mirrors
``pdfchat.core.ops.annotations.STAMPS`` so that the UI process never has to load PyMuPDF."""
GRID_ORDER = (
    "Approved", "NotApproved", "Draft", "Final", "Confidential", "ForComment", "ForPublicRelease",
    "NotForPublicRelease", "Expired", "TopSecret", "AsIs", "Departmental", "Experimental", "Sold",
)  # fmt: skip
GREEN, RED, BLUE = (0.0, 0.5, 0.22), (0.82, 0.1, 0.12), (0.1, 0.3, 0.8)
STAMP_COLORS = {
    "Approved": GREEN, "Final": GREEN, "ForPublicRelease": GREEN, "Sold": GREEN,
    "NotApproved": RED, "Confidential": RED, "NotForPublicRelease": RED, "Expired": RED,
    "TopSecret": RED,
}  # fmt: skip
"""Stamp colors by meaning (the rest are blue)."""
DYNAMIC = ("Approved", "Reviewed", "Received", "Revised", "Rejected", "Confidential")
DYNAMIC_COLORS = {"Approved": GREEN, "Rejected": RED, "Confidential": RED}
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.PNG *.JPG *.JPEG)"
PREVIEW = QSize(124, 34)
THUMBNAIL = QSize(124, 46)
DYNAMIC_PIXELS = QSize(1000, 300)
"""Size of a dynamic stamp's PNG; it is placed at whatever size the user drags."""

STYLE_SHEET = Template("""
QScrollArea#stampsScroll, QWidget#stampsContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QToolButton#stampTile {
    background: $paper; border: 1px solid $separator; border-radius: 8px; padding: 4px;
}
QToolButton#stampTile:hover { border: 1px solid $accent; }
QPushButton#toolAction {
    text-align: left; padding: 7px 10px; border: none; border-radius: 7px; background: transparent;
}
QPushButton#toolAction:hover { background: $hover; }
""")


def stamp_title(name: str) -> str:
    """A stamp's name as people write it: NotForPublicRelease becomes Not For Public Release."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", name)


def stamp_color(name: str) -> tuple[float, float, float]:
    return STAMP_COLORS.get(name, BLUE)


def draw_stamp(
    painter: QPainter, area: QRectF, title: str, color: QColor, subtitle: str = ""
) -> None:
    """A rubber stamp filling ``area``: ``title`` in bold capitals in a rounded frame, with an
    optional smaller ``subtitle`` line below."""
    height = area.height()
    pen = max(1.0, height * (0.05 if subtitle else 0.06))
    frame = area.adjusted(pen / 2, pen / 2, -pen / 2, -pen / 2)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    painter.setPen(QPen(color, pen))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(frame, height * 0.14, height * 0.14)
    inner = frame.adjusted(height * 0.12, height * 0.08, -height * 0.12, -height * 0.08)
    title_box = QRectF(inner)
    if subtitle:
        title_box.setHeight(inner.height() * 0.62)
    serif = QFont()
    serif.setFamilies(["Times New Roman", "Times", "Georgia", "Liberation Serif", "serif"])
    serif.setStyleHint(QFont.StyleHint.Serif)
    serif.setBold(True)
    painter.setPen(color)
    _fitted_text(painter, title_box, title.upper(), serif, 0.78)
    if subtitle:
        sans = QFont()
        sans.setItalic(True)
        line = QRectF(
            inner.left(), title_box.bottom(), inner.width(), inner.bottom() - title_box.bottom()
        )
        _fitted_text(painter, line, subtitle, sans, 0.62)
    painter.restore()


def _fitted_text(painter: QPainter, box: QRectF, text: str, font: QFont, share: float) -> None:
    """Draw ``text`` centered in ``box``, as large as fits (up to ``share`` of its height)."""
    size = max(1.0, box.height() * share)
    font.setPixelSize(round(size))
    width = QFontMetricsF(font).horizontalAdvance(text)
    if width > box.width():
        font.setPixelSize(max(1, int(size * box.width() / width)))
    painter.setFont(font)
    painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)


def stamp_icon(title: str, color: QColor, size: QSize, subtitle: str = "") -> QIcon:
    """A crisp picture of a stamp for a button, at the screen's resolution."""
    ratio = 2.0
    image = QImage(size * ratio, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    draw_stamp(painter, QRectF(0, 0, image.width(), image.height()), title, color, subtitle)
    painter.end()
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(ratio)
    return QIcon(pixmap)


def dynamic_stamp_png(status: str, name: str, when: datetime | None = None) -> bytes:
    """A dynamic stamp ("APPROVED / By Jane Doe at 3:41 PM, Oct 17, 2026") as a PNG with a
    transparent background."""
    image = QImage(DYNAMIC_PIXELS, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    color = QColor.fromRgbF(*DYNAMIC_COLORS.get(status, BLUE))
    draw_stamp(painter, QRectF(image.rect()), status, color, dynamic_subtitle(name, when))
    painter.end()
    return png_bytes(image)


def dynamic_subtitle(name: str, when: datetime | None = None) -> str:
    when = when or datetime.now()
    locale = QLocale()
    stamp = (
        f"{locale.toString(when.time(), QLocale.FormatType.ShortFormat)}, "
        f"{locale.toString(when.date(), QLocale.FormatType.ShortFormat)}"
    )
    return f"By {name} at {stamp}" if name.strip() else stamp


def png_bytes(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data())


class StampStore:
    """Custom stamp images (PNG or JPEG), kept in the user's data folder."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory if directory is not None else data_dir() / "stamps"

    def add(self, source: Path) -> Path:
        """Copy an image into the store and return the stored file (added again: moved first)."""
        data = Path(source).read_bytes()
        if QImage.fromData(QByteArray(data)).isNull():
            raise ValueError(f"{Path(source).name} isn't an image PDF Chat can read")
        suffix = ".png" if data.startswith(b"\x89PNG") else ".jpg"
        if not data.startswith((b"\x89PNG", b"\xff\xd8")):
            raise ValueError("Choose a PNG or JPEG image")
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{hashlib.sha256(data).hexdigest()[:20]}{suffix}"
        if path.exists():
            path.touch()
        else:
            partial = path.with_suffix(".part")
            partial.write_bytes(data)
            partial.replace(path)
        return path

    def remove(self, path: Path) -> None:
        if path.resolve().parent != self.directory.resolve():
            raise ValueError(f"{path} is not a saved stamp")
        path.unlink(missing_ok=True)

    def list(self) -> list[Path]:
        """The stored images, most recently added first."""
        if not self.directory.is_dir():
            return []
        paths = [
            p for p in self.directory.iterdir() if p.suffix in (".png", ".jpg") and p.is_file()
        ]
        return sorted(paths, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


class StampsPanel(ToolPanel):
    """Pick a stamp, then drag on the page where it should go."""

    def __init__(self, host: ToolHost, store: StampStore | None = None) -> None:
        super().__init__(host)
        self.store = store or StampStore()
        self._token = 0
        self._waiting = False
        self._preview = PREVIEW
        """The size of the stamp pictures; they shrink to fit a narrow pane."""

        content = QWidget(objectName="stampsContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)

        layout.addWidget(QLabel("STANDARD", objectName="toolSection"))
        grid = QGridLayout()
        grid.setSpacing(6)
        self.standard_buttons: dict[str, QToolButton] = {}
        for index, name in enumerate(GRID_ORDER):
            button = self._tile(stamp_title(name), PREVIEW)
            button.clicked.connect(lambda _c=False, name=name: self.place_standard(name))
            self.standard_buttons[name] = button
            grid.addWidget(button, index // 2, index % 2)
        layout.addLayout(grid)

        layout.addSpacing(8)
        layout.addWidget(QLabel("DYNAMIC", objectName="toolSection"))
        self.status_box = QComboBox()
        self.status_box.addItems(DYNAMIC)
        self.name_edit = QLineEdit(placeholderText="Your name")
        self.name_edit.setText(_saved_name())
        self.dynamic_button = self._tile("", QSize(PREVIEW.width() * 2 + 6, 52))
        self.dynamic_button.setToolTip("Place this stamp")
        self.dynamic_button.clicked.connect(self.place_dynamic)
        self.status_box.currentTextChanged.connect(self._refresh_dynamic)
        self.name_edit.textChanged.connect(self._refresh_dynamic)
        self.name_edit.editingFinished.connect(self._remember_name)
        layout.addWidget(self.status_box)
        layout.addWidget(self.name_edit)
        layout.addWidget(self.dynamic_button)

        layout.addSpacing(8)
        layout.addWidget(QLabel("CUSTOM", objectName="toolSection"))
        self._custom_grid = QGridLayout()
        self._custom_grid.setSpacing(6)
        layout.addLayout(self._custom_grid)
        self.custom_buttons: list[QToolButton] = []
        self.add_button = QPushButton("Add Image…", objectName="toolAction")
        self.add_button.clicked.connect(self.add_image)
        layout.addWidget(self.add_button)

        hint = QLabel("Choose a stamp, then drag on the page where it should go.", wordWrap=True)
        hint.setObjectName("hint")
        layout.addSpacing(6)
        layout.addWidget(hint)
        layout.addStretch(1)

        scroll = QScrollArea(objectName="stampsScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        self._refresh_custom()
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()

    # Placing stamps

    def place_standard(self, name: str) -> None:
        options = {"stamp": STAMPS.index(name), "color": stamp_color(name)}
        self._place(stamp_title(name), options)

    def place_dynamic(self) -> None:
        status = self.status_box.currentText()
        name = self.name_edit.text().strip()
        self._remember_name()
        when = datetime.now()
        png = dynamic_stamp_png(status, name, when)
        text = f"{status} by {name}" if name else status
        self._place(status, {"image": png, "text": f"{text}, {when:%Y-%m-%d %H:%M}"})

    def place_image(self, path: Path) -> None:
        try:
            image = path.read_bytes()
        except OSError as exc:
            self.host.show_error("Can't use this stamp", str(exc))
            return
        self._place("your stamp", {"image": image})

    def _place(self, title: str, options: dict) -> None:
        if self.host.document() is None:
            return
        self._token += 1
        token = self._token
        self._waiting = True
        author = self.name_edit.text().strip()
        if author:
            options = {**options, "author": author}

        def chosen(page: int, rect: Rect) -> None:
            if token != self._token or not shiboken6.isValid(self):
                return
            self._waiting = False
            info = self.host.document()
            if info is not None:
                self.host.apply_edit(
                    self.host.engine.run(
                        info.doc_id, "annots.add", page=page, kind="stamp", rect=rect, **options
                    )
                )

        self.host.request_area(f"Drag on the page where “{title}” should go", chosen)

    # Custom stamps

    def add_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Add a Stamp Image", "", IMAGE_FILTER)
        if not path:
            return
        try:
            self.store.add(Path(path))
        except (OSError, ValueError) as exc:
            self.host.show_error("Can't add this image", str(exc))
            return
        self._refresh_custom()

    def remove_image(self, path: Path) -> None:
        self.store.remove(path)
        self._refresh_custom()

    def _refresh_custom(self) -> None:
        for button in self.custom_buttons:
            self._custom_grid.removeWidget(button)
            button.deleteLater()
        self.custom_buttons = []
        for index, path in enumerate(self.store.list()):
            button = self._tile("", THUMBNAIL)
            button.setToolTip("Place this stamp · right-click to remove it")
            image = QImage(str(path))
            if not image.isNull():
                fitted = image.scaled(
                    THUMBNAIL * 2,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                pixmap = QPixmap.fromImage(fitted)
                pixmap.setDevicePixelRatio(2.0)
                button.setIcon(QIcon(pixmap))
            button.clicked.connect(lambda _c=False, path=path: self.place_image(path))
            button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda _pos, path=path, button=button: self._custom_menu(path, button)
            )
            self._custom_grid.addWidget(button, index // 2, index % 2)
            self.custom_buttons.append(button)

    def _custom_menu(self, path: Path, button: QToolButton) -> None:
        menu = QMenu(self)
        menu.addAction("Remove Stamp", lambda: self.remove_image(path))
        menu.exec(button.mapToGlobal(button.rect().center()))

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        self._token += 1
        self._waiting = False

    def deactivated(self) -> None:
        self._token += 1
        if self._waiting:
            self._waiting = False
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")

    def _tile(self, tip: str, size: QSize) -> QToolButton:
        button = QToolButton(objectName="stampTile", toolTip=tip)
        button.setIconSize(size)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return button

    def _refresh_dynamic(self) -> None:
        status = self.status_box.currentText()
        color = QColor.fromRgbF(*DYNAMIC_COLORS.get(status, BLUE))
        size = self.dynamic_button.iconSize()
        subtitle = dynamic_subtitle(self.name_edit.text())
        self.dynamic_button.setIcon(stamp_icon(status, color, size, subtitle))

    def _remember_name(self) -> None:
        open_settings().setValue("stamps/name", self.name_edit.text().strip())

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        paper = "#ececef" if theme.dark else "#ffffff"  # stamps preview on paper in both themes
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), paper=paper))
        for name, button in self.standard_buttons.items():
            button.setIconSize(self._preview)
            button.setIcon(
                stamp_icon(stamp_title(name), QColor.fromRgbF(*stamp_color(name)), self._preview)
            )
        self._refresh_dynamic()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Two tiles a row: each gets half the width, less the margins, spacing and padding.
        width = max(56, min(PREVIEW.width() + 40, (self.width() - 28 - 6) // 2 - 14))
        preview = QSize(width, round(width * PREVIEW.height() / PREVIEW.width()))
        if preview != self._preview:
            self._preview = preview
            self.dynamic_button.setIconSize(QSize(2 * width + 6, 52))
            self._apply_theme()


def _saved_name() -> str:
    saved = open_settings().value("stamps/name", "")
    if isinstance(saved, str) and saved.strip():
        return saved.strip()
    try:
        return getpass.getuser()
    except (OSError, KeyError, ImportError):
        return ""


TOOL = ToolSpec(
    "stamps", "Stamps", "stamp", "Review & sign",
    "Mark pages Approved, Draft or Confidential, add a dated stamp, or stamp your own image.",
    StampsPanel, order=40,
)  # fmt: skip
