"""Protect: require a password to open a PDF, restrict printing, copying and editing, or remove
its security. Each writes a new file; the open document stays as it is.

Also home to :class:`FormPanel`, the one-column panel layout (with engine and dialog helpers)
shared by the Protect, Redact, Compress, decoration and Properties tools.
"""

import math
import re
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QLocale, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, InvalidPassword, PasswordRequired
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

STYLE_SHEET = Template("""
QScrollArea#formScroll, QWidget#formContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QLabel#problem { color: $danger; }
QLabel#resultTitle { color: $text; font-weight: 600; font-size: 12pt; }
QFrame#card { background: $surface; border: 1px solid $separator; border-radius: 8px; }
QFrame#card QLabel { background: transparent; }
QListWidget#formList {
    background: $surface; color: $text; border: 1px solid $separator; border-radius: 8px;
    outline: none; padding: 2px;
}
QListWidget#formList::item { padding: 3px 4px; border-radius: 5px; }
QListWidget#formList::item:selected { background: $pressed; color: $text; }
QCheckBox, QRadioButton { color: $text; spacing: 7px; }
QPushButton#destructiveButton { color: $danger; }
QPushButton#smallButton { padding: 3px 9px; border-radius: 6px; }
QToolButton#swatch { border: 2px solid transparent; border-radius: 13px; padding: 2px; }
QToolButton#swatch:checked { border-color: $accent; }
QLabel#preview { background: transparent; }
""")

SYSTEM_COLORS = {
    "red": ("#ff3b30", "#ff453a"),
    "orange": ("#ff9500", "#ff9f0a"),
    "yellow": ("#ffcc00", "#ffd60a"),
    "green": ("#34c759", "#30d158"),
    "danger": ("#d70015", "#ff6961"),
}
"""Apple's system colors as (light, dark)."""

PERMISSIONS = (
    ("print", "Printing"),
    ("copy", "Copying text and images"),
    ("modify", "Editing pages and content"),
    ("annotate", "Adding comments"),
    ("fill_forms", "Filling in forms and signing"),
    ("assemble", "Inserting, deleting and rotating pages"),
)
"""The engine's permission names (pdfchat.core.ops.security.PERMISSIONS) and what they mean."""

COMMON_PASSWORDS = frozenset(
    "password passw0rd 123456 12345678 123456789 1234567890 qwerty qwertyuiop letmein welcome "
    "admin iloveyou monkey dragon abc123 111111 000000 secret sunshine football".split()
)
SEQUENCES = ("abcdefghijklmnopqrstuvwxyz", "0123456789", "qwertyuiopasdfghjklzxcvbnm")


def system_color(name: str) -> str:
    return SYSTEM_COLORS[name][1 if current_theme().dark else 0]


