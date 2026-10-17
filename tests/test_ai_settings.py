import threading
import time
from pathlib import Path

import httpx
import pytest
from keyring.errors import PasswordDeleteError
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from pdfchat.core.addons import InstallCancelled, Progress, env_python
from pdfchat.core.ai.auth import ChatGPTAuth
from pdfchat.core.ai.copilot import CLIENT_ID_VARIABLE, CopilotAuth, CopilotRuntime
from pdfchat.core.ai.secrets import KeyStore
from pdfchat.ui import ai_settings
from pdfchat.ui.ai_settings import (
    ANTHROPIC_KEYS_URL,
    OLLAMA_HOST_KEY,
    OPENAI_BASE_URL_KEY,
    SKIP_UPLOAD_PROMPT_KEY,
    AISettingsDialog,
    configured_providers,
)
from pdfchat.ui.settings import open_settings
from test_ai_auth import EMAIL, Clock, FakeOpenAI, port_of, released
from test_copilot import CLIENT_ID, FakeGitHub, fake_helper_command, make_runtime

DEVICE_PAGE = "https://github.com/login/device"

TIMEOUT_MS = 30_000
CLAUDE_KEY = "sk-ant-api03-" + "k" * 80 + "Wxyz"
OPENAI_KEY = "sk-proj-" + "o" * 60 + "Abcd"
CLAUDE_SIGN_IN_TOKEN = "sk-ant-oat01-" + "t" * 80


class MemoryKeyring:
    """A keyring backend that keeps passwords in a dict instead of the OS keychain."""

    def __init__(self) -> None:
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.passwords.pop((service, username), None) is None:
            raise PasswordDeleteError(username)


@pytest.fixture(autouse=True)
def fresh_ai_settings():
    open_settings().remove("ai")
    yield
    open_settings().remove("ai")


@pytest.fixture
def store() -> KeyStore:
    return KeyStore(MemoryKeyring())


@pytest.fixture
def fake() -> FakeOpenAI:
    return FakeOpenAI(Clock())


@pytest.fixture
def chatgpt(store, fake, tmp_path) -> ChatGPTAuth:
    return ChatGPTAuth(
        store, path=tmp_path / "chatgpt.bin", transport=fake.transport, clock=fake.clock
    )


def shown(widget: QWidget) -> bool:
    """Whether ``widget`` shows when its window does (the tests never show windows)."""
    return widget.isVisibleTo(widget.window())


def activate(dialog: AISettingsDialog) -> None:
    """What happens when the user comes back to the dialog, e.g. from a browser."""
    QApplication.sendEvent(dialog, QEvent(QEvent.Type.WindowActivate))


def test_settings_dialog_saves_checks_and_removes_keys(qtbot):
    store = KeyStore(MemoryKeyring())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.anthropic.com":
            if request.headers["x-api-key"] != "sk-ant-good":
                return httpx.Response(401, json={"error": {"type": "authentication_error"}})
            return httpx.Response(200, json={"data": [{"id": "claude-opus-5-5"}]})
        assert request.url == "http://ollama.test:11434/api/tags"
        return httpx.Response(200, json={"models": [{"name": "llama3:latest"}]})

    dialog = AISettingsDialog(store, transport=httpx.MockTransport(handler))
    qtbot.addWidget(dialog)
    row = dialog.anthropic_key
    assert not row.save_button.isEnabled() and not row.remove_button.isEnabled()
    assert row.field.echoMode() == row.field.EchoMode.Password

    row.field.setText("sk-ant-bad")
    qtbot.mouseClick(row.save_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "check failed" in row.status.text(), timeout=TIMEOUT_MS)
    assert "API key was rejected" in row.status.text()

    row.field.setText("sk-ant-good")
    qtbot.keyClick(row.field, Qt.Key.Key_Return)
    assert store.get("anthropic") == "sk-ant-good"
    assert row.field.text() == "" and row.remove_button.isEnabled()
    qtbot.waitUntil(lambda: "works" in row.status.text(), timeout=TIMEOUT_MS)

    qtbot.mouseClick(row.remove_button, Qt.MouseButton.LeftButton)
    assert store.get("anthropic") is None
    assert not row.remove_button.isEnabled()

    dialog.host.setText("ollama.test:11434")
    qtbot.mouseClick(dialog.test_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: dialog.ollama_status.text() == "Connected · 1 model", timeout=TIMEOUT_MS
    )
    assert dialog.ask_before_upload.isChecked()
    dialog.ask_before_upload.setChecked(False)
    assert open_settings().value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)
    dialog.ask_before_upload.setChecked(True)
    assert not open_settings().value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)

    dialog.accept()
    assert open_settings().value(OLLAMA_HOST_KEY) == "ollama.test:11434"


