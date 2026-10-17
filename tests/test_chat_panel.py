import shutil
import threading
import time

import pytest
from keyring.errors import PasswordDeleteError
from PySide6.QtCore import QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QMessageBox,
    QPushButton,
    QTextBrowser,
    QToolButton,
    QWidget,
)

from pdfchat.core.ai import AIError
from pdfchat.core.ai.auth import USAGE_URL, Account
from pdfchat.core.ai.providers import SetupNeeded, UsageLimitReached
from pdfchat.core.ai.secrets import KeyStore
from pdfchat.core.worker import EngineClient
from pdfchat.ui import chat_panel
from pdfchat.ui.ai_settings import SKIP_UPLOAD_PROMPT_KEY
from pdfchat.ui.chat_panel import ChatPanel, render_markdown, visible_reply
from pdfchat.ui.chat_render import MATH_OBJECT, TEX
from pdfchat.ui.settings import open_settings

TIMEOUT_MS = 30_000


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


class FakeProvider:
    """Streams a canned reply in small chunks and records every request."""

    def __init__(
        self,
        reply: str = "Hello there.",
        *,
        id: str = "fake",
        name: str = "Fake",
        local: bool = True,
        models: tuple[str, ...] = ("fake-large", "fake-small"),
        error: Exception | None = None,
        listing_error: Exception | None = None,
    ) -> None:
        self.reply = reply
        self.id = id
        self.name = name
        self.local = local
        self.models = list(models)
        self.error = error
        self.listing_error = listing_error
        self.calls: list[dict] = []

    @property
    def default_model(self) -> str:
        return self.models[0]

    def list_models(self) -> list[str]:
        if self.listing_error is not None:
            raise self.listing_error
        return list(self.models)

    def stream(self, messages, model, *, system):
        self.calls.append({"messages": messages, "model": model, "system": system})
        if self.error is not None:
            raise self.error
        for start in range(0, len(self.reply), 5):
            yield self.reply[start : start + 5]


