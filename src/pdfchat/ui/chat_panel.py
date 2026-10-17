"""The inspector's Chat tab: ask about the open PDF and get answers that cite its pages."""

import contextlib
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import QByteArray, QObject, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFocusEvent,
    QFont,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QPainter,
    QPixmap,
    QShowEvent,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.ai import AIError
from pdfchat.core.ai.context import CLOUD_BUDGET, LOCAL_BUDGET, build_messages
from pdfchat.core.ai.providers import ChatProvider, SetupNeeded
from pdfchat.core.ai.secrets import KeyStore
from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.core.worker import EngineClient
from pdfchat.ui.ai_settings import (
    SKIP_UPLOAD_PROMPT_KEY,
    AISettingsDialog,
    configured_providers,
    run_in_background,
)
from pdfchat.ui.icons import ICONS
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import current_theme
from pdfchat.ui.widgets import IconLabel, placeholder

log = logging.getLogger(__name__)

SUGGESTIONS = ("Summarize this document", "List the key points", "Explain this page")
PROVIDER_KEY = "ai/provider"
MODEL_KEY = "ai/model"
TEXT_TIMEOUT = 120.0
"""Seconds to wait for one page's text from the engine."""
MAX_PROMPT_LINES = 6
MARKDOWN = QTextDocument.MarkdownFeature.MarkdownDialectGitHub | (
    QTextDocument.MarkdownFeature.MarkdownNoHTML
)

_CITATION = re.compile(r"\[(?:pp?|pages?)\.?\s*(\d+)(?:\s*[^\w\s\]]\s*(\d+))?\]", re.IGNORECASE)
"""[p. 4], [p. 4-5], [pp. 4-5] with any dash, or [p. 4, 6]; links go to the first page."""
_THINKING = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL)

STYLE_SHEET = Template("""
QComboBox#chatModel {
    background: transparent; color: $text; border: none; border-radius: 7px;
    padding: 4px 8px; font-weight: 600;
}
QComboBox#chatModel:hover, QComboBox#chatModel:on { background: $hover; }
QComboBox#chatModel QAbstractItemView {
    background: $surface; color: $text; border: 1px solid $separator; padding: 4px;
    outline: none; selection-background-color: $accent; selection-color: $accent_text;
}
QToolButton#chatTool { background: transparent; border: none; border-radius: 7px; padding: 5px; }
QToolButton#chatTool:hover { background: $hover; }
QToolButton#chatTool:pressed { background: $pressed; }
QScrollArea#chatScroll, QWidget#chatColumn { background: transparent; }
QFrame#userBubble { background: $accent; border: none; border-radius: 14px; }
QLabel#userText { color: $accent_text; }
QLabel#userQuote { color: $user_quote; }
QFrame#replyBubble { background: $surface; border: 1px solid $separator; border-radius: 14px; }
QLabel#replyText { color: $text; }
QLabel#replyStatus { color: $secondary; }
QFrame#errorBubble { background: $error_fill; border: 1px solid $error_edge; border-radius: 14px; }
QLabel#errorText { color: $text; }
QToolButton#bubbleAction {
    background: transparent; border: none; border-radius: 5px; padding: 3px;
}
QToolButton#bubbleAction:hover { background: $hover; }
QLabel#chatEmptyTitle { color: $text; font-size: 13pt; font-weight: 600; }
QLabel#chatNotice, QLabel#chatCaption { color: $secondary; }
QPushButton#chatChip {
    background: $surface; color: $text; border: 1px solid $separator_strong;
    border-radius: 15px; padding: 6px 14px;
}
QPushButton#chatChip:hover { background: $hover_surface; }
QPushButton#chatChip:disabled { color: $secondary; }
QFrame#chatInput { background: $surface; border: 1px solid $separator_strong; border-radius: 12px; }
QFrame#chatInput[focused="true"] { border: 1px solid $accent; }
QTextEdit#chatPrompt {
    background: transparent; color: $text; border: none; selection-background-color: $accent;
}
QToolButton#chatSend { background: $accent; border: none; border-radius: 14px; }
QToolButton#chatSend:hover { background: $accent_hover; }
QToolButton#chatSend:disabled { background: $accent_faded; }
""")


