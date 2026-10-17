"""The signature dialog: draw, type or upload a signature, or reuse a saved one.

Whatever its source, a signature comes out as a PNG with a transparent background, cropped to
the ink, ready to be placed on a page.
"""

import contextlib
import hashlib
import itertools
import logging
import math
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import asdict
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QIODevice,
    QMimeData,
    QPointF,
    QRect,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QContextMenuEvent,
    QDragEnterEvent,
    QDropEvent,
    QEnterEvent,
    QEventPoint,
    QFont,
    QFontDatabase,
    QImage,
    QImageReader,
    QInputDevice,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QPointingDevice,
    QTabletEvent,
    QTouchEvent,
    QWheelEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.paths import data_dir
from pdfchat.ui.icons import ICONS
from pdfchat.ui.theme import current_theme
from pdfchat.ui.widgets import IconLabel

log = logging.getLogger(__name__)

HANDWRITING_FAMILIES = (
    "Segoe Script",
    "Lucida Handwriting",
    "Brush Script MT",
    "Ink Free",
    "Snell Roundhand",
    "Apple Chancery",
    "Zapfino",
    "URW Chancery L",
    "Z003",
)
"""Handwriting-style fonts for typed signatures, best first."""
SERIF_FAMILIES = ["Georgia", "Times New Roman", "Times", "Liberation Serif", "DejaVu Serif"]
MAX_STYLES = 4
PLACEHOLDER_NAME = "Your Name"
TEXT_PIXEL_SIZE = 96

INKS = (("Black", "#000000"), ("Dark blue", "#1b3a8c"))
PEN_WIDTH = 2.5
"""Stroke width, in pad pixels, for input without pressure: mouse and touch."""
MIN_PEN_WIDTH, MAX_PEN_WIDTH = 1.0, 4.5
"""Stroke widths at the lightest and the firmest pen pressure."""
WIDTH_SMOOTHING = 0.35
WIDTH_STEP = 0.25
"""Width changes smaller than this draw as one path."""
MIN_STEP = 1.0
"""Pointer moves shorter than this, in pad pixels, are skipped."""

RENDER_WIDTH = 800
"""Drawn and typed signatures are rasterized at least this wide."""
MIN_PNG_WIDTH = 600
MAX_PNG_SIDE = 2400
MAX_SOURCE_SIDE = 3000
"""Uploaded images are scaled down to this before processing."""
PADDING = 0.08
"""Transparent margin around the ink, as a share of the PNG's shorter side."""

THRESHOLD_RANGE = (100, 250)
"""Gray levels (0-255) the background threshold can be set to; lighter pixels are dropped."""
THRESHOLD_MARGIN = 30
"""How far below the paper's brightness the suggested threshold sits."""
FADE = 48
"""Pixels this much darker than the threshold are fully opaque; in between they fade in."""
MIN_ALPHA = 24
"""Fainter leftovers are dropped, so specks of paper texture don't widen the crop."""
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.PNG *.JPG *.JPEG)"

PAPER, PAPER_DARK = "#ffffff", "#ececef"
"""Signing surfaces stay light in dark mode, so black and blue ink stay visible."""
GUIDE, HINT, CHECKER = "#c7c7cc", "#8e8e93", "#e9e9ec"
RADIUS = 10
THUMBNAIL = QSize(132, 58)

STYLE = Template("""
QLabel#signatureTitle { font-size: 14pt; font-weight: 600; color: $text; }
QToolButton#signatureTool {
    background: transparent; border: none; border-radius: 6px; padding: 4px 8px; color: $text;
}
QToolButton#signatureTool:hover { background: $hover; }
QToolButton#signatureTool:pressed { background: $pressed; }
QToolButton#signatureTool:disabled { color: $secondary; }
QToolButton#savedDelete {
    background: $surface; border: 1px solid $separator_strong; border-radius: 9px;
}
QToolButton#savedDelete:hover { background: $window; }
QPushButton#accentButton:disabled { background: $pressed; color: $secondary; }
QSlider::groove:horizontal { height: 4px; background: $segment_track; border-radius: 2px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSlider::sub-page:horizontal:disabled { background: $segment_track; }
QSlider::handle:horizontal {
    background: #ffffff; border: 1px solid $separator_strong; width: 16px; margin: -6px 0px;
    border-radius: 8px;
}
""")

Stroke = list[tuple[float, float, float]]
"""The points of one stroke: x, y and pen width, in pad pixels."""
TOUCH_EVENTS = {
    QEvent.Type.TouchBegin,
    QEvent.Type.TouchUpdate,
    QEvent.Type.TouchEnd,
    QEvent.Type.TouchCancel,
}
TOUCHSCREEN = QInputDevice.DeviceType.TouchScreen


