"""Attachments: files embedded in the document, to open, save, add or delete."""

import contextlib
import os
import shutil
import tempfile
import time
import weakref
from concurrent.futures import Future
from pathlib import Path

from PySide6.QtCore import QEvent, QLocale, QModelIndex, QObject, QPoint, QRect, QSize, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QFileDialog,
    QMenu,
    QMessageBox,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from pdfchat.core.paths import cache_dir
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import (
    ENTRY,
    ApplyEdit,
    ListView,
    Panel,
    Picker,
    SectionModel,
    full_date,
    paint_row_background,
    qcolor,
    render_icon,
    row_state,
    themed_icon,
    tool_button,
)
from pdfchat.ui.theme import current_theme

RISKY_EXTENSIONS = frozenset(
    """
    ade adp app application appimage appref-ms appx apk bas bat cab chm cmd com command cpl crt
    csh deb desktop dll dmg docm drv exe gadget hlp hta htt img inf ins iso isp its jar jnlp js jse
    ksh lnk mad maf mag mam maq mar mas mat mau mav maw mda mdb mde mdt mdw mdz msc msh msh1 msh2
    msi msix msp mst ocx ops pcd pif pkg plg potm ppam ppsm pptm prf prg ps1 ps1xml ps2 psc1 psc2
    psm1 py pyc pyo pyw pyz rb reg rpm run scf scr sct settingcontent-ms sh shb shs sldm sys url vb
    vbe vbs vhd vhdx vsmacros vss vst vsw ws wsc wsf wsh xbap xlam xll xlsm xltm xnk
    """.split()
)
"""Extensions of programs, scripts, installers, shortcuts and macro documents."""
EXECUTABLE_SIGNATURES = (b"MZ", b"\x7fELF", b"#!", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe")
"""Windows and Linux programs, scripts, and Mach-O binaries, whatever they are called."""
WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{n}" for n in range(1, 10)),
        *(f"LPT{n}" for n in range(1, 10)),
    }
)
IMAGE_EXTENSIONS = frozenset("bmp gif heic jpeg jpg png svg tif tiff webp".split())
TABLE_EXTENSIONS = frozenset("csv numbers ods tsv xls xlsx".split())
KEEP_OPENED_FOR = 7 * 24 * 3600
"""Seconds before copies extracted for opening are cleaned up."""
BADGE, PADDING, ROW_INSET = 28, 8, 8


