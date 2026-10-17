"""Floating controls over the page view: the quick-tools pill and the page/zoom bar."""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.ui.theme import current_theme

PALETTE = (
    ("Yellow", (1.0, 0.84, 0.0)),
    ("Green", (0.2, 0.78, 0.35)),
    ("Blue", (0.0, 0.48, 1.0)),
    ("Pink", (1.0, 0.18, 0.57)),
    ("Red", (0.93, 0.18, 0.18)),
    ("Orange", (1.0, 0.58, 0.0)),
    ("Purple", (0.69, 0.32, 0.87)),
    ("Black", (0.0, 0.0, 0.0)),
)

# (tool, icon, tooltip, submenu of (tool, title))
QUICK_TOOLS = (
    ("select", "cursor", "Select text and objects (V)", ()),
    ("note", "note", "Add a comment (N)", ()),
    (
        "highlight",
        "highlight",
        "Highlight text (H)",
        (
            ("highlight", "Highlight"),
            ("underline", "Underline"),
            ("strikeout", "Strikethrough"),
            ("squiggly", "Squiggly underline"),
        ),
    ),
    (
        "ink",
        "draw",
        "Draw (D)",
        (
            ("ink", "Pen"),
            ("rect", "Rectangle"),
            ("ellipse", "Ellipse"),
            ("line", "Line"),
            ("arrow", "Arrow"),
        ),
    ),
    ("freetext", "text", "Add text (T)", ()),
    (
        "sign",
        "signature",
        "Fill & sign",
        (
            ("sign", "Add signature…"),
            ("mark-x", "Cross mark"),
            ("mark-check", "Check mark"),
            ("mark-dot", "Dot"),
            ("mark-box", "Box"),
            ("mark-line", "Line"),
        ),
    ),
    ("eraser", "eraser", "Erase comments and drawings (E)", ()),
    ("area", "snapshot", "Copy an area as an image", ()),
)


def _swatch(rgb: tuple[float, float, float], size: int = 16) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor.fromRgbF(*rgb))
    painter.setPen(QColor(0, 0, 0, 60))
    painter.drawEllipse(1, 1, size - 2, size - 2)
    painter.end()
    return QIcon(pixmap)


class _Floating(QFrame):
    """A rounded translucent pill that floats over the page view."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent, objectName="floatingBar")
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def _restyle(self) -> None:
        colors = current_theme().colors
        self.setStyleSheet(
            f"QFrame#floatingBar {{ background: {colors.surface};"
            f" border: 1px solid {colors.separator_strong}; border-radius: 12px; }}"
            f" QFrame#floatingBar QToolButton {{ border: none; border-radius: 7px; padding: 4px;"
            f" background: transparent; }}"
            f" QFrame#floatingBar QToolButton:hover {{ background: {colors.hover}; }}"
            f" QFrame#floatingBar QToolButton:checked {{ background: {colors.accent}; }}"
            f' QFrame#floatingBar QToolButton[popupMode="1"] {{ padding-right: 9px; }}'
            f" QFrame#floatingBar QToolButton::menu-button {{ border: none;"
            f" background: transparent; width: 9px; }}"
            f" QFrame#floatingBar QLineEdit {{ border: 1px solid {colors.separator_strong};"
            f" border-radius: 5px; padding: 1px 4px; background: {colors.window}; }}"
            f" QFrame#floatingBar QLabel {{ color: {colors.secondary}; }}"
        )


class QuickTools(_Floating):
    """Vertical tool pill at the top-right of the page view, like Acrobat's quick tools."""

    tool_selected = Signal(str)
    color_selected = Signal(tuple)
    signature_requested = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._buttons: dict[str, QToolButton] = {}
        self._current_kind: dict[str, str] = {}
        self._group = QButtonGroup(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 6, 5, 6)
        layout.setSpacing(3)
        for tool, icon, tip, submenu in QUICK_TOOLS:
            button = QToolButton(self, toolTip=tip, checkable=tool != "sign")
            button.setAccessibleName(tip.split(" (")[0])
            button.setIconSize(QSize(18, 18))
            button.setProperty("icon_name", icon)
            if submenu:
                menu = QMenu(button)
                for kind, title in submenu:
                    menu.addAction(title, lambda kind=kind, tool=tool: self._choose(tool, kind))
                button.setMenu(menu)
                button.setPopupMode(
                    QToolButton.ToolButtonPopupMode.InstantPopup
                    if tool == "sign"
                    else QToolButton.ToolButtonPopupMode.MenuButtonPopup
                )
            button.clicked.connect(lambda _checked=False, tool=tool: self._clicked(tool))
            if tool != "sign":
                self._group.addButton(button)
            layout.addWidget(button)
            self._buttons[tool] = button
        self._color = QToolButton(self, toolTip="Color")
        self._color.setAccessibleName("Color")
        self._color.setIconSize(QSize(16, 16))
        colors = QMenu(self._color)
        for name, rgb in PALETTE:
            colors.addAction(_swatch(rgb), name, lambda rgb=rgb: self._set_color(rgb))
        self._color.setMenu(colors)
        self._color.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._color.setIcon(_swatch(PALETTE[0][1]))
        layout.addWidget(self._color)
        self._buttons["select"].setChecked(True)
        current_theme().changed.connect(self._refresh_icons)
        self._refresh_icons()
        self.adjustSize()

    def set_active(self, tool: str) -> None:
        """Reflect the view's current tool."""
        for name, kinds in (
            ("highlight", ("highlight", "underline", "strikeout", "squiggly")),
            ("ink", ("ink", "rect", "ellipse", "line", "arrow")),
        ):
            if tool in kinds:
                self._current_kind[name] = tool
                tool = name
        button = self._buttons.get(tool)
        if button is not None and button.isCheckable():
            button.setChecked(True)
        elif tool not in self._buttons:
            self._group.setExclusive(False)
            for b in self._group.buttons():
                b.setChecked(False)
            self._group.setExclusive(True)

    def _clicked(self, tool: str) -> None:
        if tool == "sign":
            return
        self.tool_selected.emit(self._current_kind.get(tool, tool))

    def _choose(self, tool: str, kind: str) -> None:
        if kind == "sign":
            self.signature_requested.emit()
            return
        if tool != "sign":
            self._current_kind[tool] = kind
            self._buttons[tool].setChecked(True)
        self.tool_selected.emit(kind)

    def _set_color(self, rgb: tuple[float, float, float]) -> None:
        self._color.setIcon(_swatch(rgb))
        self.color_selected.emit(rgb)

    def _refresh_icons(self) -> None:
        theme = current_theme()
        for button in self._buttons.values():
            button.setIcon(theme.icon(button.property("icon_name")))


