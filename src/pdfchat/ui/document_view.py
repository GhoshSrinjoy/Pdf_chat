"""Page view for one open document: the current page, fitted to the window width.

A stand-in until Phase 1 brings the tiled, continuously scrolling view.
"""

from concurrent.futures import Future

import shiboken6
from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QPainter, QPaintEvent, QPixmap, QResizeEvent
from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

from pdfchat.core.engine import DocumentInfo, EngineError, RenderedImage
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme

PAGE_MARGIN = 28
MIN_SCALE, MAX_SCALE = 0.05, 8.0
SHADOW = ((1, 34), (2, 22), (4, 13), (7, 7), (11, 3))
"""(spread, alpha) rings drawn under the page; together they read as a soft drop shadow."""


class PageCanvas(QWidget):
    """Paints the canvas and one centered page with a soft shadow (or a status message).

    It never shrinks below the page, so the scroll area scrolls instead of cropping, and it
    stretches to fill the viewport when the page is smaller.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._message = "Rendering…"
        current_theme().changed.connect(self.update)

    def set_pixmap(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self._message = ""
        self.adjustSize()
        self.update()

    def set_message(self, text: str) -> None:
        self._pixmap = None
        self._message = text
        self.adjustSize()
        self.update()

    def sizeHint(self) -> QSize:
        if self._pixmap is None:
            return QSize(480, 320)
        size = self._pixmap.deviceIndependentSize().toSize()
        return size + QSize(2 * PAGE_MARGIN, 2 * PAGE_MARGIN)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = current_theme().colors
        painter = QPainter(self)
        painter.fillRect(event.rect(), QColor(colors.canvas))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._pixmap is None:
            painter.setPen(QColor(colors.secondary))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._message)
            return
        size = self._pixmap.deviceIndependentSize()
        x = max(PAGE_MARGIN, (self.width() - size.width()) / 2)
        y = max(PAGE_MARGIN, (self.height() - size.height()) / 2)
        page = QRectF(x, y, size.width(), size.height())
        painter.setPen(Qt.PenStyle.NoPen)
        shadow = QColor(colors.page_shadow)
        for spread, alpha in SHADOW:
            shadow.setAlpha(alpha)
            painter.setBrush(shadow)
            painter.drawRoundedRect(
                page.adjusted(-spread, -spread + 2, spread, spread + 2), spread + 1, spread + 1
            )
        painter.drawPixmap(page.topLeft(), self._pixmap)


class DocumentView(QWidget):
    page_changed = Signal(int, int)
    """Zero-based index of the new current page, and the page count."""
    page_rendered = Signal(int)

    def __init__(
        self, engine: EngineClient, info: DocumentInfo, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.engine = engine
        self.info = info
        self._index = 0
        self._generation = 0
        self._image: QImage | None = None

        self._canvas = PageCanvas()
        self._scroll = QScrollArea(frameShape=QFrame.Shape.NoFrame, widgetResizable=True)
        self._scroll.setWidget(self._canvas)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._scroll)

        # Coalesces resize storms and quick page flips into one render.
        self._render_timer = QTimer(self, singleShot=True, interval=40)
        self._render_timer.timeout.connect(self._render)
        self._render_timer.start()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    @property
    def current_page(self) -> int:
        return self._index

    @property
    def page_count(self) -> int:
        return self.info.page_count

    def current_image(self) -> QImage | None:
        """The last rendered page, at device resolution."""
        return self._image

    def go_to_page(self, index: int) -> None:
        index = max(0, min(index, self.page_count - 1))
        if index == self._index:
            return
        self._index = index
        self._scroll.verticalScrollBar().setValue(0)
        self.page_changed.emit(index, self.page_count)
        self._render_timer.start()

    def next_page(self) -> None:
        self.go_to_page(self._index + 1)

    def previous_page(self) -> None:
        self.go_to_page(self._index - 1)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._render_timer.start()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key in (Qt.Key.Key_PageDown, Qt.Key.Key_Right, Qt.Key.Key_Space):
            self.next_page()
        elif key in (Qt.Key.Key_PageUp, Qt.Key.Key_Left, Qt.Key.Key_Backspace):
            self.previous_page()
        elif key == Qt.Key.Key_Home:
            self.go_to_page(0)
        elif key == Qt.Key.Key_End:
            self.go_to_page(self.page_count - 1)
        else:
            super().keyPressEvent(event)

    def _render(self) -> None:
        if not self.page_count:
            self._canvas.set_message("This document has no pages.")
            return
        page = self.info.pages[self._index]
        scrollbar = self._scroll.verticalScrollBar().sizeHint().width()
        available = self._scroll.width() - scrollbar - 2 * PAGE_MARGIN
        scale = min(max(available / page.width, MIN_SCALE), MAX_SCALE)
        ratio = self.devicePixelRatioF()
        self._generation += 1
        generation, index = self._generation, self._index
        future = self.engine.render(self.info.doc_id, index, scale * ratio)
        on_done(future, lambda done: self._show(done, generation, index, ratio))

    def _show(self, future: Future, generation: int, index: int, ratio: float) -> None:
        if not shiboken6.isValid(self) or generation != self._generation:
            return  # the view was closed, or a newer render superseded this one
        try:
            image: RenderedImage = future.result()
        except EngineError as exc:
            self._image = None
            self._canvas.set_message(f"Could not render page {index + 1}.\n\n{exc}")
            return
        qimage = QImage(
            image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
        ).copy()
        qimage.setDevicePixelRatio(ratio)
        self._image = qimage
        self._canvas.set_pixmap(QPixmap.fromImage(qimage))
        self.page_rendered.emit(index)