def render_markdown(text: str, page_count: int, font: QFont) -> str:
    """Rich text for a reply: Markdown with page citations turned into ``page:N`` links."""

    def link(match: re.Match) -> str:
        if not 1 <= int(match.group(1)) <= page_count:
            return match.group(0)
        return f"[\\[{match.group(0)[1:-1]}\\]](page:{match.group(1)})"

    document = QTextDocument()
    document.setDefaultFont(font)
    document.setMarkdown(_CITATION.sub(link, text), MARKDOWN)
    _fit_to_panel(document)
    return document.toHtml().replace("</style>", "a { text-decoration: none; }\n</style>", 1)


def visible_reply(text: str) -> str:
    """A reply without the <think> section some local reasoning models write first."""
    return _THINKING.sub("", text).strip()


class ChatPanel(QWidget):
    """Chat about the current document with a local or cloud model.

    Each document keeps its own conversation. Its text is read through the engine when the
    first question is asked, and answers stream in on a background thread.
    """

    page_requested = Signal(int)
    """Zero-based page the user asked to see by clicking a citation."""

    def __init__(
        self,
        engine: EngineClient,
        parent: QWidget | None = None,
        *,
        store: KeyStore | None = None,
        providers_factory: Callable[[KeyStore], list[ChatProvider]] | None = None,
    ) -> None:
        super().__init__(parent, objectName="chatPanel")
        self._engine = engine
        self._store = store if store is not None else KeyStore()
        self._factory = providers_factory or configured_providers
        self._settings = open_settings()
        self._providers: list[ChatProvider] | None = None  # loaded when first needed
        self._models: dict[str, list[str]] = {}
        self._problems: dict[str, Exception] = {}
        self._listing = 0
        self._info: DocumentInfo | None = None
        self._conversations: dict[int, _Conversation] = {}
        self._texts: dict[int, list[str]] = {}
        self._send_icons: dict[str, QIcon] = {}

        self._picker = QComboBox(objectName="chatModel")
        self._picker.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._picker.setMinimumContentsLength(8)
        self._picker.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._picker.setToolTip("Model")
        self._picker.activated.connect(self._picked)
        self._settings_button = _tool_button("AI settings", self.show_settings)
        self._new_button = _tool_button("New chat", self.new_chat)
        header = QHBoxLayout()
        header.setSpacing(2)
        header.addWidget(self._picker, 1)
        header.addWidget(self._settings_button)
        header.addWidget(self._new_button)

        self._stack = QStackedWidget()
        self._no_document = placeholder(
            "sparkles",
            "Chat with your PDF",
            "Open a document to ask questions about it and get answers that cite its pages.",
        )
        self._stack.addWidget(self._no_document)
        self._empty = self._build_empty_page()
        self._stack.addWidget(self._empty)

        self._prompt = _PromptEdit()
        self._prompt.submitted.connect(self._submit)
        self._prompt.textChanged.connect(self._update_state)
        self._prompt.focus_changed.connect(self._show_focus)
        self._send = QToolButton(objectName="chatSend")
        self._send.setFixedSize(28, 28)
        self._send.setIconSize(QSize(16, 16))
        self._send.setCursor(Qt.CursorShape.PointingHandCursor)
        self._send.clicked.connect(self._send_or_stop)
        self._input = QFrame(objectName="chatInput")
        row = QHBoxLayout(self._input)
        row.setContentsMargins(10, 5, 5, 5)
        row.setSpacing(6)
        row.addWidget(self._prompt, 1)
        row.addWidget(self._send, 0, Qt.AlignmentFlag.AlignBottom)
        caption = QLabel(
            "AI can make mistakes. Check the cited pages.",
            objectName="chatCaption",
            alignment=Qt.AlignmentFlag.AlignCenter,
        )
        caption.setWordWrap(True)
        _smaller(caption)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(header)
        layout.addWidget(self._stack, 1)
        layout.addWidget(self._input)
        layout.addWidget(caption)

        current_theme().changed.connect(self._apply_theme)
        self._apply_theme()
        self._update_state()

    # Public API

    @property
    def streaming(self) -> bool:
        """Whether an answer about the current document is being written."""
        conversation = self._current()
        return conversation is not None and conversation.stream is not None

    def set_document(self, info: DocumentInfo | None) -> None:
        """Show the conversation about ``info`` (each document keeps its own), or none.

        Calling it again with changed info, e.g. after pages were edited, rereads the text.
        """
        self._info = info
        if info is not None:
            conversation = self._conversations.get(info.doc_id)
            if conversation is None:
                view = _ConversationView()
                self._stack.addWidget(view)
                self._conversations[info.doc_id] = _Conversation(info, view)
            elif conversation.info != info:
                conversation.info = info
                self._texts.pop(info.doc_id, None)
        self._update_state()

    def set_current_page(self, index: int) -> None:
        """Tell the panel which zero-based page of the current document the reader is on."""
        if conversation := self._current():
            conversation.page = index

    def ask(self, text: str, *, selection: str | None = None) -> None:
        """Ask about the current document, e.g. "Explain this" with the selected text."""
        if self.streaming:
            self.stop()
        self._send_question(text.strip(), selection)

    def stop(self) -> None:
        """Stop the answer being written for the current document, keeping what arrived."""
        conversation = self._current()
        if conversation is None or conversation.stream is None:
            return
        conversation.stream.cancel()
        reply = conversation.reply
        reply.finish()
        if answer := reply.text():
            conversation.remember(answer)
        else:
            reply.set_status("Stopped.")
        self._end(conversation)

    def new_chat(self) -> None:
        """Start the current document's conversation over."""
        conversation = self._current()
        if conversation is None:
            return
        self.stop()
        conversation.view.clear()
        conversation.history.clear()
        self._update_state()
        self._prompt.setFocus()

    def document_edited(self, doc_id: int) -> None:
        """The document's content changed: read its text again before the next answer."""
        self._texts.pop(doc_id, None)

    def forget_document(self, doc_id: int) -> None:
        """Drop the conversation and cached text of a document that was closed."""
        self._texts.pop(doc_id, None)
        conversation = self._conversations.pop(doc_id, None)
        if conversation is None:
            return
        if conversation.stream is not None:
            conversation.stream.cancel()
        self._stack.removeWidget(conversation.view)
        conversation.view.deleteLater()
        if self._info is not None and self._info.doc_id == doc_id:
            self._info = None
        self._update_state()

    def show_settings(self) -> None:
        """Open AI settings, then pick up changed keys and addresses."""
        dialog = AISettingsDialog(self._store, self)
        dialog.exec()
        dialog.deleteLater()
        self.refresh_providers()

    def refresh_providers(self) -> None:
        """Re-read keys and addresses, then list each provider's models in the background."""
        self._providers = list(self._factory(self._store))
        self._models = {}
        self._problems = {}
        self._listing += 1
        for provider in self._providers:
            run_in_background(provider.list_models, partial(self._listed, self._listing, provider))
        self._fill_picker()

    # Asking

    def _submit(self) -> None:
        text = self._prompt.toPlainText().strip()
        if not self.streaming and text and self._send_question(text, None):
            self._prompt.clear()

    def _send_or_stop(self) -> None:
        if self.streaming:
            self.stop()
        else:
            self._submit()

    def _send_question(self, text: str, selection: str | None) -> bool:
        conversation = self._current()
        if not text or conversation is None:
            return False
        if self._providers is None:
            self.refresh_providers()
        choice = self._choice()
        if choice is None:
            return False
        provider, model = choice
        if not self._allowed(conversation, provider):
            return False
        self._start(conversation, provider, model, text, selection)
        return True

    def _start(
        self,
        conversation: "_Conversation",
        provider: ChatProvider,
        model: str,
        question: str,
        selection: str | None,
    ) -> None:
        info = conversation.info
        conversation.view.add(_aligned_right(_UserBubble(question, selection)))
        reply = _ReplyBubble(info.page_count)
        reply.link_activated.connect(self._open_link)
        conversation.view.add(reply)
        texts = self._texts.get(info.doc_id)
        reply.set_status("Reading the document…" if texts is None else "Thinking…")
        request = _Request(
            info,
            provider,
            model,
            list(conversation.history),
            question,
            selection,
            conversation.page,
        )
        stream = _Stream(
            {
                "status": reply.set_status,
                "texts": partial(self._texts.__setitem__, info.doc_id),
                "chunk": reply.append,
                "finished": partial(self._finished, conversation),
                "failed": partial(self._failed, conversation),
            },
            self,
        )
        conversation.stream, conversation.reply = stream, reply
        conversation.turn = f"> {_shorten(selection, 500)}\n\n{question}" if selection else question
        stream.start(partial(_generate, engine=self._engine, request=request, texts=texts))
        self._update_state()

    def _finished(self, conversation: "_Conversation", _payload: object) -> None:
        reply = conversation.reply
        reply.finish()
        if answer := reply.text():
            conversation.remember(answer)
        else:
            reply.set_status("No answer came back. Try again, or pick another model.")
        self._end(conversation)

    def _failed(self, conversation: "_Conversation", error: Exception) -> None:
        reply = conversation.reply
        reply.finish()
        if not reply.text():
            conversation.view.remove(reply)
        message, fixable = _describe(error)
        conversation.view.add(_ErrorBubble(message, self.show_settings if fixable else None))
        self._end(conversation)

    def _end(self, conversation: "_Conversation") -> None:
        conversation.stream = conversation.reply = None
        self._update_state()

    def _allowed(self, conversation: "_Conversation", provider: ChatProvider) -> bool:
        """Local models always; a cloud provider once per document, unless told not to ask."""
        if provider.local or provider.id in conversation.approved:
            return True
        if self._settings.value(SKIP_UPLOAD_PROMPT_KEY, False, type=bool):
            return True
        allowed, remember = self._ask_permission(provider, conversation.info)
        if allowed:
            conversation.approved.add(provider.id)
            if remember:
                self._settings.setValue(SKIP_UPLOAD_PROMPT_KEY, True)
        return allowed

    def _ask_permission(self, provider: ChatProvider, info: DocumentInfo) -> tuple[bool, bool]:
        """Ask before document text leaves the computer: (send it, don't ask again)."""
        send, cancel = QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.Cancel
        box = QMessageBox(
            QMessageBox.Icon.Question,
            "Send to the cloud?",
            f"Send text from “{Path(info.path).name}” to {provider.name}?",
            send | cancel,
            self,
        )
        box.setInformativeText(
            f"To answer, {provider.name} receives your questions and text from this document. "
            "Local models keep everything on this computer."
        )
        box.button(send).setText("Send")
        box.setDefaultButton(send)
        remember = QCheckBox("Don't ask again", box)  # parented, or Python would delete it
        box.setCheckBox(remember)
        allowed = box.exec() == send
        return allowed, remember.isChecked()

    def _open_link(self, href: str) -> None:
        if href.startswith("page:"):
            with contextlib.suppress(ValueError):
                self.page_requested.emit(int(href.removeprefix("page:")) - 1)
            return
        url = QUrl(href)
        if url.scheme() in ("http", "https", "mailto"):  # never launch local files
            QDesktopServices.openUrl(url)

    # Providers and models

    def _listed(self, listing: int, provider: ChatProvider, future: Future) -> None:
        if not shiboken6.isValid(self) or listing != self._listing:
            return
        try:
            self._models[provider.id] = future.result()
        except Exception as exc:
            if not isinstance(exc, AIError):
                log.warning("Listing %s models failed", provider.name, exc_info=exc)
            self._problems[provider.id] = exc
        self._fill_picker()

    def _fill_picker(self) -> None:
        """List every provider's models, keeping the reader's last pick when it still exists."""
        remembered = (
            str(self._settings.value(PROVIDER_KEY, "")),
            str(self._settings.value(MODEL_KEY, "")),
        )
        picker = self._picker
        picker.blockSignals(True)
        picker.clear()
        for provider in self._providers or []:
            if picker.count():
                picker.insertSeparator(picker.count())
            listed = self._models.get(provider.id)
            models = list(listed or [provider.default_model])
            waiting = listed is None and remembered[0] == provider.id and remembered[1]
            if waiting and remembered[1] not in models:
                models.insert(0, remembered[1])  # keep the last pick until the list arrives
            problem = self._problems.get(provider.id)
            for model in models:
                picker.addItem(self._label(provider, model), (provider.id, model))
                if problem is not None:
                    picker.setItemData(
                        picker.count() - 1, str(problem), Qt.ItemDataRole.ToolTipRole
                    )
        index = self._index_of(remembered)
        picker.setCurrentIndex(index if index >= 0 else self._automatic_index())
        picker.blockSignals(False)
        self._update_state()

    def _label(self, provider: ChatProvider, model: str) -> str:
        if provider.local and isinstance(self._problems.get(provider.id), SetupNeeded):
            return f"{provider.name} · not running"
        if self._models.get(provider.id) == []:
            return f"{provider.name} · no models"
        return f"{provider.name} · {model.removesuffix(':latest')}"

    def _index_of(self, choice: tuple[str, str]) -> int:
        return next(
            (i for i in range(self._picker.count()) if self._picker.itemData(i) == choice), -1
        )

    def _automatic_index(self) -> int:
        """The default model of the first provider that is still loading or has models."""
        for provider in self._providers or []:
            loading = provider.id not in self._models and provider.id not in self._problems
            if loading or self._models.get(provider.id):
                index = self._index_of((provider.id, provider.default_model))
                if index >= 0:
                    return index
        return 0

    def _picked(self, index: int) -> None:
        if data := self._picker.itemData(index):
            self._settings.setValue(PROVIDER_KEY, data[0])
            self._settings.setValue(MODEL_KEY, data[1])
        self._update_state()

    def _choice(self) -> tuple[ChatProvider, str] | None:
        data = self._picker.currentData()
        if not data:
            return None
        provider = next((p for p in self._providers or [] if p.id == data[0]), None)
        return (provider, data[1]) if provider is not None else None

    # Appearance

    def _current(self) -> "_Conversation | None":
        return self._conversations.get(self._info.doc_id) if self._info is not None else None

    def _build_empty_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(8)
        layout.addStretch(2)
        layout.addWidget(IconLabel("sparkles", 34))
        title = QLabel(
            "Ask anything about this PDF",
            objectName="chatEmptyTitle",
            alignment=Qt.AlignmentFlag.AlignCenter,
        )
        title.setWordWrap(True)
        layout.addWidget(title)
        subtitle = QLabel(
            "Answers link to the pages they come from.",
            objectName="secondary",
            alignment=Qt.AlignmentFlag.AlignCenter,
        )
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)
        layout.addSpacing(10)
        self._chips: list[QPushButton] = []
        for text in SUGGESTIONS:
            chip = QPushButton(text, objectName="chatChip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.clicked.connect(lambda _checked=False, text=text: self.ask(text))
            layout.addWidget(chip, alignment=Qt.AlignmentFlag.AlignHCenter)
            self._chips.append(chip)
        layout.addSpacing(10)
        self._notice = QLabel(objectName="chatNotice", alignment=Qt.AlignmentFlag.AlignCenter)
        self._notice.setWordWrap(True)
        self._notice_button = QPushButton("Open AI Settings…")
        self._notice_button.clicked.connect(lambda _checked=False: self.show_settings())
        layout.addWidget(self._notice)
        layout.addWidget(self._notice_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(3)
        return page

    def _update_state(self, *_args: object) -> None:
        conversation = self._current()
        streaming = conversation is not None and conversation.stream is not None
        has_document = conversation is not None
        self._prompt.setEnabled(has_document)
        for chip in self._chips:
            chip.setEnabled(has_document)
        self._new_button.setEnabled(has_document and not conversation.view.is_empty())
        self._send.setEnabled(
            streaming or (has_document and bool(self._prompt.toPlainText().strip()))
        )
        self._send.setToolTip("Stop" if streaming else "Send")
        self._send.setIcon(self._send_icons["stop" if streaming else "send"])
        if conversation is None:
            self._stack.setCurrentWidget(self._no_document)
        elif conversation.view.is_empty():
            self._stack.setCurrentWidget(self._empty)
        else:
            self._stack.setCurrentWidget(conversation.view)
        self._update_notice()

    def _update_notice(self) -> None:
        text = ""
        if choice := self._choice():
            provider = choice[0]
            if problem := self._problems.get(provider.id):
                text = str(problem)
                if provider.local:
                    text += " You can also add an API key for Claude or OpenAI."
            elif self._models.get(provider.id) == []:
                text = "No local models are installed yet. Run: ollama pull llama3"
        self._notice.setText(text)
        self._notice.setVisible(bool(text))
        self._notice_button.setVisible(bool(text))

    def _show_focus(self, focused: bool) -> None:
        self._input.setProperty("focused", focused)
        self._input.style().unpolish(self._input)
        self._input.style().polish(self._input)

    def _apply_theme(self) -> None:
        if not shiboken6.isValid(self):
            return
        theme = current_theme()
        colors = theme.colors
        red = "#ff453a" if theme.dark else "#ff3b30"
        self.setStyleSheet(
            STYLE_SHEET.substitute(
                asdict(colors),
                accent_faded=_rgba(colors.accent, 110),
                user_quote=_rgba(colors.accent_text, 205),
                error_fill=_rgba(red, 34),
                error_edge=_rgba(red, 90),
            )
        )
        self._settings_button.setIcon(theme.icon("settings"))
        self._new_button.setIcon(theme.icon("new-chat"))
        self._send_icons = {
            name: _tinted_icon(name, colors.accent_text) for name in ("send", "stop")
        }
        self._update_state()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._providers is None:
            self.refresh_providers()


@dataclass(frozen=True)
class _Request:
    """Everything the background thread needs to answer one question."""

    info: DocumentInfo
    provider: ChatProvider
    model: str
    history: list[dict[str, str]]
    question: str
    selection: str | None
    page: int


@dataclass(eq=False)
class _Conversation:
    """One document's chat: its bubbles, the turns so far and the answer being written."""

    info: DocumentInfo
    view: "_ConversationView"
    history: list[dict[str, str]] = field(default_factory=list)
    page: int = 0
    approved: set[str] = field(default_factory=set)
    """Cloud providers the reader allowed to receive this document's text."""
    stream: "_Stream | None" = None
    reply: "_ReplyBubble | None" = None
    turn: str = ""
    """The question being answered, as it goes into the history."""

    def remember(self, answer: str) -> None:
        self.history += [
            {"role": "user", "content": self.turn},
            {"role": "assistant", "content": answer},
        ]


class _Stream(QObject):
    """Runs one answer on a background thread and replays its events on the GUI thread.

    After :meth:`cancel` no more events reach the handlers.
    """

    _event = Signal(str, object)

    def __init__(self, handlers: dict[str, Callable[[object], None]], parent: QObject) -> None:
        super().__init__(parent)
        self._handlers = handlers
        self._cancelled = threading.Event()
        self._thread: threading.Thread | None = None
        self._event.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)

    def start(self, job: Callable[[Callable[[str, object], None], threading.Event], None]) -> None:
        self._thread = threading.Thread(
            target=self._run, args=(job,), name="pdfchat-chat", daemon=True
        )
        self._thread.start()

    def cancel(self) -> None:
        self._cancelled.set()

    def _run(self, job: Callable[[Callable[[str, object], None], threading.Event], None]) -> None:
        try:
            job(self._post, self._cancelled)
        except Exception as exc:
            self._post("failed", exc)
        else:
            self._post("finished", None)

    def _post(self, kind: str, payload: object) -> None:
        try:
            self._event.emit(kind, payload)
        except RuntimeError:  # the panel is gone, so stop generating
            self._cancelled.set()

    @Slot(str, object)
    def _dispatch(self, kind: str, payload: object) -> None:
        if kind in ("finished", "failed"):  # the thread's last event
            self._thread.join(1)
            self.deleteLater()
        if not self._cancelled.is_set():
            self._handlers[kind](payload)


def _generate(
    post: Callable[[str, object], None],
    cancelled: threading.Event,
    *,
    engine: EngineClient,
    request: _Request,
    texts: list[str] | None,
) -> None:
    """On a worker thread: read the document if needed, then stream the answer."""
    if texts is None:
        post("status", "Reading the document…")
        texts = _read_pages(engine, request.info)
        post("texts", texts)
    if cancelled.is_set():
        return
    post("status", "Thinking…")
    system, messages = build_messages(
        texts,
        request.history,
        request.question,
        current_page=request.page,
        selection=request.selection,
        budget_chars=LOCAL_BUDGET if request.provider.local else CLOUD_BUDGET,
    )
    chunks = request.provider.stream(messages, request.model, system=system)
    try:
        for chunk in chunks:
            if cancelled.is_set():
                return
            post("chunk", chunk)
    finally:
        if close := getattr(chunks, "close", None):
            close()


def _read_pages(engine: EngineClient, info: DocumentInfo) -> list[str]:
    """Every page's text; a page that can't be read counts as empty, unless all fail."""
    futures = [engine.page_text(info.doc_id, index) for index in range(info.page_count)]
    texts: list[str] = []
    failures: list[EngineError] = []
    for future in futures:
        try:
            texts.append(future.result(TEXT_TIMEOUT))
        except EngineError as exc:
            texts.append("")
            failures.append(exc)
    if failures and len(failures) == len(futures):
        raise failures[0]
    return texts


def _describe(error: Exception) -> tuple[str, bool]:
    """A message for a failed answer, and whether AI settings can fix it."""
    if isinstance(error, AIError):
        return str(error), isinstance(error, SetupNeeded)
    if isinstance(error, EngineError):
        return f"Couldn't read this document's text: {error}", False
    if isinstance(error, TimeoutError):
        return "Reading the document took too long. Try again.", False
    log.error("Chat failed", exc_info=error)
    return f"Something went wrong: {error}", False


class _PromptEdit(QTextEdit):
    """The question box: Enter sends, Shift+Enter starts a new line, grows to six lines."""

    submitted = Signal()
    focus_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="chatPrompt")
        self.setAcceptRichText(False)
        self.setTabChangesFocus(True)
        self.setPlaceholderText("Ask about this PDF…")
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.document().setDocumentMargin(3)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self._fit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.textCursor().insertText("\n")
            else:
                self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        self.focus_changed.emit(True)

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        self.focus_changed.emit(False)

    def _fit(self, *_args: object) -> None:
        line = self.fontMetrics().lineSpacing()
        margin = 2 * self.document().documentMargin()
        height = self.document().size().height()
        height = min(max(height, line + margin), MAX_PROMPT_LINES * line + margin)
        self.setFixedHeight(round(height) + 2 * self.frameWidth())


