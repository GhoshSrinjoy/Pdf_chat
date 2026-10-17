"""Redact: mark areas or find sensitive text, then remove it for good; sanitize hidden data."""

import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, Rect
from pdfchat.ui.tools import ToolHost, ToolSpec
from pdfchat.ui.tools.protect import FormPanel, hint

PATTERNS = (
    ("email", "Email addresses"),
    ("phone", "Phone numbers"),
    ("credit_card", "Card numbers"),
    ("iban", "IBANs"),
    ("ssn", "US SSNs"),
    ("date", "Dates"),
)
"""Patterns redact.find knows (pdfchat.core.ops.redact.PATTERNS), in the order shown."""
KINDS = {"text": "Text", "email": "Email", "phone": "Phone", "credit_card": "Card number",
         "iban": "IBAN", "ssn": "SSN", "date": "Date"}  # fmt: skip
HIT = Qt.ItemDataRole.UserRole + 1
MARK = Qt.ItemDataRole.UserRole + 2


def plural(count: int, word: str, words: str | None = None) -> str:
    return f"{count} {word if count == 1 else words or word + 's'}"


def box(*items: QWidget | QHBoxLayout) -> QWidget:
    """Widgets stacked in a container, to show or hide together."""
    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    for item in items:
        if isinstance(item, QHBoxLayout):
            layout.addLayout(item)
        else:
            layout.addWidget(item)
    return container


def buttons(*items: QWidget) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(6)
    for item in items:
        layout.addWidget(item)
    layout.addStretch(1)
    return layout


