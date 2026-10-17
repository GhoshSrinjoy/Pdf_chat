"""Add-ons: install, repair and remove optional features (see pdfchat.core.addons).

:class:`AddonsDialog` lists every add-on; :class:`AddonInstaller` handles one, and the Scan & OCR
panel shows it too when the text recognition engine is missing. Jobs run on a worker thread and
report on the GUI thread. A job keeps running when the widget that started it closes, and any
other installer for the same add-on shows its progress.
"""

import contextlib
import logging
import threading
from collections.abc import Callable
from dataclasses import asdict
from string import Template

import shiboken6
from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core import addons
from pdfchat.ui.theme import current_theme
from pdfchat.ui.widgets import IconLabel

log = logging.getLogger(__name__)

ICONS = {"ocr": "ocr"}
"""Icon (from pdfchat.ui.icons) for each add-on."""
ERROR_COLORS = ("#d70015", "#ff6961")
"""Text color for errors: light theme, dark theme."""

STYLE_SHEET = Template("""
QFrame#addonCard { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QLabel#addonTitle { color: $text; font-weight: 600; }
QLabel#addonHint { color: $secondary; }
QLabel#addonError { color: $error; }
QLabel#addonsHeading { color: $text; font-size: 15pt; font-weight: 600; }
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
QScrollArea#addonsScroll, QWidget#addonsContent { background: transparent; border: none; }
""")


def _apply_style(widget: QWidget) -> None:
    theme = current_theme()
    error = ERROR_COLORS[1] if theme.dark else ERROR_COLORS[0]
    widget.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), error=error))


class AddonEvents(QObject):
    changed = Signal(str)
    """An add-on was installed, repaired or removed (its id)."""


_events: AddonEvents | None = None


def addon_events() -> AddonEvents:
    """Notifies every widget when add-ons change, wherever the change was made."""
    global _events
    if _events is None:
        _events = AddonEvents()
    return _events


class AddonJob(QObject):
    """Installs, repairs or removes an add-on on a worker thread."""

    progress = Signal(object)
    """An addons.Progress."""
    finished = Signal(object)
    """The add-on's manifest, or None after a removal."""
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        addon_id: str,
        action: str,
        preference: str = "auto",
        release: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.addon_id = addon_id
        self.action = action
        self.preference = preference
        self._release = release
        self._cancel = threading.Event()
        self.last_progress: addons.Progress | None = None
        self.progress.connect(self._remember)

    def start(self) -> None:
        _jobs[self.addon_id] = self
        for signal in (self.finished, self.failed, self.cancelled):
            signal.connect(self._done)
        threading.Thread(target=self._work, name=f"addon-{self.action}", daemon=True).start()

    def cancel(self) -> None:
        self._cancel.set()

    def _work(self) -> None:
        try:
            if self._release is not None and self.action in ("remove", "repair"):
                self._release()
            if self.action == "remove":
                addons.remove(self.addon_id)
                result = None
            else:  # a repair installs again from scratch, with the accelerator chosen now
                result = addons.install(
                    self.addon_id,
                    self.preference,
                    progress=self.progress.emit,
                    cancel=self._cancel,
                )
        except addons.InstallCancelled:
            self.cancelled.emit()
        except addons.AddonError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            log.exception("Add-on job %s %s failed", self.action, self.addon_id)
            self.failed.emit(f"Something went wrong: {exc}")
        else:
            self.finished.emit(result)

    def _remember(self, progress: addons.Progress) -> None:
        self.last_progress = progress

    def _done(self, *_args: object) -> None:
        if _jobs.get(self.addon_id) is self:
            del _jobs[self.addon_id]
        addon_events().changed.emit(self.addon_id)


_jobs: dict[str, AddonJob] = {}
"""Running jobs by add-on; also keeps them alive while their widgets come and go."""


def running_job(addon_id: str) -> AddonJob | None:
    return _jobs.get(addon_id)


def engine_release(engine, addon_id: str) -> Callable[[], None] | None:
    """A function that asks the engine process to stop using an add-on (before removing it)."""
    operation = addons.ADDONS[addon_id].release_operation
    if engine is None or operation is None:
        return None

    def release() -> None:
        with contextlib.suppress(Exception):
            engine.run(None, operation).result(timeout=30)

    return release


