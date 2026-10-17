"""Measure distances, perimeters and areas on the page, at a drawing scale of your choosing."""

import math
from dataclasses import asdict, dataclass
from itertools import pairwise
from string import Template

import shiboken6
from PySide6.QtCore import QEvent, QLocale, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, Rect
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

Point = tuple[float, float]

POINTS_PER_UNIT = {
    "pt": 1.0, "in": 72.0, "ft": 864.0, "yd": 2592.0, "mi": 4_561_920.0,
    "mm": 72 / 25.4, "cm": 72 / 2.54, "m": 72 / 0.0254, "km": 72_000 / 0.0254,
}  # fmt: skip
PAGE_UNITS = ("pt", "in", "mm", "cm")
REAL_UNITS = ("pt", "in", "ft", "yd", "mi", "mm", "cm", "m", "km")
MODES = (
    ("distance", "Distance", "line"),
    ("perimeter", "Perimeter", "draw"),
    ("area", "Area", "shape"),
)
INK = (0.0, 0.48, 1.0)
"""Color of measurements added to the page."""
VERTEX, DOT, DOT_SPACING = 4.0, 1.4, 5.0
"""Sizes (in points) of the marks that preview a measurement on the page."""
MAX_DOTS = 400
SAME_POINT = 0.5
"""Clicks closer than this (in points) to the previous one count as the same point."""
TYPING = (QLineEdit, QAbstractSpinBox, QComboBox, QPlainTextEdit, QTextEdit)

STYLE_SHEET = Template("""
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QToolButton#measureMode {
    border: 1px solid $separator; border-radius: 8px; padding: 6px 4px; background: $surface;
}
QToolButton#measureMode:hover { background: $hover_surface; }
QToolButton#measureMode:checked {
    background: $accent; color: $accent_text; border: 1px solid $accent;
}
QListWidget#measureResults {
    background: $surface; border: 1px solid $separator; border-radius: 8px; padding: 2px;
}
QListWidget#measureResults::item { padding: 5px 6px; border-radius: 5px; }
QListWidget#measureResults::item:selected { background: $accent; color: $accent_text; }
""")


@dataclass(frozen=True)
class Scale:
    """``page_value`` ``page_unit`` on paper stands for ``real_value`` ``real_unit``."""

    page_value: float = 1.0
    page_unit: str = "in"
    real_value: float = 1.0
    real_unit: str = "in"

    def per_point(self) -> float:
        """Real units per PDF point."""
        return self.real_value / (self.page_value * POINTS_PER_UNIT[self.page_unit])

    def length(self, points: float) -> float:
        return points * self.per_point()

    def area(self, square_points: float) -> float:
        return square_points * self.per_point() ** 2

    def __str__(self) -> str:
        return (
            f"{_number(self.page_value)} {self.page_unit} = "
            f"{_number(self.real_value)} {self.real_unit}"
        )

    def encode(self) -> str:
        return f"{self.page_value}|{self.page_unit}|{self.real_value}|{self.real_unit}"

    @classmethod
    def decode(cls, text: object) -> "Scale":
        """A scale saved by :meth:`encode`, or 1:1 when ``text`` isn't one."""
        try:
            page_value, page_unit, real_value, real_unit = str(text).split("|")
            scale = cls(float(page_value), page_unit, float(real_value), real_unit)
        except ValueError:
            return cls()
        valid = (
            scale.page_unit in PAGE_UNITS
            and scale.real_unit in REAL_UNITS
            and scale.page_value > 0
            and scale.real_value > 0
        )
        return scale if valid else cls()


@dataclass(frozen=True)
class Measurement:
    kind: str
    """"distance", "perimeter" (an open path) or "area" (a closed polygon)."""
    page: int
    points: tuple[Point, ...]

    def size(self) -> float:
        """The length in points, or for an area, square points."""
        return polygon_area(self.points) if self.kind == "area" else path_length(self.points)

    def describe(self, scale: Scale) -> str:
        if self.kind == "area":
            return f"Area: {_number(scale.area(self.size()), 2)} sq {scale.real_unit}"
        return f"{self.kind.title()}: {_number(scale.length(self.size()), 2)} {scale.real_unit}"


def path_length(points: tuple[Point, ...] | list[Point]) -> float:
    return sum(math.dist(a, b) for a, b in pairwise(points))


def polygon_area(points: tuple[Point, ...] | list[Point]) -> float:
    """The area enclosed by the polygon through ``points`` (the shoelace formula)."""
    if len(points) < 3:
        return 0.0
    twice = sum(
        x0 * y1 - x1 * y0
        for (x0, y0), (x1, y1) in zip(points, [*points[1:], points[0]], strict=True)
    )
    return abs(twice) / 2