class ZoomBar(_Floating):
    """Bottom-right bar: page number, previous/next, rotate, fit, zoom out/in."""

    page_requested = Signal(int)
    previous_requested = Signal()
    next_requested = Signal()
    rotate_requested = Signal()
    fit_requested = Signal(str)
    zoom_in_requested = Signal()
    zoom_out_requested = Signal()
    zoom_requested = Signal(float)
    zoom_tool_requested = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(2)
        self._page = QLineEdit(self, alignment=Qt.AlignmentFlag.AlignCenter)
        self._page.setAccessibleName("Page number")
        self._page.setFixedWidth(46)
        self._page.setMaxLength(24)
        self._page.setToolTip("Type a page number or label and press Enter")
        self._page.returnPressed.connect(self._jump)
        self._labels: list[str] = []
        self._count = QLabel("/ 0", self)
        self._buttons: list[tuple[QToolButton, str]] = []
        layout.addWidget(self._page)
        layout.addWidget(self._count)
        for icon, tip, signal in (
            ("chevron-left", "Previous page", self.previous_requested),
            ("chevron-right", "Next page", self.next_requested),
            ("rotate-right", "Rotate page clockwise", self.rotate_requested),
        ):
            layout.addWidget(self._button(icon, tip, signal.emit))
        self._display = self._button("page-layout", "Page display", lambda: None)
        self._display.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._display.hide()
        layout.addWidget(self._display)
        self._fit = self._button("fit-width", "Fit width / fit page", self._toggle_fit)
        layout.addWidget(self._fit)
        layout.addWidget(
            self._button("zoom-out", "Zoom out (Ctrl+-)", self.zoom_out_requested.emit)
        )
        self._zoom = QToolButton(self, text="100%", toolTip="Zoom")
        self._zoom.setAccessibleName("Zoom")
        self._zoom.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        presets = QMenu(self._zoom)
        for percent in (50, 75, 100, 125, 150, 200, 300, 400):
            presets.addAction(f"{percent}%", lambda p=percent: self.zoom_requested.emit(p / 100))
        presets.addSeparator()
        presets.addAction("Fit Width", lambda: self.fit_requested.emit("width"))
        presets.addAction("Fit Page", lambda: self.fit_requested.emit("page"))
        presets.addSeparator()
        presets.addAction("Zoom In on an Area", self.zoom_tool_requested.emit)
        self._zoom.setMenu(presets)
        layout.addWidget(self._zoom)
        layout.addWidget(self._button("zoom-in", "Zoom in (Ctrl+=)", self.zoom_in_requested.emit))
        self._fit_mode = "width"
        current_theme().changed.connect(self._refresh_icons)
        self.adjustSize()

    def set_page(self, index: int, count: int, label: str = "") -> None:
        """Show the page number, or its label with the number beside it, e.g. "iv (4 / 120)"."""
        labelled = bool(label) and label != str(index + 1)
        if not self._page.hasFocus():
            self._page.setText(label if labelled else str(index + 1))
        self._count.setText(f"({index + 1} / {count})" if labelled else f"/ {count}")

    def set_labels(self, labels: list[str]) -> None:
        """The page labels, so that typing "iv" goes to the page labelled iv."""
        self._labels = labels

    def set_zoom(self, zoom: float, fit: str) -> None:
        self._zoom.setText(f"{round(zoom * 100)}%")
        self._fit_mode = fit

    def set_display_menu(self, menu: QMenu) -> None:
        """Give the bar a page display button (layout, scrolling, page colors…)."""
        self._display.setMenu(menu)
        self._display.show()
        self.adjustSize()

    def focus_page(self) -> None:
        """Put the cursor in the page number field, ready to type a page to go to."""
        self._page.setFocus()
        self._page.selectAll()

    def _jump(self) -> None:
        text = self._page.text().strip()
        if text in self._labels:
            self.page_requested.emit(self._labels.index(text))
        elif text.isdigit():
            self.page_requested.emit(int(text) - 1)
        self._page.clearFocus()

    def _toggle_fit(self) -> None:
        self.fit_requested.emit("page" if self._fit_mode == "width" else "width")

    def _button(self, icon: str, tip: str, slot) -> QToolButton:
        button = QToolButton(self, toolTip=tip)
        button.setAccessibleName(tip.split(" (")[0])
        button.setIconSize(QSize(16, 16))
        button.setIcon(current_theme().icon(icon))
        button.clicked.connect(slot)
        self._buttons.append((button, icon))
        return button

    def _refresh_icons(self) -> None:
        for button, icon in self._buttons:
            button.setIcon(current_theme().icon(icon))
