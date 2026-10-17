"""Find in document: results grouped by page, each with its context and the match in bold."""

import html
import re
import weakref

from PySide6.QtCore import QEvent, QLocale, QModelIndex, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QIcon, QPainter, QTextDocument
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import EngineError
from pdfchat.core.engine.types import SearchHit
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import (
    ENTRY,
    HEADER,
    ListView,
    Panel,
    Picker,
    SectionModel,
    grouped_rows,
    paint_header,
    paint_row_background,
    qcolor,
    render_icon,
    row_state,
    tool_button,
)
from pdfchat.ui.theme import current_theme

MAX_HITS = 2000
"""Results asked of the engine; more are reported as "2,000+"."""
LEAD = 28
"""Characters of context kept before the first match of a snippet."""
SNIPPET_LINES = 2
ROW_INSET, TEXT_PADDING = 8, 10


def match_pattern(query: str) -> re.Pattern | None:
    """Case-insensitive matches of ``query``, any run of whitespace standing for a space."""
    words = query.split()
    if not words:
        return None
    return re.compile(r"\s+".join(re.escape(word) for word in words), re.IGNORECASE)


def snippet(context: str, pattern: re.Pattern | None, max_chars: int) -> str:
    """``context`` cut to about ``max_chars``, starting a little before the first match."""
    text = " ".join(context.split())
    match = pattern.search(text) if pattern is not None else None
    if match is not None and match.start() > LEAD:
        cut = match.start() - LEAD
        space = text.find(" ", cut, match.start())
        text = "…" + text[space + 1 if space >= 0 else cut :]
    if len(text) > max_chars:
        space = text.rfind(" ", max_chars // 2, max_chars)
        text = text[: space if space > 0 else max_chars].rstrip() + "…"
    return text


def snippet_html(text: str, pattern: re.Pattern | None, color: str) -> str:
    """Rich text for a snippet, every match in bold."""
    parts, last = [], 0
    for match in pattern.finditer(text) if pattern is not None else ():
        parts.append(html.escape(text[last : match.start()]))
        parts.append(f"<b>{html.escape(match.group())}</b>")
        last = match.end()
    parts.append(html.escape(text[last:]))
    return f'<span style="color: {color}">{"".join(parts)}</span>'


class _ResultDelegate(QStyledItemDelegate):
    """Page headers, and results with up to two lines of context."""

    def __init__(self, panel: "SearchPanel") -> None:
        super().__init__(panel)
        self._panel = weakref.proxy(panel)  # no cycle: panels must be freed by refcount

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        kind, hit = self._panel.model.rows[index.row()]
        metrics = option.fontMetrics
        if kind == HEADER:
            return QSize(100, metrics.height() + 14)
        width = self._text_width()
        text = self._snippet(hit, metrics, width)
        lines = 1 if metrics.horizontalAdvance(text) * 1.1 <= width else SNIPPET_LINES
        return QSize(100, metrics.lineSpacing() * lines + 2 * TEXT_PADDING)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        colors = current_theme().colors
        kind, item = self._panel.model.rows[index.row()]
        if kind == HEADER:
            page, count = item
            title, count = f"Page {page + 1}", QLocale().toString(count)
            paint_header(painter, option.rect, option.font, colors, title, count)
            return
        selected, focused, hovered = row_state(option, self._panel.list)
        rect = option.rect.adjusted(ROW_INSET, 1, -ROW_INSET, -1)
        paint_row_background(painter, rect, colors, selected, focused, hovered)
        area = QRectF(rect.adjusted(TEXT_PADDING, TEXT_PADDING - 1, -TEXT_PADDING, 0))
        color = qcolor(colors.accent_text if focused else colors.text).name()
        document = QTextDocument()
        document.setDocumentMargin(0)
        document.setDefaultFont(option.font)
        document.setTextWidth(area.width())
        text = self._snippet(item, option.fontMetrics, int(area.width()))
        document.setHtml(snippet_html(text, self._panel.pattern, color))
        painter.save()
        painter.translate(area.topLeft())
        document.drawContents(painter, QRectF(0, 0, area.width(), area.height()))
        painter.restore()

    def _text_width(self) -> int:
        return self._panel.list.viewport().width() - 2 * (ROW_INSET + TEXT_PADDING)

    def _snippet(self, hit: SearchHit, metrics: QFontMetrics, width: int) -> str:
        per_line = max(8, width // max(1, metrics.averageCharWidth()))
        return snippet(hit.context, self._panel.pattern, per_line * SNIPPET_LINES)


class SearchPanel(Panel):
    """Searches the document for the field's text when Return is pressed; Esc clears.

    Results are grouped by page. Return again, the arrow buttons, or Up and Down in the field
    step through them; each step emits ``page_requested`` and then ``hit_activated``.
    """

    hits_changed = Signal(list)
    """Every SearchHit of the current search, for the host to mark on the pages ([] clears)."""
    hit_activated = Signal(object)
    """The SearchHit the user stepped to or picked."""

    title = "Search"
    no_document = ("search", "No document", "Open a PDF to search it.")

    def __init__(self, engine: EngineClient, parent: QWidget | None = None) -> None:
        super().__init__(engine, parent)
        self._hits: list[SearchHit] = []
        self._hit_rows: list[int] = []
        self._row_hits: dict[int, int] = {}
        self._current = -1
        self._current_page = 0
        self._query: str | None = None
        """The search whose results are shown (or are on their way)."""
        self._searching = False
        self.pattern: re.Pattern | None = None

        self.field = QLineEdit(placeholderText="Search document")
        self.field.setClearButtonEnabled(True)
        self._glass = self.field.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition)
        self.field.installEventFilter(self)
        self.field.textChanged.connect(self._text_changed)
        self._status = QLabel(objectName="panelStatus")
        self._previous = tool_button(
            "chevron-up", "Previous result (Shift+Return)", self.previous_hit
        )
        self._next = tool_button("chevron-down", "Next result (Return)", self.next_hit)
        status_row = QHBoxLayout()
        status_row.setSpacing(2)
        status_row.addWidget(self._status, 1)
        status_row.addWidget(self._previous)
        status_row.addWidget(self._next)
        controls = QVBoxLayout()
        controls.setContentsMargins(12, 2, 10, 4)
        controls.setSpacing(4)
        controls.addWidget(self.field)
        controls.addLayout(status_row)
        self._layout.insertLayout(1, controls)

        self.model = SectionModel(lambda hit: hit.context, self)
        self.list = ListView()
        self.list.setModel(self.model)
        self.list.setItemDelegate(_ResultDelegate(self))
        self._picker = Picker(self.list)
        self._picker.picked.connect(self._picked)
        self.stack.addWidget(self.list)
        self.setFocusProxy(self.field)
        self.reset()
        self.apply_theme()

    @property
    def hits(self) -> list[SearchHit]:
        return list(self._hits)

    @property
    def current_hit(self) -> SearchHit | None:
        return self._hits[self._current] if 0 <= self._current < len(self._hits) else None

    def focus_search(self, text: str = "") -> None:
        """Focus the field (for Ctrl+F); with ``text``, search for it unless it is already the
        current search."""
        text = " ".join(text.split())
        if text and text != self._query:
            self.search(text)
        self.field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.field.selectAll()

    def search(self, query: str | None = None) -> None:
        """Search for ``query``, by default the field's text."""
        if query is not None:
            self.field.setText(query)
        text = " ".join(self.field.text().split())
        if not text:
            self._clear()
        elif self.info is not None:
            self._run(text, navigate=True)

    def next_hit(self) -> None:
        if self._hits:
            self._activate((self._current + 1) % len(self._hits))
        elif not self._searching and " ".join(self.field.text().split()) != (self._query or ""):
            self.search()

    def previous_hit(self) -> None:
        if self._hits:
            self._activate((self._current - 1) % len(self._hits))

    def set_current_page(self, index: int) -> None:
        """Where the reader is: a new search starts at the first result from this page on."""
        self._current_page = index

    # Panel hooks

    def reset(self) -> None:
        self._clear()
        self.field.setEnabled(self.info is not None)

    def load(self) -> None:
        if self._query:  # reloading after an edit: same search, stay put
            self._run(self._query, navigate=False)

    def theme_changed(self) -> None:
        colors = current_theme().colors
        icon = QIcon()
        for ratio in (1.0, 2.0):
            icon.addPixmap(render_icon("search", 16, colors.secondary, ratio))
        self._glass.setIcon(icon)
        self.list.viewport().update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.KeyPress or watched is not self.field:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            text = " ".join(self.field.text().split())
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.previous_hit()
            elif self._hits and text == self._query:
                self.next_hit()
            else:
                self.search()
            return True
        if key == Qt.Key.Key_Escape and (self.field.text() or self._query):
            self.field.clear()
            self._clear()
            return True
        if key == Qt.Key.Key_Down and self._hits:
            self.next_hit()
            return True
        if key == Qt.Key.Key_Up and self._hits:
            self.previous_hit()
            return True
        return False

    # Helpers

    def _run(self, query: str, *, navigate: bool) -> None:
        self._generation += 1  # replies to an earlier search are dropped
        self._stale = False  # this search is up to date; no reload needed
        self._query = query
        self.pattern = match_pattern(query)
        self._searching = True
        previous = self._current
        if navigate:
            self._show_hits([])
            self.show_empty("search", "Searching…", f"Looking for “{query}”")
        self._update_status()
        future = self.engine.run(self.info.doc_id, "text.search", query=query, max_hits=MAX_HITS)
        self.request(future, self._found, navigate, previous, failed=self._failed)

    def _found(self, hits: list[SearchHit], navigate: bool, previous: int) -> None:
        self._searching = False
        self._show_hits(hits)
        if not hits:
            self.show_empty("search", "No results", f"Nothing matches “{self._query}”.")
            self._update_status()
            return
        self.stack.setCurrentWidget(self.list)
        if navigate:
            start = self._current_page
            self._activate(next((i for i, hit in enumerate(hits) if hit.page >= start), 0))
        else:
            self._select(min(max(previous, 0), len(hits) - 1))

    def _failed(self, error: EngineError) -> None:
        self._searching = False
        self._show_hits([])
        self.show_empty("info", "Search failed", str(error))
        self._update_status()

    def _show_hits(self, hits: list[SearchHit]) -> None:
        had = bool(self._hits)
        self._hits = list(hits)
        self._current = -1
        rows = grouped_rows(self._hits, lambda hit: hit.page)
        self._hit_rows = [row for row, (kind, _) in enumerate(rows) if kind == ENTRY]
        self._row_hits = {row: hit for hit, row in enumerate(self._hit_rows)}
        self.model.set_rows(rows)
        if had or self._hits:
            self.hits_changed.emit(self.hits)
        self._update_status()

    def _clear(self) -> None:
        self._generation += 1
        self._query = None
        self.pattern = None
        self._searching = False
        self._show_hits([])
        if self.info is None:
            self.show_empty(*self.no_document)
        else:
            self.show_empty(
                "search", "Search this document", "Type a word or phrase and press Return."
            )

    def _select(self, hit: int) -> None:
        self._current = hit
        index = self.model.index(self._hit_rows[hit])
        self._picker.set_current(index)
        self.list.scrollTo(index)
        self._update_status()

    def _activate(self, hit: int) -> None:
        self._select(hit)
        found = self._hits[hit]
        self.page_requested.emit(found.page)
        self.hit_activated.emit(found)

    def _picked(self, index: QModelIndex) -> None:
        if (hit := self._row_hits.get(index.row())) is not None:
            self._activate(hit)

    def _text_changed(self, text: str) -> None:
        if not text.strip() and self._query is not None:
            self._clear()

    def _update_status(self) -> None:
        count = len(self._hits)
        locale = QLocale()
        total = locale.toString(count) + ("+" if count >= MAX_HITS else "")
        if self._searching:
            text = "Searching…"
        elif not count:
            text = "No results" if self._query else ""
        elif self._current >= 0:
            text = f"{locale.toString(self._current + 1)} of {total}"
        else:
            text = f"{total} results"
        self._status.setText(text)
        self._previous.setEnabled(count > 0)
        self._next.setEnabled(count > 0)