def test_signing_in_with_chatgpt_and_out_again(qtbot, store, fake, chatgpt):
    dialog = AISettingsDialog(store, chatgpt=chatgpt, opener=fake.browser(), clipboard=str)
    qtbot.addWidget(dialog)
    assert dialog.chatgpt_button.text() == "Continue with ChatGPT"
    assert dialog.chatgpt_status.text() == "Not signed in."
    assert not shown(dialog.chatgpt_sign_out) and not shown(dialog.chatgpt_cancel)
    assert not shown(dialog.chatgpt_switch) and not shown(dialog.chatgpt_usage)
    assert not dialog.api_key_toggle.isChecked() and not shown(dialog.api_key_area)

    qtbot.mouseClick(dialog.chatgpt_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: dialog.chatgpt_status.text().startswith(f"Signed in as {EMAIL}."),
        timeout=TIMEOUT_MS,
    )
    assert dialog.chatgpt_status.property("state") == "ok"
    assert not shown(dialog.chatgpt_button) and shown(dialog.chatgpt_sign_out)
    assert shown(dialog.chatgpt_usage), "a way to manage plan usage"
    assert chatgpt.access_token() == "access-1"

    qtbot.mouseClick(dialog.chatgpt_sign_out, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: dialog.chatgpt_status.text() == "Signed out.", timeout=TIMEOUT_MS)
    assert fake.revocations[0]["token"] == "refresh-1"
    assert chatgpt.account() is None
    assert shown(dialog.chatgpt_button) and not shown(dialog.chatgpt_sign_out)
    assert shown(dialog.chatgpt_switch), "another account can register now"


def test_signing_in_with_chatgpt_can_be_cancelled(qtbot, store, chatgpt):
    opened: list[str] = []
    dialog = AISettingsDialog(
        store, chatgpt=chatgpt, opener=lambda url: opened.append(url) or True, clipboard=str
    )
    qtbot.addWidget(dialog)
    qtbot.mouseClick(dialog.chatgpt_button, Qt.MouseButton.LeftButton)
    assert dialog.chatgpt_status.text() == "Finish signing in in your browser…"
    assert not shown(dialog.chatgpt_button) and shown(dialog.chatgpt_cancel)
    qtbot.waitUntil(lambda: bool(opened), timeout=TIMEOUT_MS)

    qtbot.mouseClick(dialog.chatgpt_cancel, Qt.MouseButton.LeftButton)
    assert dialog.chatgpt_status.text() == "Signing in was cancelled."
    assert shown(dialog.chatgpt_button) and not shown(dialog.chatgpt_cancel)
    port = port_of(opened[0])
    qtbot.waitUntil(lambda: released(port), timeout=TIMEOUT_MS)  # the wait really ended
    assert chatgpt.account() is None


def test_chatgpt_sign_in_failures_are_explained(qtbot, store, fake, chatgpt):
    dialog = AISettingsDialog(
        store, chatgpt=chatgpt, opener=fake.browser(error="access_denied"), clipboard=str
    )
    qtbot.addWidget(dialog)
    qtbot.mouseClick(dialog.chatgpt_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "declined" in dialog.chatgpt_status.text(), timeout=TIMEOUT_MS)
    assert dialog.chatgpt_status.property("state") == "error"
    assert shown(dialog.chatgpt_button)


