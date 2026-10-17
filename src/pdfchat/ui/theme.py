"""Look and feel: an Apple-inspired light and dark theme on top of Qt's Fusion style.

Fusion renders the same everywhere, so one palette and style sheet give a consistent, quiet
look on Windows, macOS and Linux. The theme follows the system's light/dark setting live.
"""

import os
import sys
from dataclasses import asdict, dataclass
from string import Template

from PySide6.QtCore import QByteArray, QObject, Qt, Signal
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from pdfchat.core.paths import cache_dir
from pdfchat.ui.icons import ICONS


@dataclass(frozen=True)
class Colors:
    window: str
    sidebar: str
    canvas: str
    surface: str
    text: str
    secondary: str
    separator: str
    separator_strong: str
    hover: str
    pressed: str
    hover_surface: str
    accent: str
    accent_hover: str
    accent_text: str
    segment_track: str
    segment_on: str
    scrollbar: str
    scrollbar_hover: str
    toast_background: str
    toast_text: str
    page_shadow: str


# Translucent values use Qt's rgba() with alpha 0-255.
LIGHT = Colors(
    window="#f5f5f7",
    sidebar="#eeeef1",
    canvas="#e3e3e8",
    surface="#ffffff",
    text="#1d1d1f",
    secondary="#6e6e73",
    separator="rgba(0, 0, 0, 23)",
    separator_strong="rgba(0, 0, 0, 41)",
    hover="rgba(0, 0, 0, 14)",
    pressed="rgba(0, 0, 0, 26)",
    hover_surface="#f7f7f9",
    accent="#007aff",
    accent_hover="#1a88ff",
    accent_text="#ffffff",
    segment_track="rgba(0, 0, 0, 15)",
    segment_on="#ffffff",
    scrollbar="rgba(0, 0, 0, 71)",
    scrollbar_hover="rgba(0, 0, 0, 115)",
    toast_background="rgba(29, 29, 31, 224)",
    toast_text="#ffffff",
    page_shadow="#000000",
)

DARK = Colors(
    window="#2a2a2d",
    sidebar="#232326",
    canvas="#19191b",
    surface="#1c1c1e",
    text="#f5f5f7",
    secondary="#98989f",
    separator="rgba(255, 255, 255, 23)",
    separator_strong="rgba(255, 255, 255, 41)",
    hover="rgba(255, 255, 255, 18)",
    pressed="rgba(255, 255, 255, 33)",
    hover_surface="#252528",
    accent="#0a84ff",
    accent_hover="#3395ff",
    accent_text="#ffffff",
    segment_track="rgba(255, 255, 255, 18)",
    segment_on="#48484c",
    scrollbar="rgba(255, 255, 255, 77)",
    scrollbar_hover="rgba(255, 255, 255, 122)",
    toast_background="rgba(245, 245, 247, 235)",
    toast_text="#1d1d1f",
    page_shadow="#000000",
)

