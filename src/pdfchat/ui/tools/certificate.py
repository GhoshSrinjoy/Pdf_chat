"""Use a certificate: sign with a digital ID (PAdES) and check the signatures in a document.

The signing itself happens in the engine ("certify.*" operations). Passphrases and document
passwords are asked for when needed and never written anywhere.
"""

import os
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QByteArray, QDateTime, QLocale, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, InvalidPassword, PasswordRequired, Rect
from pdfchat.core.paths import data_dir
from pdfchat.ui.futures import on_done
from pdfchat.ui.icons import ICONS
from pdfchat.ui.settings import open_settings
from pdfchat.ui.signature_dialog import SignatureDialog, SignatureStore
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec

if TYPE_CHECKING:
    from concurrent.futures import Future

    from pdfchat.core.engine.types import DigitalID, SignatureInfo

RECENT_IDS = "certificates/recentIds"
MAX_RECENT_IDS = 8
ID_SUFFIXES = (".p12", ".pfx")
ID_FILTER = "Digital IDs (*.p12 *.pfx *.P12 *.PFX)"
MIN_PASSPHRASE = 6
"""Mirrors pdfchat.core.ops.certify.MIN_PASSPHRASE, so the UI never loads the engine's code."""
SIGNATURE = Qt.ItemDataRole.UserRole
"""Where list items keep their SignatureInfo, and appearance choices their (kind, value)."""
REFRESH_DELAY = 250
"""Milliseconds to wait for a burst of document changes to end before checking signatures."""

TONES = {
    "good": ("#248a3d", "#30d158"),
    "warning": ("#c93400", "#ff9f0a"),
    "bad": ("#d70015", "#ff453a"),
}
"""Status colors (light, dark): Apple's system green, orange and red."""
CHANGE_NOTES = {
    "comments": "comments added after signing",
    "unsaved": "unsaved edits since signing",
    "other": "changed after signing",
}
TRUST_TEXT = {
    "trusted": "The signer's certificate comes from a trusted authority.",
    "self-signed": "Signed with a self-signed digital ID: nobody vouches for who the signer is.",
    "untrusted": "The signer's certificate doesn't come from a trusted authority.",
    "revoked": "The signer's certificate has been revoked.",
}
CHANGE_TEXT = {
    "": "Nothing has changed since it was signed.",
    "allowed": "Since signing, forms were filled in or more signatures added, which is allowed.",
    "comments": "Comments were added after it was signed.",
    "unsaved": "The document has unsaved changes since it was signed.",
    "other": "The document was changed after it was signed.",
}

STYLE_SHEET = Template("""
QScrollArea#certificateScroll, QWidget#certificateContent {
    background: transparent; border: none;
}
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QListWidget {
    background: $surface; border: 1px solid $separator; border-radius: 8px; padding: 2px;
}
QListWidget::item { padding: 5px 6px; border-radius: 5px; }
QListWidget::item:selected { background: $hover; color: $text; }
""")


# Digital ID files


def known_ids() -> list[str]:
    """Digital ID files to offer: the recently used ones, then the others in the certificates
    folder (where "Create a Digital ID" puts them), newest first."""
    value = open_settings().value(RECENT_IDS, [])
    if isinstance(value, str):  # INI files store a one-item list as a plain string
        value = [value]
    paths = [p for p in value or [] if isinstance(p, str) and os.path.isfile(p)]
    seen = {os.path.normcase(os.path.abspath(p)) for p in paths}
    folder = data_dir() / "certificates"
    if folder.is_dir():
        files = [p for p in folder.iterdir() if p.suffix.lower() in ID_SUFFIXES and p.is_file()]
        for path in sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True):
            if os.path.normcase(os.path.abspath(path)) not in seen:
                paths.append(str(path))
    return paths


def remember_id(path: str) -> None:
    """Put a digital ID first in the recent list."""
    settings = open_settings()
    key = os.path.normcase(os.path.abspath(path))
    recent = [p for p in known_ids() if os.path.normcase(os.path.abspath(p)) != key]
    settings.setValue(RECENT_IDS, [path, *recent][:MAX_RECENT_IDS])