def test_keys_copied_from_the_browser_are_added_in_one_click(qtbot, store, chatgpt):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.anthropic.com":
            assert request.headers["x-api-key"] == CLAUDE_KEY
            return httpx.Response(200, json={"data": [{"id": "claude-opus-5-5"}]})
        assert request.url == "https://api.openai.com/v1/models"
        assert request.headers["Authorization"] == f"Bearer {OPENAI_KEY}"
        return httpx.Response(200, json={"data": [{"id": "gpt-5"}]})

    clipboard = {"text": ""}
    dialog = AISettingsDialog(
        store,
        transport=httpx.MockTransport(handler),
        chatgpt=chatgpt,
        clipboard=lambda: clipboard["text"],
    )
    qtbot.addWidget(dialog)
    claude, openai = dialog.anthropic_key, dialog.openai_key
    assert not shown(claude.copied_button)
    assert ANTHROPIC_KEYS_URL == "https://platform.claude.com/settings/keys"

    clipboard["text"] = f"  {CLAUDE_KEY}\n"
    activate(dialog)
    assert shown(claude.copied_button) and not shown(openai.copied_button)
    assert claude.copied_note.text() == "Copied key ending in Wxyz"
    qtbot.mouseClick(claude.copied_button, Qt.MouseButton.LeftButton)
    assert store.get("anthropic") == CLAUDE_KEY
    qtbot.waitUntil(lambda: claude.status.text() == "Saved. The key works.", timeout=TIMEOUT_MS)
    assert not shown(claude.copied_button)
    activate(dialog)
    assert not shown(claude.copied_button), "a key that's saved already isn't offered"

    clipboard["text"] = OPENAI_KEY
    activate(dialog)
    assert dialog.api_key_toggle.isChecked() and shown(dialog.api_key_area)
    assert shown(openai.copied_button) and not shown(claude.copied_button)
    qtbot.mouseClick(openai.copied_button, Qt.MouseButton.LeftButton)
    assert store.get("openai") == OPENAI_KEY
    qtbot.waitUntil(lambda: openai.status.text() == "Saved. The key works.", timeout=TIMEOUT_MS)

    for text in (CLAUDE_SIGN_IN_TOKEN, "sk-admin-" + "a" * 40, "sk-ant-api03 with spaces"):
        clipboard["text"] = text
        activate(dialog)
        assert not shown(claude.copied_button) and not shown(openai.copied_button), text


def test_claude_sign_in_tokens_are_refused(qtbot, store, chatgpt):
    dialog = AISettingsDialog(store, chatgpt=chatgpt, clipboard=str)
    qtbot.addWidget(dialog)
    row = dialog.anthropic_key
    row.field.setText(CLAUDE_SIGN_IN_TOKEN)
    qtbot.mouseClick(row.save_button, Qt.MouseButton.LeftButton)
    assert "Claude.ai sign-in token, not an API key" in row.status.text()
    assert store.get("anthropic") is None and row.field.text() == ""


def test_the_api_key_area_opens_when_one_is_set_up(qtbot, store, chatgpt):
    open_settings().setValue(OPENAI_BASE_URL_KEY, "localhost:1234/v1")
    dialog = AISettingsDialog(store, chatgpt=chatgpt, clipboard=str)
    qtbot.addWidget(dialog)
    assert dialog.api_key_toggle.isChecked() and shown(dialog.api_key_area)
    dialog.api_key_toggle.setChecked(False)
    assert not shown(dialog.api_key_area)


# GitHub Copilot


