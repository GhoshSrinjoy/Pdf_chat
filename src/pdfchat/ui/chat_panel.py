"""The inspector's Chat tab: ask about the open PDF and get answers that cite its pages."""

import contextlib
import logging
import math
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from string import Template

import shiboken6
from PySide6.QtCore import (
    QByteArray,
    QMimeData,
    QObject,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFocusEvent,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QIcon,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QShowEvent,
    QTextOption,
    QWheelEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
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
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QTextBrowser,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.ai import AIError
from pdfchat.core.ai.auth import USAGE_URL, ChatGPTAuth
from pdfchat.core.ai.context import CLOUD_BUDGET, LOCAL_BUDGET, build_messages
from pdfchat.core.ai.providers import ChatProvider, SetupNeeded, UsageLimitReached
from pdfchat.core.ai.secrets import KeyStore
from pdfchat.core.engine import DocumentInfo, EngineError
from pdfchat.core.worker import EngineClient
from pdfchat.ui import chat_render
from pdfchat.ui.ai_settings import (
    SKIP_UPLOAD_PROMPT_KEY,
    AISettingsDialog,
    configured_providers,
    run_in_background,
)
from pdfchat.ui.chat_render import RenderStyle, render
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
SIDE_MARGIN = 16
"""Space between the panel's edges and the conversation."""
BUBBLE_WIDTH = 0.85
"""The widest a question bubble gets, as a share of the conversation's width."""
BUBBLE_RADIUS = 17.0
CHATGPT = "chatgpt"
"""The id of the provider that uses the reader's ChatGPT plan."""

_THINKING = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL)

STYLE_SHEET = Template("""
QComboBox#chatModel {
    background: transparent; color: $text; border: none; border-radius: 8px;
    padding: 5px 8px; font-weight: 600;
}
QComboBox#chatModel:hover, QComboBox#chatModel:on { background: $hover; }
QComboBox#chatModel::drop-down { width: 0px; border: none; }
QComboBox#chatModel::down-arrow { image: none; width: 0px; height: 0px; }
QComboBox#chatModel QAbstractItemView {
    background: $surface; color: $text; border: 1px solid $separator; padding: 4px;
    outline: none; selection-background-color: $accent; selection-color: $accent_text;
}
QToolButton#chatTool { background: transparent; border: none; border-radius: 8px; padding: 5px; }
QToolButton#chatTool:hover { background: $hover; }
QToolButton#chatTool:pressed { background: $pressed; }
QScrollArea#chatScroll, QWidget#chatColumn { background: transparent; }
QTextBrowser#userText, QTextBrowser#userQuote, QTextBrowser#replyText, QTextBrowser#errorText {
    background: transparent; border: none; color: $text;
    selection-background-color: $selection; selection-color: $text;
}
QTextBrowser#userQuote { color: $secondary; }
QFrame#userBubble { background: transparent; border: none; }
QFrame#replyBubble { background: transparent; border: none; }
QLabel#replyStatus { color: $secondary; }
QFrame#errorBubble { background: $error_fill; border: 1px solid $error_edge; border-radius: 14px; }
QToolButton#bubbleAction {
    background: transparent; border: none; border-radius: 6px; padding: 4px;
}
QToolButton#bubbleAction:hover { background: $hover; }
QPushButton#errorAction {
    background: $accent; color: $accent_text; border: none; border-radius: 8px;
    padding: 6px 14px; font-weight: 600;
}
QPushButton#errorAction:hover { background: $accent_hover; }
QLabel#chatEmptyTitle { color: $text; font-size: 13pt; font-weight: 600; }
QLabel#chatNotice, QLabel#chatCaption, QLabel#chatPlan { color: $secondary; }
QPushButton#chatgptButton {
    background: $brand; color: $brand_text; border: none; border-radius: 9px;
    padding: 8px 18px; font-weight: 600;
}
QPushButton#chatgptButton:hover { background: $brand_hover; }
QPushButton#chatLink { background: transparent; border: none; color: $accent; padding: 3px 6px; }
QPushButton#chatLink:hover { text-decoration: underline; }
QPushButton#chatChip {
    background: $surface; color: $text; border: 1px solid $separator_strong;
    border-radius: 15px; padding: 6px 14px;
}
QPushButton#chatChip:hover { background: $hover_surface; }
QPushButton#chatChip:disabled { color: $secondary; }
QFrame#chatInput { background: $surface; border: 1px solid $separator_strong; border-radius: 18px; }
QFrame#chatInput[focused="true"] { border: 1px solid $accent; }
QTextEdit#chatPrompt {
    background: transparent; color: $text; border: none; selection-background-color: $accent;
}
QToolButton#chatSend { background: $accent; border: none; border-radius: 14px; }
QToolButton#chatSend:hover { background: $accent_hover; }
QToolButton#chatSend:disabled { background: $accent_faded; }
""")