# Showing signatures


def signature_status(info: "SignatureInfo") -> tuple[str, str, str]:
    """An icon name, a tone ("good", "warning", "bad" or "plain") and a one-line status."""
    if not info.signed:
        return "signature", "plain", "Not signed yet · double-click to sign"
    if not info.intact:
        return "close", "bad", "Invalid: the signed content has been altered"
    if info.trust == "revoked":
        return "close", "bad", "Invalid: the certificate has been revoked"
    notes = []
    if info.trust == "self-signed":
        notes.append("identity not verified (self-signed)")
    elif info.trust != "trusted":
        notes.append("identity not verified")
    if info.changes in CHANGE_NOTES:
        notes.append(CHANGE_NOTES[info.changes])
    if notes:
        return "info", "warning", " · ".join(["Signed", *notes])
    if info.changes == "allowed":
        return "check", "good", "Valid · later filled in or signed"
    return "check", "good", "Valid"


def signature_details(info: "SignatureInfo") -> str:
    """Everything known about a listed signature, for its tooltip."""
    if info.page is None:
        where = ""
    elif info.rect is None:
        where = " (invisible)"
    else:
        where = f" on page {info.page + 1}"
    lines = [f"Field “{info.field}”{where}"]
    if not info.signed:
        lines.append("Double-click to sign it with your digital ID.")
        return "\n".join(lines)
    if info.signer:
        lines.append(f"Signed by {info.signer}")
    if info.signing_time is not None:
        label = "Time stamp" if info.timestamped else "Signed on"
        lines.append(f"{label}: {format_time(info.signing_time)}")
    if info.reason:
        lines.append(f"Reason: {info.reason}")
    if info.location:
        lines.append(f"Location: {info.location}")
    if not info.intact:
        lines.append("The signature doesn't match the document: it was altered or damaged.")
    lines.append(TRUST_TEXT.get(info.trust, ""))
    lines.append(CHANGE_TEXT.get(info.changes, ""))
    return "\n".join(line for line in lines if line)


def format_time(when: datetime) -> str:
    moment = QDateTime.fromSecsSinceEpoch(int(when.timestamp()))
    return QLocale().toString(moment, QLocale.FormatType.ShortFormat)


def format_date(when: datetime) -> str:
    moment = QDateTime.fromSecsSinceEpoch(int(when.timestamp()))
    return QLocale().toString(moment.date(), QLocale.FormatType.ShortFormat)


def tinted_icon(name: str, color: str) -> QIcon:
    svg = ICONS[name].replace("currentColor", QColor(color).name())
    icon = QIcon()
    for size in (16, 18, 24, 32, 36, 48):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(QByteArray(svg.encode())).render(painter)
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def ask_secret(parent: QWidget, title: str, prompt: str) -> str | None:
    """A passphrase or password typed into a masked field; None if cancelled."""
    text, ok = QInputDialog.getText(parent, title, prompt, QLineEdit.EchoMode.Password)
    return text if ok else None


# Creating a digital ID