class GatedRuntime(CopilotRuntime):
    """A Copilot runtime whose installation reports progress, then waits for the test."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder, command=fake_helper_command(folder))
        self.gate = threading.Event()
        self.installs = 0

    def download_mb(self, machine=None) -> int:
        return 112

    def install(self, *, progress=None, cancel=None, **_options) -> dict:
        self.installs += 1
        progress(Progress("Downloading the Copilot runtime…", 0.5, "33.4 of 66.9 MB"))
        while not self.gate.wait(0.01):
            if cancel is not None and cancel.is_set():
                raise InstallCancelled("Cancelled")
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "addon.json").write_text("{}", encoding="utf-8")
        return {}


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def copilot(store, github, tmp_path) -> CopilotAuth:
    return CopilotAuth(
        store,
        path=tmp_path / "copilot.bin",
        client_id=CLIENT_ID,
        transport=github.transport,
        sleep=lambda _seconds: time.sleep(0.01),
    )


def test_copilot_sits_after_chatgpt_and_the_claude_settings_point_to_it(
    qtbot, store, chatgpt, copilot
):
    dialog = AISettingsDialog(store, chatgpt=chatgpt, copilot=copilot, clipboard=str)
    qtbot.addWidget(dialog)
    headings = [label.text() for label in dialog.findChildren(QLabel, "settingsHeading")]
    assert headings[:3] == [
        "ChatGPT",
        "GitHub Copilot — Claude, GPT and more",
        "Claude by Anthropic",
    ]
    link = dialog.claude_via_copilot
    assert link.text() == "Prefer signing in? Use Claude through GitHub Copilot"
    qtbot.mouseClick(link, Qt.MouseButton.LeftButton)
    assert dialog.focusWidget() is dialog.copilot_button


def test_signing_in_with_github_downloads_copilot_then_shows_the_code(
    qtbot, store, chatgpt, copilot, github, tmp_path, monkeypatch
):
    copied: list[str] = []
    monkeypatch.setattr(ai_settings, "_set_clipboard_text", copied.append)
    opened: list[str] = []
    github.approved = threading.Event()
    runtime = GatedRuntime(tmp_path / "copilot")
    dialog = AISettingsDialog(
        store,
        chatgpt=chatgpt,
        copilot=copilot,
        copilot_runtime=runtime,
        opener=lambda url: opened.append(url) or True,
        clipboard=str,
    )
    qtbot.addWidget(dialog)
    assert dialog.copilot_button.text() == "Sign in with GitHub"
    assert dialog.copilot_status.text() == (
        "Not signed in. Signing in first downloads the GitHub Copilot runtime (about 112 MB)."
    )
    assert not shown(dialog.copilot_sign_out) and not shown(dialog.copilot_cancel)
    assert not shown(dialog._copilot_progress_row) and not shown(dialog._copilot_code_row)

    qtbot.mouseClick(dialog.copilot_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: dialog.copilot_progress_detail.text() == "33.4 of 66.9 MB", timeout=TIMEOUT_MS
    )
    assert dialog.copilot_status.text() == "Downloading the Copilot runtime…"
    assert dialog.copilot_progress.value() == 500
    assert shown(dialog._copilot_progress_row) and shown(dialog.copilot_cancel)
    assert not shown(dialog.copilot_button)

    runtime.gate.set()
    qtbot.waitUntil(lambda: dialog.copilot_code.text() == "WDJB-MJHT", timeout=TIMEOUT_MS)
    assert shown(dialog._copilot_code_row) and not shown(dialog._copilot_progress_row)
    assert "enter the code there" in dialog.copilot_status.text()
    qtbot.waitUntil(lambda: opened == [DEVICE_PAGE], timeout=TIMEOUT_MS)
    qtbot.mouseClick(dialog.copilot_copy, Qt.MouseButton.LeftButton)
    assert copied == ["WDJB-MJHT"] and dialog.copilot_copy.text() == "Copied"
    qtbot.mouseClick(dialog.copilot_open, Qt.MouseButton.LeftButton)
    assert opened == [DEVICE_PAGE, DEVICE_PAGE]

    github.approved.set()
    qtbot.waitUntil(lambda: "ready" in dialog.copilot_status.text(), timeout=TIMEOUT_MS)
    assert dialog.copilot_status.text() == (
        "Signed in as octocat. 4 models ready, including Claude Sonnet 5.5."
    )
    assert dialog.copilot_status.property("state") == "ok"
    assert shown(dialog.copilot_sign_out) and shown(dialog.copilot_usage)
    assert not shown(dialog.copilot_button) and not shown(dialog._copilot_code_row)
    assert runtime.installs == 1 and copilot.account().login == "octocat"

    qtbot.mouseClick(dialog.copilot_sign_out, Qt.MouseButton.LeftButton)
    assert dialog.copilot_status.text().startswith("Signed out.")
    assert copilot.account() is None
    assert shown(dialog.copilot_button) and shown(dialog.copilot_access)
    assert not shown(dialog.copilot_sign_out)


def test_signing_in_with_github_can_be_cancelled(qtbot, store, chatgpt, copilot, github, tmp_path):
    github.approved = threading.Event()
    dialog = AISettingsDialog(
        store,
        chatgpt=chatgpt,
        copilot=copilot,
        copilot_runtime=make_runtime(tmp_path / "copilot"),
        opener=lambda url: True,
        clipboard=str,
    )
    qtbot.addWidget(dialog)
    assert dialog.copilot_status.text() == "Not signed in."
    qtbot.mouseClick(dialog.copilot_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: shown(dialog._copilot_code_row), timeout=TIMEOUT_MS)

    qtbot.mouseClick(dialog.copilot_cancel, Qt.MouseButton.LeftButton)
    assert dialog.copilot_status.text() == "Signing in was cancelled."
    assert shown(dialog.copilot_button) and not shown(dialog._copilot_code_row)
    polls = github.polled()
    qtbot.wait(200)
    assert github.polled() <= polls + 1, "the polling stopped"
    github.approved.set()
    qtbot.wait(100)
    assert copilot.account() is None


def test_github_sign_in_failures_are_explained(qtbot, store, chatgpt, copilot, github, tmp_path):
    github.polls = ["authorization_pending", "access_denied"]
    dialog = AISettingsDialog(
        store,
        chatgpt=chatgpt,
        copilot=copilot,
        copilot_runtime=make_runtime(tmp_path / "copilot"),
        opener=lambda url: True,
        clipboard=str,
    )
    qtbot.addWidget(dialog)
    qtbot.mouseClick(dialog.copilot_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "declined" in dialog.copilot_status.text(), timeout=TIMEOUT_MS)
    assert dialog.copilot_status.property("state") == "error"
    assert shown(dialog.copilot_button) and not shown(dialog.copilot_cancel)


def test_without_the_app_registration_nothing_is_downloaded(
    qtbot, store, chatgpt, github, tmp_path
):
    unregistered = CopilotAuth(store, path=tmp_path / "copilot.bin", client_id="")
    runtime = GatedRuntime(tmp_path / "copilot")
    dialog = AISettingsDialog(
        store, chatgpt=chatgpt, copilot=unregistered, copilot_runtime=runtime, clipboard=str
    )
    qtbot.addWidget(dialog)
    assert not dialog.copilot_button.isEnabled()
    assert "GitHub sign-in isn't set up" in dialog.copilot_status.text()
    dialog.start_copilot_sign_in()
    assert runtime.installs == 0 and github.requests == []


def test_configured_providers_include_github_copilot(tmp_path, monkeypatch, store, github):
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(CLIENT_ID_VARIABLE, CLIENT_ID)
    folder = tmp_path / "addons" / "copilot"
    python = env_python(folder)
    python.parent.mkdir(parents=True)
    python.write_bytes(b"")
    (folder / "addon.json").write_text("{}", encoding="utf-8")
    assert "copilot" not in [provider.id for provider in configured_providers(store)]
    auth = CopilotAuth(store, transport=github.transport, sleep=lambda _seconds: None)
    auth.sign_in(on_code=lambda code: None, opener=lambda url: True).run()
    assert "copilot" in [provider.id for provider in configured_providers(store)]
