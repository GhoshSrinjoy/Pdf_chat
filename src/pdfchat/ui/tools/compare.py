"""Compare files: two versions of a document side by side, with what changed marked on both."""

import bisect
from concurrent.futures import Future
from dataclasses import asdict
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QImage,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QPolygonF,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import (
    DocumentInfo,
    EngineError,
    InvalidPassword,
    PageInfo,
    PasswordRequired,
    Rect,
)
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

TINTS = {"inserted": (52, 199, 89), "deleted": (255, 59, 48), "changed": (255, 159, 10)}
"""Green for added text, red for removed text, amber for changed text."""
VERBS = {"inserted": "Added", "deleted": "Removed", "changed": "Changed"}
GAP, MARGIN = 12, 16
KEEP_PAGES = 6
"""Rendered pages kept beyond the visible ones in each pane."""

STYLE_SHEET = Template("""
QFrame#compareHeader { background: $window; border-bottom: 1px solid $separator; }
QLabel#compareTitle { font-weight: 600; color: $text; }
QLabel#compareFile { color: $secondary; }
QLabel#paneTitle {
    color: $secondary; font-weight: 600; font-size: 8.5pt; padding: 6px 4px 2px 4px;
}
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#secondary, QLabel#hint { color: $secondary; }
QLabel#emptyTitle { font-size: 15pt; font-weight: 600; color: $text; }
QFrame#compareStart, QWidget#comparePanes { background: $canvas; }
QFrame#compareSide { background: $sidebar; border-left: 1px solid $separator; }
QListWidget#compareChanges {
    background: $surface; border: 1px solid $separator; border-radius: 8px; padding: 2px;
}
QListWidget#compareChanges::item { padding: 6px; border-radius: 5px; }
QListWidget#compareChanges::item:selected { background: $accent; color: $accent_text; }
QToolButton#compareNav { border: none; border-radius: 6px; padding: 4px; }
QToolButton#compareNav:hover { background: $hover; }
QPushButton#accentButton {
    background: $accent; color: $accent_text; border: none; border-radius: 8px;
    padding: 8px 22px; font-weight: 600;
}
QPushButton#accentButton:hover { background: $accent_hover; }
""")


def describe_change(change: dict) -> str:
    """One line for the list: "Changed “brown” to “red”"."""
    kind = change["kind"]
    if kind == "changed":
        return f"Changed “{change['text']}” to “{change['other_text']}”"
    if kind == "inserted":
        return f"Added “{change['other_text']}”"
    return f"Removed “{change['text']}”"


def summarize(summary: dict) -> str:
    total = summary["inserted"] + summary["deleted"] + summary["changed"]
    if not summary["words"] and not summary["other_words"]:
        return "Neither document has text to compare; scanned pages need text recognition first."
    if summary["identical"]:
        return "No differences: the text of both documents is the same."
    parts = [
        f"{summary[key]} {label}"
        for key, label in (("changed", "changed"), ("inserted", "added"), ("deleted", "removed"))
        if summary[key]
    ]
    pages = summary["pages_changed"]
    head = (
        f"{total} difference{'s' if total != 1 else ''} on {pages} page{'s' if pages != 1 else ''}"
    )
    if summary["page_count"] != summary["other_page_count"]:
        head += f" ({summary['page_count']} pages before, {summary['other_page_count']} after)"
    return head + (": " + ", ".join(parts) if parts else "")


def _dot(kind: str, size: int = 12) -> QIcon:
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(*TINTS[kind]))
    painter.drawEllipse(QRectF(5, 5, size * 2 - 10, size * 2 - 10))
    painter.end()
    pixmap.setDevicePixelRatio(2.0)
    icon = QIcon(pixmap)
    icon.addPixmap(pixmap, QIcon.Mode.Selected)  # keep the color on a selected row
    return icon


