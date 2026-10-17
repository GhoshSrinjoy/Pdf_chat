"""The AI settings dialog: sign in with ChatGPT or GitHub (for Copilot's Claude, GPT and other
models), add API keys, connect a local Ollama server."""

import contextlib
import importlib
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict
from functools import partial
from string import Template

import httpx
import shiboken6
from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFontDatabase, QGuiApplication, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat import APP_NAME
from pdfchat.core.addons import AddonError, InstallCancelled, Progress, size_text
from pdfchat.core.ai import AIError
from pdfchat.core.ai.auth import USAGE_URL, ChatGPTAuth, SignIn, SignInCancelled
from pdfchat.core.ai.copilot import APPLICATIONS_URL as GITHUB_APPS_URL
from pdfchat.core.ai.copilot import AUTO as COPILOT_AUTO
from pdfchat.core.ai.copilot import USAGE_URL as COPILOT_USAGE_URL
from pdfchat.core.ai.copilot import (
    CopilotAuth,
    CopilotProvider,
    CopilotRuntime,
    DeviceCode,
    GitHubAccount,
)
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

log = logging.getLogger(__name__)

OLLAMA_HOST_KEY = "ai/ollamaHost"
OPENAI_BASE_URL_KEY = "ai/openaiBaseUrl"
SKIP_UPLOAD_PROMPT_KEY = "ai/skipUploadPrompt"
"""True once the reader chose not to be asked before text goes to a cloud model."""
ANTHROPIC_KEYS_URL = "https://platform.claude.com/settings/keys"
OPENAI_KEYS_URL = "https://platform.openai.com/api-keys"
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download"
FIELD_LABELS = ("Server", "API key", "Base URL")
ANTHROPIC_KEY = re.compile(r"sk-ant-api\d\d-[A-Za-z0-9_-]{20,}")
"""What an Anthropic API key looks like, to offer one found on the clipboard."""
CLAUDE_SIGN_IN_TOKEN = re.compile(r"sk-ant-o[ar]t\d\d-")
"""Claude.ai sign-in tokens, which Anthropic doesn't let apps like this one use."""
OPENAI_KEY = re.compile(r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}")
NOT_OPENAI_KEYS = ("sk-ant-", "sk-admin-")
"""Keys shaped like OpenAI's that can't answer chats: Anthropic's, and admin keys."""
MAX_KEY_LENGTH = 400
NO_KEY = "No key saved. Copy one from your account page and come back to add it in one click."

STYLE_SHEET = Template("""
QLabel#settingsHeading { color: $text; font-weight: 600; padding: 10px 2px 2px 2px; }
QFrame#settingsGroup { background: $surface; border: 1px solid $separator; border-radius: 10px; }
QLabel#settingsNote, QLabel#settingsStatus { color: $secondary; }
QLabel#settingsStatus[state="ok"] { color: $good; }
QLabel#settingsStatus[state="error"] { color: $bad; }
QPushButton#linkButton { background: transparent; border: none; color: $accent; padding: 2px 0px; }
QPushButton#linkButton:hover { text-decoration: underline; }
QPushButton:disabled { color: $secondary; }
QPushButton#chatgptButton, QPushButton#githubButton {
    background: $brand; color: $brand_text; border: none; border-radius: 8px;
    padding: 7px 16px; font-weight: 600;
}
QPushButton#chatgptButton:hover, QPushButton#githubButton:hover { background: $brand_hover; }
QPushButton#chatgptButton:disabled, QPushButton#githubButton:disabled {
    background: $pressed; color: $secondary;
}
QLabel#deviceCode {
    color: $text; background: $segment_track; border-radius: 8px; padding: 6px 14px;
    font-size: 17pt; font-weight: 600;
}
QProgressBar { background: $segment_track; border: none; border-radius: 2px; max-height: 4px; }
QProgressBar::chunk { background: $accent; border-radius: 2px; }
QPushButton#copiedKeyButton {
    background: $accent; color: $accent_text; border: none; border-radius: 7px;
    padding: 6px 14px; font-weight: 600;
}
QPushButton#copiedKeyButton:hover { background: $accent_hover; }
QToolButton#disclosure {
    background: transparent; border: none; color: $accent; padding: 2px 0px;
}
QScrollArea#aiSettingsScroll, QWidget#aiSettingsContent { background: transparent; border: none; }
""")
SCREEN_MARGIN = 80
"""Room the dialog leaves above and below itself when it grows to show every setting."""


PROVIDER_SOURCES = (
    ("pdfchat.core.ai.llama", "local_providers"),
    ("pdfchat.core.ai.copilot", "copilot_providers"),
)
"""Optional modules adding chat providers: each function takes the key store and returns a
list of providers (empty when its add-on isn't installed or the user isn't signed in)."""


