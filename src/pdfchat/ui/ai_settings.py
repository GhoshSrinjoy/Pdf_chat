"""The AI settings dialog: connect a local Ollama server and API keys for cloud models."""

import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict
from functools import partial
from string import Template

import httpx
import shiboken6
from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.ai import AIError
from pdfchat.core.ai.ollama import DEFAULT_HOST
from pdfchat.core.ai.providers import (
    OPENAI_URL,
    AnthropicProvider,
    ChatProvider,
    OllamaProvider,
    OpenAIProvider,
    available_providers,
)
from pdfchat.core.ai.secrets import KeyStore, KeyStoreError
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme

OLLAMA_HOST_KEY = "ai/ollamaHost"
OPENAI_BASE_URL_KEY = "ai/openaiBaseUrl"
SKIP_UPLOAD_PROMPT_KEY = "ai/skipUploadPrompt"
"""True once the reader chose not to be asked before text goes to a cloud model."""
ANTHROPIC_KEYS_URL = "https://console.anthropic.com/settings/keys"
OPENAI_KEYS_URL = "https://platform.openai.com/api-keys"
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download"
FIELD_LABELS = ("Server", "API key", "Base URL")

STYLE_SHEET = Template("""
QLabel#settingsHeading { color: $text; font-weight: 600; padding: 10px 2px 2px 2px; }
QFrame#settingsGroup { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QLabel#settingsNote, QLabel#settingsStatus { color: $secondary; }
QLabel#settingsStatus[state="ok"] { color: $good; }
QLabel#settingsStatus[state="error"] { color: $bad; }
QPushButton#linkButton { background: transparent; border: none; color: $accent; padding: 2px 0px; }
QPushButton#linkButton:hover { text-decoration: underline; }
QPushButton:disabled { color: $secondary; }
""")


def configured_providers(store: KeyStore) -> list[ChatProvider]:
    """:func:`available_providers` with the Ollama host and OpenAI base URL from settings."""
    settings = open_settings()
    return available_providers(
        store,
        ollama_host=_text_setting(settings, OLLAMA_HOST_KEY) or None,
        openai_base_url=_text_setting(settings, OPENAI_BASE_URL_KEY) or None,
    )


def run_in_background(function: Callable[[], object], callback: Callable[[Future], None]) -> None:
    """Call ``function`` on a daemon thread, then ``callback(future)`` on the GUI thread."""
    future: Future = Future()

    def run() -> None:
        try:
            future.set_result(function())
        except Exception as exc:  # handed to the callback
            future.set_exception(exc)

    on_done(future, callback)
    threading.Thread(target=run, name="pdfchat-ai", daemon=True).start()