class RedactPanel(FormPanel):
    """Mark what to remove (by hand or by searching), review the marks, then apply them."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(
            host,
            "Mark what to remove, then apply. Applying deletes the text, images and drawings "
            "under the marks for good.",
        )
        self._token = 0
        self._waiting = False  # the page view is waiting for the user to drag an area
        self._marks: list = []

        self.section("Mark by hand")
        self.mark_button = QPushButton("Mark Areas", checkable=True)
        self.mark_button.toggled.connect(self._toggle_marking)
        self.row(self.mark_button)
        self.add(hint("Drag over each area to remove. Click Mark Areas again when you're done."))

        self.section("Find text")
        self.terms = QLineEdit(placeholderText="Words or phrases, comma-separated")
        self.terms.setClearButtonEnabled(True)
        self.terms.returnPressed.connect(self.find)
        self.add(self.terms)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        self.patterns: dict[str, QCheckBox] = {}
        for index, (name, label) in enumerate(PATTERNS):
            self.patterns[name] = QCheckBox(label)
            grid.addWidget(self.patterns[name], index // 2, index % 2)
        self.match_case = QCheckBox("Match case")
        self.whole_words = QCheckBox("Whole words")
        grid.addWidget(self.match_case, 3, 0)
        grid.addWidget(self.whole_words, 3, 1)
        self.add(grid)
        self.find_button = QPushButton("Find")
        self.find_button.clicked.connect(self.find)
        self.found_label = hint("")
        self.row(self.find_button, self.found_label)
        self.results = QListWidget(objectName="formList")
        self.results.setMinimumHeight(120)
        self.results.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.itemChanged.connect(self._show_overlays)
        self.results.itemClicked.connect(self._go_to_hit)
        self.select_all = QPushButton("All", objectName="smallButton")
        self.select_all.clicked.connect(lambda: self._check_all(True))
        self.select_none = QPushButton("None", objectName="smallButton")
        self.select_none.clicked.connect(lambda: self._check_all(False))
        self.mark_found = QPushButton("Mark Selected")
        self.mark_found.clicked.connect(self.mark_selected)
        self.found_box = box(self.results, buttons(self.select_all, self.select_none,
                                                   self.mark_found))  # fmt: skip
        self.found_box.hide()
        self.add(self.found_box)

        self.section("Marked for redaction")
        self.marks_label = hint("")
        self.marks = QListWidget(objectName="formList")
        self.marks.setMinimumHeight(80)
        self.marks.currentItemChanged.connect(self._show_overlays)
        self.marks.itemClicked.connect(self._go_to_mark)
        self.unmark_button = QPushButton("Remove Mark", objectName="smallButton")
        self.unmark_button.clicked.connect(self.unmark)
        self.marks_box = box(self.marks, buttons(self.unmark_button))
        self.marks_box.hide()
        self.add(self.marks_label, self.marks_box)
        self.black = QRadioButton("Black boxes", checked=True)
        self.white = QRadioButton("White boxes")
        fills = QButtonGroup(self)
        fills.addButton(self.black)
        fills.addButton(self.white)
        self.row(self.black, self.white)
        self.drawings = QCheckBox("Remove drawings that touch a mark")
        self.drawings.setToolTip("Otherwise only drawings lying entirely inside a mark go.")
        self.apply_button = QPushButton("Apply Redactions…", objectName="accentButton")
        self.apply_button.clicked.connect(self.apply)
        self.add(self.drawings)
        self.row(self.apply_button)

        self.section("Hidden information")
        self.add(hint("Remove metadata, attached files, JavaScript, hidden layers and comments."))
        self.sanitize_button = QPushButton("Remove Hidden Information…")
        self.sanitize_button.clicked.connect(self.sanitize)
        self.row(self.sanitize_button)
        self._update_buttons()
        self.finish()

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        if info is None or self.info is None or info.doc_id != self.info.doc_id:
            self._show_hits([], quiet=True)
            self.host.set_overlays({})
        super().document_changed(info)
        self._update_buttons()

    def deactivated(self) -> None:
        self.mark_button.setChecked(False)
        self._token += 1
        self.host.set_overlays({})

    def refresh(self) -> None:
        self.call("redact.list", self._show_marks, failed=lambda _exc: True)

    # Marking by hand

    def _toggle_marking(self, on: bool) -> None:
        self._token += 1
        if on:
            self._request_area()
        elif self._waiting:  # stop the page view waiting for a drag
            self._waiting = False
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")

    def _request_area(self) -> None:
        token = self._token

        def chosen(page: int, rect: Rect) -> None:
            if token != self._token or not shiboken6.isValid(self):
                return
            self._waiting = False
            self.change("redact.mark", lambda _marks: self.refresh(), page=page, rects=[rect])
            if self.mark_button.isChecked():
                self._request_area()

        self._waiting = True
        self.host.request_area("Drag over what to redact", chosen)

    # Finding

    def find(self) -> None:
        terms = [term.strip() for term in self.terms.text().split(",") if term.strip()]
        patterns = [name for name, check in self.patterns.items() if check.isChecked()]
        if not terms and not patterns:
            self.found_label.setText("Type some words or choose what to look for.")
            return
        self.find_button.setEnabled(False)
        self.found_label.setText("Searching…")
        self.call(
            "redact.find", self._show_hits, failed=self._find_failed, title="Couldn't search",
            terms=terms, patterns=patterns, case_sensitive=self.match_case.isChecked(),
            whole_words=self.whole_words.isChecked(),
        )  # fmt: skip

    def _find_failed(self, _exc: Exception) -> bool:
        self.find_button.setEnabled(True)
        self.found_label.setText("")
        return False

    def _show_hits(self, hits: list[dict], quiet: bool = False) -> None:
        self.find_button.setEnabled(self.info is not None)
        self.results.blockSignals(True)
        self.results.clear()
        for hit in hits:
            kind = KINDS.get(hit["kind"], "")
            item = QListWidgetItem(f"Page {hit['page'] + 1} · {kind} · {hit['text']}")
            item.setToolTip(hit["text"])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            item.setData(HIT, hit)
            self.results.addItem(item)
        self.results.blockSignals(False)
        self.found_box.setVisible(bool(hits))
        if not quiet:
            self.found_label.setText(plural(len(hits), "match", "matches") if hits else
                                     "Nothing found.")  # fmt: skip
        self._show_overlays()

    def checked_hits(self) -> list[dict]:
        return [
            self.results.item(row).data(HIT)
            for row in range(self.results.count())
            if self.results.item(row).checkState() == Qt.CheckState.Checked
        ]

    def _check_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.results.blockSignals(True)
        for row in range(self.results.count()):
            self.results.item(row).setCheckState(state)
        self.results.blockSignals(False)
        self._show_overlays()

    def mark_selected(self) -> None:
        areas: dict[int, list[Rect]] = {}
        for hit in self.checked_hits():
            areas.setdefault(hit["page"], []).extend(hit["rects"])
        if areas:
            self.change("redact.mark", self._found_marked, areas=areas)

    def _found_marked(self, marks: list) -> None:
        self._show_hits([], quiet=True)
        self.found_label.setText(f"Marked {plural(len(marks), 'area')}.")
        self.refresh()

    def _go_to_hit(self, item: QListWidgetItem) -> None:
        if (hit := item.data(HIT)) is not None:
            self.host.go_to_page(hit["page"])

    # Marks

    def _show_marks(self, marks: list) -> None:
        self._marks = marks
        self.marks.blockSignals(True)
        self.marks.clear()
        counts: dict[int, int] = {}
        for mark in marks:
            counts[mark.page] = counts.get(mark.page, 0) + 1
            x0, y0, x1, y1 = mark.rect
            item = QListWidgetItem(f"Page {mark.page + 1}, area {counts[mark.page]}")
            item.setToolTip(f"{x1 - x0:.0f} \u00d7 {y1 - y0:.0f} pt")
            item.setData(MARK, mark)
            self.marks.addItem(item)
        self.marks.blockSignals(False)
        self.marks_box.setVisible(bool(marks))
        self.marks_label.setText(f"{plural(len(marks), 'area')} marked." if marks else
                                 "Nothing marked yet.")  # fmt: skip
        self._show_overlays()

    def _go_to_mark(self, item: QListWidgetItem) -> None:
        if (mark := item.data(MARK)) is not None:
            self.host.go_to_page(mark.page)

    def unmark(self) -> None:
        item = self.marks.currentItem()
        if item is not None and (mark := item.data(MARK)) is not None:
            self.change("redact.unmark", lambda _n: self.refresh(), marks=[(mark.page, mark.rect)])

    def _show_overlays(self, *_args: object) -> None:
        """Preview the checked search results and the selected mark on the pages."""
        overlays: dict[int, list[Rect]] = {}
        for hit in self.checked_hits():
            overlays.setdefault(hit["page"], []).extend(hit["rects"])
        item = self.marks.currentItem()
        if item is not None and (mark := item.data(MARK)) is not None:
            overlays.setdefault(mark.page, []).append(mark.rect)
        self.host.set_overlays(overlays)
        self._update_buttons()

    # Applying

    def apply(self) -> None:
        if not (count := len(self._marks)):
            return
        text = (f"This permanently removes the text, images and drawings under "
                f"{plural(count, 'marked area')}, along with comments, links and form fields "
                "that overlap them. You can undo until you close the document, but once it's "
                "saved, the content can't be recovered.")  # fmt: skip
        if not self.confirm("Apply Redactions?", text, "Apply Redactions"):
            return
        self.mark_button.setChecked(False)
        self.change(
            "redact.apply", self._applied, fill="white" if self.white.isChecked() else "black",
            graphics="touched" if self.drawings.isChecked() else "covered",
        )  # fmt: skip

    def _applied(self, count: int) -> None:
        self.host.show_message(f"Redacted {plural(count, 'area')}. Save to make it final.")
        self.refresh()

    def sanitize(self) -> None:
        text = ("Remove the document's metadata, attached files, JavaScript, hidden layers and "
                "comments? You can undo until you close the document.")  # fmt: skip
        if self.confirm("Remove Hidden Information?", text, "Remove"):
            self.change("redact.sanitize", self._sanitized)

    def _sanitized(self, removed: dict[str, int]) -> None:
        names = {"comments": "comment", "attachments": "attached file", "scripts": "script",
                 "hidden_layers": "hidden layer"}  # fmt: skip
        parts = [plural(n, names[key]) for key, n in removed.items() if n and key in names]
        if removed.get("metadata"):
            parts.append("the metadata")
        if not parts:
            self.host.show_message("There was no hidden information to remove.")
            return
        listed = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
        self.host.show_message(f"Removed {listed}.")
        self.refresh()

    def _update_buttons(self) -> None:
        has_document = self.info is not None
        for button in (self.mark_button, self.find_button, self.sanitize_button):
            button.setEnabled(has_document)
        self.mark_found.setEnabled(has_document and bool(self.checked_hits()))
        self.unmark_button.setEnabled(self.marks.currentItem() is not None)
        self.apply_button.setEnabled(has_document and bool(self._marks))


TOOL = ToolSpec(
    "redact", "Redact", "redact", "Protect",
    "Permanently remove sensitive text and images, or hidden information like metadata.",
    RedactPanel, order=20,
)  # fmt: skip