class CreateIDDialog(QDialog):
    """The details of a new self-signed digital ID."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Create a Digital ID")
        self.setMinimumWidth(420)
        self.name_edit = QLineEdit(placeholderText="Your full name")
        self.email_edit = QLineEdit(placeholderText="Optional")
        self.organization_edit = QLineEdit(placeholderText="Optional")
        self.key_box = QComboBox()
        self.key_box.addItem("RSA 3072-bit (works everywhere)", "rsa")
        self.key_box.addItem("ECDSA P-256 (smaller, faster)", "ecdsa")
        self.years_box = QSpinBox(minimum=1, maximum=20, value=5, suffix=" years")
        self.passphrase_edit = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.passphrase_edit.setPlaceholderText(f"At least {MIN_PASSPHRASE} characters")
        self.confirm_edit = QLineEdit(echoMode=QLineEdit.EchoMode.Password)

        form = QFormLayout()
        form.setSpacing(8)
        form.addRow("Name", self.name_edit)
        form.addRow("Email", self.email_edit)
        form.addRow("Organization", self.organization_edit)
        form.addRow("Key", self.key_box)
        form.addRow("Valid for", self.years_box)
        form.addRow("Passphrase", self.passphrase_edit)
        form.addRow("Confirm", self.confirm_edit)
        note = QLabel(
            "The ID is saved in PDF Chat's data folder, protected by the passphrase. It is "
            "self-signed, so others see your signature as unverified until they trust it.",
            objectName="secondary",
            wordWrap=True,
        )
        self.problem_label = QLabel(objectName="secondary")
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self.create_button = QPushButton("Create", objectName="accentButton")
        self.create_button.setDefault(True)
        self.create_button.clicked.connect(self.accept)
        buttons = QHBoxLayout()
        buttons.addWidget(self.problem_label, 1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.create_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addLayout(buttons)
        for edit in (self.name_edit, self.passphrase_edit, self.confirm_edit):
            edit.textChanged.connect(self._update)
        self._update()

    def values(self) -> dict:
        """Keyword arguments for "certify.create_id"."""
        return {
            "full_name": self.name_edit.text().strip(),
            "passphrase": self.passphrase_edit.text(),
            "email": self.email_edit.text().strip(),
            "organization": self.organization_edit.text().strip(),
            "key_type": self.key_box.currentData(),
            "years": self.years_box.value(),
        }

    @staticmethod
    def ask(parent: QWidget | None = None) -> dict | None:
        """The new ID's details, or None if cancelled."""
        dialog = CreateIDDialog(parent)
        try:
            return dialog.values() if dialog.exec() == QDialog.DialogCode.Accepted else None
        finally:
            dialog.deleteLater()

    def _update(self) -> None:
        passphrase, confirm = self.passphrase_edit.text(), self.confirm_edit.text()
        problem = ""
        if passphrase and len(passphrase) < MIN_PASSPHRASE:
            problem = "The passphrase is too short"
        elif confirm and confirm != passphrase:
            problem = "The passphrases differ"
        self.problem_label.setText(problem)
        ready = bool(self.name_edit.text().strip()) and len(passphrase) >= MIN_PASSPHRASE
        self.create_button.setEnabled(ready and confirm == passphrase)


# The panel