class _ConversationView(QScrollArea):
    """A scrolling column of bubbles that follows new text unless the reader scrolled up."""

    def __init__(self) -> None:
        super().__init__(objectName="chatScroll", widgetResizable=True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        column = QWidget(objectName="chatColumn")
        self._layout = QVBoxLayout(column)
        self._layout.setContentsMargins(0, 2, 6, 6)
        self._layout.setSpacing(10)
        self._layout.addStretch(1)
        self.setWidget(column)
        self._follow = True
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._scrolled)
        bar.rangeChanged.connect(self._grown)

    def is_empty(self) -> bool:
        return self._layout.count() <= 1

    def add(self, widget: QWidget) -> None:
        self._layout.insertWidget(self._layout.count() - 1, widget)
        self._follow = True

    def remove(self, widget: QWidget) -> None:
        self._layout.removeWidget(widget)
        widget.hide()
        widget.deleteLater()

    def clear(self) -> None:
        while self._layout.count() > 1:
            if widget := self._layout.takeAt(0).widget():
                widget.hide()
                widget.deleteLater()

    def _scrolled(self, value: int) -> None:
        self._follow = value >= self.verticalScrollBar().maximum() - 24

    def _grown(self, _minimum: int, maximum: int) -> None:
        if self._follow:
            self.verticalScrollBar().setValue(maximum)


