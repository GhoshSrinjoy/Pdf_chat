"""Scan & OCR: recognize the text of scanned pages, so they can be searched, selected and copied.

Recognition runs in the engine process (see pdfchat.core.ops.ocr), one page per request: the
window stays responsive, progress is exact and Cancel takes effect after the current page. The
words are added in one final step, which a single Undo reverses. Without the RapidOCR engine the
panel offers to install it as an add-on (see pdfchat.ui.addons), or to use Tesseract.
"""

import sys
import time
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from string import Template

import shiboken6
from PySide6.QtCore import QLocale, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, PageInfo
from pdfchat.ui.addons import AddonInstaller, AddonsDialog, addon_events, engine_release
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec
from pdfchat.ui.widgets import IconLabel

SCANNED, ALL, CURRENT = 0, 1, 2
TESSERACT_WINDOWS = "https://github.com/UB-Mannheim/tesseract/wiki"
TESSERACT_GUIDE = "https://tesseract-ocr.github.io/tessdoc/Installation.html"
INSTALL_STEPS = (
    ("win32", "Windows", f'<a href="{TESSERACT_WINDOWS}">Installer from UB Mannheim</a>', ""),
    ("darwin", "macOS", "", "brew install tesseract"),
    ("linux", "Linux", "", "sudo apt install tesseract-ocr"),
)
"""(platform, name, link, command): how to get Tesseract on each system."""
LANGUAGE_NAMES = {
    "ch": "Chinese (Simplified)",
    "chi_sim": "Chinese (Simplified)",
    "chinese_cht": "Chinese (Traditional)",
    "chi_tra": "Chinese (Traditional)",
    "japan": "Japanese",
    "rs_latin": "Serbian (Latin)",
    "frk": "German (Fraktur)",
}
"""Names for language codes that aren't ISO 639 codes (or mean something else there)."""
VARIANTS = {"vert": "vertical", "old": "historical", "latn": "Latin", "cyrl": "Cyrillic"}
ERROR_COLORS = ("#d70015", "#ff6961")
"""Text color for errors: light theme, dark theme."""
CODE_FONTS = ["Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono", "Courier New"]

STYLE_SHEET = Template("""
QScrollArea#ocrScroll, QWidget#ocrContent { background: transparent; border: none; }
QLabel#toolSection { color: $secondary; font-weight: 600; font-size: 8.5pt; }
QLabel#hint { color: $secondary; }
QLabel#ocrError { color: $error; }
QLabel#cardTitle { color: $text; font-weight: 600; }
QLabel#command { color: $text; background: $hover; border-radius: 4px; padding: 1px 5px; }
QPushButton#linkButton { border: none; background: transparent; color: $accent; padding: 0; }
QPushButton#linkButton:hover { text-decoration: underline; }
QFrame#ocrCard { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
""")


def language_name(code: str) -> str:
    """A readable name for a recognizer's language code: "deu" and "de" are both German."""
    if code in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[code]
    base, _, variant = code.partition("_")
    language = QLocale.codeToLanguage(base, QLocale.LanguageCodeType.AnyLanguageCode)
    if language == QLocale.Language.AnyLanguage:
        return code
    name = QLocale.languageToString(language)
    return f"{name} ({VARIANTS.get(variant, variant)})" if variant else name


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}" if count == 1 else f"{count:,} {word}s"


def _duration(seconds: float) -> str:
    return f"{round(seconds)} s" if seconds < 90 else f"{round(seconds / 60)} min"


def _code_font(base: QFont) -> QFont:
    font = QFont(base)
    font.setFamilies(CODE_FONTS)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSizeF(base.pointSizeF() * 0.9)
    return font


@dataclass
class _Job:
    doc_id: int
    pages_info: tuple[PageInfo, ...]
    backend: str
    language: str
    requested: int
    pages: list[int] = field(default_factory=list)
    words: dict[int, list] = field(default_factory=dict)
    started: float = 0.0