class CertificatePanel(ToolPanel):
    """Sign with a digital ID, and list the document's signatures with their status."""

    def __init__(self, host: ToolHost, store: SignatureStore | None = None) -> None:
        super().__init__(host)
        self.store = store or SignatureStore()
        self.signatures: list[SignatureInfo] = []
        self._doc_id: int | None = None
        self._token = 0
        self._loads = 0
        self._waiting = False
        self._passwords: dict[int, str] = {}
        """Document passwords typed in this session, by doc_id (kept in memory only)."""
        self._drawn: bytes | None = None
        self._appearance_index = 0
        self._locked = self._wrong_password = self._busy = False
        self._refresh_timer = QTimer(self, singleShot=True, interval=REFRESH_DELAY)
        self._refresh_timer.timeout.connect(self.refresh)

        content = QWidget(objectName="certificateContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(6)

        layout.addWidget(QLabel("DIGITAL ID", objectName="toolSection"))
        self.id_box = QComboBox()
        self.id_box.currentIndexChanged.connect(self._id_changed)
        layout.addWidget(self.id_box)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.choose_button = QPushButton("Choose File…")
        self.choose_button.clicked.connect(self.choose_id)
        self.create_button = QPushButton("Create…", toolTip="Create a self-signed digital ID")
        self.create_button.clicked.connect(self.create_id)
        row.addWidget(self.choose_button)
        row.addWidget(self.create_button)
        layout.addLayout(row)
        self.id_label = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.id_label)

        layout.addSpacing(8)
        layout.addWidget(QLabel("SIGN", objectName="toolSection"))
        settings = open_settings()
        self.reason_edit = QLineEdit(placeholderText="Reason (optional)")
        self.reason_edit.setText(str(settings.value("certificates/reason", "") or ""))
        self.location_edit = QLineEdit(placeholderText="Location (optional)")
        self.location_edit.setText(str(settings.value("certificates/location", "") or ""))
        self.timestamp_edit = QLineEdit(placeholderText="Time stamp server URL (optional)")
        self.timestamp_edit.setToolTip(
            "An RFC 3161 time stamp server vouches for when you signed. Leave empty to skip."
        )
        self.timestamp_edit.setText(str(settings.value("certificates/timestampUrl", "") or ""))
        self.appearance_box = QComboBox(toolTip="How the signature looks on the page")
        self.appearance_box.setIconSize(QSize(54, 20))
        self.appearance_box.activated.connect(self._appearance_chosen)
        for widget in (self.reason_edit, self.location_edit, self.timestamp_edit):
            layout.addWidget(widget)
        layout.addWidget(QLabel("Appearance", objectName="hint"))
        layout.addWidget(self.appearance_box)
        layout.addSpacing(4)
        self.sign_button = QPushButton(objectName="accentButton")
        self.sign_button.clicked.connect(self.sign)
        layout.addWidget(self.sign_button)
        self.sign_hint = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.sign_hint)

        layout.addSpacing(8)
        layout.addWidget(QLabel("SIGNATURES", objectName="toolSection"))
        self.signature_list = QListWidget()
        self.signature_list.setIconSize(QSize(18, 18))
        self.signature_list.setWordWrap(True)
        self.signature_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.signature_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.signature_list.setMinimumHeight(140)
        self.signature_list.itemClicked.connect(self._item_clicked)
        self.signature_list.itemDoubleClicked.connect(self._item_double_clicked)
        layout.addWidget(self.signature_list, 1)
        self.list_label = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.list_label)

        scroll = QScrollArea(objectName="certificateScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        self._fill_ids()
        self._fill_appearances()
        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()

    # Digital IDs

    def current_id(self) -> str | None:
        path = self.id_box.currentData()
        return path if isinstance(path, str) else None

    def choose_id(self) -> None:
        folder = data_dir() / "certificates"
        start = str(folder if folder.is_dir() else Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Choose a Digital ID", start, ID_FILTER)
        if path:
            remember_id(path)
            self._fill_ids(select=path)

    def create_id(self) -> None:
        values = CreateIDDialog.ask(self)
        if values is None:
            return
        self.create_button.setEnabled(False)
        self.id_label.setText("Creating your digital ID…")
        on_done(self.host.engine.run(None, "certify.create_id", **values), self._created)

    def _created(self, future: "Future") -> None:
        if not shiboken6.isValid(self):
            return
        self.create_button.setEnabled(True)
        self.id_label.clear()
        try:
            path = future.result()
        except EngineError as exc:
            self.host.show_error("Couldn't create the digital ID", str(exc))
            return
        remember_id(path)
        self._fill_ids(select=path)
        self.host.show_message(f"Created the digital ID “{Path(path).stem}”")

    def _fill_ids(self, select: str | None = None) -> None:
        paths = known_ids()
        with QSignalBlocker(self.id_box):
            self.id_box.clear()
            for path in paths:
                self.id_box.addItem(current_theme().icon("lock"), Path(path).stem, path)
                self.id_box.setItemData(self.id_box.count() - 1, path, Qt.ItemDataRole.ToolTipRole)
            if not paths:
                self.id_box.addItem("No digital ID yet")
            self.id_box.setEnabled(bool(paths))
            if select is not None:
                key = os.path.normcase(os.path.abspath(select))
                for index, path in enumerate(paths):
                    if os.path.normcase(os.path.abspath(path)) == key:
                        self.id_box.setCurrentIndex(index)
        self._id_changed()

    def _id_changed(self, _index: int = -1) -> None:
        path = self.current_id()
        self.id_label.setText(
            "You'll enter its passphrase when you sign."
            if path
            else "Choose a digital ID file (.pfx or .p12), or create one."
        )
        self._update_sign_button()

    def _show_id(self, digital_id: "DigitalID") -> None:
        vouched = "self-signed" if digital_id.self_signed else f"issued by {digital_id.issuer}"
        until = format_date(digital_id.valid_until)
        self.id_label.setText(f"{digital_id.name} · {vouched} · valid until {until}")

    # Appearance

    def appearance(self) -> tuple[str, object]:
        """The chosen look: ("none", None), ("name", None), ("saved", path) or ("drawn", None)."""
        choice = self.appearance_box.currentData(SIGNATURE)
        return choice if isinstance(choice, tuple) else ("name", None)

    def appearance_image(self) -> bytes | None:
        kind, value = self.appearance()
        if kind == "drawn":
            return self._drawn
        if kind == "saved" and isinstance(value, Path):
            try:
                return value.read_bytes()
            except OSError:
                return None
        return None

    def _fill_appearances(self, select: tuple[str, object] | None = None) -> None:
        box = self.appearance_box
        with QSignalBlocker(box):
            box.clear()
            box.addItem("Invisible", ("none", None))
            box.addItem("Name and details", ("name", None))
            saved = self.store.list()
            for number, path in enumerate(saved, start=1):
                box.addItem(_thumbnail(_read(path)), f"Saved signature {number}", ("saved", path))
            if self._drawn is not None:
                box.addItem(_thumbnail(self._drawn), "New signature", ("drawn", None))
            box.addItem("Draw a New Signature…", ("draw", None))
            wanted = select or (("saved", saved[0]) if saved else ("name", None))
            index = next((i for i in range(box.count()) if box.itemData(i, SIGNATURE) == wanted), 1)
            box.setCurrentIndex(index)
        self._appearance_index = box.currentIndex()
        self._update_sign_button()

    def _appearance_chosen(self, index: int) -> None:
        kind, _value = self.appearance_box.itemData(index, SIGNATURE)
        if kind != "draw":
            self._appearance_index = index
            self._update_sign_button()
            return
        png = SignatureDialog.get_signature(self)
        if not shiboken6.isValid(self):
            return
        if not png:
            self.appearance_box.setCurrentIndex(self._appearance_index)
            return
        saved = next((p for p in self.store.list() if _read(p) == png), None)
        if saved is None:
            self._drawn = png
        self._fill_appearances(select=("saved", saved) if saved else ("drawn", None))

    # Signing

    def sign(self) -> None:
        """Place a visible signature by dragging on the page, or sign invisibly right away."""
        info = self.host.document()
        if info is None:
            return
        if self.current_id() is None:
            self.host.show_error("No digital ID", "Choose a digital ID file, or create one first.")
            return
        if self.appearance()[0] == "none":
            self._unlock(info, {})
            return
        self._token += 1
        token = self._token
        self._waiting = True

        def chosen(page: int, rect: Rect) -> None:
            if token != self._token or not shiboken6.isValid(self):
                return
            self._waiting = False
            current = self.host.document()
            if current is not None and current.doc_id == info.doc_id:
                self._unlock(current, {"page": page, "rect": rect})

        self.host.request_area("Drag where your signature should go", chosen)

    def sign_field(self, name: str) -> None:
        """Sign into the document's empty signature field ``name``."""
        info = self.host.document()
        if info is None:
            return
        if self.current_id() is None:
            self.host.show_error("No digital ID", "Choose a digital ID file, or create one first.")
            return
        self._unlock(info, {"field": name})

    def _unlock(self, info: DocumentInfo, placement: dict, wrong: bool = False) -> None:
        """Ask for the digital ID's passphrase and check it before going on."""
        path = self.current_id()
        if path is None:
            return
        prompt = f"Enter the passphrase for {Path(path).name}:"
        passphrase = ask_secret(
            self, "Digital ID", f"Wrong passphrase. {prompt}" if wrong else prompt
        )
        if passphrase is None:
            return
        future = self.host.engine.run(None, "certify.id_info", path=path, passphrase=passphrase)
        on_done(future, lambda done: self._unlocked(done, info, placement, path, passphrase))

    def _unlocked(
        self, future: "Future", info: DocumentInfo, placement: dict, path: str, passphrase: str
    ) -> None:
        if not shiboken6.isValid(self):
            return
        try:
            digital_id = future.result()
        except InvalidPassword:
            self._unlock(info, placement, wrong=True)
            return
        except EngineError as exc:
            self.host.show_error("Can't sign with this digital ID", str(exc))
            return
        self._show_id(digital_id)
        output = self._ask_output(info)
        if output is None:
            return
        kwargs = {
            "output": output,
            "certificate": path,
            "passphrase": passphrase,
            "image": self.appearance_image(),
            "reason": self.reason_edit.text().strip(),
            "location": self.location_edit.text().strip(),
            "timestamp_url": self.timestamp_edit.text().strip(),
            **placement,
        }
        self._sign(info, kwargs)

    def _ask_output(self, info: DocumentInfo) -> str | None:
        source = Path(info.path)
        default = str(source.with_name(f"{source.stem} (signed).pdf"))
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Signed Copy", default, "PDF files (*.pdf)"
        )
        if not path:
            return None
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(info.path)):
            self.host.show_error(
                "Choose another name", "The signed copy can't replace the open document."
            )
            return None
        return path

    def _sign(self, info: DocumentInfo, kwargs: dict) -> None:
        if info.doc_id in self._passwords:
            kwargs["document_password"] = self._passwords[info.doc_id]
        self._busy = True
        self._update_sign_button()
        future = self.host.engine.run(info.doc_id, "certify.sign", **kwargs)
        on_done(future, lambda done: self._signed(done, info, kwargs))

    def _signed(self, future: "Future", info: DocumentInfo, kwargs: dict) -> None:
        if not shiboken6.isValid(self):
            return
        self._busy = False
        self._update_sign_button()
        try:
            output = future.result()
        except PasswordRequired as exc:
            if self._ask_document_password(info, wrong=isinstance(exc, InvalidPassword)):
                self._sign(info, kwargs)
            return
        except EngineError as exc:
            self.host.show_error("Couldn't sign the document", str(exc))
            return
        remember_id(kwargs["certificate"])
        settings = open_settings()
        settings.setValue("certificates/reason", kwargs["reason"])
        settings.setValue("certificates/location", kwargs["location"])
        settings.setValue("certificates/timestampUrl", kwargs["timestamp_url"])
        self.host.open_paths([output])
        self.host.show_message(
            f"Signed and saved as {Path(output).name}. To keep the signature valid, save any "
            "later changes as a new file."
        )

    def _ask_document_password(self, info: DocumentInfo, wrong: bool) -> bool:
        name = Path(info.path).name
        prompt = (
            f"Wrong password for {name}. Try again:" if wrong else f"Enter the password of {name}:"
        )
        password = ask_secret(self, "Password required", prompt)
        if password is None:
            return False
        self._passwords[info.doc_id] = password
        return True

    # Signatures

    def refresh(self) -> None:
        """List the current document's signatures (checking them takes a moment)."""
        self._refresh_timer.stop()
        self._loads += 1
        load = self._loads
        info = self.host.document()
        if info is None:
            self._show_signatures([], "Open a PDF to see its signatures.")
            return
        kwargs = {}
        if info.doc_id in self._passwords:
            kwargs["document_password"] = self._passwords[info.doc_id]
        self.list_label.setText("Checking signatures…")
        future = self.host.engine.run(info.doc_id, "certify.list", **kwargs)
        on_done(future, lambda done: self._listed(done, load, info))

    def _listed(self, future: "Future", load: int, info: DocumentInfo) -> None:
        if not shiboken6.isValid(self) or load != self._loads:
            return
        try:
            signatures = future.result()
        except PasswordRequired as exc:
            self._show_locked(wrong=isinstance(exc, InvalidPassword))
            return
        except EngineError as exc:
            self._show_signatures([], f"Couldn't check the signatures: {exc}")
            return
        self._show_signatures(signatures, "" if signatures else "This document has no signatures.")

    def _show_signatures(self, signatures: list, note: str) -> None:
        self.signatures = list(signatures)
        self._locked = False
        self.signature_list.clear()
        for info in self.signatures:
            icon, tone, status = signature_status(info)
            title = (info.signer or info.field) if info.signed else f"{info.field} (empty)"
            if info.signed and info.signing_time is not None:
                title = f"{title} — {format_time(info.signing_time)}"
            item = QListWidgetItem(self._status_icon(icon, tone), f"{title}\n{status}")
            item.setToolTip(signature_details(info))
            item.setData(SIGNATURE, info)
            self.signature_list.addItem(item)
        self.signature_list.setVisible(bool(self.signatures))
        self.list_label.setText(note)

    def _show_locked(self, wrong: bool = False) -> None:
        """The document is password protected: checking its signatures needs the password."""
        self._show_signatures([], "")
        self._locked, self._wrong_password = True, wrong
        item = QListWidgetItem(
            current_theme().icon("lock"), "Password protected\nClick to check the signatures"
        )
        self.signature_list.addItem(item)
        self.signature_list.setVisible(True)

    def _item_clicked(self, item: QListWidgetItem) -> None:
        if self._locked:
            info = self.host.document()
            if info is not None and self._ask_document_password(info, self._wrong_password):
                self.refresh()
            return
        info = item.data(SIGNATURE)
        if info is not None and info.page is not None:
            self.host.go_to_page(info.page)

    def _item_double_clicked(self, item: QListWidgetItem) -> None:
        info = item.data(SIGNATURE)
        if info is not None and not info.signed:
            self.sign_field(info.field)

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        doc_id = info.doc_id if info is not None else None
        if doc_id != self._doc_id:
            self._doc_id = doc_id
            self._cancel()
        self._update_sign_button()
        self._refresh_timer.start()

    def content_changed(self) -> None:
        self._refresh_timer.start()  # unsaved edits change what the signatures cover

    def deactivated(self) -> None:
        self._cancel()

    def _cancel(self) -> None:
        """Forget a pending area request and leave the host's picking mode."""
        self._token += 1
        waiting, self._waiting = self._waiting, False
        if waiting:
            stop = getattr(self.host, "set_view_tool", None)
            if callable(stop):
                stop("select")

    def _update_sign_button(self) -> None:
        invisible = self.appearance()[0] == "none"
        label = "Sign Document" if invisible else "Place Signature"
        self.sign_button.setText("Signing…" if self._busy else label)
        self.sign_button.setEnabled(self.current_id() is not None and not self._busy)
        self.sign_hint.setText(
            "Signs without a mark on the page; the signed copy is saved as a new file."
            if invisible
            else "Drag on the page where the signature should go; the signed copy is saved as "
            "a new file."
        )

    def _status_icon(self, name: str, tone: str) -> QIcon:
        theme = current_theme()
        if tone not in TONES:
            return theme.icon(name)
        light, dark = TONES[tone]
        return tinted_icon(name, dark if theme.dark else light)

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(current_theme().colors)))
        for index in range(self.id_box.count()):
            if self.id_box.itemData(index) is not None:
                self.id_box.setItemIcon(index, current_theme().icon("lock"))
        if self._locked:
            self._show_locked(self._wrong_password)
        else:
            self._show_signatures(self.signatures, self.list_label.text())


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _thumbnail(png: bytes | None) -> QIcon:
    """A signature picture on a light card, for the appearance menu."""
    image = QImage.fromData(QByteArray(png or b""))
    card = QPixmap(QSize(108, 40))
    card.fill(QColor("#ffffff"))
    if not image.isNull():
        fitted = image.scaled(
            card.size() - QSize(8, 6),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        painter = QPainter(card)
        painter.drawImage(
            (card.width() - fitted.width()) // 2, (card.height() - fitted.height()) // 2, fitted
        )
        painter.end()
    return QIcon(card)


TOOL = ToolSpec(
    "certificate", "Use a certificate", "lock", "Review & sign",
    "Sign with a digital ID so anyone can verify who signed and that nothing changed since.",
    CertificatePanel, order=30,
)  # fmt: skip