class AISettingsDialog(QDialog):
    """Set up chat models: the local Ollama server and API keys for Claude and OpenAI."""

    def __init__(
        self,
        store: KeyStore,
        parent: QWidget | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """``transport`` stands in for the network in the connection checks (for tests)."""
        super().__init__(parent, objectName="aiSettings")
        self.setWindowTitle("AI Settings")
        self.setMinimumWidth(520)
        self._settings = open_settings()
        self._transport = transport
        self._tests = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 12, 22, 18)
        layout.setSpacing(4)

        self.host = QLineEdit(
            _text_setting(self._settings, OLLAMA_HOST_KEY), placeholderText=DEFAULT_HOST
        )
        self.host.editingFinished.connect(self._save_addresses)
        self.host.returnPressed.connect(self.test_ollama)
        self.test_button = _button("Test", self.test_ollama)
        self.ollama_status = _status("Press Test to check the connection.")
        grid = _group(
            layout, "Local models with Ollama", "Runs on this computer, so nothing leaves it."
        )
        grid.addWidget(_field_label("Server"), 1, 0)
        grid.addWidget(self.host, 1, 1)
        grid.addWidget(self.test_button, 1, 2)
        grid.addLayout(_footer(self.ollama_status, "Get Ollama", OLLAMA_DOWNLOAD_URL), 2, 0, 1, 4)

        self.anthropic_key = _KeyRow(
            store, AnthropicProvider.id, lambda key: AnthropicProvider(key, transport=transport)
        )
        grid = _group(
            layout,
            "Claude by Anthropic",
            "The text you ask about is sent to Anthropic to answer your questions.",
        )
        self.anthropic_key.place(grid, 1, ANTHROPIC_KEYS_URL)

        self.base_url = QLineEdit(
            _text_setting(self._settings, OPENAI_BASE_URL_KEY), placeholderText=OPENAI_URL
        )
        self.base_url.editingFinished.connect(self._save_addresses)
        self.base_url.setToolTip("Change this to use another OpenAI-compatible server")
        self.openai_key = _KeyRow(
            store,
            OpenAIProvider.id,
            lambda key: OpenAIProvider(
                key, self.base_url.text().strip() or OPENAI_URL, transport=transport
            ),
        )
        grid = _group(
            layout,
            "OpenAI",
            "The text you ask about is sent to OpenAI, or the server set below.",
        )
        self.openai_key.place(grid, 1, OPENAI_KEYS_URL)
        grid.addWidget(_field_label("Base URL"), 3, 0)
        grid.addWidget(self.base_url, 3, 1, 1, 3)

        self.ask_before_upload = QCheckBox("Ask before sending a document to a cloud model")
        self.ask_before_upload.setChecked(
            not self._settings.value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)
        )
        self.ask_before_upload.toggled.connect(self._set_ask_before_upload)
        grid = _group(layout, "Privacy", "Local models never send anything off this computer.")
        grid.addWidget(self.ask_before_upload, 1, 0, 1, 4)

        layout.addSpacing(14)
        bottom = QHBoxLayout()
        note = QLabel(
            "Keys stay in your system keychain, never in settings files.",
            objectName="settingsNote",
        )
        note.setWordWrap(True)
        bottom.addWidget(note, 1)
        done = _button("Done", self.accept, name="accentButton")
        bottom.addWidget(done)
        layout.addLayout(bottom)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()

    def test_ollama(self) -> None:
        """Check the Ollama server in the background and report what it has installed."""
        self._save_addresses()
        self._tests += 1
        _show(self.ollama_status, "Connecting…")
        provider = OllamaProvider(self.host.text().strip() or None, transport=self._transport)
        run_in_background(provider.list_models, partial(self._tested, self._tests))

    def done(self, result: int) -> None:
        self._save_addresses()
        super().done(result)

    def _tested(self, test: int, future: Future) -> None:
        if not shiboken6.isValid(self) or test != self._tests:
            return
        try:
            models = future.result()
        except AIError as exc:
            _show(self.ollama_status, str(exc), "error")
            return
        if not models:
            _show(
                self.ollama_status,
                "Connected, but no models are installed. Run: ollama pull llama3",
                "error",
            )
            return
        count = len(models)
        _show(self.ollama_status, f"Connected · {count} model{'s' * (count != 1)}", "ok")

    def _set_ask_before_upload(self, ask: bool) -> None:
        if ask:
            self._settings.remove(SKIP_UPLOAD_PROMPT_KEY)
        else:
            self._settings.setValue(SKIP_UPLOAD_PROMPT_KEY, True)

    def _save_addresses(self) -> None:
        for key, field in ((OLLAMA_HOST_KEY, self.host), (OPENAI_BASE_URL_KEY, self.base_url)):
            if value := field.text().strip():
                self._settings.setValue(key, value)
            else:
                self._settings.remove(key)

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        good, bad = ("#30d158", "#ff6961") if theme.dark else ("#248a3d", "#d70015")
        self.setStyleSheet(STYLE_SHEET.substitute(asdict(theme.colors), good=good, bad=bad))