class AddonInstaller(QFrame):
    """Install one add-on, choosing what it runs on, then repair or remove it; shows progress.

    ``compact`` is the short form for panels: an offer to get the add-on (the panel decides
    when to show it). ``release`` is called on the worker thread before removing or repairing, to
    stop processes that use the add-on (see :func:`engine_release`).
    """

    changed = Signal(str)
    """The add-on was installed, repaired or removed (its id)."""

    def __init__(
        self,
        addon_id: str,
        *,
        compact: bool = False,
        release: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, objectName="addonCard")
        self.addon_id = addon_id
        self.compact = compact
        self._release = release
        self._spec = addons.ADDONS[addon_id]
        self._job: AddonJob | None = None
        try:
            self._accelerators = addons.accelerators(addon_id)
            self._unsupported = ""
        except addons.AddonError as exc:
            self._accelerators, self._unsupported = [], str(exc)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(IconLabel(ICONS.get(addon_id, "plus"), 18), 0, Qt.AlignmentFlag.AlignTop)
        self.title = QLabel(objectName="addonTitle", wordWrap=True)
        top.addWidget(self.title, 1)
        layout.addLayout(top)
        self.description = QLabel(self._spec.description, objectName="addonHint", wordWrap=True)
        layout.addWidget(self.description)
        self.status = QLabel(wordWrap=True)
        layout.addWidget(self.status)
        self.note = QLabel(objectName="addonHint", wordWrap=True)
        layout.addWidget(self.note)

        choice = QHBoxLayout()
        choice.setSpacing(6)
        self.choice_label = QLabel("Runs on", objectName="addonHint")
        self.accelerator_combo = QComboBox()
        self.accelerator_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        choice.addWidget(self.choice_label)
        choice.addWidget(self.accelerator_combo, 1)
        layout.addLayout(choice)
        self._fill_accelerators()
        self.accelerator_combo.currentIndexChanged.connect(lambda _index: self._refresh())

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.install_button = QPushButton("Get Engine" if compact else "Install")
        self.install_button.setObjectName("accentButton")
        self.install_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.install_button.clicked.connect(lambda: self.start("install"))
        self.repair_button = QPushButton("Repair")
        self.repair_button.setToolTip("Download and set up the add-on again")
        self.repair_button.clicked.connect(lambda: self.start("repair"))
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(lambda: self.start("remove"))
        for button in (self.install_button, self.repair_button, self.remove_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.progress = QProgressBar(textVisible=False)
        self.progress.setRange(0, 1000)
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        row.setSpacing(8)
        texts = QVBoxLayout()
        texts.setSpacing(0)
        self.progress_label = QLabel(wordWrap=True)
        self.progress_detail = QLabel(objectName="addonHint")
        self.progress_detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        texts.addWidget(self.progress_label)
        texts.addWidget(self.progress_detail)
        row.addLayout(texts, 1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignTop)
        self.progress_row = QWidget()
        self.progress_row.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.progress_row)
        self.error = QLabel(objectName="addonError", wordWrap=True)
        self.error.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.error)

        current_theme().changed.connect(self._restyle)
        self._restyle()
        addon_events().changed.connect(self._addon_changed)
        if (job := running_job(addon_id)) is not None:
            self._attach(job)
        self._refresh()

    # Public API

    def preference(self) -> str:
        """The chosen accelerator id, or "auto"."""
        return self.accelerator_combo.currentData() or "auto"

    def start(self, action: str) -> None:
        """Run "install", "repair" or "remove" on a worker thread."""
        if self._job is not None or running_job(self.addon_id) is not None:
            return
        release = self._release if action != "install" else None
        job = AddonJob(self.addon_id, action, self.preference(), release)
        self._attach(job)
        job.start()
        self._refresh()

    def cancel(self) -> None:
        if self._job is not None:
            self._job.cancel()
            self.cancel_button.setEnabled(False)
            self.progress_label.setText("Cancelling…")

    def busy(self) -> bool:
        return self._job is not None

    def supported(self) -> bool:
        """Whether this computer can run the add-on at all."""
        return not self._unsupported

    # Behavior

    def _attach(self, job: AddonJob) -> None:
        self._job = job
        self.error.clear()
        job.progress.connect(self._show_progress)
        job.finished.connect(self._finished)
        job.failed.connect(self._failed)
        job.cancelled.connect(self._cancelled)
        if job.last_progress is not None:
            self._show_progress(job.last_progress)
        else:
            starting = {"remove": "Removing…", "repair": "Starting…"}.get(job.action, "Starting…")
            self._show_progress(addons.Progress(starting))

    def _show_progress(self, progress: addons.Progress) -> None:
        if not shiboken6.isValid(self):
            return
        self.progress_label.setText(progress.message)
        self.progress_detail.setText(progress.detail)
        if progress.fraction is None:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 1000)
            self.progress.setValue(round(progress.fraction * 1000))

    def _finished(self, manifest: dict | None) -> None:
        if not shiboken6.isValid(self):
            return
        self._job = None
        self._refresh()
        self.changed.emit(self.addon_id)

    def _failed(self, message: str) -> None:
        if not shiboken6.isValid(self):
            return
        self._job = None
        self._refresh()
        self.error.setText(message)
        self.error.show()

    def _cancelled(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._job = None
        self._refresh()
        self.error.setText("Cancelled. Nothing was installed.")
        self.error.show()

    def _addon_changed(self, addon_id: str) -> None:
        if addon_id == self.addon_id and shiboken6.isValid(self) and self._job is None:
            self._refresh()

    def _fill_accelerators(self) -> None:
        combo = self.accelerator_combo
        combo.clear()
        if not self._accelerators:
            return
        best = self._accelerators[0]
        combo.addItem(f"Automatic ({best.title})", "auto")
        for accelerator in self._accelerators:
            title = accelerator.title if accelerator.id != "cpu" else "CPU only"
            combo.addItem(f"{title} · {addons.size_text(accelerator.download_mb)}", accelerator.id)
            combo.setItemData(combo.count() - 1, accelerator.note, Qt.ItemDataRole.ToolTipRole)
        manifest = addons.manifest(self.addon_id) or {}
        combo.setCurrentIndex(max(0, combo.findData(manifest.get("requested", "auto"))))
        several = len(self._accelerators) > 1
        self.choice_label.setVisible(several)
        combo.setVisible(several)

    def _chosen(self) -> addons.Accelerator | None:
        preference = self.preference()
        for accelerator in self._accelerators:
            if preference in ("auto", accelerator.id):
                return accelerator
        return None

    def _refresh(self) -> None:
        """Show the add-on's state: installed or not, or the job running."""
        manifest = addons.manifest(self.addon_id)
        running = self._job is not None
        chosen = self._chosen()
        size = addons.size_text(chosen.download_mb) if chosen else ""
        if self.compact:
            title = f"Get the {self._spec.title.lower()}"
            self.title.setText(f"{title} ({size})" if size else title)
        else:
            self.title.setText(self._spec.title)
        if self._unsupported:
            self.status.setText(self._unsupported)
        elif manifest:
            used = manifest.get("disk_bytes")
            on_disk = f" · {_megabytes(used)} on disk" if isinstance(used, int) else ""
            self.status.setText(f"Installed — {manifest.get('summary', '')}{on_disk}")
        elif chosen:
            downloads = "" if self.compact else f" Downloads {size}."
            self.status.setText(f"Runs {chosen.where}.{downloads}")
        hint = chosen.note if chosen and not self.compact else ""  # compact: in the tooltip
        self.note.setText(manifest.get("note", "") if manifest else hint)
        self.note.setVisible(bool(self.note.text()))
        self.description.setVisible(not self.compact or not running)
        installed = manifest is not None
        available = not self._unsupported and bool(self._accelerators)
        self.install_button.setVisible(not installed and not running)
        self.install_button.setEnabled(available)
        self.repair_button.setVisible(installed and not running and not self.compact)
        self.remove_button.setVisible(installed and not running and not self.compact)
        self.accelerator_combo.setEnabled(not running)
        self.progress.setVisible(running)
        self.progress_row.setVisible(running)
        self.cancel_button.setEnabled(running and self._job.action != "remove")
        if running:
            self.error.hide()
        else:
            self.error.setVisible(bool(self.error.text()))

    def _restyle(self) -> None:
        if shiboken6.isValid(self):
            _apply_style(self)


def _megabytes(count: int) -> str:
    return f"{count / 1e9:.1f} GB" if count >= 1e9 else f"{round(count / 1e6)} MB"


def _find_engine(widget: QWidget | None):
    """The engine of the window a dialog belongs to (the main window has ``engine``)."""
    while widget is not None:
        engine = getattr(widget, "engine", None)
        if engine is not None and hasattr(engine, "run"):
            return engine
        widget = widget.parentWidget()
    return None


class AddonsDialog(QDialog):
    """Lists the add-ons, with what each would download and runs on, and installs, repairs or
    removes them. ``engine`` (found on the parent window when not given) lets removal stop the
    engine's use of an add-on first."""

    def __init__(self, parent: QWidget | None = None, *, engine=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add-ons")
        self.setMinimumWidth(500)
        engine = engine if engine is not None else _find_engine(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        layout.addWidget(QLabel("Add-ons", objectName="addonsHeading"))
        intro = QLabel(
            "Optional features that aren't part of the standard download. They're kept in your "
            "user folder, separate from the app, and can be removed at any time.",
            objectName="addonHint",
            wordWrap=True,
        )
        layout.addWidget(intro)
        content = QWidget(objectName="addonsContent")
        cards = QVBoxLayout(content)
        cards.setContentsMargins(0, 4, 0, 4)
        cards.setSpacing(10)
        self.installers: dict[str, AddonInstaller] = {}
        for addon_id in addons.ADDONS:
            installer = AddonInstaller(addon_id, release=engine_release(engine, addon_id))
            self.installers[addon_id] = installer
            cards.addWidget(installer)
        cards.addStretch(1)
        scroll = QScrollArea(objectName="addonsScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        footer = QHBoxLayout()
        self.folder_button = QPushButton("Show Folder")
        self.folder_button.setToolTip(str(addons.addons_root()))
        self.folder_button.clicked.connect(self._show_folder)
        done = QPushButton("Done", objectName="accentButton")
        done.setDefault(True)
        done.clicked.connect(self.accept)
        footer.addWidget(self.folder_button)
        footer.addStretch(1)
        footer.addWidget(done)
        layout.addLayout(footer)
        current_theme().changed.connect(self._restyle)
        self._restyle()
        self.resize(560, 420)

    def _show_folder(self) -> None:
        folder = addons.addons_root()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _restyle(self) -> None:
        if shiboken6.isValid(self):
            _apply_style(self)