def hint(text: str) -> QLabel:
    label = QLabel(text, objectName="hint", wordWrap=True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def human_size(size: int) -> str:
    """A byte count as people read it, e.g. "1.4 MB"."""
    return QLocale().formattedDataSize(size, 1, QLocale.DataSizeFormat.DataSizeSIFormat)


def password_strength(password: str) -> tuple[int, str]:
    """A rough strength from 0 (very weak) to 4 (very strong), with a word for it."""
    if not password:
        return 0, ""
    classes = ((r"[a-z]", 26), (r"[A-Z]", 26), (r"\d", 10), (r"[^\w\s]|_", 33), (r"\s", 1),
               (r"[^\x00-\x7f]", 64))  # fmt: skip
    pool = sum(size for pattern, size in classes if re.search(pattern, password))
    unique = len(set(password))
    bits = math.log2(max(pool, 2)) * (unique + (len(password) - unique) / 2)
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or any(lowered in seq for seq in SEQUENCES) or unique < 3:
        bits = min(bits, 20)
    score = sum(bits >= limit for limit in (35, 50, 65, 85))
    return score, ("Very weak", "Weak", "Fair", "Strong", "Very strong")[score]


class FormPanel(ToolPanel):
    """A tool panel laid out as one scrolling column of sections, with helpers to run engine
    operations on the current document and to ask for files, passwords and confirmation."""

    def __init__(self, host: ToolHost, intro: str = "") -> None:
        super().__init__(host)
        self.info: DocumentInfo | None = host.document()
        content = QWidget(objectName="formContent")
        self.column = QVBoxLayout(content)
        self.column.setContentsMargins(14, 10, 14, 14)
        self.column.setSpacing(6)
        if intro:
            self.column.addWidget(hint(intro))
        scroll = QScrollArea(objectName="formScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        current_theme().changed.connect(self._theme_changed)

    # Layout

    def section(self, title: str) -> None:
        if self.column.count():
            self.column.addSpacing(10)
        self.column.addWidget(QLabel(title.upper(), objectName="toolSection"))

    def add(self, *items: QWidget | QLayout) -> None:
        for item in items:
            if isinstance(item, QLayout):
                self.column.addLayout(item)
            else:
                self.column.addWidget(item)

    def row(self, *items: QWidget, stretch: bool = True) -> QHBoxLayout:
        layout = QHBoxLayout()
        layout.setSpacing(6)
        for item in items:
            layout.addWidget(item)
        if stretch:
            layout.addStretch(1)
        self.column.addLayout(layout)
        return layout

    def finish(self) -> None:
        """Call at the end of the subclass's __init__."""
        self.column.addStretch(1)
        self._theme_changed()
        self.refresh()

    # Document

    def document_changed(self, info: DocumentInfo | None) -> None:
        self.info = info
        self.refresh()

    def content_changed(self) -> None:
        self.refresh()

    def refresh(self) -> None:
        """Re-read what the panel shows; called when the document changes or is edited (an
        edit, undo or redo)."""

    # Engine

    def call(
        self,
        name: str,
        done: Callable[[object], None],
        *,
        failed: Callable[[EngineError], bool] | None = None,
        title: str = "Something went wrong",
        **kwargs: object,
    ) -> Future | None:
        """Run a read-only operation on the current document; ``done`` gets its result on the
        GUI thread. Errors go to ``failed`` (when it returns True they're handled) or to the
        host as ``title``."""
        info = self.host.document()
        if info is None:
            return None
        future = self.host.engine.run(info.doc_id, name, **kwargs)
        on_done(future, lambda finished: self._deliver(finished, done, failed, title, False))
        return future

    def change(
        self, name: str, done: Callable[[object], None] | None = None, **kwargs: object
    ) -> Future | None:
        """Run an operation that changes the document. The host tracks it (undo, re-rendering,
        error reports); ``done`` gets the EditResult's value when it succeeds."""
        info = self.host.document()
        if info is None:
            return None
        future = self.host.engine.run(info.doc_id, name, **kwargs)
        self.host.apply_edit(future)
        if done is not None:
            # the host reports failures of changes itself
            on_done(future, lambda finished: self._deliver(finished, done, None, "", True))
        return future

    def _deliver(self, future: Future, done, failed, title: str, edit: bool) -> None:
        if not shiboken6.isValid(self):
            return
        try:
            result = future.result()
        except EngineError as exc:
            if not edit and (failed is None or not failed(exc)):
                self.host.show_error(title, str(exc))
            return
        done(result.value if edit else result)

    # Dialogs

    def ask_save_path(self, title: str, suffix: str) -> str | None:
        """A PDF file name chosen by the user, suggested next to the document."""
        source = Path(self.info.path) if self.info is not None else Path.home() / "Document.pdf"
        suggested = str(source.with_name(f"{source.stem}-{suffix}.pdf"))
        path, _ = QFileDialog.getSaveFileName(self, title, suggested, "PDF files (*.pdf)")
        if not path:
            return None
        return path if path.lower().endswith(".pdf") else f"{path}.pdf"

    def ask_password(self, title: str, prompt: str) -> str | None:
        text, ok = QInputDialog.getText(self, title, prompt, QLineEdit.EchoMode.Password)
        return text if ok and text else None

    def confirm(self, title: str, text: str, action: str) -> bool:
        """Ask before something that can't be taken back; True if the user chose ``action``."""
        box = QMessageBox(QMessageBox.Icon.Warning, title, text, parent=self)
        accept = box.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is accept

    def retry_with_password(
        self, exc: EngineError, title: str, retry: Callable[[str], None]
    ) -> bool:
        """Handle PasswordRequired by asking for a password and calling ``retry`` with it."""
        if not isinstance(exc, PasswordRequired):
            return False
        prompt = f"{exc}. Try again:" if isinstance(exc, InvalidPassword) else f"{exc}:"
        if (password := self.ask_password(title, prompt)) is not None:
            retry(password)
        return True

    def _theme_changed(self) -> None:
        if shiboken6.isValid(self):
            colors = asdict(current_theme().colors)
            self.setStyleSheet(STYLE_SHEET.substitute(colors, danger=system_color("danger")))


class ResultCard(QFrame):
    """What a finished save produced: a line or two, and buttons to open or dismiss it."""

    def __init__(self, open_file: Callable[[str], None], parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="card")
        self.path = ""
        self._open_file = open_file
        self.title = QLabel(objectName="resultTitle", wordWrap=True)
        self.detail = hint("")
        self.open_button = QPushButton("Open")
        self.open_button.clicked.connect(lambda: self._open_file(self.path))
        self.keep_button = QPushButton("Done")
        self.keep_button.clicked.connect(self.hide)
        self.buttons = QHBoxLayout()
        self.buttons.addStretch(1)
        self.buttons.addWidget(self.keep_button)
        self.buttons.addWidget(self.open_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(4)
        layout.addWidget(self.title)
        layout.addWidget(self.detail)
        layout.addLayout(self.buttons)
        self.hide()

    def show_result(self, path: str, title: str, detail: str = "") -> None:
        self.path = path
        self.title.setText(title)
        self.detail.setText(detail or Path(path).name)
        self.show()


class StrengthMeter(QWidget):
    """Four short bars that fill up and turn green as a password gets stronger."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.score = 0
        self.active = False
        self.setFixedHeight(4)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_score(self, score: int, active: bool) -> None:
        self.score, self.active = score, active
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(160, 4)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        lit = ("red", "orange", "yellow", "green", "green")[self.score]
        gap = 4
        width = (self.width() - 3 * gap) / 4
        for index in range(4):
            on = self.active and index <= max(self.score - 1, 0)
            color = QColor(system_color(lit) if on else current_theme().colors.secondary)
            if not on:
                color.setAlpha(55)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(index * (width + gap), 0, width, 4), 2, 2)


def password_field(placeholder: str) -> QLineEdit:
    field = QLineEdit(placeholderText=placeholder)
    field.setEchoMode(QLineEdit.EchoMode.Password)
    field.setClearButtonEnabled(True)
    return field


class ProtectPanel(FormPanel):
    """Choose a password to open and/or restrictions, then save a protected copy."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(
            host,
            "Require a password to open this PDF, or limit what others can do with it. You'll "
            "save a protected copy; this document stays as it is.",
        )
        self.properties: dict = {}

        self.section("Security")
        self.status = QLabel("Checking…", wordWrap=True)
        self.remove_button = QPushButton("Remove Security…")
        self.remove_button.clicked.connect(self.remove_security)
        self.remove_button.hide()
        self.add(self.status)
        self.row(self.remove_button)

        self.section("Password to open")
        self.require_open = QCheckBox("Require a password to open the document")
        self.open_password = password_field("Password")
        self.open_confirm = password_field("Confirm password")
        self.meter = StrengthMeter()
        self.strength = hint("")
        self.add(
            self.require_open, self.open_password, self.meter, self.strength, self.open_confirm
        )

        self.section("Permissions")
        self.restrict = QCheckBox("Restrict printing, copying and editing")
        self.owner_password = password_field("Permissions password")
        self.owner_confirm = password_field("Confirm permissions password")
        self.allowed_label = hint("Allow:")
        self.add(self.restrict, self.owner_password, self.owner_confirm, self.allowed_label)
        self.allowed: dict[str, QCheckBox] = {}
        for name, label in PERMISSIONS:
            box = QCheckBox(label, checked=name in ("print", "fill_forms"))
            self.allowed[name] = box
            self.add(box)

        self.column.addSpacing(10)
        self.problem = QLabel(objectName="problem", wordWrap=True)
        self.save_button = QPushButton("Save Protected Copy…", objectName="accentButton")
        self.save_button.clicked.connect(self.save_protected)
        self.add(self.problem)
        self.row(self.save_button)
        self.add(hint("Protected copies use 256-bit AES encryption."))
        self.result = ResultCard(lambda path: self.host.open_paths([path]))
        self.add(self.result)

        self._touched = False  # say what's missing only once the user has started
        for box in (self.require_open, self.restrict, *self.allowed.values()):
            box.toggled.connect(self._validate)
            box.clicked.connect(self._touch)
        for field in (self.open_password, self.open_confirm, self.owner_password,
                      self.owner_confirm):  # fmt: skip
            field.textChanged.connect(self._validate)
            field.textEdited.connect(self._touch)
        self.require_open.setChecked(True)
        self._validate()
        self.finish()

    # State

    def refresh(self) -> None:
        self.call("doc.properties", self._show_security, failed=lambda _exc: True)

    def _show_security(self, properties: dict) -> None:
        self.properties = properties
        method = properties.get("encryption")
        if not method:
            self.status.setText("This document isn't protected.")
            self.remove_button.hide()
            return
        lines = [f"Protected with {method} encryption."]
        if self.info is not None and self.info.password_protected:
            lines.append("Opening it needs a password.")
        withheld = [label for name, label in PERMISSIONS
                    if not properties.get("permissions", {}).get(name, True)]  # fmt: skip
        if withheld:
            lines.append("Not allowed: " + ", ".join(w.lower() for w in withheld) + ".")
        self.status.setText(" ".join(lines))
        self.remove_button.show()

    def problems(self) -> str:
        """Why the protected copy can't be saved yet ("" when it can)."""
        opening, restricting = self.require_open.isChecked(), self.restrict.isChecked()
        if not opening and not restricting:
            return "Choose a password to open, or restrictions, or both."
        if opening and not self.open_password.text():
            return "Enter a password to open the document."
        if opening and self.open_confirm.text() != self.open_password.text():
            return "The passwords don't match."
        if restricting:
            if all(box.isChecked() for box in self.allowed.values()):
                return "Untick what others may not do."
            if not self.owner_password.text():
                return "Enter a permissions password: you'll need it to lift the restrictions."
            if self.owner_confirm.text() != self.owner_password.text():
                return "The permissions passwords don't match."
            if opening and self.owner_password.text() == self.open_password.text():
                return "Use a different permissions password from the password to open."
        return ""

    def _validate(self) -> None:
        opening, restricting = self.require_open.isChecked(), self.restrict.isChecked()
        for field in (self.open_password, self.open_confirm):
            field.setEnabled(opening)
        for widget in (self.owner_password, self.owner_confirm, *self.allowed.values()):
            widget.setEnabled(restricting)
        score, word = password_strength(self.open_password.text())
        typed = opening and bool(self.open_password.text())
        self.meter.set_score(score, typed)
        tip = " Use 12 or more characters mixing words, numbers and symbols." if score < 3 else ""
        self.strength.setText(f"{word}.{tip}" if typed else "")
        self.strength.setVisible(typed)
        problem = self.problems()
        self.problem.setText(problem if self._touched else "")
        self.save_button.setEnabled(not problem and self.info is not None)

    def _touch(self, *_args: object) -> None:
        self._touched = True
        self._validate()

    def options(self) -> dict:
        """Arguments for protect.save_encrypted, as set up in the panel."""
        options: dict = {}
        if self.require_open.isChecked():
            options["user_password"] = self.open_password.text()
        if self.restrict.isChecked():
            options["owner_password"] = self.owner_password.text()
            options["permissions"] = [name for name, box in self.allowed.items() if box.isChecked()]
        return options

    # Saving

    def save_protected(self) -> None:
        if (
            self.problems()
            or (path := self.ask_save_path("Save Protected Copy", "protected")) is None
        ):
            return
        self._encrypt(path, None)

    def _encrypt(self, path: str, current: str | None) -> None:
        self.save_button.setEnabled(False)

        def failed(exc: EngineError) -> bool:
            self._validate()
            return self.retry_with_password(
                exc, "Document Password", lambda pw: self._encrypt(path, pw)
            )

        self.call(
            "protect.save_encrypted", lambda saved: self._saved(saved, "Protected copy saved"),
            failed=failed, title="Couldn't protect the document", path=path,
            current_password=current, **self.options(),
        )  # fmt: skip

    def remove_security(self) -> None:
        text = ("Save a copy of this document without passwords or restrictions? Anyone will be "
                "able to open, print and change the copy.")  # fmt: skip
        if not self.confirm("Remove Security", text, "Continue…"):
            return
        if (path := self.ask_save_path("Save Copy Without Security", "unprotected")) is not None:
            self._decrypt(path, None)

    def _decrypt(self, path: str, password: str | None) -> None:
        self.call(
            "protect.save_decrypted", lambda saved: self._saved(saved, "Unprotected copy saved"),
            failed=lambda exc: self.retry_with_password(
                exc, "Document Password", lambda pw: self._decrypt(path, pw)
            ),
            title="Couldn't remove security", path=path, password=password,
        )  # fmt: skip

    def _saved(self, path: str, title: str) -> None:
        self._validate()
        self.result.show_result(path, title)
        self.host.show_message(f"{title}: {Path(path).name}")


TOOL = ToolSpec(
    "protect", "Protect a PDF", "lock", "Protect",
    "Require a password to open, or restrict printing, copying and editing.",
    ProtectPanel, order=10,
)  # fmt: skip
