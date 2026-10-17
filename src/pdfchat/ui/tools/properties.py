"""Document properties: edit the title, author, subject and keywords; see dates, PDF version,
page sizes, file size, security and fonts."""

import os

from PySide6.QtCore import QDateTime, QLocale, Qt
from PySide6.QtWidgets import (
    QFormLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
)

from pdfchat.ui.tools import ToolHost, ToolSpec
from pdfchat.ui.tools.protect import PERMISSIONS, FormPanel, hint, human_size

EDITABLE = (
    ("title", "Title"),
    ("author", "Author"),
    ("subject", "Subject"),
    ("keywords", "Keywords"),
)
PAPER = {
    "Letter": (612, 792),
    "Legal": (612, 1008),
    "Tabloid": (792, 1224),
    "A3": (842, 1191),
    "A4": (595, 842),
    "A5": (420, 595),
    "B5": (499, 709),
}
"""Common paper sizes in points (portrait)."""
TIMES = " \u00d7 "
FONT_TYPES = {
    "Type0": "Type 0 (CID)",
    "Type1": "Type 1",
    "Type3": "Type 3",
    "MMType1": "Multiple Master",
}


def describe_size(width: float, height: float) -> str:
    """A page size as people know it: its paper name when it has one, and its dimensions."""
    if QLocale().measurementSystem() == QLocale.MeasurementSystem.MetricSystem:
        dimensions = f"{width / 72 * 25.4:.0f}{TIMES}{height / 72 * 25.4:.0f} mm"
    else:
        dimensions = f"{width / 72:.2f}{TIMES}{height / 72:.2f} in"
    for name, (short, long) in PAPER.items():
        if abs(min(width, height) - short) < 2 and abs(max(width, height) - long) < 2:
            turned = ", landscape" if width > height else ""
            return f"{name}{turned} ({dimensions})"
    return dimensions


def describe_date(iso: str) -> str:
    if not iso:
        return "Unknown"
    moment = QDateTime.fromString(iso, Qt.DateFormat.ISODate)
    if not moment.isValid():
        return iso
    return QLocale().toString(moment.toLocalTime(), QLocale.FormatType.ShortFormat)