class SignatureStore:
    """Saved signatures: PNG files in the user's data folder."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory if directory is not None else data_dir() / "signatures"

    def save(self, png: bytes) -> Path:
        """Store ``png`` and return its file. Saving the same image again moves it to the front."""
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{hashlib.sha256(png).hexdigest()[:20]}.png"
        if path.exists():
            path.touch()
        else:
            partial = path.with_suffix(".part")
            partial.write_bytes(png)
            partial.replace(path)
        return path

    def delete(self, path: Path) -> None:
        """Delete a saved signature; ``path`` must be one of this store's files."""
        if path.resolve().parent != self.directory.resolve():
            raise ValueError(f"{path} is not a saved signature")
        path.unlink(missing_ok=True)

    def list(self) -> list[Path]:
        """The saved PNG files, most recently saved first."""
        entries = []
        for path in self.directory.glob("*.png"):
            with contextlib.suppress(OSError):  # deleted in the meantime
                entries.append((path.stat().st_mtime_ns, path.name, path))
        return [path for _mtime, _name, path in sorted(entries, reverse=True)]


def signature_fonts(installed: Collection[str] | None = None) -> list[QFont]:
    """Fonts for typed signatures: installed handwriting fonts, then an italic serif.

    At most ``MAX_STYLES``; ``installed`` defaults to the font families on this system.
    """
    if installed is None:
        installed = set(QFontDatabase.families())
    fonts = [QFont(family) for family in HANDWRITING_FAMILIES if family in installed]
    if len(fonts) < MAX_STYLES:
        serif = QFont()
        serif.setFamilies(SERIF_FAMILIES)
        serif.setStyleHint(QFont.StyleHint.Serif)
        serif.setItalic(True)
        fonts.append(serif)
    return fonts[:MAX_STYLES]


def remove_background(image: QImage, threshold: int) -> QImage:
    """``image`` on white, with pixels lighter than ``threshold`` (0-255) made transparent.

    Pixels a little darker than the threshold fade in, which keeps edges smooth.
    """
    flat = _on_white(image)
    gray = flat.convertToFormat(QImage.Format.Format_Grayscale8)
    levels = bytes(gray.constBits()).translate(_fade_table(threshold))
    alpha = QImage(
        levels, gray.width(), gray.height(), gray.bytesPerLine(), QImage.Format.Format_Alpha8
    )
    painter = QPainter(flat)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(0, 0, alpha)
    painter.end()
    return flat