def render_markdown(text: str, page_count: int, font: QFont) -> str:
    """Rich text for a reply: Markdown with typeset math and page citations as ``page:N``
    links. The panel itself shows :func:`chat_render.render`'s document directly."""
    document = render(text, page_count, RenderStyle.from_theme(font))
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
        self._warmed_up = False
        self._signed_out = True  # no ChatGPT account, as of the last provider refresh

        self._picker = _ModelPicker()
        self._picker.activated.connect(self._picked)
        self._settings_button = _tool_button("AI settings", self.show_settings)
        self._new_button = _tool_button("New chat", self.new_chat)
        header = QHBoxLayout()
        header.setContentsMargins(SIDE_MARGIN - 8, 8, SIDE_MARGIN - 6, 4)
        header.setSpacing(2)
        header.addWidget(self._picker)
        header.addStretch(1)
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
        row.setContentsMargins(14, 4, 5, 4)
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
        self._plan = QLabel(objectName="chatPlan", alignment=Qt.AlignmentFlag.AlignCenter)
        self._plan.setWordWrap(True)
        self._plan.setTextFormat(Qt.TextFormat.RichText)
        self._plan.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self._plan.linkActivated.connect(self._open_link)
        self._plan.setToolTip(USAGE_URL)
        self._plan.hide()
        _smaller(self._plan)
        composer = QVBoxLayout()
        composer.setContentsMargins(SIDE_MARGIN - 4, 6, SIDE_MARGIN - 4, 8)
        composer.setSpacing(5)
        composer.addWidget(self._input)
        composer.addWidget(self._plan)
        composer.addWidget(caption)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(header)
        layout.addWidget(self._stack, 1)
        layout.addLayout(composer)

        current_theme().changed.connect(self._apply_theme)
        from pdfchat.ui.addons import addon_events

        addon_events().changed.connect(self._addon_changed)  # e.g. a local model was downloaded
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

    def _addon_changed(self, _addon_id: str) -> None:
        if self._providers is not None:  # once providers were first loaded
            self.refresh_providers()

    def show_local_models(self) -> None:
        """Open the Add-ons dialog at the built-in local model, then pick up new models."""
        from pdfchat.ui.addons import AddonsDialog

        dialog = AddonsDialog(self, focus="local-ai")
        dialog.exec()
        dialog.deleteLater()
        self.refresh_providers()

    def show_settings(self) -> None:
        """Open AI settings, then pick up changed keys and addresses."""
        dialog = AISettingsDialog(self._store, self)
        dialog.exec()
        dialog.deleteLater()
        self.refresh_providers()

    def refresh_providers(self) -> None:
        """Re-read keys and addresses, then list each provider's models in the background."""
        self._providers = list(self._factory(self._store))
        self._signed_out = self._chatgpt_account() is None
        self._models = {}
        self._problems = {}
        self._listing += 1
        for provider in self._providers:
            run_in_background(provider.list_models, partial(self._listed, self._listing, provider))
        self._fill_picker()

    def _continue_with_chatgpt(self) -> None:
        """Sign in with ChatGPT through AI settings, then pick up the new provider."""
        dialog = AISettingsDialog(self._store, self)
        dialog.start_chatgpt_sign_in()
        dialog.exec()
        dialog.deleteLater()
        self.refresh_providers()

    def _chatgpt_account(self) -> object | None:
        try:
            return ChatGPTAuth(self._store).account()
        except Exception as exc:  # an unreadable sign-in counts as none
            log.warning("Couldn't read the ChatGPT sign-in", exc_info=exc)
            return None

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
        conversation.view.add(_UserRow(_UserBubble(question, selection)))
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
        action = None
        if isinstance(error, UsageLimitReached):
            action = ("Manage usage", partial(self._open_link, error.manage_url))
        bubble = _ErrorBubble(message, self.show_settings if fixable else None, action)
        conversation.view.add(bubble)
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
        picker.updateGeometry()
        self._update_state()

    def _label(self, provider: ChatProvider, model: str) -> str:
        if provider.local and isinstance(self._problems.get(provider.id), SetupNeeded):
            return f"{provider.name} · not running"
        if self._models.get(provider.id) == []:
            return f"{provider.name} · no models"
        label = getattr(provider, "label", None)  # e.g. ChatGPT's "GPT-6.1 Sol"
        name = label(model) if callable(label) else model.removesuffix(":latest")
        return f"{provider.name} · {name}"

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
        layout.setContentsMargins(SIDE_MARGIN, 0, SIDE_MARGIN, 0)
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
        # With no model to answer: ChatGPT's own button (black or white, as OpenAI asks),
        # then the other ways to get one, which AI settings explains.
        self._chatgpt_button = QPushButton("Continue with ChatGPT", objectName="chatgptButton")
        self._chatgpt_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chatgpt_button.clicked.connect(lambda _checked=False: self._continue_with_chatgpt())
        self._setup = QWidget()
        setup = QVBoxLayout(self._setup)
        setup.setContentsMargins(0, 2, 0, 0)
        setup.setSpacing(0)
        for text, action in (
            ("Download a local model", "show_local_models"),
            ("More ways to sign in", "show_settings"),
        ):
            link = QPushButton(text, objectName="chatLink")
            link.setCursor(Qt.CursorShape.PointingHandCursor)
            link.clicked.connect(lambda _checked=False, action=action: getattr(self, action)())
            setup.addWidget(link, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(2)
        layout.addWidget(self._chatgpt_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self._setup)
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
        choice = self._choice()
        if choice is not None:
            provider = choice[0]
            if problem := self._problems.get(provider.id):
                text = str(problem)
                if provider.local:
                    others = "sign in with ChatGPT, or add" if self._signed_out else "add"
                    text += f" You can also {others} an API key for Claude or OpenAI."
            elif self._models.get(provider.id) == []:
                text = (
                    "Ollama has no models yet. Download one in Ollama, or download a built-in "
                    "local model."
                )
        stuck = self._no_usable_model()
        self._notice.setText(text)
        self._notice.setVisible(bool(text))
        self._notice_button.setVisible(bool(text) and not stuck)
        self._chatgpt_button.setVisible(stuck and self._signed_out)
        self._setup.setVisible(stuck)
        self._plan.setVisible(choice is not None and choice[0].id == CHATGPT)

    def _no_usable_model(self) -> bool:
        """Whether every provider failed or has no models, once they have all answered."""
        if self._providers is None:
            return False
        return all(
            provider.id in self._problems or self._models.get(provider.id) == []
            for provider in self._providers
        )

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
        # ChatGPT's sign-in button comes in black or white only.
        brand = (
            ("#ffffff", "#0d0d0d", "#e3e3e3") if theme.dark else ("#0d0d0d", "#ffffff", "#333333")
        )
        self.setStyleSheet(
            STYLE_SHEET.substitute(
                asdict(colors),
                accent_faded=_rgba(colors.accent, 110),
                selection=_rgba(colors.accent, 90 if theme.dark else 70),
                error_fill=_rgba(red, 34),
                error_edge=_rgba(red, 90),
                brand=brand[0],
                brand_text=brand[1],
                brand_hover=brand[2],
            )
        )
        link = f'<a href="{USAGE_URL}" style="color: {colors.accent}; text-decoration: none">'
        self._plan.setText(f"Using your ChatGPT plan · {link}Manage usage</a>")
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
        if not self._warmed_up:  # load the math typesetter before the first formula arrives
            self._warmed_up = True
            threading.Thread(target=chat_render.warm_up, name="pdfchat-math", daemon=True).start()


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


class _ModelPicker(QComboBox):
    """The model menu, drawn as its name and a small chevron like a macOS pop-up button."""

    def __init__(self) -> None:
        super().__init__(objectName="chatModel")
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(4)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.setToolTip("Model")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.currentIndexChanged.connect(self.updateGeometry)

    def sizeHint(self) -> QSize:
        width = self.fontMetrics().horizontalAdvance(self.currentText())
        return QSize(width + 34, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(72, super().minimumSizeHint().height())

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = ""
        option.currentIcon = QIcon()
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        area = self.rect().adjusted(8, 0, -8, 0)
        metrics = self.fontMetrics()
        text = metrics.elidedText(
            self.currentText(), Qt.TextElideMode.ElideRight, area.width() - 14
        )
        painter.setPen(self.palette().color(QPalette.ColorRole.Text))
        painter.drawText(area, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        x = area.left() + metrics.horizontalAdvance(text) + 6
        y = self.rect().center().y() + 0.5
        pen = QPen(QColor(current_theme().colors.secondary), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        chevron = QPainterPath(QPointF(x, y - 2))
        chevron.lineTo(x + 3.5, y + 1.5)
        chevron.lineTo(x + 7, y - 2)
        painter.drawPath(chevron)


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
        self.document().setDocumentMargin(4)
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
    """A scrolling column of messages that follows new text unless the reader scrolled up."""

    def __init__(self) -> None:
        super().__init__(objectName="chatScroll", widgetResizable=True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        column = QWidget(objectName="chatColumn")
        self._layout = QVBoxLayout(column)
        self._layout.setContentsMargins(SIDE_MARGIN, 10, SIDE_MARGIN, 16)
        self._layout.setSpacing(18)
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
        # The scroll bar takes its width out of the right margin, so text never reflows.
        bar = self.verticalScrollBar().sizeHint().width()
        right = max(4, SIDE_MARGIN - bar) if maximum > 0 else SIDE_MARGIN
        margins = self._layout.contentsMargins()
        if margins.right() != right:
            margins.setRight(right)
            self._layout.setContentsMargins(margins)
        if self._follow:
            self.verticalScrollBar().setValue(maximum)


class _TextView(QTextBrowser):
    """Selectable text that wraps anywhere, even inside long words and URLs, and is exactly as
    tall as its content: the conversation scrolls, never the text."""

    def __init__(self, name: str) -> None:
        super().__init__(objectName=name)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setOpenLinks(False)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.viewport().setAutoFillBackground(False)
        self.document().setDocumentMargin(0)
        self._style: RenderStyle | None = None
        self._decorations: list[chat_render.Decoration] | None = None
        self._natural = 0
        self._watched: QObject | None = None
        self._watch()

    def show_markdown(self, text: str, page_count: int, style: RenderStyle) -> None:
        """Render ``text`` as Markdown with typeset math and page links."""
        document = render(text, page_count, style)
        self._style = style
        self.setFont(style.font)  # a QTextEdit gives its document the widget's font
        document.setParent(self)
        old = self.document()
        ours = old.parent() is self  # the first one belongs to Qt, which deletes it itself
        self.setDocument(document)
        if ours:
            old.deleteLater()
        self._watch()
        self._fit()

    def show_plain(self, text: str) -> None:
        self._style = None
        self.setPlainText(text)
        self.document().setDocumentMargin(0)
        metrics = QFontMetricsF(self.font())
        widest = max((metrics.horizontalAdvance(line) for line in text.splitlines()), default=0)
        self._natural = math.ceil(widest) + 2
        self.updateGeometry()
        self._fit()

    def natural_width(self) -> int:
        """The width plain text needs without wrapping."""
        return self._natural

    def sizeHint(self) -> QSize:
        return QSize(self._natural or super().sizeHint().width(), self.height())

    def minimumSizeHint(self) -> QSize:
        return QSize(24, self.height())

    def createMimeDataFromSelection(self) -> QMimeData:
        """Copy formulas as their TeX and citations as written, not as pictures."""
        cursor = self.textCursor()
        data = QMimeData()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        data.setText(chat_render.document_text(self.document(), start, end))
        return data

    def wheelEvent(self, event: QWheelEvent) -> None:
        """Scroll the conversation instead: this view is never taller than its text."""
        area = self.parentWidget()
        while area is not None and not isinstance(area, QScrollArea):
            area = area.parentWidget()
        if area is None:
            event.ignore()
            return
        QApplication.sendEvent(area.viewport(), event)
        event.accept()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._decorations = None

    def paintEvent(self, event: QPaintEvent) -> None:
        if self._style is not None:
            if self._decorations is None:
                self._decorations = chat_render.decorations(self.document())
            if self._decorations:
                painter = QPainter(self.viewport())
                painter.translate(
                    -self.horizontalScrollBar().value(), -self.verticalScrollBar().value()
                )
                chat_render.paint_decorations(
                    painter, self._decorations, self._style, QRectF(event.rect())
                )
                painter.end()
        super().paintEvent(event)

    def _watch(self) -> None:
        layout = self.document().documentLayout()
        if layout is not self._watched:
            self._watched = layout
            layout.documentSizeChanged.connect(self._fit)

    def _fit(self, *_args: object) -> None:
        if not shiboken6.isValid(self):
            return
        self._decorations = None
        height = math.ceil(self.document().size().height())
        if self.minimumHeight() != height or self.maximumHeight() != height:
            self.setFixedHeight(height)


class _UserBubble(QFrame):
    """The reader's question in a rounded bubble, as wide as its text."""

    def __init__(self, text: str, selection: str | None = None) -> None:
        super().__init__(objectName="userBubble")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(13, 8, 13, 8)
        layout.setSpacing(4)
        self._views: list[_TextView] = []
        if selection:
            quote = _TextView("userQuote")
            _smaller(quote)
            quote.show_plain(f"“{_shorten(selection, 280)}”")
            self._views.append(quote)
        question = _TextView("userText")
        question.show_plain(text)
        self._views.append(question)
        for view in self._views:
            layout.addWidget(view)

    def paintEvent(self, _event: QPaintEvent) -> None:
        # Painted here: a style sheet drops the rounding of a one-line bubble altogether.
        theme = current_theme()
        fill = QColor(255, 255, 255, 20) if theme.dark else QColor(theme.colors.surface)
        rect = QRectF(self.rect())
        radius = min(BUBBLE_RADIUS, rect.height() / 2)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, radius, radius)


class _UserRow(QWidget):
    """Holds a question bubble at the right, taking at most 85% of the conversation's width."""

    def __init__(self, bubble: _UserBubble) -> None:
        super().__init__()
        self._bubble = bubble
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addStretch(1)
        layout.addWidget(bubble)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._bubble.setMaximumWidth(max(48, round(self.width() * BUBBLE_WIDTH)))


class _ReplyBubble(QFrame):
    """An answer as clean full-width text: Markdown with typeset math, rendered as it streams
    in, with a copy button once it is complete."""

    link_activated = Signal(str)

    def __init__(self, page_count: int) -> None:
        super().__init__(objectName="replyBubble")
        self._page_count = page_count
        self._raw = ""
        self._shown: str | None = None
        self._style: RenderStyle | None = None
        self._status = QLabel("Thinking…", objectName="replyStatus")
        self._status.setWordWrap(True)
        self._view = _TextView("replyText")
        self._view.anchorClicked.connect(lambda url: self.link_activated.emit(url.toString()))
        self._view.hide()
        self._copy = QToolButton(objectName="bubbleAction", toolTip="Copy")
        self._copy.setIconSize(QSize(15, 15))
        self._copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy.clicked.connect(self._copy_text)
        self._copy.hide()
        self._render_timer = QTimer(self, singleShot=True)
        self._render_timer.timeout.connect(self._render)
        self._copied_timer = QTimer(self, singleShot=True, interval=1500)
        self._copied_timer.timeout.connect(lambda: self._show_copy_icon("copy"))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self._status)
        layout.addWidget(self._view)
        layout.addWidget(self._copy, alignment=Qt.AlignmentFlag.AlignLeft)
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def text(self) -> str:
        return visible_reply(self._raw)

    def append(self, chunk: str) -> None:
        """Add streamed text; redraws are coalesced, less often as the answer grows."""
        self._raw += chunk
        if not self._render_timer.isActive():
            self._render_timer.start(min(max(40, len(self._raw) // 40), 250))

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
        if not text:
            self._view.hide()
            return
        if self._view.isHidden():
            self._view.show()
            self.layout().activate()  # lay the text out at its real width from the start
        if text != self._shown:
            self._shown = text
            self._view.show_markdown(text, self._page_count, self._style)

    def _copy_text(self) -> None:
        QGuiApplication.clipboard().setText(self.text())
        self._show_copy_icon("check")
        self._copied_timer.start()

    def _show_copy_icon(self, name: str) -> None:
        self._copy.setIcon(_tinted_icon(name, current_theme().colors.secondary))

    def _restyle(self) -> None:
        if shiboken6.isValid(self):
            self._style = RenderStyle.from_theme(QGuiApplication.font())
            self._show_copy_icon("check" if self._copied_timer.isActive() else "copy")
            self._shown = None
            self._render()


class _ErrorBubble(QFrame):
    """A failed answer, tinted red, optionally with a way into AI settings and a main
    action, such as reviewing a usage limit."""

    def __init__(
        self,
        message: str,
        on_settings: Callable[[], None] | None = None,
        action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        super().__init__(objectName="errorBubble")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        text = _TextView("errorText")
        text.show_plain(message)
        layout.addWidget(text)
        if action is not None:
            label, slot = action
            button = QPushButton(label, objectName="errorAction")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _checked=False: slot())
            layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)
        if on_settings is not None:
            button = QPushButton("Open AI Settings…")
            button.clicked.connect(lambda _checked=False: on_settings())
            layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)


def _tool_button(tip: str, slot: Callable[[], None]) -> QToolButton:
    button = QToolButton(objectName="chatTool", toolTip=tip)
    button.setAccessibleName(tip)
    button.setIconSize(QSize(18, 18))
    button.clicked.connect(lambda _checked=False: slot())
    return button


def _smaller(widget: QWidget) -> None:
    font = widget.font()
    font.setPointSizeF(font.pointSizeF() * 0.85)
    widget.setFont(font)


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
