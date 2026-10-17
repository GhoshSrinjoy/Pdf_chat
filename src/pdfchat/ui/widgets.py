"""Small reusable widgets: themed icons, segmented panels, the empty state and toasts."""

from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import QPropertyAnimation, Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.ui.theme import current_theme


class IconLabel(QLabel):
    """A themed icon that redraws itself when the light/dark theme changes."""

    def __init__(self, name: str, size: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._name = name
        self._size = size
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        current_theme().changed.connect(self._refresh)
        self._refresh()

    def _refresh(self) -> None:
        if shiboken6.isValid(self):
            ratio = self.devicePixelRatioF()
            self.setPixmap(current_theme().pixmap(self._name, self._size, ratio))


def placeholder(icon: str, title: str, text: str) -> QWidget:
    """Centered icon, title and explanation for a panel that isn't built yet."""
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(18, 18, 18, 18)
    layout.setSpacing(8)
    layout.addStretch(1)
    layout.addWidget(IconLabel(icon, 30))
    heading = QLabel(title, objectName="placeholderTitle", alignment=Qt.AlignmentFlag.AlignCenter)
    layout.addWidget(heading)
    body = QLabel(text, objectName="secondary", alignment=Qt.AlignmentFlag.AlignCenter)
    body.setWordWrap(True)
    layout.addWidget(body)
    layout.addStretch(2)
    return widget


class SegmentedPanel(QFrame):
    """A side panel whose pages are picked with a macOS-style segmented control."""

    def __init__(self, pages: list[tuple[str, QWidget]], parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="panel")
        segments = QFrame(objectName="segmented")
        segments_layout = QHBoxLayout(segments)
        segments_layout.setContentsMargins(2, 2, 2, 2)
        segments_layout.setSpacing(2)
        self._stack = QStackedWidget()
        self._group = QButtonGroup(self)
        for index, (title, page) in enumerate(pages):
            button = QToolButton(text=title, checkable=True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self._group.addButton(button, index)
            segments_layout.addWidget(button)
            self._stack.addWidget(page)
        self._group.idClicked.connect(self._stack.setCurrentIndex)
        self._group.button(0).setChecked(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        layout.addWidget(segments)
        layout.addWidget(self._stack, 1)


class EmptyState(QFrame):
    """What the window shows with no document open: a call to action and recent files."""

    MAX_RECENT = 5

    def __init__(
        self,
        on_open: Callable[[], None],
        on_recent: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, objectName="emptyState")
        self._on_recent = on_recent
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addStretch(3)
        layout.addWidget(IconLabel("document", 64))
        layout.addSpacing(6)
        layout.addWidget(
            QLabel("Open a PDF", objectName="emptyTitle", alignment=Qt.AlignmentFlag.AlignCenter)
        )
        layout.addWidget(
            QLabel(
                "Drop a file here, or choose one from your computer.",
                objectName="secondary",
                alignment=Qt.AlignmentFlag.AlignCenter,
            )
        )
        layout.addSpacing(8)
        button = QPushButton("Choose File…", objectName="accentButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(on_open)
        layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addSpacing(18)
        self._recent = QVBoxLayout()
        self._recent.setSpacing(2)
        layout.addLayout(self._recent)
        layout.addStretch(4)

    def set_recent(self, paths: list[str]) -> None:
        while (item := self._recent.takeAt(0)) is not None:
            if widget := item.widget():
                widget.deleteLater()
        if not paths:
            return
        header = QLabel(
            "Recent", objectName="sectionHeader", alignment=Qt.AlignmentFlag.AlignCenter
        )
        self._recent.addWidget(header)
        for path in paths[: self.MAX_RECENT]:
            link = QPushButton(Path(path).name, objectName="recentItem")
            link.setToolTip(path)
            link.setCursor(Qt.CursorShape.PointingHandCursor)
            link.clicked.connect(lambda _checked=False, path=path: self._on_recent(path))
            self._recent.addWidget(link, alignment=Qt.AlignmentFlag.AlignCenter)


class Toast(QLabel):
    """A short message floating near the top of its parent that fades out by itself."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent, objectName="toast")
        self.hide()
        self._effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._effect)
        self._fade = QPropertyAnimation(self._effect, b"opacity", self)
        self._fade.setDuration(450)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.hide)
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self._fade.start)

    def show_message(self, text: str, milliseconds: int = 4000) -> None:
        self._fade.stop()
        self._effect.setOpacity(1.0)
        self.setText(text)
        self.adjustSize()
        parent = self.parentWidget()
        self.move((parent.width() - self.width()) // 2, 14)
        self.raise_()
        self.show()
        self._timer.start(milliseconds)


class NoticeBar(QFrame):
    """A suggestion floating over the top of a document, with one action and a close button,
    e.g. "This document looks scanned. [Recognize Text]"."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent, objectName="noticeBar")
        self.hide()
        self._icon = IconLabel("info", 16)
        self._text = QLabel(objectName="noticeText")
        self._action = QPushButton(objectName="accentButton")
        self._action.setCursor(Qt.CursorShape.PointingHandCursor)
        self._action.clicked.connect(self._act)
        close = QToolButton(autoRaise=True, toolTip="Dismiss")
        close.setAccessibleName("Dismiss")
        close.clicked.connect(self.hide)
        self._close = close
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 6, 6)
        layout.setSpacing(10)
        layout.addWidget(self._icon)
        layout.addWidget(self._text, 1)
        layout.addWidget(self._action)
        layout.addWidget(close)
        self._callback: Callable[[], None] | None = None
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def show_notice(self, text: str, action: str, callback: Callable[[], None]) -> None:
        self._text.setText(text)
        self._action.setText(action)
        self._callback = callback
        self.adjustSize()
        self.show()
        self.raise_()

    def _act(self) -> None:
        self.hide()
        if self._callback is not None:
            self._callback()

    def _restyle(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        colors = theme.colors
        self._close.setIcon(theme.icon("close"))
        self.setStyleSheet(
            f"QFrame#noticeBar {{ background: {colors.surface}; border-radius: 12px;"
            f" border: 1px solid {colors.separator_strong}; }}"
            f" QLabel#noticeText {{ color: {colors.text}; }}"
            " QPushButton#accentButton { padding: 5px 14px; }"
        )