STYLE_SHEET = Template("""
QMainWindow, QDialog, QMessageBox { background: $window; }
QMainWindow::separator { background: $separator; width: 1px; height: 1px; }
QToolTip {
    background: $surface; color: $text; border: 1px solid $separator;
    border-radius: 6px; padding: 4px 8px;
}

QToolBar#toolbar {
    background: $window; border: none; border-bottom: 1px solid $separator;
    padding: 6px 10px; spacing: 4px;
}
QToolBar QToolButton {
    background: transparent; border: none; border-radius: 7px; padding: 5px; color: $text;
}
QToolBar QToolButton:hover { background: $hover; }
QToolBar QToolButton:pressed, QToolBar QToolButton:checked { background: $pressed; }
QToolButton::menu-indicator { image: none; width: 0px; }
QLabel#pageLabel { color: $secondary; padding: 0px 8px; }

QTabWidget::pane { border: none; }
QTabBar { background: $window; qproperty-drawBase: 0; }
QTabBar::tab {
    background: transparent; color: $secondary; border: 1px solid transparent;
    border-radius: 7px; padding: 5px 6px 5px 12px; margin: 5px 3px 6px 0px;
    min-width: 90px; max-width: 240px;
}
QTabBar::tab:first { margin-left: 8px; }
QTabBar::tab:hover { background: $hover; color: $text; }
QTabBar::tab:selected { background: $surface; color: $text; border-color: $separator; }
QToolButton#tabClose { background: transparent; border: none; border-radius: 4px; padding: 2px; }
QToolButton#tabClose:hover { background: $pressed; }

QDockWidget { border: none; }
QFrame#panel { background: $sidebar; border: none; }
QFrame#segmented { background: $segment_track; border-radius: 8px; }
QFrame#segmented QToolButton {
    background: transparent; border: none; border-radius: 6px; padding: 4px 8px;
    color: $secondary;
}
QFrame#segmented QToolButton:hover { color: $text; }
QFrame#segmented QToolButton:checked { background: $segment_on; color: $text; }
QLabel#placeholderTitle { font-weight: 600; color: $text; }
QLabel#secondary { color: $secondary; }

QFrame#emptyState { background: $canvas; }
QLabel#emptyTitle { font-size: 17pt; font-weight: 600; color: $text; }
QLabel#sectionHeader { color: $secondary; font-weight: 600; }
QPushButton#accentButton {
    background: $accent; color: $accent_text; border: none; border-radius: 8px;
    padding: 8px 22px; font-weight: 600;
}
QPushButton#accentButton:hover { background: $accent_hover; }
QPushButton#recentItem {
    background: transparent; border: none; color: $accent; padding: 3px 6px;
}
QPushButton#recentItem:hover { text-decoration: underline; }

QScrollArea { background: transparent; border: none; }
QScrollBar:vertical { background: transparent; width: 12px; margin: 3px 2px 3px 2px; }
QScrollBar::handle:vertical { background: $scrollbar; border-radius: 4px; min-height: 36px; }
QScrollBar::handle:vertical:hover { background: $scrollbar_hover; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 2px 3px 2px 3px; }
QScrollBar::handle:horizontal { background: $scrollbar; border-radius: 4px; min-width: 36px; }
QScrollBar::handle:horizontal:hover { background: $scrollbar_hover; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0px; height: 0px; border: none; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }

QMenu {
    background: $surface; color: $text; border: 1px solid $separator;
    border-radius: 9px; padding: 5px;
}
QMenu::item { background: transparent; padding: 5px 26px 5px 12px; border-radius: 5px; }
QMenu::item:selected { background: $accent; color: $accent_text; }
QMenu::item:disabled { color: $secondary; }
QMenu::separator { height: 1px; background: $separator; margin: 4px 8px; }

QPushButton {
    background: $surface; color: $text; border: 1px solid $separator_strong;
    border-radius: 7px; padding: 6px 16px;
}
QPushButton:hover { background: $hover_surface; }
QPushButton:pressed { background: $pressed; }
QPushButton:disabled { color: $secondary; background: transparent; border-color: $separator; }
QCheckBox::indicator, QAbstractItemView::indicator, QRadioButton::indicator {
    width: 14px; height: 14px; border: 1px solid $separator_strong; background: $surface;
}
QCheckBox::indicator, QAbstractItemView::indicator { border-radius: 4px; }
QRadioButton::indicator { border-radius: 8px; }
QCheckBox::indicator:hover, QAbstractItemView::indicator:hover,
QRadioButton::indicator:hover { border-color: $accent; }
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked {
    background: $accent; border-color: $accent; image: url($check_mark);
}
QCheckBox::indicator:indeterminate, QAbstractItemView::indicator:indeterminate {
    background: $accent; border-color: $accent; image: url($dash_mark);
}
QRadioButton::indicator:checked {
    background: $accent; border-color: $accent; image: url($dot_mark);
}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled { background: $hover; }
QPushButton#accentButton:disabled { background: $pressed; color: $secondary; }
QLineEdit {
    background: $surface; color: $text; border: 1px solid $separator_strong;
    border-radius: 7px; padding: 5px 8px; selection-background-color: $accent;
}
QLineEdit:focus { border: 1px solid $accent; }
QLabel#toast {
    background: $toast_background; color: $toast_text; border-radius: 10px; padding: 7px 14px;
}
""")


def _solid(value: str, fallback: str) -> QColor:
    """QPalette needs solid colors; translucent style-sheet tokens map to a fallback."""
    return QColor(fallback if value.startswith("rgba") else value)


def build_palette(colors: Colors, dark: bool) -> QPalette:
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: colors.window,
        QPalette.ColorRole.WindowText: colors.text,
        QPalette.ColorRole.Base: colors.surface,
        QPalette.ColorRole.AlternateBase: colors.sidebar,
        QPalette.ColorRole.Text: colors.text,
        QPalette.ColorRole.Button: colors.surface if not dark else "#3a3a3c",
        QPalette.ColorRole.ButtonText: colors.text,
        QPalette.ColorRole.Highlight: colors.accent,
        QPalette.ColorRole.HighlightedText: colors.accent_text,
        QPalette.ColorRole.Accent: colors.accent,
        QPalette.ColorRole.Link: colors.accent,
        QPalette.ColorRole.PlaceholderText: colors.secondary,
        QPalette.ColorRole.ToolTipBase: colors.surface,
        QPalette.ColorRole.ToolTipText: colors.text,
        QPalette.ColorRole.Light: colors.surface,
        QPalette.ColorRole.Midlight: colors.window,
        QPalette.ColorRole.Mid: "#d2d2d7" if not dark else "#48484a",
        QPalette.ColorRole.Dark: "#a1a1a6" if not dark else "#636366",
        QPalette.ColorRole.Shadow: "#8e8e93" if not dark else "#000000",
    }
    for role, value in roles.items():
        palette.setColor(role, _solid(value, colors.secondary))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(colors.secondary))
    return palette