class _UserBubble(QFrame):
    """The reader's question, in the accent colour."""

    def __init__(self, text: str, selection: str | None = None) -> None:
        super().__init__(objectName="userBubble")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)
        if selection:
            quote = _text_label(f"“{_shorten(selection, 280)}”", "userQuote")
            _smaller(quote)
            layout.addWidget(quote)
        layout.addWidget(_text_label(text, "userText"))


class _ReplyBubble(QFrame):
    """An answer on the surface colour, rendered as Markdown while it streams in."""

    link_activated = Signal(str)

    def __init__(self, page_count: int) -> None:
        super().__init__(objectName="replyBubble")
        self._page_count = page_count
        self._raw = ""
        self._status = QLabel("Thinking…", objectName="replyStatus")
        self._label = _text_label("", "replyText", rich=True)
        self._label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self._label.setOpenExternalLinks(False)
        self._label.linkActivated.connect(self.link_activated)
        self._label.hide()
        self._copy = QToolButton(objectName="bubbleAction", toolTip="Copy")
        self._copy.setIconSize(QSize(14, 14))
        self._copy.clicked.connect(self._copy_text)
        self._copy.hide()
        self._render_timer = QTimer(self, singleShot=True)
        self._render_timer.timeout.connect(self._render)
        self._copied_timer = QTimer(self, singleShot=True, interval=1500)
        self._copied_timer.timeout.connect(lambda: self._show_copy_icon("copy"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 6)
        layout.setSpacing(2)
        layout.addWidget(self._status)
        layout.addWidget(self._label)
        layout.addWidget(self._copy, alignment=Qt.AlignmentFlag.AlignLeft)
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def text(self) -> str:
        return visible_reply(self._raw)

    def append(self, chunk: str) -> None:
        """Add streamed text; redraws are coalesced, less often as the answer grows."""
        self._raw += chunk
        if not self._render_timer.isActive():
            self._render_timer.start(min(max(33, len(self._raw) // 40), 250))

    def set_status(self, text: str) -> None:
        self._status.setText(text)
        self._status.setVisible(not self.text())

    def finish(self) -> None:
        self._render_timer.stop()
        self._render()
        self._copy.setVisible(bool(self.text()))

    def _render(self) -> None:
        if not shiboken6.isValid(self):
            return
        text = self.text()
        self._status.setVisible(not text)
        self._label.setVisible(bool(text))
        if text:
            self._label.setText(render_markdown(text, self._page_count, self._label.font()))

    def _copy_text(self) -> None:
        QGuiApplication.clipboard().setText(self.text())
        self._show_copy_icon("check")
        self._copied_timer.start()

    def _show_copy_icon(self, name: str) -> None:
        self._copy.setIcon(_tinted_icon(name, current_theme().colors.secondary))

    def _restyle(self) -> None:
        if shiboken6.isValid(self):
            self._show_copy_icon("check" if self._copied_timer.isActive() else "copy")
            self._render()


class _ErrorBubble(QFrame):
    """A failed answer, tinted red, optionally with a way into AI settings."""

    def __init__(self, message: str, on_settings: Callable[[], None] | None = None) -> None:
        super().__init__(objectName="errorBubble")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(8)
        layout.addWidget(_text_label(message, "errorText"))
        if on_settings is not None:
            button = QPushButton("Open AI Settings…")
            button.clicked.connect(lambda _checked=False: on_settings())
            layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)


def _aligned_right(widget: QWidget) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addSpacing(36)
    layout.addStretch(1)
    layout.addWidget(widget)
    return row


class _Label(QLabel):
    """A label whose plain text prefers its natural line width.

    Selectable QLabels otherwise squeeze short text into a narrow, nearly square block.
    """

    def sizeHint(self) -> QSize:
        if self.textFormat() != Qt.TextFormat.PlainText:
            return super().sizeHint()
        metrics = self.fontMetrics()
        lines = self.text().splitlines()
        width = max((metrics.horizontalAdvance(line) for line in lines), default=0)
        margins = self.contentsMargins()
        width += margins.left() + margins.right() + 2 * self.margin() + 2
        return QSize(width, self.heightForWidth(width))


def _text_label(text: str, name: str, *, rich: bool = False) -> QLabel:
    label = _Label(text, objectName=name)
    label.setTextFormat(Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setMinimumWidth(1)  # a long word or URL must not widen the panel
    return label


def _tool_button(tip: str, slot: Callable[[], None]) -> QToolButton:
    button = QToolButton(objectName="chatTool", toolTip=tip)
    button.setAccessibleName(tip)
    button.setIconSize(QSize(18, 18))
    button.clicked.connect(lambda _checked=False: slot())
    return button


def _smaller(label: QLabel) -> None:
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 0.85)
    label.setFont(font)


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _rgba(color: str, alpha: int) -> str:
    value = QColor(color)
    return f"rgba({value.red()}, {value.green()}, {value.blue()}, {alpha})"


def _tinted_icon(name: str, color: str) -> QIcon:
    """A line icon drawn in ``color``, for places the theme's text-coloured icons don't suit."""
    svg = QByteArray(ICONS[name].replace("currentColor", QColor(color).name()).encode())
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(svg).render(painter)
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def _fit_to_panel(document: QTextDocument) -> None:
    """Suit Markdown to a narrow panel: modest headings, wrapped code on a soft background."""
    shade = QColor(current_theme().colors.text)
    shade.setAlpha(20)
    code_blocks, headings, code_spans = [], [], []
    block = document.begin()
    while block.isValid():
        block_format = block.blockFormat()
        if block_format.nonBreakableLines():
            code_blocks.append(block.position())
        if level := block_format.headingLevel():
            headings.append((block.position(), block.length() - 1, level))
        fragments = block.begin()
        while not fragments.atEnd():
            fragment = fragments.fragment()
            if fragment.charFormat().fontFixedPitch() and not block_format.nonBreakableLines():
                code_spans.append((fragment.position(), fragment.length()))
            fragments += 1
        block = block.next()

    cursor = QTextCursor(document)
    for position in code_blocks:
        cursor.setPosition(position)
        block_format = cursor.blockFormat()
        block_format.setNonBreakableLines(False)
        block_format.setBackground(shade)
        cursor.setBlockFormat(block_format)
    for position, length, level in headings:
        heading = QTextCharFormat()
        heading.setProperty(QTextFormat.Property.FontSizeAdjustment, 1 if level == 1 else 0)
        _select(cursor, position, length)
        cursor.mergeCharFormat(heading)
    for position, length in code_spans:
        code = QTextCharFormat()
        code.setBackground(shade)
        _select(cursor, position, length)
        cursor.mergeCharFormat(code)


def _select(cursor: QTextCursor, position: int, length: int) -> None:
    cursor.setPosition(position)
    cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