def safe_filename(name: str, fallback: str = "attachment") -> str:
    """A file name that can be created safely on any system, made from an untrusted one."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]  # never a path
    name = "".join("_" if char in '<>:"|?*' or ord(char) < 32 else char for char in name)
    name = name.strip().rstrip(". ")  # Windows drops trailing dots and spaces
    if not name.strip("."):
        return fallback
    stem, extension = os.path.splitext(name)
    if stem.split(".")[0].upper() in WINDOWS_RESERVED:
        name, stem = f"_{name}", f"_{stem}"
    if len(name) > 150:
        extension = extension[:20]
        name = stem[: 150 - len(extension)] + extension
    return name


def is_risky(filename: str, data: bytes = b"") -> bool:
    """Whether opening the file could run code: a program, script, installer or shortcut."""
    extension = os.path.splitext(filename)[1].lower().lstrip(".")
    return extension in RISKY_EXTENSIONS or data.startswith(EXECUTABLE_SIGNATURES)


def size_text(size: int | None) -> str:
    """``"14 bytes"``, ``"4.9 KB"``, ``"293 KB"``; a decimal only below 10 units."""
    if size is None:
        return ""
    if size < 1024:
        return f"{size} byte" if size == 1 else f"{size} bytes"
    value = float(size)
    while value >= 1024:
        value /= 1024
    precision = 1 if round(value, 1) < 10 else 0
    return QLocale().formattedDataSize(
        size, precision, QLocale.DataSizeFormat.DataSizeTraditionalFormat
    )


def _where(attachment: object) -> dict[str, object]:
    """Operation arguments that find ``attachment`` again."""
    if attachment.page is None:
        return {"key": attachment.name}
    return {"page": attachment.page, "xref": attachment.xref}


def _details(attachment: object) -> str:
    parts = [size_text(attachment.size)]
    if attachment.page is not None:
        parts.append(f"Page {attachment.page + 1}")
    parts.append(" ".join(attachment.description.split()))
    return " · ".join(part for part in parts if part)


def _tooltip(attachment: object) -> str:
    lines = [attachment.filename, _details(attachment)]
    if when := full_date(attachment.modified):
        lines.append(f"Modified {when}")
    return "\n".join(line for line in lines if line)


def _icon_for(filename: str) -> str:
    extension = os.path.splitext(filename)[1].lower().lstrip(".")
    if extension in IMAGE_EXTENSIONS:
        return "image"
    if extension in TABLE_EXTENSIONS:
        return "table"
    return "document"


class _AttachmentDelegate(QStyledItemDelegate):
    """A file: a type badge, its name, then size, page and description."""

    def __init__(self, panel: "AttachmentsPanel") -> None:
        super().__init__(panel)
        self._panel = weakref.proxy(panel)  # no cycle: panels must be freed by refcount

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        metrics = option.fontMetrics
        return QSize(100, 2 * PADDING + max(BADGE, metrics.height() + metrics.lineSpacing() + 2))

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        colors = current_theme().colors
        attachment = self._panel.model.rows[index.row()][1]
        selected, focused, hovered = row_state(option, self._panel.list)
        rect = option.rect.adjusted(ROW_INSET, 1, -ROW_INSET, -1)
        paint_row_background(painter, rect, colors, selected, focused, hovered)
        text_color = qcolor(colors.accent_text if focused else colors.text)
        quiet_color = qcolor(colors.accent_text if focused else colors.secondary)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        badge = QRect(rect.x() + 10, rect.y() + (rect.height() - BADGE) // 2, BADGE, BADGE)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 60) if focused else qcolor(colors.hover))
        painter.drawRoundedRect(badge, 7, 7)
        ratio = painter.device().devicePixelRatioF()
        icon = "paperclip" if attachment.page is not None else _icon_for(attachment.filename)
        painter.drawPixmap(badge.x() + 6, badge.y() + 6, render_icon(icon, 16, text_color, ratio))

        metrics = option.fontMetrics
        left = badge.right() + 11
        width = rect.right() - 10 - left
        name_font = QFont(option.font)
        name_font.setWeight(QFont.Weight.DemiBold)
        top = rect.y() + (rect.height() - metrics.height() - metrics.lineSpacing() - 2) // 2
        align = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft
        painter.setFont(name_font)
        painter.setPen(text_color)
        name = QFontMetrics(name_font).elidedText(
            attachment.filename, Qt.TextElideMode.ElideMiddle, width
        )
        painter.drawText(QRect(left, top, width, metrics.height()), align, name)
        painter.setFont(option.font)
        painter.setPen(quiet_color)
        details = metrics.elidedText(_details(attachment), Qt.TextElideMode.ElideRight, width)
        detail_box = QRect(left, top + metrics.height() + 2, width, metrics.lineSpacing())
        painter.drawText(detail_box, align, details)
        painter.restore()


class AttachmentsPanel(Panel):
    """Files attached to the document and to its pages. Open (with a warning first for
    programs and scripts), Save As…, and, with ``apply_edit``, Add File… and Delete. Picking
    a file attached to a page emits ``page_requested`` for that page."""

    title = "Attachments"
    no_document = ("paperclip", "No document", "Open a PDF to see the files attached to it.")

    def __init__(
        self,
        engine: EngineClient,
        parent: QWidget | None = None,
        *,
        apply_edit: ApplyEdit | None = None,
    ) -> None:
        super().__init__(engine, parent, apply_edit=apply_edit)
        self._attachments: list = []
        self._keep: tuple[str, int | None, int] | None = None
        # Argument-free slots: clicked(bool) would hand "checked" to an optional parameter.
        self._add = tool_button("plus", "Add File…", self._add_clicked)
        self._open = tool_button("open-external", "Open", self._open_clicked)
        self._save = tool_button("download", "Save As…", self._save_clicked)
        self._delete = tool_button("trash", "Delete", self._delete_clicked)
        for button in (self._add, self._open, self._save, self._delete):
            self.header.addWidget(button)
        self._add.setVisible(apply_edit is not None)
        self._delete.setVisible(apply_edit is not None)

        self.model = SectionModel(lambda a: a.filename, self, tooltip=_tooltip)
        self.list = ListView()
        self.list.setModel(self.model)
        self.list.setItemDelegate(_AttachmentDelegate(self))
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu_requested)
        self.list.doubleClicked.connect(self._double_clicked)
        self.list.selectionModel().selectionChanged.connect(self._update_buttons)
        self._picker = Picker(self.list)
        self._picker.picked.connect(self._picked)
        self.list.installEventFilter(self)  # after the picker's, so it sees Return first
        self.stack.addWidget(self.list)
        self.setFocusProxy(self.list)
        self._update_buttons()
        self.apply_theme()

    @property
    def attachments(self) -> list:
        """The listed files (``pdfchat.core.ops.attachments.Attachment``)."""
        return list(self._attachments)

    def selected(self) -> object | None:
        index = self.list.currentIndex()
        if not index.isValid() or not self.list.selectionModel().isSelected(index):
            return None
        return self._at(index)

    def open_attachment(self, attachment: object | None = None) -> None:
        """Open a copy with the app the system picks, after a warning for programs."""
        attachment = attachment or self.selected()
        if attachment is None or self.info is None:
            return
        name = safe_filename(attachment.filename or attachment.name)
        failure = "Couldn't open the attachment"
        self.when_done(self._extract(attachment), self._open_extracted, failure, name)

    def save_attachment(self, attachment: object | None = None, path: str | None = None) -> None:
        """Save the file, asking where unless ``path`` is given."""
        attachment = attachment or self.selected()
        if attachment is None or self.info is None:
            return
        if path is None:
            name = safe_filename(attachment.filename or attachment.name)
            path, _ = QFileDialog.getSaveFileName(
                self, "Save Attachment", str(Path(self.info.path).with_name(name))
            )
            if not path:
                return
        failure = "Couldn't save the attachment"
        self.when_done(self._extract(attachment), self._save_extracted, failure, path)

    def add_attachment(self, path: str | None = None) -> None:
        """Attach a file to the document, asking which unless ``path`` is given."""
        if not self.can_edit:
            return
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Add Attachment", str(Path(self.info.path).parent)
            )
            if not path:
                return
        self.edit(self.engine.run(self.info.doc_id, "attachments.add", path=path))

    def delete_attachment(self, attachment: object | None = None) -> None:
        attachment = attachment or self.selected()
        if attachment is not None and self.can_edit:
            self.edit(self.engine.run(self.info.doc_id, "attachments.delete", **_where(attachment)))

    def confirm_open(self, name: str) -> bool:
        """Ask before opening a program or script."""
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            "Open Attachment?",
            f"“{name}” is a program or script.",
            parent=self.window(),
        )
        box.setInformativeText(
            "Opening it can harm your computer. Only open attachments from people you trust."
        )
        open_button = box.addButton("Open", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        return box.clickedButton() is open_button

    # Panel hooks

    def reset(self) -> None:
        self._attachments = []
        self.model.set_rows([])
        self._update_buttons()

    def load(self) -> None:
        if (selected := self.selected()) is not None and self._keep is None:
            self._keep = (selected.name, selected.page, selected.xref)
        self.request(self.engine.run(self.info.doc_id, "attachments.list"), self._loaded)

    def edit_done(self, result: object) -> None:
        added = getattr(result, "value", None)
        if added is not None and hasattr(added, "filename"):
            self._keep = (added.name, added.page, added.xref)
        self.refresh()

    def theme_changed(self) -> None:
        self.list.viewport().update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.KeyPress or watched is not self.list:
            return False
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.selected() is not None:
            self.open_attachment()
            return True
        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and self.can_edit:
            self.delete_attachment()
            return True
        return False

    # Helpers

    def _loaded(self, attachments: list) -> None:
        keep, self._keep = self._keep, None
        self._attachments = list(attachments)
        self.model.set_rows([(ENTRY, attachment) for attachment in self._attachments])
        self._update_buttons()
        if not self._attachments:
            self.show_empty(
                "paperclip",
                "No attachments",
                "Files attached to this PDF show here.",
                "Add File…" if self.can_edit else "",
                self.add_attachment if self.can_edit else None,
            )
            return
        self.stack.setCurrentWidget(self.list)
        row = next(
            (
                row
                for row, attachment in enumerate(self._attachments)
                if keep == (attachment.name, attachment.page, attachment.xref)
            ),
            None,
        )
        if row is not None:
            self._picker.set_current(self.model.index(row))
            self.list.scrollTo(self.model.index(row))
        else:
            self._picker.set_current(
                self.model.index(0), self.list.selectionModel().SelectionFlag.NoUpdate
            )
        self._update_buttons()

    def _open_extracted(self, data: bytes, name: str) -> None:
        if is_risky(name, data) and not self.confirm_open(name):
            return
        try:
            path = _write_temporary(name, data)
        except OSError as exc:
            self.show_error("Couldn't open the attachment", exc.strerror or str(exc))
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.show_error("Couldn't open the attachment", f"No app opens {name}.")

    def _save_extracted(self, data: bytes, path: str) -> None:
        try:
            Path(path).write_bytes(data)
        except OSError as exc:
            self.show_error("Couldn't save the attachment", exc.strerror or str(exc))
            return
        self.message.emit(f"Saved {Path(path).name}")

    def _extract(self, attachment: object) -> Future:
        return self.engine.run(self.info.doc_id, "attachments.extract", **_where(attachment))

    def _at(self, index: QModelIndex) -> object | None:
        if not index.isValid() or index.row() >= len(self.model.rows):
            return None
        return self.model.rows[index.row()][1]

    def _add_clicked(self) -> None:
        self.add_attachment()

    def _open_clicked(self) -> None:
        self.open_attachment()

    def _save_clicked(self) -> None:
        self.save_attachment()

    def _delete_clicked(self) -> None:
        self.delete_attachment()

    def _double_clicked(self, index: QModelIndex) -> None:
        if (attachment := self._at(index)) is not None:
            self.open_attachment(attachment)

    def _picked(self, index: QModelIndex) -> None:
        attachment = self._at(index)
        if attachment is not None and attachment.page is not None:
            self.page_requested.emit(attachment.page)

    def _update_buttons(self, *_args: object) -> None:
        chosen = self.selected() is not None
        for button in (self._open, self._save, self._delete):
            button.setEnabled(chosen)
        self._add.setEnabled(self.can_edit)

    def _menu_requested(self, position: QPoint) -> None:
        attachment = self._at(self.list.indexAt(position))
        if attachment is None:
            return
        self._picker.set_current(self.list.indexAt(position))
        menu = self.attachment_menu(attachment)
        menu.exec(self.list.viewport().mapToGlobal(position))
        menu.deleteLater()

    def attachment_menu(self, attachment: object) -> QMenu:
        """The context menu for ``attachment``."""
        menu = QMenu(self)
        menu.addAction(
            themed_icon("open-external", menu=True),
            "Open",
            lambda: self.open_attachment(attachment),
        )
        menu.addAction(
            themed_icon("download", menu=True),
            "Save As…",
            lambda: self.save_attachment(attachment),
        )
        if self.can_edit:
            menu.addSeparator()
            menu.addAction(themed_icon("plus", menu=True), "Add File…", self.add_attachment)
            menu.addAction(
                themed_icon("trash", menu=True),
                "Delete",
                lambda: self.delete_attachment(attachment),
            )
        return menu


def _write_temporary(name: str, data: bytes) -> Path:
    """Write a copy to open into its own folder in the cache, and clear out old copies."""
    base = cache_dir() / "attachments"
    base.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - KEEP_OPENED_FOR
    for folder in base.iterdir():
        with contextlib.suppress(OSError):  # a copy may still be open in another app
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder)
    path = Path(tempfile.mkdtemp(dir=base)) / name
    path.write_bytes(data)
    return path