class _KeyRow:
    """One cloud provider's API key: masked entry, Save, Remove and a status line."""

    def __init__(
        self,
        store: KeyStore,
        provider_id: str,
        make_provider: Callable[[str], ChatProvider],
    ) -> None:
        self._store = store
        self._provider_id = provider_id
        self._make_provider = make_provider
        self._checks = 0
        self.field = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.field.textChanged.connect(self._update)
        self.field.returnPressed.connect(self.save)
        self.save_button = _button("Save", self.save)
        self.remove_button = _button("Remove", self.remove)
        self.status = _status()
        self._stored = store.get(provider_id) is not None
        if not store.available():
            _show(self.status, "No system keychain is available, so keys can't be saved.", "error")
        else:
            _show(self.status, "Saved in the system keychain." if self._stored else "No key saved.")
        self._update()

    def place(self, grid: QGridLayout, row: int, keys_url: str) -> None:
        grid.addWidget(_field_label("API key"), row, 0)
        grid.addWidget(self.field, row, 1)
        grid.addWidget(self.save_button, row, 2)
        grid.addWidget(self.remove_button, row, 3)
        grid.addLayout(_footer(self.status, "Get a key", keys_url), row + 1, 0, 1, 4)

    def save(self) -> None:
        key = self.field.text().strip()
        if not key:
            return
        try:
            self._store.set(self._provider_id, key)
        except KeyStoreError as exc:
            _show(self.status, str(exc), "error")
            return
        self._stored = True
        self.field.clear()
        self._checks += 1
        _show(self.status, "Saved. Checking the key…")
        run_in_background(
            self._make_provider(key).list_models, partial(self._checked, self._checks)
        )
        self._update()

    def remove(self) -> None:
        try:
            self._store.delete(self._provider_id)
        except KeyStoreError as exc:
            _show(self.status, str(exc), "error")
            return
        self._stored = False
        self._checks += 1
        _show(self.status, "Key removed.")
        self._update()

    def _checked(self, check: int, future: Future) -> None:
        if not shiboken6.isValid(self.status) or check != self._checks:
            return
        try:
            future.result()
        except AIError as exc:
            _show(self.status, f"Saved, but the check failed: {exc}", "error")
        else:
            _show(self.status, "Saved. The key works.", "ok")

    def _update(self) -> None:
        self.field.setPlaceholderText(
            "Saved in the system keychain" if self._stored else "Paste your API key"
        )
        self.save_button.setEnabled(bool(self.field.text().strip()))
        self.remove_button.setEnabled(self._stored)


def _group(layout: QVBoxLayout, title: str, note: str) -> QGridLayout:
    """A heading and a rounded box whose grid starts with an explanatory note."""
    layout.addWidget(QLabel(title, objectName="settingsHeading"))
    box = QFrame(objectName="settingsGroup")
    grid = QGridLayout(box)
    grid.setContentsMargins(14, 12, 14, 10)
    grid.setHorizontalSpacing(8)
    grid.setVerticalSpacing(8)
    grid.setColumnStretch(1, 1)
    description = QLabel(note, objectName="settingsNote")
    description.setWordWrap(True)
    grid.addWidget(description, 0, 0, 1, 4)
    layout.addWidget(box)
    return grid


def _field_label(text: str) -> QLabel:
    """A field label as wide as the widest one, so fields line up across groups."""
    label = QLabel(text)
    metrics = label.fontMetrics()
    label.setMinimumWidth(max(metrics.horizontalAdvance(name) for name in FIELD_LABELS) + 6)
    return label


def _footer(status: QLabel, link_text: str, url: str) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addWidget(status, 1)
    link = _button(link_text, lambda: QDesktopServices.openUrl(QUrl(url)), name="linkButton")
    link.setToolTip(url)
    row.addWidget(link)
    return row


def _button(text: str, slot: Callable[[], object], *, name: str = "") -> QPushButton:
    button = QPushButton(text, objectName=name)
    button.setAutoDefault(False)  # Enter in a text field must not press a button
    button.clicked.connect(lambda _checked=False: slot())
    return button


def _status(text: str = "") -> QLabel:
    label = QLabel(text, objectName="settingsStatus")
    label.setWordWrap(True)
    return label


def _show(label: QLabel, text: str, state: str = "") -> None:
    label.setText(text)
    label.setProperty("state", state)
    label.style().unpolish(label)
    label.style().polish(label)


def _text_setting(settings: QSettings, key: str) -> str:
    value = settings.value(key, "")
    return value.strip() if isinstance(value, str) else ""
