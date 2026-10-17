"""Prepare a form: draw fields on the page, accept fields the app suggests for a flat form,
edit their properties, and flatten the form when it's done."""

from concurrent.futures import Future
from dataclasses import asdict
from string import Template

import shiboken6
from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, Rect
from pdfchat.core.engine.types import FormField
from pdfchat.ui.futures import on_done
from pdfchat.ui.icons import ICONS
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

FIELD = Qt.ItemDataRole.UserRole
"""Where list items keep their FormField (or, for suggestions, the suggestion dict)."""
PALETTE = (
    ("text", "Text"), ("multiline", "Paragraph"), ("date", "Date"),
    ("checkbox", "Checkbox"), ("radio", "Radio"), ("dropdown", "Dropdown"),
    ("listbox", "List"), ("signature", "Signature"), ("button", "Button"),
)  # fmt: skip
TITLES = {
    "text": "text field", "multiline": "paragraph field", "date": "date field",
    "checkbox": "checkbox", "radio": "radio button", "dropdown": "dropdown", "listbox": "list box",
    "signature": "signature field", "button": "button", "combobox": "dropdown",
}  # fmt: skip
DEFAULT_CHOICES = ["Option 1", "Option 2", "Option 3"]
GLYPHS = {
    "text": '<rect x="3" y="7" width="18" height="10" rx="2"/><path d="M7 10v4"/>',
    "multiline": '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/>'
                 '<path d="M7 9h10M7 12.5h10M7 16h6"/>',
    "date": '<rect x="4" y="5.5" width="16" height="14" rx="2"/>'
            '<path d="M4 10h16M8.5 3.5v4M15.5 3.5v4"/>',
    "checkbox": '<rect x="4.5" y="4.5" width="15" height="15" rx="3"/>'
                '<path d="m8 12.2 2.8 2.8L16.5 9"/>',
    "radio": '<circle cx="12" cy="12" r="7.5"/>'
             '<circle cx="12" cy="12" r="2.6" fill="currentColor"/>',
    "dropdown": '<rect x="3" y="7" width="18" height="10" rx="2"/><path d="m13.5 11 2 2 2-2"/>',
    "listbox": '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/>'
               '<path d="M7 8.5h10M7 15.5h10"/>'
               '<rect x="5.5" y="10.5" width="13" height="3" rx="1"/>',
    "button": '<rect x="3" y="7" width="18" height="10" rx="5"/><path d="M9 12h6"/>',
}  # fmt: skip
"""Line drawings for the field types, in the style of pdfchat.ui.icons."""
LINE_STYLE = (
    'fill="none" stroke="currentColor" stroke-width="1.75" '
    'stroke-linecap="round" stroke-linejoin="round"'
)

STYLE_SHEET = Template("""
QScrollArea#formScroll, QWidget#formContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QToolButton#fieldType {
    border: 1px solid transparent; border-radius: 8px; padding: 5px 2px; background: transparent;
}
QToolButton#fieldType:hover { background: $hover; }
QToolButton#fieldType:checked { background: $pressed; border: 1px solid $separator_strong; }
QListWidget {
    background: $surface; border: 1px solid $separator; border-radius: 8px; padding: 2px;
}
QListWidget::item { padding: 4px 6px; border-radius: 5px; }
QListWidget::item:selected { background: $accent; color: $accent_text; }
QFrame#fieldProperties {
    background: transparent; border: 1px solid $separator_strong; border-radius: 8px;
}
QPushButton#toolAction {
    text-align: left; padding: 7px 10px; border: none; border-radius: 7px; background: transparent;
}
QPushButton#toolAction:hover { background: $hover; }
QToolButton#linkButton { border: none; color: $accent; background: transparent; padding: 0px; }
QToolButton#linkButton:hover { text-decoration: underline; }
""")


def field_icon(kind: str) -> QIcon:
    """The line drawing for a field type, in the current theme's text color."""
    if kind == "signature":
        svg = ICONS["signature"]
    else:
        body = GLYPHS.get(kind, GLYPHS["text"])
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" {LINE_STYLE}>{body}</svg>'
        )
    colors = current_theme().colors
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48):
        icon.addPixmap(_render(svg, size, colors.text))
        icon.addPixmap(_render(svg, size, colors.accent_text), QIcon.Mode.Selected)
    return icon


def _render(svg: str, size: int, color: str) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(svg.replace("currentColor", QColor(color).name()).encode()))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter)
    painter.end()
    return pixmap


def design_kind(field: FormField) -> str:
    """The palette entry a listed field corresponds to (as far as FormField tells)."""
    if field.kind == "combobox":
        return "dropdown"
    if field.kind == "text" and field.multiline:
        return "multiline"
    return field.kind if field.kind in GLYPHS or field.kind == "signature" else "text"