class EndlessProvider(FakeProvider):
    """Keeps streaming until it is stopped."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = threading.Event()

    def stream(self, messages, model, *, system):
        self.calls.append({"messages": messages, "model": model, "system": system})
        try:
            while True:
                time.sleep(0.01)
                yield "tick "
        finally:
            self.closed.set()


@pytest.fixture(scope="module")
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture(autouse=True)
def fresh_ai_settings():
    open_settings().remove("ai")
    yield
    open_settings().remove("ai")


@pytest.fixture
def document(engine, sample_pdf):
    return engine.open(sample_pdf).result(60)


def make_panel(qtbot, engine, *providers) -> ChatPanel:
    panel = ChatPanel(
        engine, store=KeyStore(MemoryKeyring()), providers_factory=lambda store: list(providers)
    )
    qtbot.addWidget(panel)
    panel.resize(360, 640)
    panel.show()
    return panel


def reply_texts(panel: ChatPanel) -> list[str]:
    return [
        bubble.text()
        for bubble in panel.findChildren(QFrame, "replyBubble")
        if bubble.parent() is not None and bubble.isVisibleTo(panel)
    ]


def last_status(panel: ChatPanel) -> str:
    bubbles = [b for b in panel.findChildren(QFrame, "replyBubble") if b.isVisibleTo(panel)]
    return bubbles[-1].findChild(QLabel, "replyStatus").text()


def wait_for_answer(qtbot, panel: ChatPanel) -> None:
    qtbot.waitUntil(lambda: not panel.streaming, timeout=TIMEOUT_MS)


def test_question_streams_an_answer_built_from_the_document(qtbot, engine, document):
    provider = FakeProvider("The first page says hello [p. 1].")
    panel = make_panel(qtbot, engine, provider)
    panel.set_document(document)
    panel.set_current_page(1)
    qtbot.keyClicks(panel._prompt, "What is on page 1?")
    qtbot.keyClick(panel._prompt, Qt.Key.Key_Return)
    assert panel._prompt.toPlainText() == ""
    wait_for_answer(qtbot, panel)

    assert reply_texts(panel) == ["The first page says hello [p. 1]."]
    [call] = provider.calls
    assert call["model"] == "fake-large"
    assert "[p. N]" in call["system"]
    content = call["messages"][-1]["content"]
    assert "Sample page 1" in content and "Sample page 3" in content
    assert "looking at page 2 of 3" in content
    assert content.endswith("What is on page 1?")

    panel.ask("And the next one?")
    wait_for_answer(qtbot, panel)
    follow_up = provider.calls[1]["messages"]
    assert follow_up[0] == {"role": "user", "content": "What is on page 1?"}
    assert follow_up[1] == {"role": "assistant", "content": "The first page says hello [p. 1]."}
    assert follow_up[2]["content"].endswith("And the next one?")


def test_document_text_is_read_once(qtbot, engine, document, monkeypatch):
    requested = []
    page_text = engine.page_text

    def counting(doc_id, index):
        requested.append(index)
        return page_text(doc_id, index)

    monkeypatch.setattr(engine, "page_text", counting)
    panel = make_panel(qtbot, engine, FakeProvider())
    panel.set_document(document)
    panel.ask("One")
    assert last_status(panel) == "Reading the document…"
    wait_for_answer(qtbot, panel)
    panel.ask("Two")
    assert last_status(panel) == "Thinking…"
    wait_for_answer(qtbot, panel)
    assert requested == [0, 1, 2]


def test_clicking_a_citation_requests_its_page(qtbot, engine, document):
    panel = make_panel(qtbot, engine, FakeProvider("See [p. 2] and [p. 9]."))
    panel.set_document(document)
    panel.ask("Where?")
    wait_for_answer(qtbot, panel)
    view = panel.findChild(QTextBrowser, "replyText")
    assert 'href="page:2"' in view.toHtml()
    assert "page:9" not in view.toHtml(), "a page the document doesn't have stays plain text"
    with qtbot.waitSignal(panel.page_requested, timeout=TIMEOUT_MS) as requested:
        view.anchorClicked.emit(QUrl("page:2"))
    assert requested.args == [1]

    copy = panel.findChild(QToolButton, "bubbleAction")
    copy.click()  # not by position: the new reply may still be laying out
    assert QGuiApplication.clipboard().text() == "See [p. 2] and [p. 9]."


def test_stop_cancels_the_stream_and_keeps_what_arrived(qtbot, engine, document):
    provider = EndlessProvider()
    panel = make_panel(qtbot, engine, provider)
    panel.set_document(document)
    panel.ask("Go on forever")
    qtbot.waitUntil(lambda: "tick" in reply_texts(panel)[0], timeout=TIMEOUT_MS)
    assert panel.streaming
    assert panel._send.toolTip() == "Stop"

    qtbot.mouseClick(panel._send, Qt.MouseButton.LeftButton)
    assert not panel.streaming
    assert panel._send.toolTip() == "Send"
    assert provider.closed.wait(5), "the provider's stream is closed"
    partial = reply_texts(panel)[0]
    qtbot.wait(100)
    assert reply_texts(panel)[0] == partial, "nothing arrives after stopping"

    panel.ask("Next")
    qtbot.waitUntil(lambda: len(provider.calls) == 2, timeout=TIMEOUT_MS)
    history = provider.calls[1]["messages"]
    assert history[0]["content"] == "Go on forever"
    assert history[1] == {"role": "assistant", "content": partial}
    panel.stop()


def test_suggestion_chip_sends_right_away(qtbot, engine, document):
    provider = FakeProvider("A short summary.")
    panel = make_panel(qtbot, engine, provider)
    panel.set_document(document)
    assert panel._stack.currentWidget() is panel._empty
    chips = {chip.text(): chip for chip in panel.findChildren(QPushButton, "chatChip")}
    assert set(chips) == {"Summarize this document", "List the key points", "Explain this page"}
    qtbot.mouseClick(chips["Summarize this document"], Qt.MouseButton.LeftButton)
    wait_for_answer(qtbot, panel)
    assert provider.calls[0]["messages"][-1]["content"].endswith("Summarize this document")
    assert panel._stack.currentWidget() is not panel._empty
    assert reply_texts(panel) == ["A short summary."]


def test_enter_sends_and_shift_enter_adds_a_line(qtbot, engine, document):
    provider = FakeProvider()
    panel = make_panel(qtbot, engine, provider)
    panel.set_document(document)
    prompt = panel._prompt
    assert prompt.placeholderText() == "Ask about this PDF…"
    one_line = prompt.height()
    qtbot.keyClicks(prompt, "first")
    qtbot.keyClick(prompt, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClicks(prompt, "second")
    assert prompt.toPlainText() == "first\nsecond"
    assert not provider.calls
    qtbot.waitUntil(lambda: prompt.height() > one_line)

    prompt.setPlainText("\n".join(f"line {number}" for number in range(20)))
    qtbot.waitUntil(lambda: prompt.height() > 3 * one_line)
    tallest = prompt.height()
    prompt.setPlainText("\n".join(f"line {number}" for number in range(9)))
    qtbot.wait(50)
    assert prompt.height() == tallest, "the box stops growing at six lines"

    prompt.setPlainText("first\nsecond")
    qtbot.keyClick(prompt, Qt.Key.Key_Return)
    wait_for_answer(qtbot, panel)
    assert provider.calls[0]["messages"][-1]["content"].endswith("first\nsecond")


def test_failure_shows_an_error_bubble_with_a_way_to_settings(qtbot, engine, document, monkeypatch):
    error = SetupNeeded("Can't reach Ollama at http://localhost:11434. Is it running?")
    panel = make_panel(qtbot, engine, FakeProvider(error=error))
    opened = []
    monkeypatch.setattr(panel, "show_settings", lambda: opened.append(True))
    panel.set_document(document)
    panel.ask("Hello?")
    wait_for_answer(qtbot, panel)
    bubble = panel.findChild(QFrame, "errorBubble")
    assert "Is it running?" in bubble.findChild(QTextBrowser, "errorText").toPlainText()
    qtbot.waitUntil(lambda: not reply_texts(panel), timeout=TIMEOUT_MS)
    qtbot.mouseClick(bubble.findChild(QPushButton), Qt.MouseButton.LeftButton)
    assert opened == [True]


def test_other_failures_have_no_settings_button(qtbot, engine, document):
    panel = make_panel(qtbot, engine, FakeProvider(error=AIError("Rate limited, try again.")))
    panel.set_document(document)
    panel.ask("Hello?")
    wait_for_answer(qtbot, panel)
    bubble = panel.findChild(QFrame, "errorBubble")
    assert bubble.findChild(QTextBrowser, "errorText").toPlainText() == "Rate limited, try again."
    assert bubble.findChild(QPushButton) is None


def test_cloud_provider_asks_once_per_document(qtbot, engine, document, monkeypatch):
    provider = FakeProvider(local=False)
    panel = make_panel(qtbot, engine, provider)
    asked = []
    monkeypatch.setattr(
        panel, "_ask_permission", lambda p, info: asked.append(info) or (True, False)
    )
    panel.set_document(document)
    panel.ask("One")
    wait_for_answer(qtbot, panel)
    panel.ask("Two")
    wait_for_answer(qtbot, panel)
    assert asked == [document]
    assert len(provider.calls) == 2
    assert not open_settings().value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)


def test_declining_the_upload_sends_nothing(qtbot, engine, document, monkeypatch):
    provider = FakeProvider(local=False)
    panel = make_panel(qtbot, engine, provider)
    monkeypatch.setattr(panel, "_ask_permission", lambda p, info: (False, False))
    panel.set_document(document)
    qtbot.keyClicks(panel._prompt, "Private question")
    qtbot.keyClick(panel._prompt, Qt.Key.Key_Return)
    qtbot.wait(100)
    assert not provider.calls
    assert panel._prompt.toPlainText() == "Private question", "the question isn't lost"
    assert panel._stack.currentWidget() is panel._empty


def test_dont_ask_again_is_remembered(qtbot, engine, document, monkeypatch):
    panel = make_panel(qtbot, engine, FakeProvider(local=False))
    monkeypatch.setattr(panel, "_ask_permission", lambda p, info: (True, True))
    panel.set_document(document)
    panel.ask("One")
    wait_for_answer(qtbot, panel)
    assert open_settings().value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool)

    provider = FakeProvider(local=False)
    later = make_panel(qtbot, engine, provider)
    monkeypatch.setattr(later, "_ask_permission", lambda p, info: pytest.fail("asked again"))
    later.set_document(document)
    later.ask("Two")
    wait_for_answer(qtbot, later)
    assert len(provider.calls) == 1


def test_local_models_never_ask(qtbot, engine, document, monkeypatch):
    provider = FakeProvider(local=True)
    panel = make_panel(qtbot, engine, provider)
    monkeypatch.setattr(panel, "_ask_permission", lambda p, info: pytest.fail("asked"))
    panel.set_document(document)
    panel.ask("Hi")
    wait_for_answer(qtbot, panel)
    assert len(provider.calls) == 1


def test_permission_box_reports_the_choice(qtbot, engine, document, monkeypatch):
    shown = []

    answers = iter([QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.Cancel])

    def answer(box: QMessageBox) -> int:
        shown.append((box.text(), box.button(QMessageBox.StandardButton.Ok).text()))
        box.checkBox().setChecked(True)
        return next(answers)

    monkeypatch.setattr(QMessageBox, "exec", answer)
    provider = FakeProvider(name="Claude", local=False)
    panel = make_panel(qtbot, engine, provider)
    assert panel._ask_permission(provider, document) == (True, True)
    assert panel._ask_permission(provider, document)[0] is False
    assert shown[0] == ("Send text from “sample.pdf” to Claude?", "Send")


def test_each_document_keeps_its_own_conversation(qtbot, engine, document, sample_pdf, tmp_path):
    copy = tmp_path / "other.pdf"
    shutil.copy(sample_pdf, copy)
    other = engine.open(copy).result(60)
    provider = FakeProvider("Answer.")
    panel = make_panel(qtbot, engine, provider)

    panel.set_document(document)
    panel.ask("About the first")
    wait_for_answer(qtbot, panel)
    panel.set_document(other)
    assert panel._stack.currentWidget() is panel._empty
    panel.ask("About the second")
    wait_for_answer(qtbot, panel)
    assert len(provider.calls[1]["messages"]) == 1, "no history from the other document"
    panel.set_document(document)
    assert reply_texts(panel) == ["Answer."]

    panel.set_document(None)
    assert panel._stack.currentWidget() is panel._no_document
    assert not panel._prompt.isEnabled()
    panel.forget_document(other.doc_id)
    panel.set_document(other)
    assert panel._stack.currentWidget() is panel._empty


def test_new_chat_starts_over(qtbot, engine, document):
    provider = FakeProvider("Answer.")
    panel = make_panel(qtbot, engine, provider)
    panel.set_document(document)
    assert not panel._new_button.isEnabled()
    panel.ask("First")
    wait_for_answer(qtbot, panel)
    qtbot.mouseClick(panel._new_button, Qt.MouseButton.LeftButton)
    assert panel._stack.currentWidget() is panel._empty
    panel.ask("Again")
    wait_for_answer(qtbot, panel)
    assert len(provider.calls[1]["messages"]) == 1


def test_model_picker_lists_every_provider_and_remembers_the_pick(qtbot, engine, document):
    def providers():
        return (
            FakeProvider(id="local", name="Local", models=("llama3:latest", "qwen2.5:7b")),
            FakeProvider(id="cloud", name="Claude", local=False, models=("claude-opus-5-5",)),
        )

    panel = make_panel(qtbot, engine, *providers())
    picker = panel._picker
    expected = ["Local · llama3", "Local · qwen2.5:7b", "", "Claude · claude-opus-5-5"]
    qtbot.waitUntil(lambda: [picker.itemText(i) for i in range(picker.count())] == expected)
    assert picker.currentText() == "Local · llama3"
    picker.setCurrentIndex(3)
    picker.activated.emit(3)

    later = make_panel(qtbot, engine, *providers())
    qtbot.waitUntil(lambda: later._picker.count() == 4)
    assert later._picker.currentText() == "Claude · claude-opus-5-5"


def test_unreachable_local_server_is_shown_with_a_way_to_settings(qtbot, engine, document):
    problem = SetupNeeded("Can't reach Ollama at http://localhost:11434. Is it running?")
    panel = make_panel(qtbot, engine, FakeProvider(name="Local", listing_error=problem))
    panel.set_document(document)
    qtbot.waitUntil(lambda: panel._picker.currentText() == "Local · not running")
    notice = panel.findChild(QLabel, "chatNotice")
    assert notice.isVisible() and "Is it running?" in notice.text()


def test_automatic_choice_skips_a_local_server_that_is_not_running(qtbot, engine):
    problem = SetupNeeded("Can't reach Ollama at http://localhost:11434. Is it running?")
    panel = make_panel(
        qtbot,
        engine,
        FakeProvider(id="local", name="Local", listing_error=problem),
        FakeProvider(id="cloud", name="Claude", local=False, models=("claude-opus-5-5",)),
    )
    qtbot.waitUntil(lambda: panel._picker.currentText() == "Claude · claude-opus-5-5")


def test_markdown_rendering_helpers(qapp):
    html = render_markdown("See [p. 2-3], [pp. 4] and [p. 7].\n\n# Title", 5, qapp.font())
    assert 'href="page:2"' in html and 'href="page:4"' in html
    assert "page:7" not in html
    assert "text-decoration: none" in html
    assert visible_reply("<think>\nplanning\n</think>\n\nThe answer") == "The answer"
    assert visible_reply("<think>still thinking") == ""


WIDE_ANSWER = (
    "Look at `torch.nn.functional.scaled_dot_product_attention_with_a_really_long_name`, "
    "https://example.com/a/very/long/path/that/never/breaks/anywhere/at/all/really and "
    "averyveryveryveryveryveryveryverylongwordwithoutanyplacetobreakatallanywhere.\n\n"
    "$$" + " + ".join(f"x_{{{i}}}^2" for i in range(25)) + "$$\n\n"
    "| Column one | Column two | Column three |\n|---|---|---|\n| a | b | c |\n\n"
    "```\nx = 1  # " + "a long comment " * 12 + "\n```\n"
)


def formula_sources(view: QTextBrowser) -> list[str]:
    found = []
    block = view.document().begin()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fmt = iterator.fragment().charFormat()
            iterator += 1
            if fmt.objectType() == MATH_OBJECT:
                found.append(fmt.stringProperty(TEX))
        block = block.next()
    return found


def test_nothing_overflows_a_narrow_panel(qtbot, engine, document):
    panel = make_panel(qtbot, engine, FakeProvider(WIDE_ANSWER))
    panel.resize(280, 640)
    panel.set_document(document)
    panel.ask("Please explain this-very-long-hyphenated-question-that-cannot-break-at-spaces")
    wait_for_answer(qtbot, panel)
    view = panel._current().view
    column = view.widget()
    qtbot.wait(50)
    assert column.width() <= view.viewport().width()
    for widget in column.findChildren(QWidget):
        if widget.isVisible():
            right = widget.mapTo(column, widget.rect().topRight()).x()
            assert right < column.width(), f"{widget.objectName()} is cut off"
    for name in ("replyText", "userText"):
        text = panel.findChild(QTextBrowser, name)
        assert text.document().idealWidth() <= text.viewport().width(), f"{name} is too wide"
    assert formula_sources(panel.findChild(QTextBrowser, "replyText")), "the sum is typeset"


def test_equations_are_typeset_and_copying_keeps_their_tex(qtbot, engine, document):
    answer = r"The update is $$M_t = M_{t-1} - \theta_t \nabla \ell$$ with rate $\theta_t$ [p. 2]."
    panel = make_panel(qtbot, engine, FakeProvider(answer))
    panel.set_document(document)
    panel.ask("How?")
    wait_for_answer(qtbot, panel)
    view = panel.findChild(QTextBrowser, "replyText")
    assert formula_sources(view) == [r"M_t = M_{t-1} - \theta_t \nabla \ell", r"\theta_t"]
    view.selectAll()
    copied = view.createMimeDataFromSelection().text()
    assert r"$$M_t = M_{t-1} - \theta_t \nabla \ell$$" in copied
    assert copied.endswith(r"with rate $\theta_t$ [p. 2].")
    panel.findChild(QToolButton, "bubbleAction").click()
    assert QGuiApplication.clipboard().text() == answer, "the copy button copies the Markdown"


class SignIn:
    """Stands in for this computer's ChatGPT sign-in."""

    signed_in = False

    def __init__(self, store) -> None:
        pass

    def account(self) -> Account | None:
        if not self.signed_in:
            return None
        return Account(email="reader@example.com", name="Reader", subject="s", plan_enabled=True)