def suggested_threshold(image: QImage) -> int:
    """A background threshold just below the paper's brightness (the median of a small copy)."""
    small = image.scaled(
        64, 64, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
    )
    gray = _on_white(small).convertToFormat(QImage.Format.Format_Grayscale8)
    data, stride, width = bytes(gray.constBits()), gray.bytesPerLine(), gray.width()
    levels = sorted(b"".join(data[y * stride : y * stride + width] for y in range(gray.height())))
    low, high = THRESHOLD_RANGE
    return max(low, min(high, levels[len(levels) // 2] - THRESHOLD_MARGIN))


def ink_bounds(image: QImage) -> QRect:
    """The smallest rectangle holding every pixel that isn't fully transparent."""
    alpha = image.convertToFormat(QImage.Format.Format_Alpha8)
    data, stride, width = bytes(alpha.constBits()), alpha.bytesPerLine(), alpha.width()
    blank = bytes(width)
    rows = [data[y * stride : y * stride + width] for y in range(alpha.height())]
    inked = [y for y, row in enumerate(rows) if row != blank]
    if not inked:
        return QRect()
    left = min(width - len(rows[y].lstrip(b"\0")) for y in inked)
    right = max(len(rows[y].rstrip(b"\0")) for y in inked)
    return QRect(left, inked[0], right - left, inked[-1] - inked[0] + 1)


def encode_signature(image: QImage) -> bytes | None:
    """``image`` cropped to its ink with a small margin and sized for placing, as an RGBA PNG."""
    box = ink_bounds(image)
    if box.isEmpty():
        return None
    image = image.copy(box)
    width, height = image.width(), image.height()
    factor = min(max(1.0, MIN_PNG_WIDTH / width), MAX_PNG_SIDE / max(width, height))
    if factor != 1.0:
        image = image.scaled(
            max(1, round(width * factor)),
            max(1, round(height * factor)),
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    margin = max(4, round(PADDING * min(image.width(), image.height())))
    framed = QImage(
        image.width() + 2 * margin,
        image.height() + 2 * margin,
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    framed.fill(Qt.GlobalColor.transparent)
    painter = QPainter(framed)
    painter.drawImage(margin, margin, image)
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    framed.convertToFormat(QImage.Format.Format_ARGB32).save(buffer, "PNG")
    return bytes(buffer.data())


def _fade_table(threshold: int) -> bytes:
    """The alpha for each gray level: clear from ``threshold`` up, opaque well below it."""
    table = bytearray(256)
    for level in range(threshold):
        alpha = round(255 * (threshold - level) / FADE)
        table[level] = min(alpha, 255) if alpha >= MIN_ALPHA else 0
    return bytes(table)


def _on_white(image: QImage) -> QImage:
    flat = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
    flat.fill(Qt.GlobalColor.white)
    painter = QPainter(flat)
    painter.drawImage(0, 0, image)
    painter.end()
    return flat


def _render(bounds: QRectF, paint: Callable[[QPainter], None]) -> QImage:
    """Rasterize vector content inside ``bounds`` onto a transparent image at a crisp scale."""
    width, height = max(bounds.width(), 1.0), max(bounds.height(), 1.0)
    scale = min(max(2.0, RENDER_WIDTH / width), MAX_PNG_SIDE / max(width, height))
    image = QImage(
        math.ceil(width * scale),
        math.ceil(height * scale),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(scale, scale)
    painter.translate(-bounds.topLeft())
    paint(painter)
    painter.end()
    return image


def _text_path(text: str, font: QFont) -> QPainterPath:
    """``text`` as outlines in ``font`` at a large size, with the baseline at y = 0."""
    sized = QFont(font)
    sized.setPixelSize(TEXT_PIXEL_SIZE)
    path = QPainterPath()
    path.addText(QPointF(0, 0), sized, text)
    path.setFillRule(Qt.FillRule.WindingFill)  # joined script letters overlap
    return path


def _pen_width(pressure: float | None) -> float:
    if pressure is None:
        return PEN_WIDTH
    return MIN_PEN_WIDTH + (MAX_PEN_WIDTH - MIN_PEN_WIDTH) * min(max(pressure, 0.0), 1.0)


def _stroke_paths(stroke: Stroke) -> Iterator[tuple[float, QPainterPath]]:
    """A stroke as quadratic curves through the midpoints between its points.

    Yields (pen width, path) pairs, starting a new path where the pen width changes.
    """
    points = [QPointF(x, y) for x, y, _width in stroke]
    middles = [
        QPointF((a.x() + b.x()) / 2, (a.y() + b.y()) / 2) for a, b in itertools.pairwise(points)
    ]
    pieces = [(points[0], None, middles[0], stroke[0][2])]
    pieces += [
        (middles[i - 1], points[i], middles[i], stroke[i][2]) for i in range(1, len(points) - 1)
    ]
    pieces.append((middles[-1], None, points[-1], stroke[-1][2]))
    path, width = QPainterPath(points[0]), stroke[0][2]
    for start, control, end, piece_width in pieces:
        if abs(piece_width - width) > WIDTH_STEP:
            yield width, path
            path, width = QPainterPath(start), piece_width
        if control is None:
            path.lineTo(end)
        else:
            path.quadTo(control, end)
    yield width, path


def _paint_stroke(painter: QPainter, stroke: Stroke, color: QColor) -> None:
    if len(stroke) == 1:
        x, y, width = stroke[0]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(x, y), width / 2, width / 2)
        return
    pen = QPen(
        color, 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin
    )
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for width, path in _stroke_paths(stroke):
        pen.setWidthF(width)
        painter.setPen(pen)
        painter.drawPath(path)


def _qcolor(value: str) -> QColor:
    """A theme color; translucent ones are written rgba(r, g, b, alpha 0-255)."""
    if value.startswith("rgba("):
        red, green, blue, alpha = (int(part) for part in value[5:-1].split(","))
        return QColor(red, green, blue, alpha)
    return QColor(value)


def _paint_paper(
    painter: QPainter, rect: QRect, border: QColor | None = None, width: float = 1.0
) -> QRectF:
    """Paint ``rect`` as a light rounded sheet with a thin border, and return the sheet."""
    theme = current_theme()
    inset = width / 2
    sheet = QRectF(rect).adjusted(inset, inset, -inset, -inset)
    painter.setPen(QPen(border or _qcolor(theme.colors.separator_strong), width))
    painter.setBrush(QColor(PAPER_DARK if theme.dark else PAPER))
    painter.drawRoundedRect(sheet, RADIUS, RADIUS)
    return sheet


def _hint_icon(name: str, size: int, ratio: float) -> QPixmap:
    """An icon in the hint gray, for the light signing surfaces."""
    svg = ICONS[name].replace("currentColor", HINT)
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def _image_path(mime: QMimeData) -> str | None:
    for url in mime.urls():
        if (path := url.toLocalFile()).lower().endswith(IMAGE_SUFFIXES):
            return path
    return None


class _Thumbnail:
    """An image scaled smoothly to fit a box; rescaled only when the box or screen changes."""

    def __init__(self, image: QImage, max_zoom: float = 1.0) -> None:
        self.image = image
        self._max_zoom = max_zoom
        self._pixmap = QPixmap()
        self._key: tuple[int, int, float] | None = None

    def paint(self, painter: QPainter, box: QRectF, ratio: float) -> None:
        """Draw the image centered in ``box``, as large as fits."""
        size = self.image.size().scaled(box.size().toSize(), Qt.AspectRatioMode.KeepAspectRatio)
        if size.width() > self._max_zoom * self.image.width():
            size = self.image.size() * self._max_zoom
        if self._key != (size.width(), size.height(), ratio):
            self._key = (size.width(), size.height(), ratio)
            pixels = QSize(
                max(1, round(size.width() * ratio)), max(1, round(size.height() * ratio))
            )
            scaled = self.image.scaled(
                pixels,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._pixmap = QPixmap.fromImage(scaled)
            self._pixmap.setDevicePixelRatio(ratio)
        target = QRectF(QPointF(0, 0), self._pixmap.deviceIndependentSize())
        target.moveCenter(box.center())
        painter.drawPixmap(target.topLeft(), self._pixmap)


class SignaturePad(QWidget):
    """Paper to sign with a mouse, pen or finger.

    Strokes are kept as points and drawn as smooth curves; when the pen reports pressure, it
    sets the line width.
    """

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._strokes: list[Stroke] = []
        self._stroke: Stroke | None = None
        self._device = ""
        self._touch_id = -1
        self._color = QColor(INKS[0][1])
        self._cache: QPixmap | None = None
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        self.setMinimumSize(460, 200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setAccessibleName("Signature pad")
        current_theme().changed.connect(self.update)

    def is_empty(self) -> bool:
        return not self._strokes

    def strokes(self) -> list[Stroke]:
        return [list(stroke) for stroke in self._strokes]

    def add_stroke(
        self, points: Iterable[tuple[float, float]], pressure: float | None = None
    ) -> None:
        """Add a stroke through ``points`` as if drawn; ``pressure`` (0-1) sets its weight."""
        for index, (x, y) in enumerate(points):
            if index == 0:
                self._begin("api", QPointF(x, y), pressure)
            else:
                self._extend("api", QPointF(x, y), pressure)
        self._end("api")

    def undo(self) -> None:
        if self._strokes:
            self._strokes.pop()
            self._changed()

    def clear(self) -> None:
        self._stroke = None
        if self._strokes:
            self._strokes.clear()
            self._changed()

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        self._cache = None
        self.update()

    def signature_image(self) -> QImage | None:
        """The strokes on a transparent background, rendered at least ``RENDER_WIDTH`` wide."""
        if not self._strokes:
            return None
        points = [point for stroke in self._strokes for point in stroke]
        reach = max(width for *_xy, width in points) / 2 + 1
        xs = [x for x, _y, _width in points]
        ys = [y for _x, y, _width in points]
        bounds = QRectF(QPointF(min(xs), min(ys)), QPointF(max(xs), max(ys)))
        return _render(bounds.adjusted(-reach, -reach, reach, reach), self._paint_strokes)

    def _paint_strokes(self, painter: QPainter) -> None:
        for stroke in self._strokes:
            _paint_stroke(painter, stroke, self._color)

    def _changed(self) -> None:
        self._cache = None
        self.update()
        self.changed.emit()

    def _begin(self, device: str, position: QPointF, pressure: float | None) -> None:
        if self._stroke is not None:  # another device is drawing
            return
        self._device = device
        self._stroke = [(position.x(), position.y(), _pen_width(pressure))]
        self.update()

    def _extend(self, device: str, position: QPointF, pressure: float | None) -> None:
        if self._stroke is None or device != self._device:
            return
        last_x, last_y, last_width = self._stroke[-1]
        if math.hypot(position.x() - last_x, position.y() - last_y) < MIN_STEP:
            return
        width = last_width + (_pen_width(pressure) - last_width) * WIDTH_SMOOTHING
        self._stroke.append((position.x(), position.y(), width))
        self.update()

    def _end(self, device: str) -> None:
        if self._stroke is None or device != self._device:
            return
        self._strokes.append(self._stroke)
        self._stroke = None
        self._changed()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._begin("mouse", event.position(), None)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._extend("mouse", event.position(), None)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._extend("mouse", event.position(), None)
            self._end("mouse")

    def tabletEvent(self, event: QTabletEvent) -> None:
        event.accept()  # otherwise Qt repeats the input as mouse events
        if event.pointerType() == QPointingDevice.PointerType.Eraser:
            return
        device = event.pointingDevice()
        has_pressure = device is not None and device.hasCapability(QInputDevice.Capability.Pressure)
        pressure = event.pressure() if has_pressure else None
        if event.type() == QEvent.Type.TabletPress:
            self._begin("tablet", event.position(), pressure)
        elif event.type() == QEvent.Type.TabletMove:
            self._extend("tablet", event.position(), pressure)
        elif event.type() == QEvent.Type.TabletRelease:
            self._extend("tablet", event.position(), pressure)
            self._end("tablet")

    def event(self, event: QEvent) -> bool:
        # Touchpads report touches too, at the cursor position; only touchscreens draw.
        if event.type() in TOUCH_EVENTS and event.device().type() == TOUCHSCREEN:
            self._touch(event)
            event.accept()
            return True
        return super().event(event)

    def _touch(self, event: QTouchEvent) -> None:
        if event.type() == QEvent.Type.TouchCancel:
            self._end("touch")
            return
        for point in event.points():
            if point.state() == QEventPoint.State.Pressed and self._stroke is None:
                self._touch_id = point.id()
                self._begin("touch", point.position(), None)
            elif point.id() == self._touch_id:
                self._extend("touch", point.position(), None)
                if point.state() == QEventPoint.State.Released:
                    self._end("touch")

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        sheet = _paint_paper(painter, self.rect())
        left, right = 44.0, self.width() - 28.0
        baseline = round(self.height() * 0.68) + 0.5
        painter.setPen(QPen(QColor(GUIDE), 1.0))
        painter.drawLine(QPointF(left, baseline), QPointF(right, baseline))
        cross = QPointF(28, baseline - 12)
        painter.setPen(QPen(QColor(HINT), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(cross + QPointF(-4, -4), cross + QPointF(4, 4))
        painter.drawLine(cross + QPointF(-4, 4), cross + QPointF(4, -4))
        if not self._strokes and self._stroke is None:
            painter.setPen(QColor(HINT))
            hint = QRectF(left, baseline + 8, right - left, 24)
            painter.drawText(
                hint, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, "Sign here"
            )
        clip = QPainterPath()
        clip.addRoundedRect(sheet, RADIUS, RADIUS)
        painter.setClipPath(clip)
        painter.drawPixmap(0, 0, self._ink())
        if self._stroke is not None:
            _paint_stroke(painter, self._stroke, self._color)

    def _ink(self) -> QPixmap:
        """The finished strokes, cached at device resolution."""
        ratio = self.devicePixelRatioF()
        size = QSize(math.ceil(self.width() * ratio), math.ceil(self.height() * ratio))
        if self._cache is None or self._cache.size() != size:
            self._cache = QPixmap(size)
            self._cache.setDevicePixelRatio(ratio)
            self._cache.fill(Qt.GlobalColor.transparent)
            painter = QPainter(self._cache)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            self._paint_strokes(painter)
            painter.end()
        return self._cache


class InkSwatch(QAbstractButton):
    """A round, checkable ink color."""

    def __init__(self, name: str, color: QColor, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.color = color
        self.setCheckable(True)
        self.setFixedSize(24, 24)
        self.setToolTip(name)
        self.setAccessibleName(f"{name} ink")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        current_theme().changed.connect(self.update)

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = current_theme().colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = QRectF(self.rect()).center()
        if self.isChecked() or self.underMouse() or self.hasFocus():
            ring = QColor(colors.accent) if self.isChecked() else _qcolor(colors.separator_strong)
            painter.setPen(QPen(ring, 2.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(center, 10.5, 10.5)
        painter.setPen(QPen(_qcolor(colors.separator_strong), 1.0))
        painter.setBrush(self.color)
        painter.drawEllipse(center, 7.5, 7.5)


class InkPicker(QWidget):
    """The ink colors to choose from."""

    color_changed = Signal(QColor)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self._group = QButtonGroup(self)
        for index, (name, value) in enumerate(INKS):
            swatch = InkSwatch(name, QColor(value))
            self._group.addButton(swatch, index)
            layout.addWidget(swatch)
        self._group.button(0).setChecked(True)
        self._group.idClicked.connect(self._clicked)

    def swatches(self) -> list[InkSwatch]:
        return self._group.buttons()

    def set_color(self, color: QColor) -> None:
        for swatch in self._group.buttons():
            if swatch.color == color:
                swatch.setChecked(True)

    def _clicked(self, index: int) -> None:
        self.color_changed.emit(QColor(INKS[index][1]))


class StyleCard(QAbstractButton):
    """A checkable preview of the typed name in one font."""

    def __init__(self, font: QFont, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.face = QFont(font)
        self._text = ""
        self._path = QPainterPath()
        self._color = QColor(INKS[0][1])
        self.setCheckable(True)
        self.setMinimumSize(200, 72)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setToolTip(font.family())
        self.setAccessibleName(f"{font.family()} style")
        self.set_text("")
        current_theme().changed.connect(self.update)

    def set_text(self, text: str) -> None:
        self._text = text
        self._path = _text_path(text or PLACEHOLDER_NAME, self.face)
        self.update()

    def set_color(self, color: QColor) -> None:
        self._color = QColor(color)
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(240, 72)

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = current_theme().colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.isChecked():
            sheet = _paint_paper(painter, self.rect(), QColor(colors.accent), 2.0)
        elif self.underMouse() or self.hasFocus():
            sheet = _paint_paper(painter, self.rect(), QColor(colors.secondary))
        else:
            sheet = _paint_paper(painter, self.rect())
        bounds = self._path.boundingRect()
        if bounds.isEmpty():
            return
        area = sheet.adjusted(16, 10, -16, -10)
        scale = min(area.width() / bounds.width(), area.height() / bounds.height())
        painter.translate(area.center())
        painter.scale(scale, scale)
        painter.translate(-bounds.center())
        painter.fillPath(self._path, self._color if self._text else QColor(HINT))


class UploadPreview(QWidget):
    """The imported signature on a checkerboard, or a hint while there is none."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._thumbnail: _Thumbnail | None = None
        self._message = ""
        self.setMinimumHeight(170)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        current_theme().changed.connect(self.update)

    def set_image(self, image: QImage | None, message: str = "") -> None:
        self._thumbnail = _Thumbnail(image, max_zoom=2.0) if image is not None else None
        self._message = message
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        sheet = _paint_paper(painter, self.rect())
        if self._thumbnail is None:
            self._paint_hint(painter, sheet)
            return
        clip = QPainterPath()
        clip.addRoundedRect(sheet.adjusted(1, 1, -1, -1), RADIUS - 1, RADIUS - 1)
        painter.setClipPath(clip)
        painter.fillRect(sheet, _checkerboard())
        self._thumbnail.paint(painter, sheet.adjusted(18, 18, -18, -18), self.devicePixelRatioF())

    def _paint_hint(self, painter: QPainter, sheet: QRectF) -> None:
        icon = _hint_icon("image", 32, self.devicePixelRatioF())
        top = sheet.center().y() - 42
        painter.drawPixmap(QPointF(sheet.center().x() - 16, top), icon)
        lines = (
            self._message
            or "Drop an image here, or choose one.\nPNG or JPG, on a white background."
        )
        painter.setPen(QColor(HINT))
        text = QRectF(sheet.left() + 16, top + 42, sheet.width() - 32, 60)
        painter.drawText(text, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, lines)


def _checkerboard() -> QBrush:
    tile = QPixmap(16, 16)
    tile.fill(QColor(PAPER))
    painter = QPainter(tile)
    painter.fillRect(0, 0, 8, 8, QColor(CHECKER))
    painter.fillRect(8, 8, 8, 8, QColor(CHECKER))
    painter.end()
    return QBrush(tile)


class SavedSignature(QAbstractButton):
    """A saved signature: click to use it. A corner button, shown on hover, deletes it."""

    delete_requested = Signal(Path)

    def __init__(self, path: Path, image: QImage, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path = path
        self._thumbnail = _Thumbnail(image)
        self.setFixedSize(THUMBNAIL)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setToolTip("Use this signature")
        self.setAccessibleName("Saved signature")
        self.delete_button = QToolButton(self, objectName="savedDelete")
        self.delete_button.setToolTip("Delete")
        self.delete_button.setAccessibleName("Delete saved signature")
        self.delete_button.setFixedSize(18, 18)
        self.delete_button.setIconSize(QSize(10, 10))
        self.delete_button.move(self.width() - 22, 4)
        self.delete_button.setCursor(Qt.CursorShape.ArrowCursor)
        self.delete_button.hide()
        self.delete_button.clicked.connect(self._request_delete)
        current_theme().changed.connect(self._refresh)
        self._refresh()

    def _refresh(self) -> None:
        if shiboken6.isValid(self):
            self.delete_button.setIcon(current_theme().icon("close"))
            self.update()

    def _request_delete(self) -> None:
        self.delete_requested.emit(self.path)

    def enterEvent(self, event: QEnterEvent) -> None:
        self.delete_button.show()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self.delete_button.hide()
        super().leaveEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self._request_delete()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        menu = QMenu(self)
        menu.addAction("Use Signature", self.click)
        menu.addAction("Delete", self._request_delete)
        menu.exec(event.globalPos())

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        hot = self.underMouse() or self.hasFocus()
        sheet = _paint_paper(
            painter, self.rect(), QColor(current_theme().colors.accent) if hot else None
        )
        self._thumbnail.paint(painter, sheet.adjusted(10, 8, -10, -8), self.devicePixelRatioF())


class _SideScroller(QScrollArea):
    """A horizontal scroll area that an ordinary mouse wheel scrolls too."""

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta()
        if delta.y() and not delta.x():
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - delta.y())
            event.accept()
        else:
            super().wheelEvent(event)


class SavedSignatures(QWidget):
    """A row of saved signatures for one-click reuse; hidden while there are none."""

    chosen = Signal(Path)
    delete_requested = Signal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._buttons: list[SavedSignature] = []
        row = QWidget()
        self._row = QHBoxLayout(row)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(8)
        scroll = _SideScroller(widgetResizable=True, frameShape=QFrame.Shape.NoFrame)
        scroll.setWidget(row)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedHeight(THUMBNAIL.height() + 14)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(QLabel("Saved signatures", objectName="sectionHeader"))
        layout.addWidget(scroll)

    def buttons(self) -> list[SavedSignature]:
        return list(self._buttons)

    def set_paths(self, paths: Iterable[Path]) -> None:
        for button in self._buttons:
            button.hide()
            button.deleteLater()
        self._buttons = []
        while self._row.takeAt(0) is not None:
            pass
        for path in paths:
            image = QImage(str(path))
            if image.isNull():
                continue
            button = SavedSignature(path, image)
            button.clicked.connect(lambda _checked=False, path=path: self.chosen.emit(path))
            button.delete_requested.connect(self.delete_requested)
            self._row.addWidget(button)
            self._buttons.append(button)
        self._row.addStretch(1)
        self.setVisible(bool(self._buttons))


class _Page(QWidget):
    """One way to make a signature."""

    changed = Signal()

    def has_signature(self) -> bool:
        raise NotImplementedError

    def signature_image(self) -> QImage | None:
        """The signature on a transparent background, or None."""
        raise NotImplementedError


class DrawPage(_Page):
    """Sign with a mouse, pen or finger."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.pad = SignaturePad()
        self.pad.changed.connect(self._pad_changed)
        self.ink = InkPicker()
        self.ink.color_changed.connect(self.set_ink)
        self.undo_button = QToolButton(text="Undo", objectName="signatureTool")
        self.undo_button.setShortcut(QKeySequence(QKeySequence.StandardKey.Undo))
        self.undo_button.setToolTip("Undo the last stroke")
        self.undo_button.clicked.connect(self.pad.undo)
        self.clear_button = QToolButton(text="Clear", objectName="signatureTool")
        self.clear_button.setToolTip("Start over")
        self.clear_button.clicked.connect(self.pad.clear)
        for button in (self.undo_button, self.clear_button):
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            button.setCursor(Qt.CursorShape.PointingHandCursor)

        tools = QHBoxLayout()
        tools.addWidget(self.ink)
        tools.addStretch(1)
        tools.addWidget(self.undo_button)
        tools.addWidget(self.clear_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.pad, 1)
        layout.addLayout(tools)
        current_theme().changed.connect(self._refresh_icons)
        self._refresh_icons()
        self._pad_changed()

    def has_signature(self) -> bool:
        return not self.pad.is_empty()

    def signature_image(self) -> QImage | None:
        return self.pad.signature_image()

    def set_ink(self, color: QColor) -> None:
        self.ink.set_color(color)
        self.pad.set_color(color)

    def _pad_changed(self) -> None:
        for button in (self.undo_button, self.clear_button):
            button.setEnabled(not self.pad.is_empty())
        self.changed.emit()

    def _refresh_icons(self) -> None:
        if shiboken6.isValid(self):
            self.undo_button.setIcon(current_theme().icon("undo"))
            self.clear_button.setIcon(current_theme().icon("trash"))


class TypePage(_Page):
    """Type a name and pick a handwriting style for it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = QColor(INKS[0][1])
        self.name_edit = QLineEdit(placeholderText="Type your name")
        self.name_edit.setMaxLength(60)
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.textChanged.connect(self._name_changed)
        self.ink = InkPicker()
        self.ink.color_changed.connect(self.set_ink)
        self._group = QButtonGroup(self)
        self.cards = [StyleCard(font) for font in signature_fonts()]
        grid = QGridLayout()
        grid.setSpacing(10)
        columns = 2 if len(self.cards) > 1 else 1
        for index, card in enumerate(self.cards):
            self._group.addButton(card, index)
            grid.addWidget(card, index // columns, index % columns)
        self.cards[0].setChecked(True)

        tools = QHBoxLayout()
        tools.addWidget(self.ink)
        tools.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self.name_edit)
        layout.addLayout(grid)
        layout.addStretch(1)
        layout.addLayout(tools)

    def text(self) -> str:
        return " ".join(self.name_edit.text().split())

    def has_signature(self) -> bool:
        return bool(self.text())

    def signature_image(self) -> QImage | None:
        text = self.text()
        if not text:
            return None
        path = _text_path(text, self.cards[max(self._group.checkedId(), 0)].face)
        if path.isEmpty():
            return None
        color = QColor(self._color)
        return _render(
            path.boundingRect().adjusted(-2, -2, 2, 2), lambda p: p.fillPath(path, color)
        )

    def set_ink(self, color: QColor) -> None:
        self.ink.set_color(color)
        self._color = QColor(color)
        for card in self.cards:
            card.set_color(color)

    def _name_changed(self) -> None:
        for card in self.cards:
            card.set_text(self.text())
        self.changed.emit()


class UploadPage(_Page):
    """Import a PNG or JPG; its light background becomes transparent."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source: QImage | None = None
        self._result: QImage | None = None
        self.preview = UploadPreview()
        self.choose_button = QPushButton("Choose Image…")
        self.choose_button.setAutoDefault(False)
        self.choose_button.clicked.connect(self.choose)
        low, high = THRESHOLD_RANGE
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(255 - high, 255 - low)  # to the right removes more
        self.slider.setFixedWidth(170)
        self.slider.setEnabled(False)
        self.slider.setToolTip("Remove more or less of the background")
        self.slider.setAccessibleName("Background removal")
        self.slider.valueChanged.connect(self._threshold_changed)
        self._timer = QTimer(self, singleShot=True, interval=40)
        self._timer.timeout.connect(self._process)
        self.setAcceptDrops(True)

        tools = QHBoxLayout()
        tools.addWidget(self.choose_button)
        tools.addStretch(1)
        tools.addWidget(QLabel("Background", objectName="secondary"))
        tools.addWidget(self.slider)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(self.preview, 1)
        layout.addLayout(tools)

    def threshold(self) -> int:
        return 255 - self.slider.value()

    def choose(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, "Choose Signature Image", str(Path.home()), IMAGE_FILTER
        )
        if path:
            self.load(path)

    def load(self, path: str) -> bool:
        reader = QImageReader(path)
        reader.setAutoTransform(True)  # photos from phones carry their rotation separately
        size = reader.size()
        if max(size.width(), size.height()) > MAX_SOURCE_SIDE:
            limit = QSize(MAX_SOURCE_SIDE, MAX_SOURCE_SIDE)
            reader.setScaledSize(size.scaled(limit, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        if image.isNull():
            self._source = self._result = None
            self.slider.setEnabled(False)
            self.preview.set_image(None, f"Couldn't open {Path(path).name}.\nTry a PNG or JPG.")
            self.changed.emit()
            return False
        self._source = image
        with QSignalBlocker(self.slider):
            self.slider.setValue(255 - suggested_threshold(image))
        self.slider.setEnabled(True)
        self._process()
        return True

    def has_signature(self) -> bool:
        return self._result is not None

    def signature_image(self) -> QImage | None:
        if self._timer.isActive():
            self._timer.stop()
            self._process()
        return self._result

    def _threshold_changed(self) -> None:
        self._timer.start()

    def _process(self) -> None:
        if self._source is None:
            return
        result = remove_background(self._source, self.threshold())
        bounds = ink_bounds(result)
        if bounds.isEmpty():
            self._result = None
            self.preview.set_image(None, "Nothing is left of the image.\nRemove less background.")
        else:
            self._result = result
            self.preview.set_image(result.copy(bounds))
        self.changed.emit()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if _image_path(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        if path := _image_path(event.mimeData()):
            event.acceptProposedAction()
            self.load(path)


class SignatureDialog(QDialog):
    """Add your signature: draw, type or upload one, or reuse a saved one.

    After acceptance, ``signature_png()`` holds the signature as an RGBA PNG with a transparent
    background, cropped to the ink with a small margin, at least about 600 pixels wide.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="signatureDialog")
        self.setWindowTitle("Add Signature")
        self.setMinimumWidth(580)
        self._png: bytes | None = None
        self._store = SignatureStore()

        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(IconLabel("signature", 22))
        header.addWidget(QLabel("Add your signature", objectName="signatureTitle"))
        header.addStretch(1)

        self._saved = SavedSignatures()
        self._saved.chosen.connect(self._use_saved)
        self._saved.delete_requested.connect(self._delete_saved)

        self._draw, self._type, self._upload = DrawPage(), TypePage(), UploadPage()
        self._stack = QStackedWidget()
        segments = QFrame(objectName="segmented")
        segments_layout = QHBoxLayout(segments)
        segments_layout.setContentsMargins(2, 2, 2, 2)
        segments_layout.setSpacing(2)
        self._tabs = QButtonGroup(self)
        pages = (("Draw", self._draw), ("Type", self._type), ("Upload", self._upload))
        for index, (title, page) in enumerate(pages):
            button = QToolButton(text=title, checkable=True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self._tabs.addButton(button, index)
            segments_layout.addWidget(button)
            self._stack.addWidget(page)
            page.changed.connect(self._update_buttons)
        self._tabs.button(0).setChecked(True)
        self._tabs.idClicked.connect(self._show_page)
        for page in (self._draw, self._type):
            page.ink.color_changed.connect(self._set_ink)

        self._save_box = QCheckBox("Save for later", checked=True)
        self._save_box.setToolTip("Keep this signature to reuse it with one click")
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self._accept_button = QPushButton("Add Signature", objectName="accentButton")
        self._accept_button.setDefault(True)
        self._accept_button.clicked.connect(self.accept)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self._save_box)
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self._accept_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addLayout(header)
        layout.addWidget(self._saved)
        layout.addWidget(segments)
        layout.addWidget(self._stack, 1)
        layout.addSpacing(2)
        layout.addLayout(buttons)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._saved.set_paths(self._store.list())
        self._draw.pad.setFocus()
        self._update_buttons()

    def signature_png(self) -> bytes | None:
        """The signature PNG once the dialog has been accepted, otherwise None."""
        return self._png

    @staticmethod
    def get_signature(parent: QWidget | None = None) -> bytes | None:
        """Ask for a signature; returns its PNG, or None if the dialog was cancelled."""
        dialog = SignatureDialog(parent)
        try:
            dialog.exec()
            return dialog.signature_png()
        finally:
            dialog.deleteLater()

    def accept(self) -> None:
        image = self._page().signature_image()
        png = encode_signature(image) if image is not None else None
        if png is None:
            return
        if self._save_box.isChecked():
            try:
                self._store.save(png)
            except OSError:
                log.warning("Couldn't save the signature for later", exc_info=True)
        self._finish(png)

    def reject(self) -> None:
        self._png = None
        super().reject()

    def _finish(self, png: bytes) -> None:
        self._png = png
        super().accept()

    def _page(self) -> _Page:
        return self._stack.currentWidget()

    def _show_page(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        focus = (self._draw.pad, self._type.name_edit, self._upload.choose_button)[index]
        focus.setFocus()
        self._update_buttons()

    def _update_buttons(self) -> None:
        self._accept_button.setEnabled(self._page().has_signature())

    def _set_ink(self, color: QColor) -> None:
        """Draw and Type share one ink color."""
        self._draw.set_ink(color)
        self._type.set_ink(color)

    def _use_saved(self, path: Path) -> None:
        try:
            png = path.read_bytes()
        except OSError:
            log.warning("Couldn't read saved signature %s", path, exc_info=True)
            self._saved.set_paths(self._store.list())
            return
        self._finish(png)

    def _delete_saved(self, path: Path) -> None:
        try:
            self._store.delete(path)
        except (OSError, ValueError):
            log.warning("Couldn't delete saved signature %s", path, exc_info=True)
        self._saved.set_paths(self._store.list())

    def _apply_theme(self) -> None:
        if shiboken6.isValid(self):
            self.setStyleSheet(STYLE.substitute(asdict(current_theme().colors)))