class PagesPane(QAbstractScrollArea):
    """One document's pages in a continuous strip, fitted to the width, with tinted marks."""

    scrolled = Signal()
    """The user scrolled (not emitted while scrolling programmatically with ``quietly``)."""

    def __init__(self, engine: EngineClient, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.doc_id: int | None = None
        self.pages: tuple[PageInfo, ...] = ()
        self.marks: dict[int, list[tuple[Rect, str]]] = {}
        self.anchors: dict[int, list[tuple[Rect, str]]] = {}
        """Where the other document has text this one lacks, drawn as carets."""
        self.focus: tuple[int, list[Rect]] | None = None
        self.message = ""
        self._scale = 1.0
        self._tops: list[float] = []
        self._pixmaps: dict[int, tuple[float, QPixmap]] = {}
        self._pending: set[tuple[int, float]] = set()
        self._generation = 0
        self._quiet = False
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.verticalScrollBar().setSingleStep(40)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)
        self._timer = QTimer(self, singleShot=True, interval=30)
        self._timer.timeout.connect(self._render_visible)
        current_theme().changed.connect(self._repaint)

    def set_document(self, doc_id: int | None, pages: tuple[PageInfo, ...]) -> None:
        self.doc_id = doc_id
        self.pages = tuple(pages)
        self.marks = {}
        self.anchors = {}
        self.focus = None
        self._pixmaps.clear()
        self._pending.clear()
        self._generation += 1
        self._relayout()
        self.quietly(lambda: self.verticalScrollBar().setValue(0))

    def set_marks(
        self,
        marks: dict[int, list[tuple[Rect, str]]],
        anchors: dict[int, list[tuple[Rect, str]]] | None = None,
    ) -> None:
        self.marks = marks
        self.anchors = anchors or {}
        self.viewport().update()

    def set_focus(self, page: int | None, rects: list[Rect]) -> None:
        self.focus = (page, rects) if page is not None else None
        self.viewport().update()

    def position(self) -> tuple[int, float]:
        """The page at the top of the view, and how far down that page the view starts."""
        if not self.pages:
            return 0, 0.0
        y = self.verticalScrollBar().value() + MARGIN
        index = max(0, min(bisect.bisect_right(self._tops, y) - 1, len(self.pages) - 1))
        height = self.pages[index].height * self._scale
        return index, max(0.0, min((y - self._tops[index]) / height, 1.0)) if height else 0.0

    def scroll_to(self, page: int, fraction: float = 0.0) -> None:
        if 0 <= page < len(self.pages):
            top = self._tops[page] + fraction * self.pages[page].height * self._scale - MARGIN
            self.quietly(lambda: self.verticalScrollBar().setValue(round(top)))

    def reveal(self, page: int | None, rects: list[Rect]) -> None:
        """Scroll so ``rects`` on ``page`` (or the page's top) sit near the top of the view."""
        if page is None or not 0 <= page < len(self.pages):
            return
        y = min((rect[1] for rect in rects), default=0.0)
        top = self._tops[page] + y * self._scale - self.viewport().height() / 4
        self.quietly(lambda: self.verticalScrollBar().setValue(round(top)))

    def quietly(self, scroll) -> None:
        self._quiet = True
        try:
            scroll()
        finally:
            self._quiet = False

    def page_rect(self, index: int) -> QRectF:
        page = self.pages[index]
        width, height = page.width * self._scale, page.height * self._scale
        x = (self.viewport().width() - width) / 2
        return QRectF(x, self._tops[index] - self.verticalScrollBar().value(), width, height)

    def to_view(self, index: int, rect: Rect) -> QRectF:
        base = self.page_rect(index)
        s = self._scale
        return QRectF(base.x() + rect[0] * s, base.y() + rect[1] * s,
                      (rect[2] - rect[0]) * s, (rect[3] - rect[1]) * s)  # fmt: skip

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        page, fraction = self.position()
        self._relayout()
        self.scroll_to(page, fraction)

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        self.viewport().update()
        self._timer.start()

    def paintEvent(self, event: QPaintEvent) -> None:
        colors = current_theme().colors
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), QColor(colors.canvas))
        if not self.pages:
            painter.setPen(QColor(colors.secondary))
            painter.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter, self.message)
            return
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        for index in self._visible():
            self._paint_page(painter, index)

    def _paint_page(self, painter: QPainter, index: int) -> None:
        rect = self.page_rect(index)
        painter.setPen(Qt.PenStyle.NoPen)
        for spread, alpha in ((1, 30), (3, 12), (6, 5)):
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRect(rect.adjusted(-spread, -spread + 1, spread, spread + 1))
        painter.fillRect(rect, Qt.GlobalColor.white)
        if (rendered := self._pixmaps.get(index)) is not None:
            painter.drawPixmap(rect, rendered[1], QRectF(rendered[1].rect()))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for mark, kind in self.marks.get(index, ()):
            color = QColor(*TINTS[kind])
            box = self.to_view(index, mark).adjusted(-1, -1, 1, 1)
            fill = QColor(color)
            fill.setAlpha(70)
            painter.fillRect(box, fill)
            painter.setPen(QPen(color, 1))
            painter.drawLine(box.bottomLeft(), box.bottomRight())
            painter.setPen(Qt.PenStyle.NoPen)
        for anchor, kind in self.anchors.get(index, ()):
            color = QColor(*TINTS[kind])
            bar = self.to_view(index, anchor)
            x, top = bar.center().x(), bar.top()
            painter.setPen(QPen(color, 2))
            painter.drawLine(QPointF(x, top), QPointF(x, bar.bottom()))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            caret = [QPointF(x - 4, top - 5), QPointF(x + 4, top - 5), QPointF(x, top)]
            painter.drawPolygon(QPolygonF(caret))
        if self.focus is not None and self.focus[0] == index:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(current_theme().colors.accent), 2))
            for mark in self.focus[1]:
                painter.drawRoundedRect(self.to_view(index, mark).adjusted(-3, -3, 3, 3), 3, 3)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _relayout(self) -> None:
        available = max(1, self.viewport().width() - 2 * MARGIN)
        widest = max((page.width for page in self.pages), default=612.0)
        self._scale = max(0.05, available / widest)
        tops, y = [], float(MARGIN)
        for page in self.pages:
            tops.append(y)
            y += page.height * self._scale + GAP
        self._tops = tops
        total = y - GAP + MARGIN if self.pages else 0
        bar = self.verticalScrollBar()
        bar.setPageStep(max(1, self.viewport().height()))
        bar.setRange(0, max(0, round(total - self.viewport().height())))
        self._timer.start()
        self.viewport().update()

    def _visible(self, extra: float = 0.0) -> range:
        if not self.pages:
            return range(0)
        top = self.verticalScrollBar().value() - extra
        bottom = top + self.viewport().height() + 2 * extra
        first = max(0, bisect.bisect_right(self._tops, top) - 1)
        last = max(first, min(bisect.bisect_right(self._tops, bottom), len(self.pages)))
        return range(first, last)

    def _render_visible(self) -> None:
        if self.doc_id is None or not self.pages:
            return
        ratio = self.devicePixelRatioF()
        scale = round(min(self._scale * ratio, 8.0), 3)
        wanted = self._visible(extra=self.viewport().height() / 2)
        for index in wanted:
            have = self._pixmaps.get(index)
            key = (index, scale)
            if (have is not None and have[0] == scale) or key in self._pending:
                continue
            self._pending.add(key)
            generation = self._generation
            future = self.engine.render(self.doc_id, index, scale)
            on_done(future, lambda done, key=key, generation=generation: self._rendered(
                done, key, generation, ratio))  # fmt: skip
        keep = range(wanted.start - KEEP_PAGES, wanted.stop + KEEP_PAGES)
        for index in [i for i in self._pixmaps if i not in keep]:
            del self._pixmaps[index]

    def _rendered(self, future: Future, key: tuple[int, float], generation: int, ratio: float):
        if not shiboken6.isValid(self):
            return
        self._pending.discard(key)
        if generation != self._generation:
            return
        try:
            image = future.result()
        except EngineError:
            return
        qimage = QImage(
            image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
        ).copy()
        pixmap = QPixmap.fromImage(qimage)
        pixmap.setDevicePixelRatio(ratio)
        self._pixmaps[key[0]] = (key[1], pixmap)
        self.viewport().update()

    def _scrolled(self) -> None:
        self._timer.start()
        if not self._quiet:
            self.scrolled.emit()

    def _repaint(self) -> None:
        if shiboken6.isValid(self):
            self.viewport().update()