def stuck_panel(qtbot, engine, monkeypatch, *, signed_in: bool) -> tuple[ChatPanel, list]:
    """A panel whose only provider, a local server, isn't running."""
    auth = type("Auth", (SignIn,), {"signed_in": signed_in})
    monkeypatch.setattr(chat_panel, "ChatGPTAuth", auth)
    problem = SetupNeeded("Can't reach Ollama at http://localhost:11434. Is it running?")
    refreshes = []

    def providers(store):
        refreshes.append(store)
        return [FakeProvider(name="Local", listing_error=problem)]

    panel = ChatPanel(engine, store=KeyStore(MemoryKeyring()), providers_factory=providers)
    qtbot.addWidget(panel)
    panel.resize(360, 640)
    panel.show()
    return panel, refreshes


def test_without_a_usable_model_chatgpt_sign_in_is_offered(qtbot, engine, document, monkeypatch):
    calls = []

    class Dialog:
        def __init__(self, store, parent) -> None:
            calls.append("open")

        def start_chatgpt_sign_in(self) -> None:
            calls.append("sign in")

        def exec(self) -> int:
            calls.append("wait")
            return 0

        def deleteLater(self) -> None:
            calls.append("close")

    monkeypatch.setattr(chat_panel, "AISettingsDialog", Dialog)
    panel, refreshes = stuck_panel(qtbot, engine, monkeypatch, signed_in=False)
    panel.set_document(document)
    button = panel.findChild(QPushButton, "chatgptButton")
    qtbot.waitUntil(button.isVisible)
    assert button.text() == "Continue with ChatGPT"
    notice = panel.findChild(QLabel, "chatNotice").text()
    assert "Is it running?" in notice and "sign in with ChatGPT" in notice
    others = [link for link in panel.findChildren(QPushButton, "chatLink") if link.isVisible()]
    assert [link.text() for link in others] == ["Download a local model", "More ways to sign in"]
    opened = []
    monkeypatch.setattr(panel, "show_local_models", lambda: opened.append("local"))
    monkeypatch.setattr(panel, "show_settings", lambda: opened.append("settings"))
    for link in others:
        qtbot.mouseClick(link, Qt.MouseButton.LeftButton)
    assert opened == ["local", "settings"]

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert calls == ["open", "sign in", "wait", "close"]
    assert len(refreshes) == 2, "the providers are read again after signing in"