def configured_providers(store: KeyStore) -> list[ChatProvider]:
    """:func:`available_providers` with the Ollama host and OpenAI base URL from settings, then
    the providers of optional modules (the built-in local model, GitHub Copilot)."""
    settings = open_settings()
    providers = available_providers(
        store,
        ollama_host=_text_setting(settings, OLLAMA_HOST_KEY) or None,
        openai_base_url=_text_setting(settings, OPENAI_BASE_URL_KEY) or None,
    )
    for module_name, function in PROVIDER_SOURCES:
        try:
            source = getattr(importlib.import_module(module_name), function)
        except (ImportError, AttributeError):
            continue  # not part of this build
        try:
            providers.extend(source(store))
        except Exception:  # a broken extra must not hide the other providers
            log.exception("Chat providers from %s failed to load", module_name)
    return providers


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


class _CopilotRelay(QObject):
    """Brings news of a GitHub Copilot sign-in from its worker thread to the GUI thread; each
    signal carries the sign-in's cancel event first, which identifies it."""

    progress = Signal(object, object)
    """Installing the runtime: a :class:`~pdfchat.core.addons.Progress`."""
    code = Signal(object, object)
    """The :class:`~pdfchat.core.ai.copilot.DeviceCode` to show."""


class AISettingsDialog(QDialog):
    """Set up chat models: Sign in with ChatGPT or GitHub (Copilot), API keys for Claude and
    OpenAI, and Ollama."""

    def __init__(
        self,
        store: KeyStore,
        parent: QWidget | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        chatgpt: ChatGPTAuth | None = None,
        copilot: CopilotAuth | None = None,
        copilot_runtime: CopilotRuntime | None = None,
        opener: Callable[[str], bool] | None = None,
        clipboard: Callable[[], str] | None = None,
    ) -> None:
        """``transport`` stands in for the network, ``chatgpt`` for this computer's ChatGPT
        sign-in and ``copilot`` and ``copilot_runtime`` for its GitHub sign-in and Copilot
        runtime; ``opener`` shows sign-in pages instead of the system browser and
        ``clipboard`` returns the clipboard's text. They are for tests."""
        super().__init__(parent, objectName="aiSettings")
        self.setWindowTitle("AI Settings")
        self.setMinimumWidth(540)
        self._settings = open_settings()
        self._transport = transport
        self._chatgpt = chatgpt if chatgpt is not None else ChatGPTAuth(store, transport=transport)
        self._copilot = copilot if copilot is not None else CopilotAuth(store, transport=transport)
        self._copilot_runtime = copilot_runtime or CopilotRuntime()
        self._opener = opener
        self._clipboard = clipboard or _clipboard_text
        self._sign_in: SignIn | None = None
        self._copilot_job: threading.Event | None = None
        """Set to cancel the GitHub sign-in (and runtime download) under way, if any."""
        self._copilot_code: DeviceCode | None = None
        self._copilot_installing = False
        self._copilot_checks = 0
        self._tests = 0
        self._fitted = False

        content = QWidget(objectName="aiSettingsContent")
        groups = QVBoxLayout(content)
        groups.setContentsMargins(0, 0, 0, 0)
        groups.setSpacing(4)
        self._build_chatgpt(groups, store)
        self._build_copilot(groups)
        self._build_claude(groups, store)
        self._build_local(groups)
        self._build_ollama(groups)
        self.ask_before_upload = QCheckBox("Ask before sending a document to a cloud model")
        self.ask_before_upload.setChecked(
            not self._settings.value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)
        )
        self.ask_before_upload.toggled.connect(self._set_ask_before_upload)
        grid = _group(groups, "Privacy", "Local models never send anything off this computer.")
        grid.addWidget(self.ask_before_upload, 1, 0, 1, 4)
        groups.addStretch(1)
        # On small screens the settings scroll, while Done stays in reach.
        self._scroll = QScrollArea(objectName="aiSettingsScroll", widgetResizable=True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(content)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 12, 22, 18)
        layout.setSpacing(0)
        layout.addWidget(self._scroll, 1)
        layout.addSpacing(14)
        bottom = QHBoxLayout()
        note = QLabel(
            "Keys and sign-ins are protected by your system keychain, never kept in settings.",
            objectName="settingsNote",
        )
        note.setWordWrap(True)
        bottom.addWidget(note, 1)
        done = _button("Done", self.accept, name="accentButton")
        bottom.addWidget(done)
        layout.addLayout(bottom)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._update_chatgpt()
        self._update_copilot()

    def _build_chatgpt(self, layout: QVBoxLayout, store: KeyStore) -> None:
        """Sign in with ChatGPT, with an OpenAI API key and server tucked away below it."""
        grid = _group(
            layout,
            "ChatGPT",
            "Use your ChatGPT Plus or Pro plan, with no API key. "
            "The text you ask about is sent to OpenAI.",
        )
        self.chatgpt_status = _status()
        self.chatgpt_button = _button(
            "Continue with ChatGPT", self.start_chatgpt_sign_in, name="chatgptButton"
        )
        self.chatgpt_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chatgpt_cancel = _button("Cancel", self.cancel_chatgpt_sign_in)
        self.chatgpt_sign_out = _button("Sign Out", self.sign_out_of_chatgpt)
        row = QHBoxLayout()
        row.addWidget(self.chatgpt_status, 1)
        for button in (self.chatgpt_cancel, self.chatgpt_sign_out, self.chatgpt_button):
            row.addWidget(button)
        grid.addLayout(row, 1, 0, 1, 4)
        self.chatgpt_switch = _button(
            "Use a different account",
            partial(self.start_chatgpt_sign_in, new_account=True),
            name="linkButton",
        )
        self.chatgpt_usage = _button("Manage usage", partial(_open, USAGE_URL), name="linkButton")
        self.chatgpt_usage.setToolTip(USAGE_URL)
        self._chatgpt_links = _strip(None, self.chatgpt_switch, self.chatgpt_usage)
        grid.addWidget(self._chatgpt_links, 2, 0, 1, 4)

        self.api_key_toggle = QToolButton(
            text="Use an API key instead", objectName="disclosure", checkable=True
        )
        self.api_key_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.api_key_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.api_key_toggle.toggled.connect(self._show_api_key_area)
        grid.addWidget(self.api_key_toggle, 3, 0, 1, 4)

        self.base_url = QLineEdit(
            _text_setting(self._settings, OPENAI_BASE_URL_KEY), placeholderText=OPENAI_URL
        )
        self.base_url.editingFinished.connect(self._save_addresses)
        self.base_url.setToolTip("Change this to use another OpenAI-compatible server")
        self.openai_key = _KeyRow(
            store,
            OpenAIProvider.id,
            lambda key: OpenAIProvider(
                key, self.base_url.text().strip() or OPENAI_URL, transport=self._transport
            ),
        )
        self.api_key_area = QWidget()
        area = QGridLayout(self.api_key_area)
        area.setContentsMargins(0, 0, 0, 0)
        area.setHorizontalSpacing(8)
        area.setVerticalSpacing(8)
        area.setColumnStretch(1, 1)
        note = QLabel(
            "For OpenAI API accounts and servers that work like OpenAI's. The text you ask "
            "about is sent to OpenAI, or to the server set below.",
            objectName="settingsNote",
        )
        note.setWordWrap(True)
        area.addWidget(note, 0, 0, 1, 4)
        row = self.openai_key.place(area, 1, OPENAI_KEYS_URL)
        area.addWidget(_field_label("Base URL"), row, 0)
        area.addWidget(self.base_url, row, 1, 1, 3)
        grid.addWidget(self.api_key_area, 4, 0, 1, 4)
        expanded = self.openai_key.stored or bool(self.base_url.text().strip())
        self.api_key_toggle.setChecked(expanded)
        self._show_api_key_area(expanded)

    def _build_copilot(self, layout: QVBoxLayout) -> None:
        """Sign in with GitHub to use the Claude, GPT and other models of a Copilot plan."""
        grid = _group(
            layout,
            "GitHub Copilot — Claude, GPT and more",
            "GitHub Copilot plans include Claude, GPT and other models, so you can use Claude "
            "without an API key. Copilot Free picks the model for each answer; paid plans let "
            "you choose. The text you ask about is sent to GitHub.",
        )
        self._copilot_box = grid.parentWidget()
        self.copilot_status = _status()
        self.copilot_button = _button(
            "Sign in with GitHub", self.start_copilot_sign_in, name="githubButton"
        )
        self.copilot_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copilot_cancel = _button("Cancel", self.cancel_copilot_sign_in)
        self.copilot_sign_out = _button("Sign Out", self.sign_out_of_copilot)
        row = QHBoxLayout()
        row.addWidget(self.copilot_status, 1)
        for button in (self.copilot_cancel, self.copilot_sign_out, self.copilot_button):
            row.addWidget(button)
        grid.addLayout(row, 1, 0, 1, 4)

        self.copilot_progress = QProgressBar(textVisible=False)
        self.copilot_progress.setRange(0, 1000)
        self.copilot_progress_detail = QLabel(objectName="settingsNote")
        self.copilot_progress_detail.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._copilot_progress_row = QWidget()
        column = QVBoxLayout(self._copilot_progress_row)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        column.addWidget(self.copilot_progress)
        column.addWidget(self.copilot_progress_detail)
        grid.addWidget(self._copilot_progress_row, 2, 0, 1, 4)

        self.copilot_code = QLabel(objectName="deviceCode")
        self.copilot_code.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.copilot_code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copilot_copy = _button("Copy Code", self.copy_copilot_code)
        self.copilot_open = _button("Open GitHub", self.open_copilot_page, name="linkButton")
        self._copilot_code_row = _strip(
            QLabel("Enter this code on GitHub:"),
            self.copilot_code,
            self.copilot_copy,
            self.copilot_open,
            None,
        )
        grid.addWidget(self._copilot_code_row, 3, 0, 1, 4)

        self.copilot_usage = _button(
            "Manage usage", partial(_open, COPILOT_USAGE_URL), name="linkButton"
        )
        self.copilot_usage.setToolTip(COPILOT_USAGE_URL)
        self.copilot_reinstall = _button(
            "Reinstall runtime", self.reinstall_copilot_runtime, name="linkButton"
        )
        self.copilot_reinstall.setToolTip("Download the GitHub Copilot runtime again")
        self.copilot_access = _button(
            "Review access on GitHub", partial(_open, GITHUB_APPS_URL), name="linkButton"
        )
        self.copilot_access.setToolTip(GITHUB_APPS_URL)
        self._copilot_links = _strip(
            None, self.copilot_access, self.copilot_reinstall, self.copilot_usage
        )
        grid.addWidget(self._copilot_links, 4, 0, 1, 4)
        self.copilot_access.hide()  # offered once signed out

    def _build_claude(self, layout: QVBoxLayout, store: KeyStore) -> None:
        self.anthropic_key = _KeyRow(
            store,
            AnthropicProvider.id,
            lambda key: AnthropicProvider(key, transport=self._transport),
            check=_claude_key_problem,
        )
        grid = _group(
            layout,
            "Claude by Anthropic",
            "Anthropic requires an API key for apps like this one, so a Claude.ai sign-in "
            "can't be used here. The text you ask about is sent to Anthropic.",
        )
        self.claude_via_copilot = _button(
            "Prefer signing in? Use Claude through GitHub Copilot",
            self.show_copilot,
            name="linkButton",
        )
        self.claude_via_copilot.setCursor(Qt.CursorShape.PointingHandCursor)
        grid.addWidget(_strip(self.claude_via_copilot, None), 1, 0, 1, 4)
        self.anthropic_key.place(grid, 2, ANTHROPIC_KEYS_URL)

    def _build_local(self, layout: QVBoxLayout) -> None:
        self.local_status = _status()
        self.local_button = _button("Download a Local Model…", self.show_local_models)
        grid = _group(
            layout,
            "Built-in local model",
            "Runs on this computer, on your graphics card when it can. Nothing leaves it and "
            "there is nothing to sign in to.",
        )
        row = QHBoxLayout()
        row.addWidget(self.local_status, 1)
        row.addWidget(self.local_button)
        grid.addLayout(row, 1, 0, 1, 4)
        self._update_local()

    def show_local_models(self) -> None:
        """The Add-ons dialog, opened at the local AI model."""
        from pdfchat.ui.addons import AddonsDialog

        dialog = AddonsDialog(self, focus="local-ai")
        dialog.exec()
        dialog.deleteLater()
        self._update_local()

    def _update_local(self) -> None:
        try:
            from pdfchat.core import addons
            from pdfchat.core.ai import llama

            ready = addons.manifest(llama.ADDON) is not None
            models = llama.installed_models() if ready else []
        except Exception:  # an unreadable add-on folder just reads as not installed
            log.warning("Couldn't read the local model add-on", exc_info=True)
            models = []
        if models:
            names = ", ".join(model.title for model in models)
            self.local_status.setText(f"Installed: {names}.")
            self.local_button.setText("Manage Local Models…")
        else:
            self.local_status.setText("Download a model once (1.3 to 14 GB) and chat offline.")
            self.local_button.setText("Download a Local Model…")

    def _build_ollama(self, layout: QVBoxLayout) -> None:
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

    # ChatGPT

    def start_chatgpt_sign_in(self, *, new_account: bool = False) -> None:
        """Open the ChatGPT sign-in page in the browser and wait for it in the background.

        ``new_account`` registers with another ChatGPT account instead of the one used before.
        """
        if self._sign_in is not None:
            return
        account = self._chatgpt.account()
        sign_in = self._chatgpt.sign_in(
            new_account=new_account,
            consent=account is not None and not account.plan_enabled,
            opener=self._opener,
        )
        self._sign_in = sign_in
        self._update_chatgpt()
        run_in_background(sign_in.run, partial(self._signed_in, sign_in))

    def cancel_chatgpt_sign_in(self) -> None:
        """Stop waiting for the browser."""
        if self._sign_in is None:
            return
        self._sign_in.cancel()
        self._sign_in = None
        self._update_chatgpt("Signing in was cancelled.")

    def sign_out_of_chatgpt(self) -> None:
        """Forget the ChatGPT sign-in and end its session at OpenAI, in the background."""
        self.chatgpt_sign_out.setEnabled(False)
        _show(self.chatgpt_status, "Signing out…")
        run_in_background(self._chatgpt.sign_out, self._signed_out)

    def _signed_in(self, sign_in: SignIn, future: Future) -> None:
        if not shiboken6.isValid(self) or sign_in is not self._sign_in:
            return  # cancelled, or the dialog is gone
        self._sign_in = None
        try:
            future.result()
        except SignInCancelled:
            self._update_chatgpt("Signing in was cancelled.")
        except AIError as exc:
            self._update_chatgpt(str(exc), "error")
        except Exception as exc:
            log.error("Signing in with ChatGPT failed", exc_info=exc)
            self._update_chatgpt(f"Signing in failed: {exc}", "error")
        else:
            self._update_chatgpt()
            self.raise_()  # back in front of the browser
            self.activateWindow()

    def _signed_out(self, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        self.chatgpt_sign_out.setEnabled(True)
        try:
            revoked = future.result()
        except Exception as exc:
            log.error("Signing out of ChatGPT failed", exc_info=exc)
            self._update_chatgpt(f"Couldn't sign out: {exc}", "error")
            return
        if revoked:
            self._update_chatgpt("Signed out.")
        else:
            self._update_chatgpt(
                "Signed out on this computer, but OpenAI couldn't be reached to end the "
                f"session. You can disconnect {APP_NAME} in ChatGPT's settings.",
                "error",
            )

    def _update_chatgpt(self, message: str | None = None, state: str = "") -> None:
        """Show the sign-in as it stands: signed out, waiting for the browser, or signed in."""
        waiting = self._sign_in is not None
        account = None if waiting else self._chatgpt.account()
        usable = account is not None and account.plan_enabled
        keepable = self._chatgpt.available()
        switch = not waiting and account is None and self._chatgpt.has_registration()
        self.chatgpt_button.setVisible(not waiting and not usable)
        self.chatgpt_button.setEnabled(keepable)
        self.chatgpt_cancel.setVisible(waiting)
        self.chatgpt_sign_out.setVisible(account is not None)
        self.chatgpt_switch.setVisible(switch and keepable)
        self.chatgpt_usage.setVisible(usable)
        self._chatgpt_links.setVisible(usable or (switch and keepable))
        if message is None:
            if waiting:
                message = "Finish signing in in your browser…"
            elif usable:
                message = f"Signed in as {account.label}. Chats with ChatGPT use your plan."
                state = "ok"
            elif account is not None:
                message = (
                    f"Signed in as {account.label}, but {APP_NAME} isn't allowed to use your "
                    "plan yet. Continue with ChatGPT to allow it, or use an API key."
                )
                state = "error"
            elif not keepable:
                message = (
                    f"No system keychain is available, so {APP_NAME} can't keep you signed in."
                )
                state = "error"
            else:
                message = "Not signed in."
        _show(self.chatgpt_status, message, state)

    # GitHub Copilot

    def start_copilot_sign_in(self) -> None:
        """Download the Copilot runtime if it's missing, then sign in with GitHub: the dialog
        shows a code and the browser opens GitHub's page for entering it. Both run in the
        background; :meth:`cancel_copilot_sign_in` stops them."""
        if self._copilot_job is not None:
            return
        if self._copilot.account() is None and not (
            self._copilot.configured() and self._copilot.available()
        ):
            self._update_copilot()  # says why signing in can't work, before any download
            return
        cancel = threading.Event()
        relay = _CopilotRelay(self)
        relay.progress.connect(self._copilot_progress_made)
        relay.code.connect(self._copilot_code_arrived)
        auth, runtime, opener = self._copilot, self._copilot_runtime, self._opener
        installing = not runtime.installed()

        def run() -> GitHubAccount | None:
            if installing:
                runtime.install(progress=partial(_relay, relay.progress, cancel), cancel=cancel)
            if (account := auth.account()) is not None:
                return account
            on_code = partial(_relay, relay.code, cancel)
            return auth.sign_in(on_code=on_code, opener=opener, cancel=cancel).run()

        self._copilot_job, self._copilot_code = cancel, None
        self._copilot_installing = installing
        if installing:
            self._copilot_progress_shown(Progress("Preparing to download GitHub Copilot…", None))
            self._update_copilot()
        else:
            self._update_copilot("Asking GitHub for a sign-in code…")
        run_in_background(run, partial(self._copilot_signed_in, cancel, relay))

    def cancel_copilot_sign_in(self) -> None:
        """Stop the GitHub sign-in or runtime download under way."""
        if self._copilot_job is None:
            return
        self._copilot_job.set()
        self._copilot_job = None
        self._copilot_installing = False
        self._update_copilot("Signing in was cancelled.")

    def sign_out_of_copilot(self) -> None:
        """Forget the GitHub sign-in on this computer."""
        try:
            self._copilot.sign_out()
        except Exception as exc:
            log.error("Signing out of GitHub failed", exc_info=exc)
            self._update_copilot(f"Couldn't sign out: {exc}", "error")
            return
        self._update_copilot(
            f"Signed out. To remove {APP_NAME}'s access to your GitHub account completely, "
            "review it on GitHub."
        )
        self.copilot_access.show()
        self._copilot_links.show()

    def reinstall_copilot_runtime(self) -> None:
        """Download the Copilot runtime again, e.g. when it stopped working."""
        if self._copilot_job is not None:
            return
        try:
            self._copilot_runtime.remove()
        except AddonError as exc:
            self._update_copilot(str(exc), "error")
            return
        self.start_copilot_sign_in()

    def copy_copilot_code(self) -> None:
        """Put the sign-in code on the clipboard, for pasting on GitHub's page."""
        if self._copilot_code is not None:
            _set_clipboard_text(self._copilot_code.user_code)
            self.copilot_copy.setText("Copied")

    def open_copilot_page(self) -> None:
        """Open GitHub's page for entering the code, e.g. after the browser was closed."""
        if self._copilot_code is None:
            return
        url = self._copilot_code.verification_uri
        if self._opener is not None:
            self._opener(url)
        else:
            _open(url)

    def show_copilot(self) -> None:
        """Bring the GitHub Copilot settings into view (from the Claude settings)."""
        self._scroll.ensureWidgetVisible(self._copilot_box, 0, 60)
        for button in (self.copilot_button, self.copilot_cancel, self.copilot_sign_out):
            if button.isVisibleTo(self) and button.isEnabled():
                button.setFocus(Qt.FocusReason.OtherFocusReason)
                break

    def _copilot_progress_made(self, job: threading.Event, progress: Progress) -> None:
        if job is self._copilot_job:
            self._copilot_progress_shown(progress)

    def _copilot_progress_shown(self, progress: Progress) -> None:
        if progress.fraction is None:
            self.copilot_progress.setRange(0, 0)  # busy, length unknown
        else:
            self.copilot_progress.setRange(0, 1000)
            self.copilot_progress.setValue(round(progress.fraction * 1000))
        self.copilot_progress_detail.setText(progress.detail)
        _show(self.copilot_status, progress.message)

    def _copilot_code_arrived(self, job: threading.Event, code: DeviceCode) -> None:
        if job is not self._copilot_job:
            return
        self._copilot_code, self._copilot_installing = code, False
        self.copilot_code.setText(code.user_code)
        self.copilot_copy.setText("Copy Code")
        self.copilot_open.setToolTip(code.verification_uri)
        self._update_copilot(
            "Your browser opens GitHub: enter the code there and approve "
            f"{APP_NAME}, then come back. Waiting for GitHub…"
        )

    def _copilot_signed_in(self, job: threading.Event, relay: QObject, future: Future) -> None:
        if not shiboken6.isValid(self):
            return
        relay.deleteLater()
        if job is not self._copilot_job:
            return  # cancelled
        self._copilot_job, self._copilot_code = None, None
        self._copilot_installing = False
        try:
            account = future.result()
        except (SignInCancelled, InstallCancelled):
            self._update_copilot("Signing in was cancelled.")
        except (AIError, AddonError) as exc:
            self._update_copilot(str(exc), "error")
        except Exception as exc:
            log.error("Signing in with GitHub failed", exc_info=exc)
            self._update_copilot(f"Signing in failed: {exc}", "error")
        else:
            self._update_copilot()
            self.raise_()  # back in front of the browser
            self.activateWindow()
            if account is not None:
                self._check_copilot(account)

    def _check_copilot(self, account: GitHubAccount) -> None:
        """Ask Copilot for the account's models, to say whether its plan works here."""
        self._copilot_checks += 1
        _show(self.copilot_status, f"Signed in as {account.label}. Checking your Copilot plan…")
        provider = CopilotProvider(self._copilot, self._copilot_runtime)
        run_in_background(
            provider.list_models,
            partial(self._copilot_checked, self._copilot_checks, account, provider),
        )

    def _copilot_checked(
        self, check: int, account: GitHubAccount, provider: CopilotProvider, future: Future
    ) -> None:
        if not shiboken6.isValid(self) or check != self._copilot_checks:
            return
        if self._copilot_job is not None or self._copilot.account() is None:
            return  # signed out or busy again meanwhile
        try:
            models = future.result()
        except AIError as exc:
            _show(self.copilot_status, f"Signed in as {account.label}, but {exc}", "error")
            return
        signed_in = f"Signed in as {account.label}."
        if models == [COPILOT_AUTO]:
            text = f"{signed_in} Copilot picks the model for each answer on your plan."
        else:
            count = len(models)
            text = f"{signed_in} {count} model{'s' * (count != 1)} ready"
            if claude := [model for model in models if model.startswith("claude")]:
                best = provider.default_model
                text += f", including {provider.label(best if best in claude else claude[0])}"
            text += "."
        _show(self.copilot_status, text, "ok")

    def _update_copilot(self, message: str | None = None, state: str = "") -> None:
        """Show the GitHub sign-in as it stands: signed out, busy, or signed in."""
        busy = self._copilot_job is not None
        account = None if busy else self._copilot.account()
        installed = self._copilot_runtime.installed()
        configured = self._copilot.configured()
        keepable = self._copilot.available()
        needs_runtime = account is not None and not installed
        self.copilot_button.setText(
            "Download Copilot Runtime" if needs_runtime else "Sign in with GitHub"
        )
        self.copilot_button.setVisible(not busy and (account is None or not installed))
        self.copilot_button.setEnabled(keepable and (configured or account is not None))
        self.copilot_cancel.setVisible(busy)
        self.copilot_sign_out.setVisible(account is not None)
        self._copilot_progress_row.setVisible(busy and self._copilot_installing)
        self._copilot_code_row.setVisible(busy and self._copilot_code is not None)
        self.copilot_usage.setVisible(account is not None and installed)
        self.copilot_reinstall.setVisible(account is not None and installed)
        if busy or account is not None:
            self.copilot_access.hide()
        self._copilot_links.setVisible(
            any(
                link.isVisibleTo(self._copilot_links)
                for link in (self.copilot_usage, self.copilot_reinstall, self.copilot_access)
            )
        )
        if message is None and not busy:
            download = size_text(self._copilot_runtime.download_mb())
            if account is not None and installed:
                message = f"Signed in as {account.label}. Chats can use your GitHub Copilot plan."
                state = "ok"
            elif account is not None:
                message = (
                    f"Signed in as {account.label}. The GitHub Copilot runtime needs to be "
                    f"downloaded ({download})."
                )
            elif not configured:
                message = (
                    f"GitHub sign-in isn't set up in this copy of {APP_NAME} yet, so GitHub "
                    "Copilot can't be used here."
                )
            elif not keepable:
                message = (
                    f"No system keychain is available, so {APP_NAME} can't keep you signed in."
                )
                state = "error"
            elif installed:
                message = "Not signed in."
            else:
                message = (
                    "Not signed in. Signing in first downloads the GitHub Copilot runtime "
                    f"({download})."
                )
        if message is not None:
            _show(self.copilot_status, message, state)
        if self._fitted:
            self._fit_height()

    def _show_api_key_area(self, shown: bool) -> None:
        self.api_key_area.setVisible(shown)
        arrow = Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow
        self.api_key_toggle.setArrowType(arrow)
        if self._fitted:
            self._fit_height()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._fitted:
            self._fitted = True
            self._fit_height()

    def _fit_height(self) -> None:
        """Be tall enough to show every setting without scrolling, as far as the screen allows.

        Wrapped text needs more height than a dialog's minimum size accounts for, so this
        asks the settings how tall they are at the current width.
        """
        self.layout().activate()
        content = self._scroll.widget()
        width = self._scroll.viewport().width()
        needed = content.heightForWidth(width)
        if needed < 0:
            needed = content.sizeHint().height()
        chrome = self.height() - self._scroll.viewport().height()
        screen = self.screen().availableGeometry().height() - SCREEN_MARGIN
        self.resize(self.width(), max(min(needed + chrome, screen), self.minimumHeight()))

    # API keys on the clipboard

    def check_clipboard(self) -> None:
        """Offer an API key found on the clipboard, e.g. one just copied from a website."""
        text = self._clipboard().strip()
        if len(text) > MAX_KEY_LENGTH or any(character.isspace() for character in text):
            text = ""
        claude = text if ANTHROPIC_KEY.fullmatch(text) else ""
        openai = ""
        if not claude and not text.startswith(NOT_OPENAI_KEYS) and OPENAI_KEY.fullmatch(text):
            openai = text
        self.anthropic_key.offer(claude)
        self.openai_key.offer(openai)
        if self.openai_key.offered and not self.api_key_toggle.isChecked():
            self.api_key_toggle.setChecked(True)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.WindowActivate:  # back from the browser, maybe with a key
            self.check_clipboard()
        return super().event(event)

    # Ollama and the rest

    def test_ollama(self) -> None:
        """Check the Ollama server in the background and report what it has installed."""
        self._save_addresses()
        self._tests += 1
        _show(self.ollama_status, "Connecting…")
        provider = OllamaProvider(self.host.text().strip() or None, transport=self._transport)
        run_in_background(provider.list_models, partial(self._tested, self._tests))

    def done(self, result: int) -> None:
        if self._sign_in is not None:
            self._sign_in.cancel()
            self._sign_in = None
        if self._copilot_job is not None:
            self._copilot_job.set()
            self._copilot_job = None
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
        # ChatGPT's sign-in button comes in black or white only.
        brand = (
            ("#ffffff", "#0d0d0d", "#e3e3e3") if theme.dark else ("#0d0d0d", "#ffffff", "#333333")
        )
        self.setStyleSheet(
            STYLE_SHEET.substitute(
                asdict(theme.colors),
                good=good,
                bad=bad,
                brand=brand[0],
                brand_text=brand[1],
                brand_hover=brand[2],
            )
        )


class _KeyRow:
    """One cloud provider's API key: masked entry, Save, Remove and a status line, plus a
    one-click way to add a key the user just copied."""

    def __init__(
        self,
        store: KeyStore,
        provider_id: str,
        make_provider: Callable[[str], ChatProvider],
        *,
        check: Callable[[str], str | None] | None = None,
    ) -> None:
        """``check`` returns why a key can't be used, or ``None`` when it may be saved."""
        self._store = store
        self._provider_id = provider_id
        self._make_provider = make_provider
        self._check = check
        self._checks = 0
        self._offered = ""
        self.field = QLineEdit(echoMode=QLineEdit.EchoMode.Password)
        self.field.textChanged.connect(self._update)
        self.field.returnPressed.connect(self.save)
        self.save_button = _button("Save", self.save)
        self.remove_button = _button("Remove", self.remove)
        self.copied_button = _button(
            "Use the Key You Copied", self.use_copied, name="copiedKeyButton"
        )
        self.copied_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copied_note = QLabel(objectName="settingsNote")
        self._copied = _strip(self.copied_button, self.copied_note, None)
        self._copied.hide()
        self.status = _status()
        self.stored = store.get(provider_id) is not None
        self._keychain = store.available()
        if not self._keychain:
            _show(self.status, "No system keychain is available, so keys can't be saved.", "error")
        else:
            _show(self.status, "Saved in the system keychain." if self.stored else NO_KEY)
        self._update()

    @property
    def offered(self) -> str:
        """The copied key on offer, if any."""
        return self._offered

    def place(self, grid: QGridLayout, row: int, keys_url: str) -> int:
        """Lay the row out in ``grid`` from ``row`` on; returns the next free row."""
        grid.addWidget(_field_label("API key"), row, 0)
        grid.addWidget(self.field, row, 1)
        grid.addWidget(self.save_button, row, 2)
        grid.addWidget(self.remove_button, row, 3)
        grid.addWidget(self._copied, row + 1, 1, 1, 3)
        grid.addLayout(_footer(self.status, "Get a key", keys_url), row + 2, 0, 1, 4)
        return row + 3

    def offer(self, key: str) -> None:
        """Offer to save ``key``, which the user copied, unless it's empty or saved already."""
        if key and (not self._keychain or key == self._store.get(self._provider_id)):
            key = ""
        self._offered = key
        self.copied_note.setText(f"Copied key ending in {key[-4:]}" if key else "")
        self._copied.setVisible(bool(key))

    def use_copied(self) -> None:
        """Save and check the copied key on offer."""
        key = self._offered
        self.offer("")
        if key:
            self.field.setText(key)
            self.save()

    def save(self) -> None:
        key = self.field.text().strip()
        if not key:
            return
        if self._check is not None and (problem := self._check(key)):
            self.field.clear()
            _show(self.status, problem, "error")
            return
        try:
            self._store.set(self._provider_id, key)
        except KeyStoreError as exc:
            _show(self.status, str(exc), "error")
            return
        self.stored = True
        self.field.clear()
        if key == self._offered:
            self.offer("")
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
        self.stored = False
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
            "Saved in the system keychain" if self.stored else "Paste your API key"
        )
        self.save_button.setEnabled(bool(self.field.text().strip()))
        self.remove_button.setEnabled(self.stored)