def preview_marks(points: list[Point] | tuple[Point, ...], closed: bool) -> list[Rect]:
    """Small squares that draw a measurement over the page: one per corner, and a dotted
    line along each side (the host's overlays can only draw rectangles)."""
    marks = [(x - VERTEX / 2, y - VERTEX / 2, x + VERTEX / 2, y + VERTEX / 2) for x, y in points]
    sides = list(pairwise(points))
    if closed and len(points) > 2:
        sides.append((points[-1], points[0]))
    budget = MAX_DOTS
    for (x0, y0), (x1, y1) in sides:
        count = min(int(math.dist((x0, y0), (x1, y1)) / DOT_SPACING), budget)
        budget -= count
        for step in range(1, count):
            x = x0 + (x1 - x0) * step / count
            y = y0 + (y1 - y0) * step / count
            marks.append((x - DOT / 2, y - DOT / 2, x + DOT / 2, y + DOT / 2))
    return marks


def _number(value: float, decimals: int | None = None) -> str:
    """``value`` written the user's way (1,234.50 or 1.234,50); without ``decimals``, as
    briefly as it allows."""
    locale = QLocale()
    if decimals is not None:
        return locale.toString(float(value), "f", decimals)
    locale.setNumberOptions(QLocale.NumberOption.OmitGroupSeparator)
    return locale.toString(float(value), "g", 10)


class _NumberBox(QDoubleSpinBox):
    """A number field that shows 1 or 0.125 rather than 1.000 or 0.125."""

    def textFromValue(self, value: float) -> str:
        return _number(value)


