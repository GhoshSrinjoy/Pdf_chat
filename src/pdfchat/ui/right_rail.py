"""The right-hand rail of panel buttons (AI chat, comments, bookmarks, pages, search…)."""

from PySide6.QtCore import QSize, Signal
from PySide6.QtWidgets import QFrame, QToolButton, QVBoxLayout, QWidget

from pdfchat.ui.theme import current_theme

RAIL = (
    ("chat", "sparkles", "AI Assistant"),
    ("comments", "note", "Comments"),
    ("bookmarks", "bookmark", "Bookmarks"),
    ("pages", "thumbnails", "Pages"),
    ("search", "search", "Search"),
    ("attachments", "link", "Attachments"),
)


class RightRail(QFrame):
    panel_toggled = Signal(str)
    """The panel to show, or "" when the user closed the open one."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="rightRail")
        self._buttons: dict[str, QToolButton] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 10, 6, 10)
        layout.setSpacing(6)
        for name, icon, title in RAIL:
            button = QToolButton(toolTip=title, checkable=True)
            button.setAccessibleName(title)
            button.setIconSize(QSize(18, 18))
            button.setProperty("icon_name", icon)
            button.clicked.connect(lambda checked, name=name: self._clicked(name, checked))
            layout.addWidget(button)
            self._buttons[name] = button
        layout.addStretch(1)
        self.setFixedWidth(46)
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def set_active(self, name: str) -> None:
        for key, button in self._buttons.items():
            button.setChecked(key == name)

    def _clicked(self, name: str, checked: bool) -> None:
        self.set_active(name if checked else "")
        self.panel_toggled.emit(name if checked else "")

    def _restyle(self) -> None:
        theme = current_theme()
        colors = theme.colors
        for button in self._buttons.values():
            button.setIcon(theme.icon(button.property("icon_name")))
        self.setStyleSheet(
            f"QFrame#rightRail {{ background: {colors.window};"
            f" border-left: 1px solid {colors.separator}; }}"
            f" QFrame#rightRail QToolButton {{ border: none; border-radius: 8px; padding: 6px;"
            f" background: transparent; }}"
            f" QFrame#rightRail QToolButton:hover {{ background: {colors.hover}; }}"
            f" QFrame#rightRail QToolButton:checked {{ background: {colors.pressed}; }}"
        )