class Theme(QObject):
    """Owns the palette and style sheet and renders themed icons; emits ``changed``."""

    changed = Signal()

    def __init__(self, app: QApplication) -> None:
        super().__init__(app)
        self.app = app
        self.dark = False
        self.colors = LIGHT
        self.mode = "system"
        app.setStyle("Fusion")
        _use_modern_font(app)
        app.styleHints().colorSchemeChanged.connect(self.apply)
        self.apply()

    def set_mode(self, mode: str) -> None:
        """``"system"`` (follow the system's light or dark setting), ``"light"`` or ``"dark"``."""
        if mode != self.mode:
            self.mode = mode
            self.apply()

    def apply(self, *_args: object) -> None:
        override = os.environ.get("PDFCHAT_THEME", "").lower() or self.mode
        system_dark = self.app.styleHints().colorScheme() == Qt.ColorScheme.Dark
        self.dark = override == "dark" or (override != "light" and system_dark)
        self.colors = DARK if self.dark else LIGHT
        if sys.platform == "darwin":  # honor the user's macOS accent color
            accent = QGuiApplication.palette().color(QPalette.ColorRole.Accent)
            if accent.isValid():
                self.colors = _with_accent(self.colors, accent)
        self.app.setPalette(build_palette(self.colors, self.dark))
        self.app.setStyleSheet(STYLE_SHEET.substitute(asdict(self.colors), **_marks()))
        self.changed.emit()

    def icon(self, name: str) -> QIcon:
        icon = QIcon()
        for size in (16, 18, 20, 24, 32, 36, 40, 48):
            icon.addPixmap(self._render(name, size, self.colors.text))
            icon.addPixmap(self._render(name, size, self.colors.secondary), QIcon.Mode.Disabled)
        return icon

    def pixmap(
        self, name: str, size: int, ratio: float = 1.0, *, secondary: bool = True
    ) -> QPixmap:
        color = self.colors.secondary if secondary else self.colors.text
        pixmap = self._render(name, round(size * ratio), color)
        pixmap.setDevicePixelRatio(ratio)
        return pixmap

    @staticmethod
    def _render(name: str, size: int, color: str) -> QPixmap:
        svg = ICONS[name].replace("currentColor", QColor(color).name())
        renderer = QSvgRenderer(QByteArray(svg.encode()))
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()
        return pixmap


MARKS = {
    "check_mark": '<path d="M6 12.5l4 4 8-9" stroke-width="2.6"/>',
    "dash_mark": '<path d="M7 12h10" stroke-width="2.6"/>',
    "dot_mark": '<circle cx="12" cy="12" r="4" fill="#ffffff" stroke="none"/>',
}
"""White marks drawn on checked boxes and radio buttons (style sheets need image files)."""


def _marks() -> dict[str, str]:
    """Write the check, dash and dot images once and return their paths for the style sheet."""
    folder = cache_dir() / "theme"
    paths = {}
    for name, body in MARKS.items():
        path = folder / f"{name}.svg"
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="#ffffff" stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
        )
        try:
            if not path.is_file() or path.read_text(encoding="utf-8") != svg:
                folder.mkdir(parents=True, exist_ok=True)
                path.write_text(svg, encoding="utf-8")
        except OSError:  # no writable cache: checked boxes still show the accent color
            pass
        paths[name] = path.as_posix()
    return paths


def _with_accent(colors: Colors, accent: QColor) -> Colors:
    values = asdict(colors)
    values["accent"] = accent.name()
    values["accent_hover"] = accent.lighter(112).name()
    return Colors(**values)


UI_FONTS = {
    "win32": ["Segoe UI Variable Text", "Segoe UI"],
    "linux": ["Inter", "Cantarell", "Noto Sans", "Ubuntu", "DejaVu Sans"],
}
"""Preferred UI fonts per platform, best first. macOS keeps its system font (SF Pro)."""


def _use_modern_font(app: QApplication) -> None:
    font = app.font()
    available = set(QFontDatabase.families())
    preferred = [family for family in UI_FONTS.get(sys.platform, []) if family in available]
    if preferred:
        font.setFamilies(preferred)
    if sys.platform == "win32":
        font.setPointSizeF(max(font.pointSizeF(), 10.0))
    app.setFont(font)


_theme: Theme | None = None


def current_theme() -> Theme:
    """The theme of the running QApplication, installed on first use."""
    global _theme
    app = QApplication.instance()
    if _theme is None or _theme.app is not app:
        _theme = Theme(app)
    return _theme
