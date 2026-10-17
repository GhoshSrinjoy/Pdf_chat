"""Bookmarks: the document's outline as a tree; clicking an entry shows its page."""

from bisect import bisect_right

from PySide6.QtCore import QModelIndex, QRect, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QWidget,
)

from pdfchat.core.engine import OutlineItem
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import Panel, Picker, paint_row_background, qcolor, row_state
from pdfchat.ui.theme import current_theme

PAGE_ROLE = Qt.ItemDataRole.UserRole
"""Zero-based target page of an entry, or -1 when it points outside the document."""


class _BookmarkDelegate(QStyledItemDelegate):
    """An entry: its title, elided, with the page number on the right."""

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return QSize(100, option.fontMetrics.height() + 12)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        colors = current_theme().colors
        selected, focused, hovered = row_state(option, self.parent())
        rect = option.rect.adjusted(0, 1, -6, -1)
        paint_row_background(painter, rect, colors, selected, focused, hovered)
        page = index.data(PAGE_ROLE)
        number = "" if page is None or page < 0 else str(page + 1)
        metrics = option.fontMetrics
        number_width = metrics.horizontalAdvance(number) + 8 if number else 0
        text = rect.adjusted(6, 0, -8 - number_width, 0)
        title = metrics.elidedText(index.data(), Qt.TextElideMode.ElideRight, text.width())
        strong = focused
        painter.save()
        painter.setFont(option.font)
        if strong:
            painter.setPen(qcolor(colors.accent_text))
        else:
            painter.setPen(qcolor(colors.text if number else colors.secondary))
        align = Qt.AlignmentFlag.AlignVCenter
        painter.drawText(text, align | Qt.AlignmentFlag.AlignLeft, title)
        if number:
            if not strong:
                painter.setPen(qcolor(colors.secondary))
            numbers = QRect(rect.right() - 8 - number_width, rect.y(), number_width, rect.height())
            painter.drawText(numbers, align | Qt.AlignmentFlag.AlignRight, number)
        painter.restore()


class BookmarksPanel(Panel):
    """The outline as a tree with the top level expanded. Clicking an entry, or moving to it
    with the arrow keys, emits ``page_requested``; ``set_current_page`` highlights the entry of
    the section being read."""

    title = "Bookmarks"
    no_document = ("bookmark", "No document", "Open a PDF to see its bookmarks here.")

    def __init__(self, engine: EngineClient, parent: QWidget | None = None) -> None:
        super().__init__(engine, parent)
        self._starts: list[tuple[int, int]] = []
        """(page, order) of every entry that has a page, sorted, for set_current_page."""
        self._items: list[QTreeWidgetItem] = []
        self.tree = QTreeWidget(objectName="panelList")
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(1)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(16)
        self.tree.setAnimated(True)
        self.tree.setMouseTracking(True)
        self.tree.setExpandsOnDoubleClick(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.tree.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.tree.setItemDelegate(_BookmarkDelegate(self.tree))
        self._picker = Picker(self.tree)
        self._picker.picked.connect(self._picked)
        self.stack.addWidget(self.tree)
        self.setFocusProxy(self.tree)
        self.apply_theme()

    def set_current_page(self, index: int) -> None:
        """Highlight the entry whose section contains page ``index`` (no page_requested)."""
        position = bisect_right(self._starts, (index, len(self._items)))
        if not position:
            self.tree.clearSelection()
            return
        item = self._items[self._starts[position - 1][1]]
        while (parent := item.parent()) is not None and not parent.isExpanded():
            item = parent  # the entry itself is folded away; mark the closest visible one
        self._picker.set_current(self.tree.indexFromItem(item))
        self.tree.scrollToItem(item)

    def reset(self) -> None:
        self.tree.clear()
        self._items = []
        self._starts = []

    def load(self) -> None:
        self.request(self.engine.outline(self.info.doc_id), self._show)

    def theme_changed(self) -> None:
        self.tree.viewport().update()

    def _show(self, outline: list[OutlineItem]) -> None:
        self.reset()
        if not outline:
            self.show_empty("bookmark", "No bookmarks", "This document has no bookmarks.")
            return
        parents: list[tuple[int, QTreeWidgetItem]] = []
        top_level = []
        for order, entry in enumerate(outline):
            title = " ".join(entry.title.split()) or "Untitled"
            item = QTreeWidgetItem([title])
            if entry.page is None:
                item.setData(0, PAGE_ROLE, -1)
                item.setToolTip(0, f"{title}\nPoints outside this document")
            else:
                item.setData(0, PAGE_ROLE, entry.page)
                item.setToolTip(0, f"{title}\nPage {entry.page + 1}")
                self._starts.append((entry.page, order))
            while parents and parents[-1][0] >= entry.level:
                parents.pop()
            if parents:
                parents[-1][1].addChild(item)
            else:
                top_level.append(item)
            parents.append((entry.level, item))
            self._items.append(item)
        self._starts.sort()
        self.tree.addTopLevelItems(top_level)
        for item in top_level:
            item.setExpanded(True)
        self._picker.set_current(
            self.tree.indexFromItem(top_level[0]), self.tree.selectionModel().SelectionFlag.NoUpdate
        )
        self.stack.setCurrentWidget(self.tree)

    def _picked(self, index: QModelIndex) -> None:
        page = index.data(PAGE_ROLE)
        if page is not None and page >= 0:
            self.page_requested.emit(page)