def _claude_key_problem(key: str) -> str | None:
    if CLAUDE_SIGN_IN_TOKEN.match(key):
        return (
            "That's a Claude.ai sign-in token, not an API key. Anthropic doesn't allow apps "
            "like this one to use Claude.ai sign-ins, so get an API key instead."
        )
    return None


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


def _strip(*items: QWidget | None) -> QWidget:
    """A row of widgets with no margins; ``None`` stands for stretchy space."""
    strip = QWidget()
    row = QHBoxLayout(strip)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(12)
    for item in items:
        if item is None:
            row.addStretch(1)
        else:
            row.addWidget(item)
    return strip


def _field_label(text: str) -> QLabel:
    """A field label as wide as the widest one, so fields line up across groups."""
    label = QLabel(text)
    metrics = label.fontMetrics()
    label.setMinimumWidth(max(metrics.horizontalAdvance(name) for name in FIELD_LABELS) + 6)
    return label


def _footer(status: QLabel, link_text: str, url: str) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addWidget(status, 1)
    link = _button(link_text, partial(_open, url), name="linkButton")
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


def _open(url: str) -> None:
    QDesktopServices.openUrl(QUrl(url))


def _clipboard_text() -> str:
    clipboard = QGuiApplication.clipboard()
    return clipboard.text() if clipboard is not None else ""


def _set_clipboard_text(text: str) -> None:
    clipboard = QGuiApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(text)


def _relay(signal: Signal, job: threading.Event, value: object) -> None:
    """Emit ``signal`` from a worker thread; quietly, once the dialog is gone."""
    with contextlib.suppress(RuntimeError):
        signal.emit(job, value)


def _text_setting(settings: QSettings, key: str) -> str:
    value = settings.value(key, "")
    return value.strip() if isinstance(value, str) else ""