class PreparePanel(ToolPanel):
    """Add fields by drawing them, review suggested fields, edit and flatten the form."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._token = 0
        self._waiting = False
        self._loads = 0
        self._doc_id: int | None = None
        self._select_xref: int | None = None
        self._properties: dict | None = None
        self._suggestions: list[dict] = []
        self._armed: str | None = None
        self._icons: dict[str, QIcon] = {}

        content = QWidget(objectName="formContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)

        layout.addWidget(QLabel("ADD A FIELD", objectName="toolSection"))
        grid = QGridLayout()
        grid.setSpacing(2)
        self.palette_buttons: dict[str, QToolButton] = {}
        for index, (kind, title) in enumerate(PALETTE):
            button = QToolButton(text=title, objectName="fieldType", checkable=True)
            button.setToolTip(f"Add a {TITLES[kind]}: click, then drag on the page")
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIconSize(QSize(22, 22))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda _c=False, kind=kind: self.draw(kind))
            self.palette_buttons[kind] = button
            grid.addWidget(button, index // 3, index % 3)
        layout.addLayout(grid)
        self.hint = QLabel("Choose a field type, then drag on the page where it should go.")
        self.hint.setObjectName("hint")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        layout.addSpacing(8)
        header = QHBoxLayout()
        self.fields_label = QLabel("FIELDS", objectName="toolSection")
        header.addWidget(self.fields_label)
        header.addStretch(1)
        self.detect_button = QToolButton(text="Auto-detect", objectName="linkButton")
        self.detect_button.setToolTip("Find fill-in lines, boxes and empty table cells")
        self.detect_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.detect_button.clicked.connect(self.detect)
        header.addWidget(self.detect_button)
        layout.addLayout(header)

        self.suggestion_box = QWidget()
        suggestions = QVBoxLayout(self.suggestion_box)
        suggestions.setContentsMargins(0, 0, 0, 6)
        suggestions.setSpacing(4)
        self.suggestion_label = QLabel(objectName="hint", wordWrap=True)
        self.suggestion_list = QListWidget()
        self.suggestion_list.setMinimumHeight(120)
        self.suggestion_list.currentRowChanged.connect(self._suggestion_selected)
        self.accept_button = QPushButton("Add Selected")
        self.accept_button.clicked.connect(self.accept_suggestions)
        self.dismiss_button = QPushButton("Dismiss")
        self.dismiss_button.clicked.connect(self.dismiss_suggestions)
        row = QHBoxLayout()
        row.addWidget(self.accept_button)
        row.addWidget(self.dismiss_button)
        row.addStretch(1)
        suggestions.addWidget(self.suggestion_label)
        suggestions.addWidget(self.suggestion_list)
        suggestions.addLayout(row)
        self.suggestion_box.hide()
        layout.addWidget(self.suggestion_box)

        self.field_list = QListWidget()
        self.field_list.setMinimumHeight(150)
        self.field_list.currentRowChanged.connect(self._field_selected)
        layout.addWidget(self.field_list, 1)
        self.empty_label = QLabel("No fields yet.", objectName="hint")
        layout.addWidget(self.empty_label)

        self.properties = QFrame(objectName="fieldProperties")
        form = QFormLayout(self.properties)
        form.setContentsMargins(10, 10, 10, 10)
        form.setSpacing(6)
        self.name_edit = QLineEdit()
        self.export_edit = QLineEdit(toolTip="The value the field has when it's selected")
        self.choices_edit = QPlainTextEdit(placeholderText="One choice per line")
        self.choices_edit.setFixedHeight(76)
        self.font_box = QSpinBox(minimum=0, maximum=96, suffix=" pt", specialValueText="Auto")
        self.required_box = QCheckBox("Required")
        self.read_only_box = QCheckBox("Read only")
        self.multiline_box = QCheckBox("Multiple lines")
        form.addRow("Name", self.name_edit)
        form.addRow("Value", self.export_edit)
        form.addRow("Choices", self.choices_edit)
        form.addRow("Font size", self.font_box)
        flags = QHBoxLayout()
        flags.addWidget(self.required_box)
        flags.addWidget(self.read_only_box)
        flags.addStretch(1)
        form.addRow(flags)
        form.addRow(self.multiline_box)
        buttons = QHBoxLayout()
        self.move_button = QPushButton("Move…", toolTip="Drag a new area for this field")
        self.move_button.clicked.connect(self.move_field)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self.delete_field)
        self.apply_button = QPushButton("Apply")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self.apply_properties)
        self.name_edit.returnPressed.connect(self.apply_properties)
        buttons.addWidget(self.move_button)
        buttons.addWidget(self.delete_button)
        buttons.addStretch(1)
        buttons.addWidget(self.apply_button)
        form.addRow(buttons)
        self._form = form
        self.properties.hide()
        layout.addWidget(self.properties)

        layout.addSpacing(8)
        self.flatten_button = QPushButton("Flatten Form…", objectName="toolAction")
        self.flatten_button.setToolTip("Turn the fields into ordinary page content")
        self.flatten_button.clicked.connect(self.flatten)
        layout.addWidget(self.flatten_button)

        scroll = QScrollArea(objectName="formScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._show_fields([])

    # Drawing fields

    def draw(self, kind: str) -> None:
        """Arm the palette: the next area dragged on the page becomes a ``kind`` field."""
        if self.host.document() is None or (self._waiting and self._armed == kind):
            self._cancel()  # a second click on the armed field type disarms it
            return
        token = self._begin()
        self._armed = kind
        for name, button in self.palette_buttons.items():
            button.setChecked(name == kind)
        group = self._selected_radio_group() if kind == "radio" else None
        joining = f" It joins the group “{group}”." if group else ""
        self.hint.setText(f"Drag on the page where the {TITLES[kind]} should go.{joining}")

        def chosen(page: int, rect: Rect) -> None:
            if not self._current(token):
                return
            self._end()
            info = self.host.document()
            if info is None:
                return
            options: dict = {"choices": DEFAULT_CHOICES} if kind in ("dropdown", "listbox") else {}
            if group:
                options["field_name"] = group
            self._change(
                self.host.engine.run(
                    info.doc_id, "forms.add_field", page=page, kind=kind, rect=rect, **options
                )
            )

        self.host.request_area(f"Drag on the page where the {TITLES[kind]} should go", chosen)

    def move_field(self) -> None:
        field = self.current_field()
        if field is None:
            return
        token = self._begin()
        self.hint.setText(f"Drag the new area for “{field.name}”.")

        def chosen(page: int, rect: Rect) -> None:
            if not self._current(token):
                return
            self._end()
            if page != field.page:
                self.host.show_message("A field can only move within its page.")
                return
            self._update_field(field, rect=rect)

        self.host.request_area(f"Drag the new area for “{field.name}”", chosen)

    # The field list

    def refresh(self) -> None:
        """Reload the document's fields."""
        info = self.host.document()
        self._loads += 1
        if info is None:
            self._show_fields([])
            return
        load = self._loads
        future = self.host.engine.run(info.doc_id, "forms.fields")
        on_done(future, lambda done: self._fields_loaded(done, load))

    def current_field(self) -> FormField | None:
        item = self.field_list.currentItem()
        return item.data(FIELD) if item is not None else None

    def select_field(self, row: int) -> None:
        self.field_list.setCurrentRow(row)

    def _fields_loaded(self, future: Future, load: int) -> None:
        if not shiboken6.isValid(self) or load != self._loads:
            return
        try:
            fields = future.result()
        except EngineError as exc:
            self.host.show_message(f"Couldn't read the form fields: {exc}")
            return
        self._show_fields(fields)

    def _show_fields(self, fields: list[FormField]) -> None:
        """List ``fields``, keeping (or moving to) the selection; nothing happens when the list
        is unchanged, so a refresh never moves the page view."""
        current = self.current_field()
        listed = [self.field_list.item(row).data(FIELD) for row in range(self.field_list.count())]
        wanted, self._select_xref = self._select_xref, None
        if fields == listed and (wanted is None or (current and current.xref == wanted)):
            return
        if wanted is None and current is not None:
            wanted = current.xref
        self.field_list.blockSignals(True)
        self.field_list.clear()
        selected = -1
        for row, field in enumerate(fields):
            text = f"{field.name} ({field.on_value})" if field.kind == "radio" else field.name
            item = QListWidgetItem(self._icon(design_kind(field)), text)
            item.setData(FIELD, field)
            kind = TITLES.get(field.kind, field.kind).capitalize()
            item.setToolTip(f"{kind} on page {field.page + 1}")
            self.field_list.addItem(item)
            if field.xref == wanted:
                selected = row
        self.field_list.setCurrentRow(selected)
        self.field_list.blockSignals(False)
        count = len(fields)
        self.fields_label.setText(f"FIELDS ({count})" if count else "FIELDS")
        self.empty_label.setVisible(not count)
        self.flatten_button.setEnabled(bool(count))
        if self.current_field() != current or self._properties is None:
            self._field_selected(selected)

    def _field_selected(self, row: int) -> None:
        field = self.current_field() if row >= 0 else None
        self._properties = None
        if field is None:
            self.properties.hide()
            if not self._suggestions:
                self.host.set_overlays({})
            return
        if field.page != self.host.current_page():
            self.host.go_to_page(field.page)
        self.host.set_overlays({field.page: [field.rect]})
        info = self.host.document()
        if info is None:
            return
        future = self.host.engine.run(
            info.doc_id, "forms.properties", page=field.page, xref=field.xref
        )
        on_done(future, lambda done: self._properties_loaded(done, field))

    def _properties_loaded(self, future: Future, field: FormField) -> None:
        if not shiboken6.isValid(self) or self.current_field() != field:
            return
        try:
            props = future.result()
        except EngineError:
            self.properties.hide()
            return
        self._properties = props
        kind = props["kind"]
        self.name_edit.setText(props["field_name"])
        self.export_edit.setText(props["export_value"])
        self.choices_edit.setPlainText("\n".join(props["choices"]))
        self.font_box.setValue(round(props["font_size"]))
        self.required_box.setChecked(props["required"])
        self.read_only_box.setChecked(props["read_only"])
        self.multiline_box.setChecked(props["multiline"])
        rows = {
            self.export_edit: kind in ("checkbox", "radio"),
            self.choices_edit: kind in ("dropdown", "listbox"),
            self.font_box: kind in ("text", "multiline", "date", "dropdown", "listbox"),
            self.multiline_box: kind in ("text", "multiline"),
        }
        for widget, visible in rows.items():
            self._form.setRowVisible(widget, visible)
        self.properties.show()

    # Editing

    def apply_properties(self) -> None:
        """Save what changed in the properties of the selected field."""
        field, props = self.current_field(), self._properties
        if field is None or props is None:
            return
        wanted = {
            "field_name": self.name_edit.text().strip(),
            "required": self.required_box.isChecked(),
            "read_only": self.read_only_box.isChecked(),
        }
        kind = props["kind"]
        if kind in ("checkbox", "radio"):
            wanted["export_value"] = self.export_edit.text().strip()
        if kind in ("dropdown", "listbox"):
            lines = self.choices_edit.toPlainText().splitlines()
            wanted["choices"] = [line.strip() for line in lines if line.strip()]
        if kind in ("text", "multiline", "date", "dropdown", "listbox"):
            wanted["font_size"] = float(self.font_box.value())
        if kind in ("text", "multiline"):
            wanted["multiline"] = self.multiline_box.isChecked()
        changes = {key: value for key, value in wanted.items() if value != props.get(key)}
        if changes.get("field_name") == "":
            self.host.show_message("A field needs a name.")
            return
        if changes:
            self._update_field(field, **changes)

    def delete_field(self) -> None:
        field = self.current_field()
        info = self.host.document()
        if field is None or info is None:
            return
        row = self.field_list.currentRow()
        if self.field_list.count() > 1:  # select the neighbour once the list reloads
            neighbour = self.field_list.item(
                row + 1 if row + 1 < self.field_list.count() else row - 1
            )
            self._select_xref = neighbour.data(FIELD).xref
        self._change(
            self.host.engine.run(
                info.doc_id, "forms.delete_field", page=field.page, xref=field.xref
            )
        )

    def flatten(self) -> None:
        info = self.host.document()
        if info is None or not self.field_list.count():
            return
        answer = QMessageBox.question(
            self,
            "Flatten Form",
            "Flattening turns every field into ordinary page content: what's filled in stays "
            "visible, but the form can't be filled in any more.\n\n"
            "You can undo this until you close the document.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._change(self.host.engine.run(info.doc_id, "forms.flatten"))

    def _update_field(self, field: FormField, **changes: object) -> None:
        info = self.host.document()
        if info is None:
            return
        self._select_xref = field.xref
        self._change(
            self.host.engine.run(
                info.doc_id, "forms.update_field", page=field.page, xref=field.xref, **changes
            )
        )

    def _change(self, future: Future) -> None:
        """Hand a document change to the host, then reload the list once it's made."""
        self.host.apply_edit(future)
        on_done(future, self._changed)

    def _changed(self, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        if not future.cancelled() and future.exception() is None:
            value = future.result().value
            if isinstance(value, list) and value and isinstance(value[0], FormField):
                value = value[0]
            if isinstance(value, FormField):
                self._select_xref = value.xref
        else:
            self._select_xref = None
        self.refresh()

    # Suggestions

    def detect(self) -> None:
        """Look for places that want a field, and list them for review."""
        info = self.host.document()
        if info is None:
            return
        self.detect_button.setEnabled(False)
        self.suggestion_label.setText("Looking for fields…")
        future = self.host.engine.run(info.doc_id, "forms.detect")
        on_done(future, lambda done: self._detected(done, info.doc_id))

    def accept_suggestions(self) -> None:
        info = self.host.document()
        chosen = [
            self.suggestion_list.item(row).data(FIELD)
            for row in range(self.suggestion_list.count())
            if self.suggestion_list.item(row).checkState() == Qt.CheckState.Checked
        ]
        if info is None or not chosen:
            return
        specs = [
            {"page": s["page"], "kind": s["kind"], "rect": s["rect"], "field_name": s["field_name"]}
            for s in chosen
        ]
        self._clear_suggestions()
        self._change(self.host.engine.run(info.doc_id, "forms.add_fields", fields=specs))

    def dismiss_suggestions(self) -> None:
        self._clear_suggestions()
        self._field_selected(self.field_list.currentRow())

    def _detected(self, future: Future, doc_id: int) -> None:
        if not shiboken6.isValid(self):
            return
        self.detect_button.setEnabled(True)
        info = self.host.document()
        if info is None or info.doc_id != doc_id:
            return
        try:
            found = future.result()
        except EngineError as exc:
            self.host.show_error("Couldn't look for fields", str(exc))
            return
        if not found:
            self._clear_suggestions()
            self.host.show_message("No more places for fields were found.")
            return
        self._suggestions = found
        self.suggestion_list.clear()
        for suggestion in found:
            kind = suggestion["kind"]
            text = f"{suggestion['field_name']} · {TITLES[kind]} · page {suggestion['page'] + 1}"
            item = QListWidgetItem(self._icon(kind), text)
            item.setData(FIELD, suggestion)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.suggestion_list.addItem(item)
        count = len(found)
        self.suggestion_label.setText(
            f"Found {count} place{'s' if count != 1 else ''} for fields, marked on the pages. "
            "Untick any you don't want."
        )
        self.suggestion_box.show()
        overlays: dict[int, list[Rect]] = {}
        for suggestion in found:
            overlays.setdefault(suggestion["page"], []).append(suggestion["rect"])
        self.host.set_overlays(overlays)
        self.host.go_to_page(found[0]["page"])

    def _suggestion_selected(self, row: int) -> None:
        if 0 <= row < len(self._suggestions):
            self.host.go_to_page(self._suggestions[row]["page"])

    def _clear_suggestions(self) -> None:
        self._suggestions = []
        self.suggestion_list.clear()
        self.suggestion_box.hide()
        self.host.set_overlays({})

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        doc_id = info.doc_id if info is not None else None
        if doc_id != self._doc_id:
            self._doc_id = doc_id
            self._cancel()
            self._clear_suggestions()
            self.field_list.clear()
        self.refresh()

    def deactivated(self) -> None:
        self._cancel()
        self.host.set_overlays({})

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()

    def content_changed(self) -> None:
        self.refresh()  # fields may have come or gone with an undo or redo

    def _selected_radio_group(self) -> str | None:
        field = self.current_field()
        return field.name if field is not None and field.kind == "radio" else None

    def _begin(self) -> int:
        self._token += 1
        self._waiting = True
        return self._token

    def _current(self, token: int) -> bool:
        return token == self._token and shiboken6.isValid(self)

    def _end(self) -> None:
        self._waiting = False
        self._armed = None
        for button in self.palette_buttons.values():
            button.setChecked(False)
        self.hint.setText("Choose a field type, then drag on the page where it should go.")

    def _cancel(self) -> None:
        """Forget a pending area request and, where the host can, leave its picking mode."""
        self._token += 1
        waiting, self._waiting = self._waiting, False
        self._end()
        if waiting:
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(current_theme().colors)))
        self._icons.clear()
        for kind, button in self.palette_buttons.items():
            button.setIcon(self._icon(kind))
        for row in range(self.field_list.count()):
            item = self.field_list.item(row)
            item.setIcon(self._icon(design_kind(item.data(FIELD))))
        for row in range(self.suggestion_list.count()):
            item = self.suggestion_list.item(row)
            item.setIcon(self._icon(item.data(FIELD)["kind"]))

    def _icon(self, kind: str) -> QIcon:
        if kind not in self._icons:
            self._icons[kind] = field_icon(kind)
        return self._icons[kind]


TOOL = ToolSpec(
    "prepare-form", "Prepare a form", "form", "Edit",
    "Add text fields, checkboxes, dropdowns and signature fields, or let PDF Chat find them.",
    PreparePanel, order=40,
)  # fmt: skip