class MeasurePanel(ToolPanel):
    """Choose what to measure, then click on the page."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        settings = open_settings()
        self.scale = Scale.decode(settings.value("measure/scale", ""))
        self.mode: str | None = None
        self.points: list[Point] = []
        self.page: int | None = None
        self.results: list[Measurement] = []
        self._token = 0
        self._waiting = False
        self._filtering = False
        self._doc_id: int | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)

        layout.addWidget(QLabel("MEASURE", objectName="toolSection"))
        modes = QHBoxLayout()
        modes.setSpacing(6)
        self.mode_buttons: dict[str, QToolButton] = {}
        for mode, title, _icon in MODES:
            button = QToolButton(text=title, objectName="measureMode", checkable=True)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIconSize(QSize(20, 20))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda checked, mode=mode: self._mode_clicked(mode, checked))
            self.mode_buttons[mode] = button
            modes.addWidget(button)
        layout.addLayout(modes)
        self.hint = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.hint)
        progress = QHBoxLayout()
        self.finish_button = QPushButton("Finish")
        self.finish_button.clicked.connect(self.finish)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel)
        progress.addWidget(self.finish_button)
        progress.addWidget(self.cancel_button)
        progress.addStretch(1)
        layout.addLayout(progress)

        layout.addSpacing(8)
        layout.addWidget(QLabel("SCALE", objectName="toolSection"))
        row = QHBoxLayout()
        row.setSpacing(4)
        self.page_value = self._number_box(self.scale.page_value)
        self.page_unit = self._unit_box(PAGE_UNITS, self.scale.page_unit)
        self.real_value = self._number_box(self.scale.real_value)
        self.real_unit = self._unit_box(REAL_UNITS, self.scale.real_unit)
        for widget in (self.page_value, self.page_unit, QLabel("="), self.real_value,
                       self.real_unit):  # fmt: skip
            row.addWidget(widget)
        layout.addLayout(row)
        self.annotate_box = QCheckBox("Add measurements to the page as comments")
        self.annotate_box.setChecked(settings.value("measure/annotate", False, type=bool))
        self.annotate_box.toggled.connect(
            lambda on: open_settings().setValue("measure/annotate", on)
        )
        layout.addWidget(self.annotate_box)

        layout.addSpacing(8)
        layout.addWidget(QLabel("RESULTS", objectName="toolSection"))
        self.result_list = QListWidget(objectName="measureResults")
        self.result_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.result_list.currentRowChanged.connect(self._result_selected)
        layout.addWidget(self.result_list, 1)
        actions = QHBoxLayout()
        self.copy_button = QPushButton("Copy")
        self.copy_button.setToolTip("Copy the selected measurements, or all when none is selected")
        self.copy_button.clicked.connect(self.copy_results)
        self.add_button = QPushButton("Add to Page")
        self.add_button.setToolTip("Add the selected measurement to the page as a comment")
        self.add_button.clicked.connect(self.annotate_selected)
        self.clear_button = QPushButton("Clear")
        self.clear_button.clicked.connect(self.clear_results)
        for button in (self.copy_button, self.add_button, self.clear_button):
            actions.addWidget(button)
        layout.addLayout(actions)

        for widget in (self.page_value, self.real_value):
            widget.valueChanged.connect(self._scale_changed)
        for widget in (self.page_unit, self.real_unit):
            widget.currentTextChanged.connect(self._scale_changed)
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._update()

    # Measuring

    def start(self, mode: str) -> None:
        """Begin a new measurement of ``mode`` ("distance", "perimeter" or "area")."""
        if self.host.document() is None:
            self.mode_buttons[mode].setChecked(False)
            return
        self.mode = mode
        self.points = []
        self.page = None
        for name, button in self.mode_buttons.items():
            button.setChecked(name == mode)
        self._watch_keys(True)
        self._show_selected()  # the last result stays visible until the next click
        self._request()
        self._update()

    def finish(self) -> None:
        """Complete the perimeter or area being drawn."""
        if self.mode is None or self.page is None:
            return
        needed = 3 if self.mode == "area" else 2
        if len(self.points) < needed:
            self.host.show_message(f"Click at least {needed} points to measure this.")
            return
        self._record(Measurement(self.mode, self.page, tuple(self.points)))
        self.start(self.mode)  # ready for the next one, like Acrobat's measuring tools

    def cancel(self) -> None:
        """Stop measuring and drop the measurement in progress."""
        self.mode = None
        self.points = []
        self.page = None
        for button in self.mode_buttons.values():
            button.setChecked(False)
        self._watch_keys(False)
        self._stop_waiting()
        self._show_selected()
        self._update()

    def _mode_clicked(self, mode: str, checked: bool) -> None:
        if checked:
            self.start(mode)
        else:
            self.cancel()

    def _request(self) -> None:
        self._token += 1
        token = self._token
        self._waiting = True
        self.host.request_point(
            self._prompt(), lambda page, point: self._clicked(token, page, point)
        )

    def _clicked(self, token: int, page: int, point: Point) -> None:
        if token != self._token or self.mode is None or not shiboken6.isValid(self):
            return
        self._waiting = False
        point = (float(point[0]), float(point[1]))
        if self.page is not None and page != self.page:
            self.host.show_message("A measurement stays on one page; starting again here.")
            self.points = []
        self.page = page
        if not self.points or math.dist(point, self.points[-1]) > SAME_POINT:
            self.points.append(point)
        if self.mode == "distance" and len(self.points) == 2:
            self._record(Measurement("distance", page, tuple(self.points)))
            self.start("distance")
            return
        self.host.set_overlays({page: preview_marks(self.points, self.mode == "area")})
        self._request()
        self._update()

    def _record(self, measurement: Measurement) -> None:
        self.results.append(measurement)
        item = QListWidgetItem(self._label(measurement))
        self.result_list.addItem(item)
        self.result_list.setCurrentItem(item)
        if self.annotate_box.isChecked():
            self.annotate(measurement)

    # Results

    def annotate(self, measurement: Measurement) -> None:
        """Add ``measurement`` to the page: a line, or the outline drawn in ink, with the
        value as its comment."""
        info = self.host.document()
        if info is None:
            return
        points = list(measurement.points)
        if measurement.kind == "distance":
            shape = {"kind": "line", "point": points[0], "end": points[1]}
        else:
            stroke = [*points, points[0]] if measurement.kind == "area" else points
            shape = {"kind": "ink", "strokes": [stroke]}
        self.host.apply_edit(
            self.host.engine.run(
                info.doc_id, "annots.add", page=measurement.page,
                text=measurement.describe(self.scale), color=INK, width=1.0, **shape,
            )
        )  # fmt: skip

    def annotate_selected(self) -> None:
        for measurement in self._selected():
            self.annotate(measurement)

    def copy_results(self) -> None:
        """Copy the selected results (or all of them) as text."""
        chosen = self._selected() or self.results
        if chosen:
            QGuiApplication.clipboard().setText("\n".join(self._label(m) for m in chosen))
            self.host.show_message(
                "Copied the measurement" if len(chosen) == 1 else "Copied the measurements"
            )

    def clear_results(self) -> None:
        self.results = []
        self.result_list.clear()
        self._show_selected()

    def _selected(self) -> list[Measurement]:
        rows = sorted(index.row() for index in self.result_list.selectedIndexes())
        return [self.results[row] for row in rows if 0 <= row < len(self.results)]

    def _result_selected(self, row: int) -> None:
        if self.points:
            return  # don't hide the measurement being drawn
        if 0 <= row < len(self.results):
            self.host.go_to_page(self.results[row].page)
        self._show_selected()

    def _show_selected(self) -> None:
        row = self.result_list.currentRow()
        if 0 <= row < len(self.results) and not self.points:
            shown = self.results[row]
            closed = shown.kind == "area"
            self.host.set_overlays({shown.page: preview_marks(shown.points, closed)})
        elif not self.points:
            self.host.set_overlays({})

    def _label(self, measurement: Measurement) -> str:
        return f"{measurement.describe(self.scale)} · page {measurement.page + 1}"

    # Scale

    def _scale_changed(self, *_args: object) -> None:
        self.scale = Scale(
            self.page_value.value() or 1.0,
            self.page_unit.currentText(),
            self.real_value.value() or 1.0,
            self.real_unit.currentText(),
        )
        open_settings().setValue("measure/scale", self.scale.encode())
        for row, measurement in enumerate(self.results):
            self.result_list.item(row).setText(self._label(measurement))
        self._update()

    def set_scale(self, scale: Scale) -> None:
        self.page_value.setValue(scale.page_value)
        self.page_unit.setCurrentText(scale.page_unit)
        self.real_value.setValue(scale.real_value)
        self.real_unit.setCurrentText(scale.real_unit)

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        doc_id = info.doc_id if info is not None else None
        if doc_id != self._doc_id:
            self._doc_id = doc_id
            self.cancel()
            self.clear_results()

    def deactivated(self) -> None:
        self.cancel()
        self.host.set_overlays({})

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """While measuring, Escape stops (the page view ends its own request too). While
        drawing a path, a double-click on the page or Enter finishes it: the page view
        swallows the second click of a double-click, so it can't report it."""
        if self.mode is None:
            return False
        kind = event.type()
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            QTimer.singleShot(0, self, self.cancel)
            return False
        if self.mode == "distance" or not self.points:
            return False
        if kind == QEvent.Type.MouseButtonDblClick and not self._owns(watched):
            QTimer.singleShot(0, self, self.finish)  # after the first click has been recorded
        elif (
            kind == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and not isinstance(watched, TYPING)
        ):
            self.finish()
            return True
        return False

    def _owns(self, watched: QObject) -> bool:
        return isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched))

    def _watch_keys(self, on: bool) -> None:
        app = QApplication.instance()
        if on and not self._filtering:
            app.installEventFilter(self)
        elif not on and self._filtering:
            app.removeEventFilter(self)
        self._filtering = on

    def _stop_waiting(self) -> None:
        """Forget the pending click and, where the host can, leave its picking mode."""
        self._token += 1
        if self._waiting:
            self._waiting = False
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")

    def _prompt(self) -> str:
        if self.mode == "distance":
            return "Click where it ends" if self.points else "Click where the distance starts"
        if self.mode == "perimeter":
            return "Click each point along the path; double-click or press Enter to finish"
        if self.mode == "area":
            return "Click each corner of the area; double-click or press Enter to finish"
        return "Choose what to measure, then click on the page."

    def _update(self) -> None:
        text = self._prompt()
        drawing = self.mode in ("perimeter", "area") and bool(self.points)
        if drawing:
            sofar = Measurement(self.mode, self.page or 0, tuple(self.points))
            value = sofar.describe(self.scale).split(": ", 1)[1]
            noun = "corner" if self.mode == "area" else "point"
            count = len(self.points)
            text += f".\n{count} {noun}{'s' if count != 1 else ''} · {value} so far"
        elif self.mode is not None:
            text += f". Scale {self.scale}."
        self.hint.setText(text)
        self.finish_button.setVisible(drawing)
        self.cancel_button.setVisible(self.mode is not None)

    def _number_box(self, value: float) -> QDoubleSpinBox:
        box = _NumberBox(decimals=4, minimum=0.0001, maximum=1_000_000.0, value=value)
        box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return box

    def _unit_box(self, units: tuple[str, ...], current: str) -> QComboBox:
        box = QComboBox()
        box.addItems(units)
        box.setCurrentText(current)
        return box

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors)))
        for mode, _title, icon in MODES:
            self.mode_buttons[mode].setIcon(theme.icon(icon))


TOOL = ToolSpec(
    "measure", "Measure", "line", "More",
    "Measure distances, perimeters and areas, at the scale of your drawing.",
    MeasurePanel, order=30,
)  # fmt: skip