class PropertiesPanel(FormPanel):
    """Shows what the document says about itself, and edits its description."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self.loaded: dict[str, str] = {}

        self.section("Description")
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setVerticalSpacing(6)
        self.fields: dict[str, QLineEdit] = {}
        for key, title in EDITABLE:
            field = QLineEdit()
            field.setClearButtonEnabled(True)
            field.textEdited.connect(self._edited)
            field.returnPressed.connect(self.save)
            self.fields[key] = field
            form.addRow(title, field)
        self.add(form)
        self.save_button = QPushButton("Save Changes", objectName="accentButton")
        self.save_button.clicked.connect(self.save)
        self.revert_button = QPushButton("Revert")
        self.revert_button.clicked.connect(self.revert)
        self.row(self.save_button, self.revert_button)

        self.section("Document")
        self.details = QFormLayout()
        self.details.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.details.setVerticalSpacing(4)
        self.values: dict[str, QLabel] = {}
        for key, title in (
            ("created", "Created"), ("modified", "Modified"), ("creator", "Application"),
            ("producer", "PDF producer"), ("pdf_version", "PDF version"), ("pages", "Pages"),
            ("page_size", "Page size"), ("file_size", "File size"), ("tagged", "Tagged PDF"),
            ("fast_web_view", "Fast web view"), ("contents", "Contains"),
        ):  # fmt: skip
            value = QLabel(wordWrap=True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.values[key] = value
            label = hint(title)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            self.details.addRow(label, value)
        self.add(self.details)

        self.section("Security")
        self.security = QLabel(wordWrap=True)
        self.add(self.security)

        self.section("Fonts")
        self.fonts_label = hint("")
        self.fonts = QListWidget(objectName="formList")
        self.fonts.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.fonts.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.fonts.setMinimumHeight(110)
        self.add(self.fonts_label, self.fonts)
        self._edited()
        self.finish()

    def refresh(self) -> None:
        self.call("doc.properties", self.show_properties, failed=lambda _exc: True)

    def show_properties(self, properties: dict) -> None:
        if not self.is_edited():  # never overwrite what the user is typing
            self.loaded = {key: properties.get(key, "") for key, _title in EDITABLE}
            for key, field in self.fields.items():
                field.setText(self.loaded[key])
        values = self.values
        values["created"].setText(describe_date(properties["created"]))
        values["modified"].setText(describe_date(properties["modified"]))
        values["creator"].setText(properties["creator"] or "Unknown")
        values["producer"].setText(properties["producer"] or "Unknown")
        values["pdf_version"].setText(properties["pdf_version"] or "Unknown")
        values["pages"].setText(f"{properties['page_count']:,}")
        sizes = properties["page_sizes"]
        values["page_size"].setText(
            "\n".join(
                describe_size(width, height) + (f" — {count} pages" if len(sizes) > 1 else "")
                for width, height, count in sizes[:6]
            )
            + ("\n…" if len(sizes) > 6 else "")
        )
        size = properties["file_size"]
        if size is None and self.info is not None:
            size = _file_size(self.info.path)
        values["file_size"].setText(human_size(size) if size else "Not saved yet")
        values["tagged"].setText("Yes" if properties["tagged"] else "No")
        values["fast_web_view"].setText("Yes" if properties["fast_web_view"] else "No")
        contents = [
            f"{properties[key]:,} {word}{'' if properties[key] == 1 else 's'}"
            for key, word in (("form_fields", "form field"), ("attachments", "attachment"),
                              ("layers", "layer"))
            if properties.get(key)
        ]  # fmt: skip
        values["contents"].setText(", ".join(contents) or "No form fields, attachments or layers")
        self.security.setText(self._security_text(properties))
        self._show_fonts(properties["fonts"])
        self._edited()

    def _security_text(self, properties: dict) -> str:
        if not properties["encryption"]:
            return "No security. Anyone can open, print and change this document."
        lines = [f"Protected with {properties['encryption']} encryption."]
        if self.info is not None and self.info.password_protected:
            lines.append("Opening it needs a password.")
        withheld = [label.lower() for name, label in PERMISSIONS
                    if not properties["permissions"].get(name, True)]  # fmt: skip
        lines.append(
            f"Not allowed: {', '.join(withheld)}." if withheld else "Nothing is restricted."
        )
        return " ".join(lines)

    def _show_fonts(self, fonts: list[dict]) -> None:
        self.fonts.clear()
        for font in fonts:
            if font["embedded"]:
                status = "Embedded subset" if font["subset"] else "Embedded"
            else:
                status = "Not embedded"
            kind = FONT_TYPES.get(font["type"], font["type"])
            item = QListWidgetItem(f"{font['name']}\n{kind} · {status}")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.fonts.addItem(item)
        count = len(fonts)
        missing = sum(not font["embedded"] for font in fonts)
        if not fonts:
            summary = "This document uses no fonts; it may be a scan."
        elif missing:
            which = "it isn't" if count == 1 else f"{missing} aren't"
            summary = (f"{count} font{'s' if count != 1 else ''}; {which} embedded, so other "
                       "computers may show a similar font instead.")  # fmt: skip
        else:
            summary = f"{count} font{'s' if count != 1 else ''}, all embedded."
        self.fonts_label.setText(summary)
        self.fonts.setVisible(bool(fonts))
        if fonts:  # as tall as its rows, up to six
            rows = self.fonts.sizeHintForRow(0) * min(count, 6)
            self.fonts.setFixedHeight(rows + 2 * self.fonts.frameWidth() + 8)

    # Editing

    def changes(self) -> dict[str, str]:
        return {
            key: field.text().strip()
            for key, field in self.fields.items()
            if field.text().strip() != self.loaded.get(key, "")
        }

    def is_edited(self) -> bool:
        return bool(self.loaded) and bool(self.changes())

    def _edited(self, *_args: object) -> None:
        edited = self.is_edited()
        self.save_button.setEnabled(edited and self.info is not None)
        self.revert_button.setEnabled(edited)

    def save(self) -> None:
        if changes := self.changes():
            self.change("doc.set_metadata", self._saved, **changes)

    def _saved(self, values: dict[str, str]) -> None:
        self.loaded = {key: values.get(key, "") for key, _title in EDITABLE}
        for key, field in self.fields.items():
            field.setText(self.loaded[key])
        self.host.show_message("Document properties changed. Save the document to keep them.")
        self.refresh()

    def revert(self) -> None:
        for key, field in self.fields.items():
            field.setText(self.loaded.get(key, ""))
        self._edited()


def _file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


TOOL = ToolSpec(
    "properties", "Document properties", "info", "More",
    "See and edit the title, author and keywords, and check fonts, security and page sizes.",
    PropertiesPanel, order=40,
)  # fmt: skip