class ComparePanel(ToolPanel):
    """The workspace: the open document on the left, another version of it on the right."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self.info: DocumentInfo | None = host.document()
        self.other: DocumentInfo | None = None
        self.other_path: str | None = None
        self.password: str | None = None
        self.result: dict | None = None
        self.changes: list[dict] = []
        self._run = 0
        self._left_to_right: dict[int, int] = {}
        self._right_to_left: dict[int, int] = {}

        header = QFrame(objectName="compareHeader")
        top = QHBoxLayout(header)
        top.setContentsMargins(14, 8, 10, 8)
        top.setSpacing(8)
        self._icon = QLabel()
        top.addWidget(self._icon)
        top.addWidget(QLabel("Compare Files", objectName="compareTitle"))
        top.addSpacing(10)
        self.files_label = QLabel(objectName="compareFile")
        top.addWidget(self.files_label, 1)
        self.previous_button = QToolButton(objectName="compareNav", toolTip="Previous change")
        self.previous_button.clicked.connect(self.previous_change)
        self.position_label = QLabel(objectName="compareFile")
        self.next_button = QToolButton(objectName="compareNav", toolTip="Next change")
        self.next_button.clicked.connect(self.next_change)
        for widget in (self.previous_button, self.position_label, self.next_button):
            top.addWidget(widget)
        top.addSpacing(6)
        self.choose_button = QPushButton("Choose File…")
        self.choose_button.clicked.connect(self.choose_file)
        top.addWidget(self.choose_button)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close_workspace)
        top.addWidget(self.close_button)

        self.start_page = QFrame(objectName="compareStart")
        start = QVBoxLayout(self.start_page)
        start.addStretch(3)
        self._start_icon = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        start.addWidget(self._start_icon)
        start.addWidget(QLabel("Compare two versions", objectName="emptyTitle",
                               alignment=Qt.AlignmentFlag.AlignCenter))  # fmt: skip
        self.start_text = QLabel(objectName="secondary", alignment=Qt.AlignmentFlag.AlignCenter)
        self.start_text.setWordWrap(True)
        start.addWidget(self.start_text)
        start.addSpacing(8)
        self.start_button = QPushButton("Choose File…", objectName="accentButton")
        self.start_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_button.clicked.connect(self.choose_file)
        start.addWidget(self.start_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self.status = QLabel(objectName="secondary", alignment=Qt.AlignmentFlag.AlignCenter)
        self.status.setWordWrap(True)
        start.addWidget(self.status)
        start.addStretch(4)

        self.left = PagesPane(host.engine)
        self.right = PagesPane(host.engine)
        self.left_title = QLabel(objectName="paneTitle")
        self.right_title = QLabel(objectName="paneTitle")
        panes = QSplitter(Qt.Orientation.Horizontal, objectName="comparePanes")
        for title, pane in ((self.left_title, self.left), (self.right_title, self.right)):
            column = QWidget(objectName="comparePanes")
            layout = QVBoxLayout(column)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.addWidget(title)
            layout.addWidget(pane, 1)
            panes.addWidget(column)
        side = QFrame(objectName="compareSide")
        side.setMinimumWidth(220)
        column = QVBoxLayout(side)
        column.setContentsMargins(12, 12, 12, 12)
        column.setSpacing(6)
        column.addWidget(QLabel("CHANGES", objectName="toolSection"))
        self.summary_label = QLabel(objectName="secondary", wordWrap=True)
        column.addWidget(self.summary_label)
        legend = QHBoxLayout()
        legend.setSpacing(10)
        for kind in ("inserted", "deleted", "changed"):
            chip = QLabel(objectName="secondary")
            chip.setText(f'<span style="color: rgb{TINTS[kind]}">●</span> {VERBS[kind]}')
            legend.addWidget(chip)
        legend.addStretch(1)
        column.addLayout(legend)
        self.change_list = QListWidget(objectName="compareChanges")
        self.change_list.setWordWrap(True)
        self.change_list.currentRowChanged.connect(self._change_selected)
        column.addWidget(self.change_list, 1)
        panes.addWidget(side)
        panes.setStretchFactor(0, 1)
        panes.setStretchFactor(1, 1)
        panes.setStretchFactor(2, 0)
        panes.setSizes([500, 500, 280])
        self.results_page = panes

        self.stack = QStackedWidget()
        self.stack.addWidget(self.start_page)
        self.stack.addWidget(self.results_page)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self.stack, 1)

        self.left.scrolled.connect(lambda: self._follow(self.left, self.right, True))
        self.right.scrolled.connect(lambda: self._follow(self.right, self.left, False))
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._reset()

    # Comparing

    def choose_file(self) -> None:
        start = str(Path(self.info.path).parent) if self.info else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Compare With", start, "PDF files (*.pdf *.PDF);;All files (*)"
        )
        if path:
            self.compare_with(path)

    def compare_with(self, path: str, password: str | None = None) -> None:
        """Open ``path`` next to the current document and compare the two."""
        if self.info is None:
            return
        self._release()
        self._run += 1
        run = self._run
        self.other_path, self.password = str(path), password
        self.status.setText(f"Opening {Path(path).name}…")
        self.stack.setCurrentWidget(self.start_page)
        engine = self.host.engine
        on_done(engine.open(path, password), lambda done: self._opened(done, run, engine))

    def _opened(self, future: Future, run: int, engine: EngineClient) -> None:
        if not shiboken6.isValid(self) or run != self._run:  # closed or superseded meanwhile
            if not future.cancelled() and future.exception() is None:
                engine.close_document(future.result().doc_id)
            return
        try:
            self.other = future.result()
        except PasswordRequired as exc:
            self._ask_password(isinstance(exc, InvalidPassword))
            return
        except EngineError as exc:
            self.status.setText(f"Couldn't open {Path(self.other_path or '').name}: {exc}")
            return
        self._compare()

    def _compare(self) -> None:
        if self.info is None or self.other is None:
            return
        self._run += 1
        run = self._run
        self.status.setText("Comparing…")
        future = self.host.engine.run(
            self.info.doc_id, "compare.documents", other_path=self.other_path,
            password=self.password,
        )  # fmt: skip
        on_done(future, lambda done: self._compared(done, run))

    def _compared(self, future: Future, run: int) -> None:
        if not shiboken6.isValid(self) or run != self._run or self.info is None:
            return
        try:
            result = future.result()
        except EngineError as exc:
            self.status.setText(f"Couldn't compare the documents: {exc}")
            return
        self.show_result(result)

    def show_result(self, result: dict) -> None:
        """Mark the differences in both documents and list them."""
        assert self.info is not None and self.other is not None
        self.result = result
        self.changes = [change for pair in result["pages"] for change in pair["changes"]]
        marks: tuple[dict, dict] = ({}, {})
        anchors: tuple[dict, dict] = ({}, {})
        for change in self.changes:
            kind = change["kind"]
            for side, prefix in enumerate(("", "other_")):
                page = change[f"{prefix}page"]
                for rect in change[f"{prefix}rects"]:
                    marks[side].setdefault(page, []).append((rect, kind))
                if change.get(f"{prefix}anchor") is not None and page is not None:
                    anchors[side].setdefault(page, []).append((change[f"{prefix}anchor"], kind))
        self.left.set_document(self.info.doc_id, self.info.pages)
        self.right.set_document(self.other.doc_id, self.other.pages)
        self.left.set_marks(marks[0], anchors[0])
        self.right.set_marks(marks[1], anchors[1])
        self._map_pages(result["pages"])
        self.left_title.setText(f"ORIGINAL · {Path(self.info.path).name}")
        self.right_title.setText(f"REVISED · {Path(self.other.path).name}")
        self.files_label.setText(f"{Path(self.info.path).name}  ⟷  {Path(self.other.path).name}")
        self.summary_label.setText(summarize(result["summary"]))
        self.change_list.blockSignals(True)
        self.change_list.clear()
        for change in self.changes:
            pages = self._pages_label(change)
            item = QListWidgetItem(_dot(change["kind"]), f"{describe_change(change)}\n{pages}")
            item.setToolTip(describe_change(change))
            self.change_list.addItem(item)
        self.change_list.blockSignals(False)
        self.stack.setCurrentWidget(self.results_page)
        self.choose_button.setVisible(True)
        if self.changes:
            self.select_change(0)
        else:
            self._update_navigation()

    # Moving between changes

    def select_change(self, index: int) -> None:
        if 0 <= index < len(self.changes):
            self.change_list.setCurrentRow(index)

    def next_change(self) -> None:
        self.select_change(self.change_list.currentRow() + 1)

    def previous_change(self) -> None:
        self.select_change(max(0, self.change_list.currentRow() - 1))

    def _change_selected(self, row: int) -> None:
        if not 0 <= row < len(self.changes):
            self.left.set_focus(None, [])
            self.right.set_focus(None, [])
            self._update_navigation()
            return
        change = self.changes[row]
        for pane, prefix in ((self.left, ""), (self.right, "other_")):
            page, anchor = change[f"{prefix}page"], change.get(f"{prefix}anchor")
            rects = change[f"{prefix}rects"] or ([anchor] if anchor is not None else [])
            pane.set_focus(page, rects)
            pane.reveal(page, rects)
        self._update_navigation()

    def _update_navigation(self) -> None:
        row, count = self.change_list.currentRow(), len(self.changes)
        showing = self.stack.currentWidget() is self.results_page and count > 0
        for widget in (self.previous_button, self.next_button, self.position_label):
            widget.setVisible(showing)
        self.previous_button.setEnabled(row > 0)
        self.next_button.setEnabled(0 <= row < count - 1)
        self.position_label.setText(f"{row + 1} of {count}" if row >= 0 else f"{count} changes")

    # Scrolling together

    def _map_pages(self, pairs: list[dict]) -> None:
        """For each page, the page of the other document it lines up with (or the nearest)."""
        self._left_to_right, self._right_to_left = {}, {}
        last_left = last_right = 0
        for pair in pairs:
            page, other = pair["page"], pair["other_page"]
            if page is not None and other is not None:
                last_left, last_right = page, other
            if page is not None:
                self._left_to_right[page] = other if other is not None else last_right
            if other is not None:
                self._right_to_left[other] = page if page is not None else last_left

    def _follow(self, source: PagesPane, target: PagesPane, from_left: bool) -> None:
        if self.stack.currentWidget() is not self.results_page:
            return
        page, fraction = source.position()
        mapping = self._left_to_right if from_left else self._right_to_left
        target.scroll_to(mapping.get(page, page), fraction)

    # Panel

    def close_workspace(self) -> None:
        self._release()
        self._reset()
        self.close_requested.emit()

    def document_changed(self, info: DocumentInfo | None) -> None:
        same = info is not None and self.info is not None and info.doc_id == self.info.doc_id
        self.info = info
        if not same:
            self._release()
            self._reset()
        elif self.other is not None and self.result is not None:
            self.left.set_document(info.doc_id, info.pages)
            self._compare()  # the document was edited: compare again

    def deactivated(self) -> None:
        self._release()
        self._reset()

    def _ask_password(self, wrong: bool) -> None:
        name = Path(self.other_path or "").name
        prompt = (
            f"Wrong password for {name}. Try again:"
            if wrong
            else f"{name} is password protected. Enter its password:"
        )
        password, ok = QInputDialog.getText(
            self, "Password Required", prompt, QLineEdit.EchoMode.Password
        )
        if ok and self.other_path:
            self.compare_with(self.other_path, password)
        else:
            self.status.setText("")

    def _release(self) -> None:
        """Close the second document, if one is open."""
        self._run += 1
        if self.other is not None:
            self.host.engine.close_document(self.other.doc_id)
        self.other = None
        self.result = None
        self.changes = []

    def _reset(self) -> None:
        self.stack.setCurrentWidget(self.start_page)
        self.left.set_document(None, ())
        self.right.set_document(None, ())
        self.change_list.clear()
        self.status.setText("")
        name = Path(self.info.path).name if self.info else None
        self.start_text.setText(
            f"See what changed between {name} and another version of it."
            if name
            else "Open a document first."
        )
        self.files_label.setText(name or "")
        self.start_button.setEnabled(self.info is not None)
        self.choose_button.setVisible(False)
        self._update_navigation()

    def _pages_label(self, change: dict) -> str:
        page, other = change["page"], change["other_page"]
        if page is not None and page == other:
            return f"Page {page + 1}"
        if change["kind"] == "inserted" or page is None:
            return f"Revised page {other + 1}"
        if change["kind"] == "deleted" or other is None:
            return f"Original page {page + 1}"
        return f"Page {page + 1} → {other + 1}"

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors)))
        ratio = self.devicePixelRatioF()
        self._icon.setPixmap(theme.pixmap("compare", 18, ratio, secondary=False))
        self._start_icon.setPixmap(theme.pixmap("compare", 56, ratio))
        self.previous_button.setIcon(theme.icon("chevron-left"))
        self.next_button.setIcon(theme.icon("chevron-right"))
        for button in (self.previous_button, self.next_button):
            button.setIconSize(QSize(16, 16))


TOOL = ToolSpec(
    "compare", "Compare files", "compare", "More",
    "See what changed between two versions of a document, side by side.",
    ComparePanel, workspace=True, order=20,
)  # fmt: skip