def test_a_signed_in_chatgpt_account_is_not_offered_again(qtbot, engine, document, monkeypatch):
    panel, _refreshes = stuck_panel(qtbot, engine, monkeypatch, signed_in=True)
    panel.set_document(document)
    notice = panel.findChild(QLabel, "chatNotice")
    qtbot.waitUntil(notice.isVisible)
    assert not panel.findChild(QPushButton, "chatgptButton").isVisible()
    assert "ChatGPT" not in notice.text()
    assert any(link.isVisible() for link in panel.findChildren(QPushButton, "chatLink"))


def test_a_usage_limit_offers_to_manage_usage(qtbot, engine, document, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    panel = make_panel(qtbot, engine, FakeProvider(error=UsageLimitReached()))
    panel.set_document(document)
    panel.ask("Hello?")
    wait_for_answer(qtbot, panel)
    bubble = panel.findChild(QFrame, "errorBubble")
    [button] = bubble.findChildren(QPushButton)
    assert button.text() == "Manage usage"
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert opened == [UsageLimitReached.manage_url]


def test_the_chatgpt_plan_is_named_by_the_composer(qtbot, engine, document, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    panel = make_panel(
        qtbot,
        engine,
        FakeProvider(id="chatgpt", name="ChatGPT", local=False, models=("gpt-6.1-sol",)),
        FakeProvider(id="local", name="Local", models=("llama3",)),
    )
    panel.set_document(document)
    picker = panel._picker
    qtbot.waitUntil(lambda: picker.count() == 3)
    plan = panel.findChild(QLabel, "chatPlan")
    assert plan.isVisible()
    assert "Using your ChatGPT plan" in plan.text() and USAGE_URL in plan.text()
    plan.linkActivated.emit(USAGE_URL)
    assert opened == [USAGE_URL]
    picker.setCurrentIndex(2)
    picker.activated.emit(2)
    assert not plan.isVisible()


def test_model_picker_uses_the_providers_own_names(qtbot, engine):
    class Labelled(FakeProvider):
        def label(self, model: str) -> str:
            return {"gpt-6.1-sol": "GPT-6.1 Sol"}.get(model, model)

    provider = Labelled(id="chatgpt", name="ChatGPT", models=("gpt-6.1-sol",))
    panel = make_panel(qtbot, engine, provider)
    picker = panel._picker
    qtbot.waitUntil(lambda: picker.itemText(0) == "ChatGPT · GPT-6.1 Sol")
    assert picker.itemData(0) == ("chatgpt", "gpt-6.1-sol")


def test_scrolling_over_an_answer_scrolls_the_conversation(qtbot, engine, document):
    panel = make_panel(qtbot, engine, FakeProvider("A long answer.\n\n" * 60))
    panel.set_document(document)
    panel.ask("Go")
    wait_for_answer(qtbot, panel)
    bar = panel._current().view.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 0)
    bar.setValue(0)
    reply = panel.findChild(QTextBrowser, "replyText")
    position = QPointF(20, 20)
    wheel = QWheelEvent(
        position,
        reply.viewport().mapToGlobal(position),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(reply.viewport(), wheel)
    assert bar.value() > 0
