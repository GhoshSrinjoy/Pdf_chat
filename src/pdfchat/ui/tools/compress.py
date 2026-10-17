"""Compress: save a smaller copy by downsampling images and cleaning up the file."""

import contextlib
import os
from pathlib import Path

from PySide6.QtWidgets import QButtonGroup, QPushButton, QRadioButton

from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.ui.tools import ToolHost, ToolSpec
from pdfchat.ui.tools.protect import FormPanel, ResultCard, hint, human_size

PRESETS = (
    ("high-quality", "High quality", "Only very detailed images are reduced. Good for printing."),
    ("balanced", "Balanced", "Images are reduced to about 150 dpi. Good for sharing on screen."),
    ("smallest", "Smallest file", "Images are reduced to screen resolution. Good for email."),
)
"""The engine's presets (pdfchat.core.ops.compress.PRESETS) as offered in the panel."""


class CompressPanel(FormPanel):
    """Pick a quality, save a compressed copy, then see how much smaller it is."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(
            host,
            "Save a smaller copy of this PDF by reducing image resolution and cleaning up the "
            "file. This document stays as it is.",
        )
        self.section("This document")
        self.size_label = hint("")
        self.add(self.size_label)

        self.section("Quality")
        self.presets: dict[str, QRadioButton] = {}
        group = QButtonGroup(self)
        for name, title, detail in PRESETS:
            button = QRadioButton(title, checked=name == "balanced")
            group.addButton(button)
            self.presets[name] = button
            self.add(button)
            note = hint(detail)
            note.setContentsMargins(24, 0, 0, 4)
            self.add(note)

        self.column.addSpacing(8)
        self.save_button = QPushButton("Compress and Save Copy…", objectName="accentButton")
        self.save_button.clicked.connect(self.compress)
        self.row(self.save_button)
        self.result = ResultCard(lambda path: self.host.open_paths([path]))
        self.delete_button = QPushButton("Delete Copy", objectName="destructiveButton")
        self.delete_button.clicked.connect(self.delete_copy)
        self.result.buttons.insertWidget(1, self.delete_button)
        self.add(self.result)
        self.finish()

    def preset(self) -> str:
        return next(name for name, button in self.presets.items() if button.isChecked())

    def document_changed(self, info: DocumentInfo | None) -> None:
        super().document_changed(info)
        self.result.hide()

    def refresh(self) -> None:
        size = None
        if self.info is not None:
            with contextlib.suppress(OSError):
                size = os.path.getsize(self.info.path)
        self.size_label.setText(f"The file is {human_size(size)}." if size else "")
        self.save_button.setEnabled(self.info is not None)

    def compress(self) -> None:
        if (path := self.ask_save_path("Save Compressed Copy", "compressed")) is not None:
            self._compress(path, None)

    def _compress(self, path: str, password: str | None) -> None:
        self.save_button.setEnabled(False)
        self.save_button.setText("Compressing…")

        def failed(exc: EngineError) -> bool:
            self._idle()
            return self.retry_with_password(
                exc, "Document Password", lambda entered: self._compress(path, entered)
            )

        self.call(
            "compress.save_as", lambda sizes: self._compressed(path, *sizes), failed=failed,
            title="Couldn't compress the document", path=path, preset=self.preset(),
            password=password,
        )  # fmt: skip

    def _idle(self) -> None:
        self.save_button.setText("Compress and Save Copy…")
        self.save_button.setEnabled(self.info is not None)

    def _compressed(self, path: str, before: int, after: int) -> None:
        self._idle()
        smaller = after < before
        title = f"{human_size(before)} → {human_size(after)}"
        if smaller:
            detail = f"{round(100 * (before - after) / before)}% smaller · {Path(path).name}"
        else:
            detail = "This file was already well compressed, so the copy isn't smaller."
        self.result.show_result(path, title, detail)
        self.delete_button.setVisible(not smaller)
        self.result.keep_button.setText("Keep" if smaller else "Keep Anyway")
        self.host.show_message(f"Saved {Path(path).name}")

    def delete_copy(self) -> None:
        try:
            os.remove(self.result.path)
        except OSError as exc:
            self.host.show_error("Couldn't delete the copy", str(exc))
            return
        self.result.hide()


TOOL = ToolSpec(
    "compress", "Compress a PDF", "download", "Protect",
    "Make the file smaller by reducing image resolution and cleaning it up.",
    CompressPanel, order=30,
)  # fmt: skip