class OcrPanel(ToolPanel):
    """Choose pages and a language, then recognize text page by page."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._settings = open_settings()
        self._status: dict | None = None
        self._info: DocumentInfo | None = None
        self._scanned: list[int] | None = None
        self._job: _Job | None = None
        self._token = 0

        content = QWidget(objectName="ocrContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(4)
        intro = QLabel(
            "Recognize the text in scanned pages so you can search, select and copy it. "
            "The pages keep their look.",
            objectName="hint",
            wordWrap=True,
        )
        layout.addWidget(intro)
        layout.addSpacing(10)
        self.checking = QLabel("Looking for text recognition…", objectName="hint")
        layout.addWidget(self.checking)
        self.engine_installer = AddonInstaller(
            "ocr", compact=True, release=engine_release(host.engine, "ocr")
        )
        self.engine_installer.hide()
        self._installer_slot = QVBoxLayout()
        self._installer_slot.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self._installer_slot)
        layout.addWidget(self._setup_card())
        self.controls = self._controls()
        layout.addWidget(self.controls)
        layout.addStretch(1)

        scroll = QScrollArea(objectName="ocrScroll", widgetResizable=True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        addon_events().changed.connect(self._addon_changed)
        self._show_status()
        self.refresh_status()

    # Public API

    def refresh_status(self, refresh: bool = False) -> None:
        """Ask the engine which recognizers are available (``refresh`` looks again)."""
        self.check_again.setEnabled(False)
        future = self.host.engine.run(None, "ocr.status", refresh=refresh)
        on_done(future, self._status_ready)

    def selected_mode(self) -> int:
        return self._modes.checkedId()

    def select_mode(self, mode: int) -> None:
        self._modes.button(mode).setChecked(True)
        self._update_hint()

    def recognize(self) -> None:
        """Start recognizing the chosen pages."""
        info = self.host.document()
        backend = self._backend()
        if info is None or backend is None or self._job is not None:
            return
        language = self.language_combo.currentData() or backend["default_language"]
        self._settings.setValue("ocr/backend", backend["id"])
        self._settings.setValue(f"ocr/language/{backend['id']}", language)
        mode = self.selected_mode()
        pages = None
        if mode == ALL:
            pages = list(range(info.page_count))
        elif mode == CURRENT:
            pages = [self.host.current_page()]
        requested = len(pages) if pages is not None else 0
        self._token += 1
        self._job = _Job(info.doc_id, info.pages, backend["id"], language, requested)
        self._set_running(True, "Finding the pages to recognize…")
        future = self.host.engine.run(
            info.doc_id, "ocr.plan", pages=pages, force=self.force_check.isChecked()
        )
        on_done(future, self._callback(self._planned))

    def cancel(self) -> None:
        if self._job is not None:
            self._stop("Cancelled. No changes were made.")

    # Panel

    def document_changed(self, info: DocumentInfo | None) -> None:
        switched = info is None or self._info is None or info.doc_id != self._info.doc_id
        if self._job is not None and (
            info is None or info.doc_id != self._job.doc_id or info.pages != self._job.pages_info
        ):
            self._stop("Stopped because the document changed. No changes were made.")
        elif switched:  # results shown were about another document
            for widget in (self.message, self.error, self.result_card):
                widget.hide()
        self._info = info
        self._scanned = None
        if info is not None:
            future = self.host.engine.run(info.doc_id, "ocr.scanned_pages")
            doc_id = info.doc_id
            on_done(future, lambda done: self._scanned_ready(done, doc_id))
        self._update_hint()
        self._update_enabled()

    def deactivated(self) -> None:
        self._token += 1  # pending answers are ignored; a page being read finishes harmlessly
        self._job = None
        self.host.engine.run(None, "ocr.release")  # recognition models give back their memory

    # Building blocks

    def _setup_card(self) -> QFrame:
        """Tesseract's install steps: the way to recognize text besides the add-on."""
        self.setup_card = QFrame(objectName="ocrCard")
        layout = QVBoxLayout(self.setup_card)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(IconLabel("ocr", 18), 0, Qt.AlignmentFlag.AlignTop)
        or_tesseract = self.engine_installer.supported()
        title = "Or use Tesseract" if or_tesseract else "Install a text recognition engine"
        top.addWidget(QLabel(title, objectName="cardTitle", wordWrap=True), 1)
        layout.addLayout(top)
        layout.addWidget(
            QLabel(
                "Tesseract is a free engine you install separately. Install it, then click "
                "Check Again:",
                objectName="hint" if or_tesseract else "",
                wordWrap=True,
            )
        )
        steps = sorted(INSTALL_STEPS, key=lambda step: not sys.platform.startswith(step[0]))
        for _platform, system, link, command in steps:
            layout.addSpacing(2)
            layout.addWidget(QLabel(system, objectName="hint"))
            if link:
                step = QLabel(link, openExternalLinks=True, textFormat=Qt.TextFormat.RichText)
            else:
                step = QLabel(command, objectName="command")
                step.setFont(_code_font(step.font()))
                step.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(step, 0, Qt.AlignmentFlag.AlignLeft)
        more = QLabel(
            "Other languages need their data too, such as tesseract-ocr-deu for German. "
            f'<a href="{TESSERACT_GUIDE}">More ways to install</a>',
            objectName="hint",
            wordWrap=True,
            openExternalLinks=True,
        )
        layout.addWidget(more)
        self.problems = QLabel(objectName="ocrError", wordWrap=True)
        self.problems.hide()
        layout.addWidget(self.problems)
        self.check_again = QPushButton("Check Again")
        self.check_again.clicked.connect(lambda: self.refresh_status(refresh=True))
        layout.addWidget(self.check_again, 0, Qt.AlignmentFlag.AlignLeft)
        self.setup_card.hide()
        return self.setup_card

    def _controls(self) -> QWidget:
        controls = QWidget()
        layout = QVBoxLayout(controls)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(QLabel("PAGES", objectName="toolSection"))
        segments = QFrame(objectName="segmented")
        segments_layout = QHBoxLayout(segments)
        segments_layout.setContentsMargins(2, 2, 2, 2)
        segments_layout.setSpacing(2)
        self._modes = QButtonGroup(self)
        for mode, (title, tip) in enumerate(
            (
                ("Scanned", "Pages that are pictures of paper, without text"),
                ("All", "Every page that doesn't have text yet"),
                ("Current", "The page you're viewing"),
            )
        ):
            button = QToolButton(text=title, checkable=True, toolTip=tip)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            self._modes.addButton(button, mode)
            segments_layout.addWidget(button)
        self._modes.button(SCANNED).setChecked(True)
        self._modes.idClicked.connect(lambda _mode: self._update_hint())
        layout.addWidget(segments)
        self.mode_hint = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.mode_hint)
        self.force_check = QCheckBox("Redo pages that already have text")
        self.force_check.setToolTip(
            "Recognize these pages even though they have text, replacing earlier recognition"
        )
        self.force_check.toggled.connect(lambda _on: self._update_hint())
        layout.addWidget(self.force_check)

        layout.addSpacing(10)
        layout.addWidget(QLabel("LANGUAGE", objectName="toolSection"))
        self.language_combo = QComboBox()
        layout.addWidget(self.language_combo)
        self.engine_section = QLabel("ENGINE", objectName="toolSection")
        self.engine_combo = QComboBox()
        self.engine_combo.currentIndexChanged.connect(lambda _index: self._fill_languages())
        layout.addSpacing(10)
        layout.addWidget(self.engine_section)
        layout.addWidget(self.engine_combo)

        layout.addSpacing(14)
        self.recognize_button = QPushButton("Recognize Text", objectName="accentButton")
        self.recognize_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recognize_button.clicked.connect(self.recognize)
        layout.addWidget(self.recognize_button)
        self.progress = QProgressBar(textVisible=False)
        layout.addWidget(self.progress)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.progress_label = QLabel(objectName="hint", wordWrap=True)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel)
        row.addWidget(self.progress_label, 1)
        row.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignTop)
        self.progress_row = QWidget()
        self.progress_row.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.progress_row)
        self.progress.hide()
        self.progress_row.hide()
        self.message = QLabel(objectName="hint", wordWrap=True)
        self.error = QLabel(objectName="ocrError", wordWrap=True)
        self.message.hide()
        self.error.hide()
        layout.addSpacing(4)
        layout.addWidget(self.message)
        layout.addWidget(self.error)
        layout.addWidget(self._result_card())
        layout.addSpacing(10)
        self.engine_note = QLabel(objectName="hint", wordWrap=True)
        layout.addWidget(self.engine_note)
        self.addons_button = QPushButton("Add-ons…", objectName="linkButton")
        self.addons_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.addons_button.setToolTip("Install, repair or remove the text recognition engine")
        self.addons_button.clicked.connect(self._open_addons)
        layout.addWidget(self.addons_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._offer_slot = QVBoxLayout()
        self._offer_slot.setContentsMargins(0, 6, 0, 0)
        layout.addLayout(self._offer_slot)
        controls.hide()
        return controls

    def _result_card(self) -> QFrame:
        self.result_card = QFrame(objectName="ocrCard")
        layout = QHBoxLayout(self.result_card)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        layout.addWidget(IconLabel("check", 18), 0, Qt.AlignmentFlag.AlignTop)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.result_label = QLabel(objectName="cardTitle", wordWrap=True)
        self.result_note = QLabel(objectName="hint", wordWrap=True)
        texts.addWidget(self.result_label)
        texts.addWidget(self.result_note)
        layout.addLayout(texts, 1)
        self.result_card.hide()
        return self.result_card

    # Recognizers

    def _status_ready(self, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        self.check_again.setEnabled(True)
        if future.exception() is not None:
            self._status = {"backends": [], "problems": [str(future.exception())]}
        else:
            self._status = future.result()
        self._show_status()

    def _show_status(self) -> None:
        status = self._status
        self.checking.setVisible(status is None)
        backends = status["backends"] if status else []
        self.setup_card.setVisible(status is not None and not backends)
        self.controls.setVisible(bool(backends))
        problems = status["problems"] if status else []
        self.problems.setText("\n".join(problems))
        self.problems.setVisible(bool(problems))
        has_rapidocr = any(backend["id"] == "rapidocr" for backend in backends)
        installer = self.engine_installer
        # Without any recognizer the add-on comes first; next to Tesseract it's an extra offer.
        (self._offer_slot if backends else self._installer_slot).addWidget(installer)
        installer.setVisible(status is not None and (not has_rapidocr or installer.busy()))
        if not backends:
            return
        saved = str(self._settings.value("ocr/backend", ""))
        self.engine_combo.blockSignals(True)
        self.engine_combo.clear()
        for backend in backends:
            self.engine_combo.addItem(backend["name"], backend["id"])
            index = self.engine_combo.count() - 1
            self.engine_combo.setItemData(index, backend["detail"], Qt.ItemDataRole.ToolTipRole)
        self.engine_combo.setCurrentIndex(max(0, self.engine_combo.findData(saved)))
        self.engine_combo.blockSignals(False)
        several = len(backends) > 1
        self.engine_section.setVisible(several)
        self.engine_combo.setVisible(several)
        self._fill_languages()
        self._update_enabled()

    def _backend(self) -> dict | None:
        backends = self._status["backends"] if self._status else []
        chosen = self.engine_combo.currentData()
        return next((b for b in backends if b["id"] == chosen), backends[0] if backends else None)

    def _fill_languages(self) -> None:
        backend = self._backend()
        self.language_combo.clear()
        if backend is None:
            return
        names = {code: language_name(code) for code in backend["languages"]}
        for code in sorted(names, key=lambda c: names[c].casefold()):
            self.language_combo.addItem(names[code], code)
        preferred = self._preferred_language(backend)
        self.language_combo.setCurrentIndex(max(0, self.language_combo.findData(preferred)))
        problems = self._status["problems"] if self._status else []
        how = backend.get("summary") or backend["name"]
        self.engine_note.setText(
            "\n".join([f"Text recognition by {how}, on this computer.", *problems])
        )
        self.engine_note.setToolTip(backend["detail"])

    def _preferred_language(self, backend: dict) -> str:
        """The language used last with this recognizer, else the system's, else its default."""
        languages = backend["languages"]
        saved = str(self._settings.value(f"ocr/language/{backend['id']}", ""))
        if saved in languages:
            return saved
        system = QLocale.system().language()
        for kind in (
            QLocale.LanguageCodeType.ISO639Part1,
            QLocale.LanguageCodeType.ISO639Part2T,
            QLocale.LanguageCodeType.ISO639Part2B,
            QLocale.LanguageCodeType.ISO639Part3,
        ):
            code = QLocale.languageToCode(system, kind)
            if code in languages:
                return code
        return backend["default_language"]

    # Recognition

    def _callback(self, method):
        """Run ``method(future)`` for the job running now; drop answers for older jobs."""
        token = self._token

        def deliver(future: Future) -> None:
            if shiboken6.isValid(self) and token == self._token and self._job is not None:
                method(future)

        return deliver

    def _planned(self, future: Future) -> None:
        job = self._job
        if future.exception() is not None:
            self._stop(f"Couldn't check the pages: {future.exception()}", error=True)
            return
        job.pages = list(future.result())
        if not job.pages:
            self._stop(self._nothing_to_do(), error=False)
            return
        job.started = time.monotonic()
        self.progress.setRange(0, len(job.pages))
        self.progress.setValue(0)
        self._recognize_next()

    def _recognize_next(self) -> None:
        job = self._job
        done = len(job.words)
        if done == len(job.pages):
            self._add_text()
            return
        page = job.pages[done]
        self.progress_label.setText(self._progress_text(job, page))
        future = self.host.engine.run(
            job.doc_id, "ocr.recognize", page=page, language=job.language, backend=job.backend
        )
        on_done(future, self._callback(lambda done_future: self._recognized(done_future, page)))

    def _recognized(self, future: Future, page: int) -> None:
        job = self._job
        if future.exception() is not None:
            message = f"Couldn't recognize page {page + 1}: {future.exception()}"
            self._stop(f"{message}. No changes were made.", error=True)
            return
        job.words[page] = list(future.result())
        self.progress.setValue(len(job.words))
        self._recognize_next()

    def _add_text(self) -> None:
        job = self._job
        words = {page: found for page, found in job.words.items() if found}
        if not words:
            count = len(job.pages)
            self._stop(
                f"No text was found on {f'the {count:,} pages' if count > 1 else 'the page'}."
            )
            return
        info = self.host.document()
        if info is None or info.doc_id != job.doc_id:
            self._stop("Stopped because the document changed. No changes were made.")
            return
        self.progress.setRange(0, 0)
        self.progress_label.setText("Adding the text to the pages…")
        self.cancel_button.setEnabled(False)
        future = self.host.engine.run(job.doc_id, "ocr.add_text_layer", words=words)
        self.host.apply_edit(future)
        on_done(future, self._callback(self._added))

    def _added(self, future: Future) -> None:
        job = self._job
        if future.exception() is not None:  # the window reports the error itself
            self._stop("The recognized text couldn't be added.", error=True)
            return
        counts = future.result().value
        total = sum(counts.values())
        pages = sum(1 for count in counts.values() if count)
        summary = (
            f"{_plural(total, 'word')} recognized on {_plural(pages, 'page')} — "
            "the document is now searchable"
        )
        skipped = job.requested - len(job.pages) if job.requested else 0
        self._stop(None)
        self.result_label.setText(summary)
        self.result_note.setText(
            f"{_plural(skipped, 'page')} that already had text "
            f"{'was' if skipped == 1 else 'were'} skipped."
            if skipped
            else "Search, select and copy work on these pages now."
        )
        self.result_card.show()
        self.host.show_message(summary)
        self.document_changed(self.host.document())  # fewer pages look scanned now

    def _stop(self, message: str | None, *, error: bool = False) -> None:
        self._token += 1
        self._job = None
        self._set_running(False)
        shown, hidden = (self.error, self.message) if error else (self.message, self.error)
        shown.setText(message or "")
        shown.setVisible(bool(message))
        hidden.hide()

    def _nothing_to_do(self) -> str:
        mode = self.selected_mode()
        if mode == SCANNED:
            return "No pages look scanned. To recognize text anyway, choose All or Current."
        if mode == CURRENT:
            return (
                "This page already has text. To recognize it anyway, turn on "
                "“Redo pages that already have text”."
            )
        return "Every page already has text, or is blank."

    def _progress_text(self, job: _Job, page: int) -> str:
        done, total = len(job.words), len(job.pages)
        text = f"Recognizing page {page + 1}" + (f" ({done + 1} of {total})" if total > 1 else "")
        if done and total - done > 1:
            left = (time.monotonic() - job.started) / done * (total - done)
            return f"{text} · about {_duration(left)} left"
        return f"{text}…"

    # State

    def _set_running(self, running: bool, text: str = "") -> None:
        self.recognize_button.setVisible(not running)
        self.progress.setVisible(running)
        self.progress_row.setVisible(running)
        self.cancel_button.setEnabled(running)
        if running:
            self.progress.setRange(0, 0)
            self.progress_label.setText(text)
            self.message.hide()
            self.error.hide()
            self.result_card.hide()
        for widget in (self.language_combo, self.engine_combo, self.force_check):
            widget.setEnabled(not running)
        for button in self._modes.buttons():
            button.setEnabled(not running)
        self._update_enabled()

    def _update_enabled(self) -> None:
        ready = self._backend() is not None and self._info is not None
        self.recognize_button.setEnabled(ready and self._job is None)

    def _update_hint(self) -> None:
        mode = self.selected_mode()
        info = self._info
        self.force_check.setVisible(mode != SCANNED)
        if info is None:
            self.mode_hint.setText("")
            return
        skip = "" if self.force_check.isChecked() else " Pages that already have text are skipped."
        if mode == ALL:
            self.mode_hint.setText(f"All {_plural(info.page_count, 'page')}.{skip}")
        elif mode == CURRENT:
            self.mode_hint.setText(f"The page you're viewing.{skip}")
        elif self._scanned is None:
            self.mode_hint.setText("Looking for scanned pages…")
        elif not self._scanned:
            self.mode_hint.setText("No pages look scanned.")
        else:
            count = len(self._scanned)
            verb = "looks" if count == 1 else "look"
            self.mode_hint.setText(
                f"{count:,} of {_plural(info.page_count, 'page')} {verb} scanned."
            )

    def _scanned_ready(self, future: Future, doc_id: int) -> None:
        if not shiboken6.isValid(self) or self._info is None or self._info.doc_id != doc_id:
            return
        self._scanned = None if future.exception() is not None else list(future.result())
        if future.exception() is not None:
            self.mode_hint.setText("")
            return
        self._update_hint()

    def _addon_changed(self, addon_id: str) -> None:
        if addon_id == "ocr" and shiboken6.isValid(self):
            self.refresh_status(refresh=True)  # the engine looks for the add-on again

    def _open_addons(self) -> None:
        dialog = AddonsDialog(self.window(), engine=self.host.engine)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.open()

    def _apply_theme(self) -> None:
        theme = current_theme()
        error = ERROR_COLORS[1] if theme.dark else ERROR_COLORS[0]
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), error=error))


TOOL = ToolSpec(
    id="ocr",
    title="Scan & OCR",
    icon="ocr",
    category="Create & convert",
    description="Recognize text in scanned pages so you can search, select and copy it.",
    panel=OcrPanel,
    order=30,
)
