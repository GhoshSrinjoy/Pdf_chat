"""The main window: the tools pane, document tabs, the right-hand panels and the start screen.

It also implements :class:`pdfchat.ui.tools.ToolHost`, the interface tools use to reach the
document, the page view and the engine.
"""

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path

import PySide6
import shiboken6
from PySide6.QtCore import QSettings, QSize, QStringListModel, Qt, QTimer, QUrl, Signal, qVersion
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabBar,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat import APP_NAME, SOURCE_URL, __version__
from pdfchat.core.engine import DocumentInfo, EngineError, InvalidPassword, PasswordRequired, Rect
from pdfchat.core.engine.types import EditResult, SearchHit
from pdfchat.core.paths import log_dir
from pdfchat.core.worker import EngineClient
from pdfchat.ui.document_area import DocumentArea, display_menu
from pdfchat.ui.futures import on_done
from pdfchat.ui.page_view import PAGE_COLORS, PageView
from pdfchat.ui.preferences import PreferencesDialog, preference
from pdfchat.ui.recovery import Recovery
from pdfchat.ui.right_rail import RAIL, RightRail
from pdfchat.ui.settings import (
    add_recent_file,
    clear_recent_files,
    last_position,
    recent_files,
    remember_position,
    save_session,
    session_files,
)
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolPanel, ToolSpec, discover
from pdfchat.ui.tools_hub import ToolPane, ToolsHub
from pdfchat.ui.widgets import EmptyState, Toast, placeholder

log = logging.getLogger(__name__)

IS_MAC = sys.platform == "darwin"
AUTOSAVE_MS = 60_000
SCAN_CHECK_MAX_PAGES = 300
"""Larger documents aren't checked for scanned pages when they open, to keep opening quick."""
LAZY_PANELS = {"chat"}
"""Panels created when first opened: the chat panel loads the keychain and HTTP libraries."""
AUTOSAVE_MAX_BYTES = 300 * 1024 * 1024
VIEW_TOOLS = (
    ("V", "select", "Select Tool"),
    ("H", "highlight", "Highlight Tool"),
    ("U", "underline", "Underline Tool"),
    ("N", "note", "Note Tool"),
    ("D", "ink", "Draw Tool"),
    ("T", "freetext", "Text Box Tool"),
    ("E", "eraser", "Eraser Tool"),
)


SHOW_IN_FOLDER = {"darwin": "Show in Finder", "win32": "Show in File Explorer"}.get(
    sys.platform, "Show in Folder"
)


def is_pdf_path(path: str) -> bool:
    return path.lower().endswith(".pdf")


def _small(path: str) -> bool:
    """Whether a file is small enough to copy aside every minute without slowing the engine."""
    try:
        return os.path.getsize(path) <= AUTOSAVE_MAX_BYTES
    except OSError:
        return True


def show_in_folder(path: str) -> None:
    """Open the file's folder with the file selected, where the system allows it."""
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))


class MainWindow(QMainWindow):
    document_opened = Signal(object)
    """Emitted with the new DocumentArea once a document has opened."""
    open_failed = Signal(str, str)
    """Emitted with the path and an error message when a document can't be opened."""

    def __init__(
        self, engine: EngineClient, settings: QSettings, *, interactive: bool = True
    ) -> None:
        """``interactive=False`` never shows modal dialogs (used by the self-test)."""
        super().__init__()
        self.engine = engine
        self.settings = settings
        self.interactive = interactive
        self._opening: set[str] = set()
        self._theme = current_theme()
        self._theme.set_mode(str(preference(settings, "appearance/theme")))
        self._workspace: tuple[ToolSpec, ToolPanel] | None = None
        self._read_mode = False
        self._chrome: list[bool] = []
        self._presenting: DocumentArea | None = None
        self._was_maximized = False
        self._recovery = Recovery()
        self._autosave_timer = QTimer(self, interval=AUTOSAVE_MS)
        self._autosave_timer.timeout.connect(self.autosave)
        self._autosave_timer.start()
        self._background: set[str] = set()
        """Documents to open without bringing their tab to the front (session restore)."""

        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)
        self.resize(1360, 880)
        self.setUnifiedTitleAndToolBarOnMac(True)

        self._tabs = QTabWidget(documentMode=True, movable=True)
        self._tabs.setTabBarAutoHide(True)
        self._tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._tabs.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tabs.tabBar().customContextMenuRequested.connect(self._tab_menu)
        self._tabs.currentChanged.connect(self._current_changed)
        self._empty = EmptyState(self.open_dialog, lambda path: self.open_paths([path]))
        self._center = QStackedWidget()
        self._center.addWidget(self._empty)
        self._center.addWidget(self._tabs)
        self._toast = Toast(self._center)

        self._hub = ToolsHub(discover())
        self._hub.tool_activated.connect(self.activate_tool)
        self._tool_pane = ToolPane(self._hub)
        self._tool_pane.back_requested.connect(self.show_tools_hub)
        self._tool_pane.close_requested.connect(lambda: self._tool_pane.hide())
        self._right_stack = QStackedWidget()
        self._right = QFrame(objectName="panel")
        right_layout = QVBoxLayout(self._right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self._right_stack)
        self._rail = RightRail()
        self._rail.panel_toggled.connect(self.show_panel)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.addWidget(self._tool_pane)
        self._splitter.addWidget(self._center)
        self._splitter.addWidget(self._right)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([270, 800, 360])
        central = QWidget()
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._splitter, 1)
        central_layout.addWidget(self._rail)
        self.setCentralWidget(central)

        self._create_panels()
        self._create_actions()
        self._create_menus()
        self._create_toolbar()
        self._restore_layout()
        self._theme.changed.connect(self._refresh_icons)
        self._refresh_icons()
        self._refresh_recent()
        self._current_changed()

    # Documents

    def current_area(self) -> DocumentArea | None:
        widget = self._tabs.currentWidget()
        return widget if isinstance(widget, DocumentArea) else None

    def areas(self) -> list[DocumentArea]:
        return [self._tabs.widget(i) for i in range(self._tabs.count())]

    def open_dialog(self) -> None:
        start = str(self.settings.value("lastFolder", str(Path.home())))
        if not Path(start).is_dir():
            start = str(Path.home())
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open PDF", start, "PDF files (*.pdf *.PDF);;All files (*)"
        )
        if paths:
            self.settings.setValue("lastFolder", str(Path(paths[0]).parent))
            self.open_paths(paths)

    def open_paths(self, paths: list[str]) -> None:
        """Open each path (or switch to it) and bring the window to the front."""
        for path in paths:
            self.open_path(path)
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def autosave(self) -> None:
        """Keep a recovery copy of each document with unsaved changes."""
        for area in self.areas():
            if area.state.dirty and area.autosaved is not area.state and _small(area.info.path):
                state, doc_id = area.state, area.info.doc_id
                path = str(self._recovery.copy_path(doc_id))
                future = self.engine.run(doc_id, "recovery.save_copy", path=path)
                on_done(future, lambda done, a=area, s=state: self._autosaved(done, a, s))

    def _autosaved(self, future: Future, area: DocumentArea, state: object) -> None:
        if future.exception() is None and shiboken6.isValid(area) and area.state.dirty:
            area.autosaved = state
            self._recovery.saved(area.info.doc_id, area.info.path)

    def offer_recovery(self) -> None:
        """After a crash, offer the unsaved changes kept aside, one document at a time."""
        for copy in self._recovery.left_behind():
            name = Path(copy.original).name or "a document"
            when = time.strftime("%H:%M on %d %B", time.localtime(copy.saved))
            if not self.interactive:
                return
            answer = QMessageBox.question(
                self,
                "Recover unsaved changes?",
                f"{APP_NAME} closed before your changes to {name} were saved.\n\n"
                f"Open the changes kept at {when}?",
                QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Discard,
            )
            if answer == QMessageBox.StandardButton.Open:
                self.open_paths([str(self._recovery.keep(copy))])
                self.show_message(f"Recovered {name}. Use Save As to keep it.")
            else:
                self._recovery.forget(copy)

    def restore_session(self) -> None:
        """Reopen the documents that were open when the app last quit, in the same order,
        with the one that was in front in front again."""
        if not preference(self.settings, "session/restore"):
            return
        files, current = session_files(self.settings)
        files = [path for path in files if os.path.isfile(path)]
        front = os.path.normcase(current)
        self._background.update(
            os.path.normcase(os.path.abspath(path))
            for path in files
            if os.path.normcase(path) != front
        )
        for path in files:
            self.open_path(path)

    def open_path(self, path: str, password: str | None = None) -> None:
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        for index, area in enumerate(self.areas()):
            if os.path.normcase(area.info.path) == key:
                self._tabs.setCurrentIndex(index)
                return
        if key in self._opening and password is None:
            return
        self._opening.add(key)
        on_done(self.engine.open(path, password), lambda done: self._opened(done, path))

    def close_tab(self, index: int) -> bool:
        area = self._tabs.widget(index)
        if not isinstance(area, DocumentArea) or not self._confirm_close(area):
            return False
        remember_position(self.settings, area.info.path, area.position())
        self._recovery.discard(area.info.doc_id)
        self._tabs.removeTab(index)
        self.engine.close_document(area.info.doc_id)
        if hasattr(chat := self._panels.get("chat"), "forget_document"):
            chat.forget_document(area.info.doc_id)
        area.deleteLater()
        if not self._tabs.count():
            self._center.setCurrentWidget(self._empty)
            self._current_changed()
        return True

    def _tab_menu(self, position) -> None:
        bar = self._tabs.tabBar()
        index = bar.tabAt(position)
        area = self._tabs.widget(index)
        if not isinstance(area, DocumentArea):
            return
        menu = QMenu(self)
        menu.addAction("Close", lambda: self.close_tab(self._tabs.indexOf(area)))
        others = menu.addAction("Close Others", lambda: self._close_others(area))
        others.setEnabled(self._tabs.count() > 1)
        right = menu.addAction("Close Tabs to the Right", lambda: self._close_right_of(area))
        right.setEnabled(index < self._tabs.count() - 1)
        menu.addSeparator()
        menu.addAction(SHOW_IN_FOLDER, lambda: show_in_folder(area.info.path))
        menu.addAction(
            "Copy File Path", lambda: QGuiApplication.clipboard().setText(area.info.path)
        )
        menu.exec(bar.mapToGlobal(position))

    def _close_others(self, keep: DocumentArea) -> None:
        for area in self.areas():
            if area is not keep and not self.close_tab(self._tabs.indexOf(area)):
                return

    def _close_right_of(self, area: DocumentArea) -> None:
        start = self._tabs.indexOf(area) + 1
        for other in self.areas()[start:]:
            if not self.close_tab(self._tabs.indexOf(other)):
                return

    def show_shortcuts(self) -> None:
        """A list of the keyboard shortcuts, read from the window's own actions."""
        rows = []
        for item in self.actions():
            keys = ", ".join(
                sequence.toString(QKeySequence.SequenceFormat.NativeText)
                for sequence in item.shortcuts()
            )
            if keys:
                rows.append((item.text().replace("&", "").replace("…", ""), keys))
        rows += [
            ("Page down / up", "Space, Shift+Space"),
            ("First / last page", "Home, End"),
            ("Zoom", "Ctrl + mouse wheel, or pinch"),
            ("Cancel a tool, leave full screen", "Esc"),
        ]
        table = "".join(
            f"<tr><td>{name}</td><td style='padding-left:24px'><b>{keys}</b></td></tr>"
            for name, keys in sorted(set(rows))
        )
        box = QMessageBox(self)
        box.setWindowTitle("Keyboard Shortcuts")
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(f"<table>{table}</table>")
        box.exec()

    def close_current_tab(self) -> None:
        if self._tabs.count():
            self.close_tab(self._tabs.currentIndex())

    def save(self, area: DocumentArea | None = None) -> None:
        area = area or self.current_area()
        if area is not None:
            self._track_save(area, self.engine.save(area.info.doc_id))

    def save_as(self, area: DocumentArea | None = None) -> None:
        area = area or self.current_area()
        if area is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save as", area.info.path, "PDF files (*.pdf)")
        if path:
            self._track_save(area, self.engine.save(area.info.doc_id, path))

    def undo(self) -> None:
        if (area := self.current_area()) is not None and area.state.can_undo:
            self.apply_edit(self.engine.undo(area.info.doc_id))

    def redo(self) -> None:
        if (area := self.current_area()) is not None and area.state.can_redo:
            self.apply_edit(self.engine.redo(area.info.doc_id))

    def print_current(self) -> None:
        area = self.current_area()
        if area is None:
            return
        from pdfchat.ui.printing import print_document

        if error := print_document(self, self.engine, area.info, area.view.current_page()):
            self.show_error("Printing", error)

    def _opened(self, future: Future, path: str) -> None:
        self._opening.discard(os.path.normcase(path))
        if not shiboken6.isValid(self):
            return
        try:
            info = future.result()
        except PasswordRequired as exc:
            self._ask_password(path, wrong=isinstance(exc, InvalidPassword))
            return
        except EngineError as exc:
            self._report_open_failure(path, str(exc))
            return
        self._add_area(info)
        add_recent_file(self.settings, path)
        self._refresh_recent()
        if info.repaired:
            self.show_message(f"{Path(path).name} is damaged; showing a repaired copy.")

    def _add_area(self, info: DocumentInfo) -> None:
        self._close_workspace()  # a newly opened document shows in front of any workspace
        area = DocumentArea(self.engine, info, self.apply_edit)
        view = area.view
        view.current_page_changed.connect(lambda page: self._page_changed(area, page))
        view.message.connect(self.show_message)
        view.ask_ai_requested.connect(self._ask_about)
        view.signature_needed.connect(self.request_signature)
        view.history_changed.connect(self._update_actions)
        view.display_changed.connect(lambda: self._display_changed(area))
        area.tools.signature_requested.connect(self.request_signature)
        area.read_mode_requested.connect(self.toggle_read_mode)
        area.full_screen_requested.connect(self.toggle_full_screen)
        view.author = str(preference(self.settings, "comments/author"))
        colors = str(preference(self.settings, "view/pageColors"))
        if colors in PAGE_COLORS:
            view.set_page_colors(colors)
        index = self._tabs.addTab(area, Path(info.path).name)
        self._tabs.setTabToolTip(index, info.path)
        close = QToolButton(objectName="tabClose", autoRaise=True)
        close.setIconSize(QSize(12, 12))
        close.setIcon(self._theme.icon("close"))
        close.setToolTip("Close")
        close.clicked.connect(lambda: self.close_tab(self._tabs.indexOf(area)))
        self._tabs.tabBar().setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        key = os.path.normcase(info.path)
        if key not in self._background or self._tabs.count() == 1:
            self._tabs.setCurrentIndex(index)
            view.setFocus()
        self._background.discard(key)
        self._center.setCurrentWidget(self._tabs)
        if info.page_count <= SCAN_CHECK_MAX_PAGES:
            on_done(
                self.engine.run(info.doc_id, "ocr.scanned_pages"),
                lambda done: self._suggest_ocr(done, area),
            )
        position = self._new_document_view()
        if preference(self.settings, "session/positions"):
            position = last_position(self.settings, info.path) or position
        defer(lambda: shiboken6.isValid(area) and area.restore_position(position))
        self.document_opened.emit(area)

    def _suggest_ocr(self, future: Future, area: DocumentArea) -> None:
        """Offer to recognize the text of a document that is a scan."""
        if future.exception() is not None or not shiboken6.isValid(area):
            return
        scanned = future.result()
        if not scanned:
            return
        if len(scanned) == area.info.page_count:
            subject = "This document looks"
        else:
            subject = f"{len(scanned)} pages look"

        def recognize() -> None:
            self._tabs.setCurrentWidget(area)
            self.open_tool("ocr")

        area.show_notice(
            f"{subject} scanned. Recognize the text to search, select and copy it.",
            "Recognize Text",
            recognize,
        )

    def _new_document_view(self) -> dict:
        """The page layout and zoom chosen in Preferences for documents opened afresh."""
        fit = str(preference(self.settings, "view/fit"))
        return {
            "layout": str(preference(self.settings, "view/layout")),
            "continuous": bool(preference(self.settings, "view/continuous")),
            "fit": fit if fit in ("width", "page") else "custom",
            "zoom": 1.0,
        }

    def show_preferences(self) -> None:
        def ai_settings() -> None:
            if hasattr(chat := self._panel("chat"), "show_settings"):
                chat.show_settings()

        dialog = PreferencesDialog(self.settings, self, ai_settings, self.show_addons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._apply_preferences()

    def show_addons(self) -> None:
        """Optional extras that download on request, such as the text recognition engine."""
        try:
            from pdfchat.ui.addons import AddonsDialog
        except ImportError:
            self.show_message("Add-ons aren't available in this version")
            return
        AddonsDialog(self, engine=self.engine).exec()

    def _apply_preferences(self) -> None:
        self._theme.set_mode(str(preference(self.settings, "appearance/theme")))
        author = str(preference(self.settings, "comments/author"))
        colors = str(preference(self.settings, "view/pageColors"))
        for area in self.areas():
            for view in area.views():
                view.author = author
                if colors in PAGE_COLORS:
                    view.set_page_colors(colors)

    def _ask_password(self, path: str, *, wrong: bool) -> None:
        name = Path(path).name
        if not self.interactive:
            self._report_open_failure(path, "password required")
            return
        prompt = (
            f"Wrong password for {name}. Try again:"
            if wrong
            else f"{name} is password protected. Enter its password:"
        )
        password, ok = QInputDialog.getText(
            self, "Password required", prompt, QLineEdit.EchoMode.Password
        )
        if ok:
            self.open_path(path, password)

    def _report_open_failure(self, path: str, message: str) -> None:
        self.open_failed.emit(path, message)
        if self.interactive:
            QMessageBox.warning(
                self, "Can't open file", f"{Path(path).name} could not be opened.\n\n{message}"
            )

    def _track_save(self, area: DocumentArea, future: Future) -> None:
        def saved(done: Future) -> None:
            try:
                result: EditResult = done.result()
            except EngineError as exc:
                self.show_error("Couldn't save", str(exc))
                return
            if not shiboken6.isValid(area):
                return
            path = str(result.value)
            if path != area.info.path:
                area.view.info = DocumentInfo(
                    area.info.doc_id,
                    path,
                    area.info.pages,
                    area.info.metadata,
                    area.info.password_protected,
                    area.info.repaired,
                )
                add_recent_file(self.settings, path)
                self._refresh_recent()
            area.state = result.state
            if not area.state.dirty:
                self._recovery.discard(area.info.doc_id)
            self._update_area_title(area)
            self._update_actions()
            self.show_message(f"Saved {Path(path).name}")

        on_done(future, saved)

    def _confirm_close(self, area: DocumentArea) -> bool:
        if not area.state.dirty or not self.interactive:
            return True
        answer = QMessageBox.question(
            self,
            "Save changes?",
            f"Do you want to save the changes you made to {Path(area.info.path).name}?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Cancel:
            return False
        if answer == QMessageBox.StandardButton.Save:
            try:
                self.engine.save(area.info.doc_id).result(timeout=60)
            except (EngineError, TimeoutError) as exc:
                self.show_error("Couldn't save", str(exc))
                return False
        return True

    # ToolHost

    def document(self) -> DocumentInfo | None:
        area = self.current_area()
        return area.info if area is not None else None

    def current_page(self) -> int:
        area = self.current_area()
        return area.view.current_page() if area is not None else 0

    def go_to_page(self, index: int) -> None:
        if (area := self.current_area()) is not None:
            area.view.jump_to(index)

    def apply_edit(self, future: Future) -> None:
        area = self.current_area()
        on_done(future, lambda done: self._edit_done(done, area))

    def request_area(self, prompt: str, callback: Callable[[int, Rect], None]) -> None:
        if (area := self.current_area()) is not None:
            area.view.request_area(prompt, callback)

    def request_point(
        self, prompt: str, callback: Callable[[int, tuple[float, float]], None]
    ) -> None:
        if (area := self.current_area()) is not None:
            area.view.request_point(prompt, callback)

    def set_overlays(self, rects_by_page: dict[int, list[Rect]]) -> None:
        if (area := self.current_area()) is not None:
            area.view.set_overlays(rects_by_page)

    def show_message(self, text: str) -> None:
        self._toast.show_message(text)

    def show_error(self, title: str, text: str) -> None:
        if self.interactive:
            QMessageBox.warning(self, title, text)
        else:
            log.warning("%s: %s", title, text)

    def set_view_tool(self, name: str, **options: object) -> None:
        if (area := self.current_area()) is not None:
            area.view.set_tool(name, **options)
            area.view.setFocus()

    def place_image(self, image: bytes, kind: str = "stamp") -> None:
        area = self.current_area()
        if area is None:
            return
        picture = QImage.fromData(image)
        aspect = picture.height() / picture.width() if not picture.isNull() else 0.35
        area.view.set_tool(
            kind, image=image, aspect=aspect, width_pt=180.0 if kind == "signature" else 200.0
        )
        self.show_message("Click where it should go, or drag to size it")
        area.view.setFocus()

    def request_signature(self, initials: bool = False) -> None:
        try:
            from pdfchat.ui.signature_dialog import SignatureDialog
        except Exception:
            self.show_message("Signatures aren't available in this build yet")
            return
        image = SignatureDialog.get_signature(self)
        if image:
            self.place_image(image, "signature")
            if initials and (area := self.current_area()) is not None:
                area.view.set_tool(
                    "signature",
                    image=image,
                    width_pt=70.0,
                    aspect=area.view._options.get("aspect", 0.5),
                )

    def open_tool(self, tool_id: str) -> None:
        for spec in self._hub.tools():
            if spec.id == tool_id:
                self.activate_tool(spec)
                return
        self.show_message("That tool isn't available yet")

    def open_chat(self, prompt: str | None = None) -> None:
        self.show_panel("chat")
        chat = self._panel("chat")
        if prompt and hasattr(chat, "ask"):
            chat.ask(prompt)

    def show_panel(self, name: str) -> None:
        if not name or self._panel(name) is None:
            self._right.hide()
            self._rail.set_active("")
            return
        self._right_stack.setCurrentWidget(self._panels[name])
        self._right.show()
        self._rail.set_active(name)
        if name == "search" and hasattr(self._panels[name], "focus_search"):
            self._panels[name].focus_search(self._find.text())

    # Tools

    def activate_tool(self, spec: ToolSpec) -> None:
        if spec.needs_document and self.current_area() is None:
            self.show_message("Open a PDF first")
            return
        if spec.action is not None:
            spec.action(self)
            return
        if spec.panel is None:
            return
        if spec.id == "ocr" and (area := self.current_area()) is not None:
            area.notice.hide()  # the suggestion to recognize text has been taken up
        panel = spec.panel(self)
        panel.document_changed(self.document())
        if spec.workspace:
            self._show_workspace(spec, panel)
            return
        panel.close_requested.connect(self.show_tools_hub)
        self._tool_pane.show_panel(spec, panel)
        self._tool_pane.show()

    def show_tools_hub(self) -> None:
        self._tool_pane.show_hub()
        self._tool_pane.show()

    def toggle_tool_pane(self) -> None:
        self._tool_pane.setVisible(not self._tool_pane.isVisible())

    def _show_workspace(self, spec: ToolSpec, panel: ToolPanel) -> None:
        self._close_workspace()
        self._workspace = (spec, panel)
        panel.close_requested.connect(self._close_workspace)
        self._center.addWidget(panel)
        self._center.setCurrentWidget(panel)

    def _close_workspace(self) -> None:
        if self._workspace is None:
            return
        _, panel = self._workspace
        self._workspace = None
        panel.deactivated()
        self._center.removeWidget(panel)
        panel.deleteLater()
        self._center.setCurrentWidget(self._tabs if self._tabs.count() else self._empty)
        if (area := self.current_area()) is not None:
            on_done(
                self.engine.pages(area.info.doc_id), lambda done: self._pages_reloaded(done, area)
            )

    def _pages_reloaded(self, future: Future, area: DocumentArea) -> None:
        if shiboken6.isValid(area) and not future.exception():
            area.content_changed(future.result())

    def _edit_done(self, future: Future, area: DocumentArea | None) -> None:
        try:
            result = future.result()
        except EngineError as exc:
            self.show_error("Couldn't make that change", str(exc))
            return
        if not isinstance(result, EditResult) or area is None or not shiboken6.isValid(area):
            return
        pages_changed = result.pages != area.view.pages
        area.content_changed(result.pages)
        area.state = result.state
        self._update_area_title(area)
        self._update_actions()
        if hasattr(chat := self._panels.get("chat"), "document_edited"):
            chat.document_edited(area.info.doc_id)
        if area is self.current_area():
            self._notify_panels(pages_changed)
            for panel in (self._tool_pane.panel(), self._workspace and self._workspace[1]):
                if panel is not None:
                    panel.content_changed()

    # Panels

    def _create_panels(self) -> None:
        self._panels: dict[str, QWidget] = {}
        self._factories = {
            "chat": self._make_chat,
            "comments": self._make_comments,
            "bookmarks": self._make_bookmarks,
            "pages": self._make_thumbnails,
            "search": self._make_search,
            "attachments": self._make_attachments,
        }
        for name, _icon, _title in RAIL:
            if name not in LAZY_PANELS:
                self._panel(name)
        self._right.hide()

    def _panel(self, name: str) -> QWidget | None:
        """The panel called ``name``, created the first time it is needed."""
        if name in self._panels or name not in self._factories:
            return self._panels.get(name)
        icon, title = next((icon, title) for key, icon, title in RAIL if key == name)
        try:
            widget = self._factories[name]()
        except Exception:  # a panel that fails to load must not take the window down
            log.exception("The %s panel could not be created", name)
            widget = placeholder(icon, title, "Coming soon.")
        if hasattr(widget, "message"):
            widget.message.connect(self.show_message)
        if hasattr(widget, "show_error"):
            widget.show_error = self.show_error  # follows the window's interactive mode
        self._panels[name] = widget
        self._right_stack.addWidget(widget)
        if hasattr(widget, "set_document") and hasattr(self, "_tabs"):
            widget.set_document(self.document())
            if hasattr(widget, "set_current_page") and self.current_area() is not None:
                widget.set_current_page(self.current_page())
        return widget

    def _make_chat(self) -> QWidget:
        from pdfchat.ui.chat_panel import ChatPanel

        panel = ChatPanel(self.engine)
        panel.page_requested.connect(self.go_to_page)
        return panel

    def _make_comments(self) -> QWidget:
        from pdfchat.ui.panels.comments import CommentsPanel

        panel = CommentsPanel(self.engine, apply_edit=self.apply_edit)
        panel.page_requested.connect(self.go_to_page)
        panel.annotation_activated.connect(lambda page, _xref: self.go_to_page(page))
        return panel

    def _make_bookmarks(self) -> QWidget:
        from pdfchat.ui.panels.bookmarks import BookmarksPanel

        panel = BookmarksPanel(self.engine)
        panel.page_requested.connect(self.go_to_page)
        return panel

    def _make_thumbnails(self) -> QWidget:
        from pdfchat.ui.panels.thumbnails import ThumbnailsPanel

        panel = ThumbnailsPanel(self.engine, apply_edit=self.apply_edit)
        panel.page_requested.connect(self.go_to_page)
        return panel

    def _make_search(self) -> QWidget:
        from pdfchat.ui.panels.search import SearchPanel

        panel = SearchPanel(self.engine)
        panel.page_requested.connect(self.go_to_page)
        panel.hits_changed.connect(self._search_hits)
        panel.hit_activated.connect(self._show_hit)
        return panel

    def _make_attachments(self) -> QWidget:
        from pdfchat.ui.panels.attachments import AttachmentsPanel

        panel = AttachmentsPanel(self.engine, apply_edit=self.apply_edit)
        panel.page_requested.connect(self.go_to_page)
        return panel

    def _notify_panels(self, pages_changed: bool = True) -> None:
        info = self.document()
        for name, panel in self._panels.items():
            if pages_changed and hasattr(panel, "set_document"):
                panel.set_document(info)  # the same document with new pages: reload
            elif name in ("comments", "attachments", "pages") and hasattr(panel, "refresh"):
                panel.refresh()  # comments, files and page pictures may have changed
        if pages_changed and (panel := self._tool_pane.panel()) is not None:
            panel.document_changed(info)
        if pages_changed and self._workspace is not None:
            self._workspace[1].document_changed(info)

    def _search_hits(self, hits: list) -> None:
        if (area := self.current_area()) is not None:
            area.view.set_search_hits(hits)

    def _show_hit(self, hit: SearchHit) -> None:
        if (area := self.current_area()) is not None:
            area.view.show_hit(hit)

    def _ask_about(self, text: str) -> None:
        self.show_panel("chat")
        chat = self._panel("chat")
        if hasattr(chat, "ask"):
            chat.ask("Explain this passage.", selection=text)

    def _page_changed(self, area: DocumentArea, page: int) -> None:
        if area is not self.current_area():
            return
        for panel in self._panels.values():
            if hasattr(panel, "set_current_page"):
                panel.set_current_page(page)

    def _find_submitted(self) -> None:
        text = self._find.text().strip()
        if not text:
            return
        for spec in self._hub.tools():
            if spec.title.lower() == text.lower():
                self._find.clear()
                self.activate_tool(spec)
                return
        if self.current_area() is None:
            self.show_message("Open a PDF to search it")
            return
        search = self._panels.get("search")
        if hasattr(search, "focus_search"):
            self.show_panel("search")
            return
        self._quick_search(text)

    def _quick_search(self, text: str) -> None:
        area = self.current_area()
        if area is None:
            return

        def found(done: Future) -> None:
            if done.exception() is not None or not shiboken6.isValid(area):
                return
            hits = done.result()
            area.view.set_search_hits(hits)
            if hits:
                area.view.show_hit(hits[0])
            self.show_message(f"{len(hits)} match{'es' if len(hits) != 1 else ''} for “{text}”")

        on_done(self.engine.run(area.info.doc_id, "text.search", query=text), found)

    # Window furniture

    def _create_actions(self) -> None:
        def action(text: str, slot, *shortcuts) -> QAction:
            created = QAction(text, self, triggered=slot)
            if shortcuts:
                created.setShortcuts([QKeySequence(s) for s in shortcuts])
            self.addAction(created)  # shortcuts work even where no menu bar is shown
            return created

        self._tools_action = action("All &Tools", self.toggle_tool_pane, "Ctrl+Shift+T")
        self._open_action = action("&Open…", self.open_dialog, QKeySequence.StandardKey.Open)
        self._save_action = action("&Save", self.save, QKeySequence.StandardKey.Save)
        self._save_as_action = action("Save &As…", self.save_as, "Ctrl+Shift+S")
        self._print_action = action("&Print…", self.print_current, QKeySequence.StandardKey.Print)
        self._close_tab_action = action(
            "&Close Tab", self.close_current_tab, QKeySequence.StandardKey.Close
        )
        self._quit_action = action("&Quit", self.close, "Ctrl+Q")
        self._quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        self._undo_action = action("&Undo", self.undo, QKeySequence.StandardKey.Undo)
        self._redo_action = action("&Redo", self.redo, "Ctrl+Shift+Z", "Ctrl+Y")
        self._find_action = action("&Find…", self._focus_find, QKeySequence.StandardKey.Find)
        self._find_next_action = action(
            "Find &Next", lambda: self._step_search(+1), QKeySequence.StandardKey.FindNext
        )
        self._find_previous_action = action(
            "Find Pre&vious", lambda: self._step_search(-1), QKeySequence.StandardKey.FindPrevious
        )
        self._zoom_in_action = action(
            "Zoom &In", lambda: self._view_call("zoom_in"), "Ctrl+=", "Ctrl++"
        )
        self._zoom_out_action = action("Zoom &Out", lambda: self._view_call("zoom_out"), "Ctrl+-")
        self._fit_page_action = action(
            "Fit &Page", lambda: self._view_call("set_fit", "page"), "Ctrl+0"
        )
        self._actual_action = action(
            "&Actual Size", lambda: self._view_call("set_fit", "actual"), "Ctrl+1"
        )
        self._fit_width_action = action(
            "Fit &Width", lambda: self._view_call("set_fit", "width"), "Ctrl+2"
        )
        self._chat_action = action("Ask &AI", lambda: self.open_chat(), "Ctrl+Shift+A")
        self._back_action = action(
            "&Back", lambda: self._view_call("back"), "Ctrl+[" if IS_MAC else "Alt+Left"
        )
        self._forward_action = action(
            "&Forward", lambda: self._view_call("forward"), "Ctrl+]" if IS_MAC else "Alt+Right"
        )
        self._go_to_action = action("&Go to Page…", self._go_to_page_field, "Ctrl+Shift+N")
        self._read_mode_action = action(
            "&Read Mode", self.toggle_read_mode, *(() if IS_MAC else ("Ctrl+H",))
        )
        self._read_mode_action.setCheckable(True)
        self._full_screen_action = action(
            "&Full Screen", self.toggle_full_screen, QKeySequence.StandardKey.FullScreen, "Ctrl+L"
        )
        self._full_screen_action.setCheckable(True)
        self._split_action = action("&Split View", self.toggle_split)
        self._split_action.setCheckable(True)
        self._auto_scroll_action = action(
            "Scroll &Automatically", self._toggle_auto_scroll, "Ctrl+Shift+H"
        )
        for key, tool, title in VIEW_TOOLS:
            action(title, lambda tool=tool: self.set_view_tool(tool), key)
        self._preferences_action = action(
            "&Preferences…", self.show_preferences, QKeySequence.StandardKey.Preferences
        )
        self._preferences_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        self._shortcuts_action = action("&Keyboard Shortcuts", self.show_shortcuts)
        self._addons_action = action("A&dd-ons…", self.show_addons)
        self._log_action = action("Open &Log Folder", self._open_log_folder)
        self._about_action = action(f"&About {APP_NAME}", self._show_about)
        self._about_action.setMenuRole(QAction.MenuRole.AboutRole)
        tips = {
            self._tools_action: "All tools",
            self._open_action: "Open a PDF (Ctrl+O)",
            self._save_action: "Save (Ctrl+S)",
            self._print_action: "Print (Ctrl+P)",
            self._undo_action: "Undo (Ctrl+Z)",
            self._redo_action: "Redo (Ctrl+Shift+Z)",
        }
        for item, tip in tips.items():
            item.setToolTip(tip)

    def _create_menus(self) -> None:
        self._recent_menu = QMenu("Open &Recent", self)
        file_items = [
            self._open_action,
            self._recent_menu,
            None,
            self._save_action,
            self._save_as_action,
            self._print_action,
            None,
            self._close_tab_action,
        ]
        edit_items = [
            self._undo_action,
            self._redo_action,
            None,
            self._find_action,
            self._find_next_action,
            self._find_previous_action,
            None,
            self._preferences_action,
            self._addons_action,
        ]
        view_items = [
            self._zoom_in_action,
            self._zoom_out_action,
            None,
            self._fit_width_action,
            self._fit_page_action,
            self._actual_action,
            None,
            display_menu(self, self._current_view),
            self._read_mode_action,
            self._full_screen_action,
            self._split_action,
            None,
            self._back_action,
            self._forward_action,
            self._go_to_action,
            None,
            self._tools_action,
            self._chat_action,
        ]
        help_items = [self._shortcuts_action, self._log_action, self._about_action]
        if IS_MAC:
            for title, items in (
                ("&File", file_items),
                ("&Edit", edit_items),
                ("&View", view_items),
                ("&Help", help_items),
            ):
                self._fill(self.menuBar().addMenu(title), items)
            self._fill(self.menuBar().actions()[0].menu(), [None, self._quit_action])
            self._app_menu = None
        else:
            self._app_menu = QMenu(self)
            view_menu = QMenu("&View", self._app_menu)
            self._fill(view_menu, view_items)
            self._fill(
                self._app_menu,
                [
                    *file_items,
                    None,
                    self._find_action,
                    view_menu,
                    None,
                    self._preferences_action,
                    self._addons_action,
                    *help_items,
                    None,
                    self._quit_action,
                ],
            )

    @staticmethod
    def _fill(menu: QMenu, items: list) -> None:
        for item in items:
            if item is None:
                menu.addSeparator()
            elif isinstance(item, QMenu):
                menu.addMenu(item)
            else:
                menu.addAction(item)

    def _create_toolbar(self) -> None:
        toolbar = QToolBar("Toolbar", self, objectName="toolbar")
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        toolbar.setIconSize(QSize(18, 18))
        toolbar.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        toolbar.toggleViewAction().setVisible(False)
        self.addToolBar(toolbar)
        self._toolbar = toolbar
        for item in (
            self._tools_action,
            self._open_action,
            self._save_action,
            self._print_action,
            None,
            self._undo_action,
            self._redo_action,
        ):
            toolbar.addSeparator() if item is None else toolbar.addAction(item)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)
        self._find = QLineEdit(placeholderText="Find text or tools")
        self._find.setClearButtonEnabled(True)
        self._find.setFixedWidth(300)
        self._find.returnPressed.connect(self._find_submitted)
        self._find_icon = self._find.addAction(
            self._theme.icon("search"), QLineEdit.ActionPosition.LeadingPosition
        )
        completer = QCompleter(QStringListModel([t.title for t in self._hub.tools()]), self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.activated.connect(lambda _text: QTimer.singleShot(0, self._find_submitted))
        self._find.setCompleter(completer)
        toolbar.addWidget(self._find)
        gap = QWidget()
        gap.setFixedWidth(8)
        toolbar.addWidget(gap)
        self._ask_ai = QPushButton(" Ask AI", objectName="accentButton")
        self._ask_ai.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ask_ai.clicked.connect(lambda: self.open_chat())
        toolbar.addWidget(self._ask_ai)
        if self._app_menu is not None:
            self._more_button = QToolButton(toolTip="More")
            self._more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            self._more_button.setMenu(self._app_menu)
            toolbar.addWidget(self._more_button)

    def _refresh_icons(self) -> None:
        icons = {
            self._tools_action: "sidebar",
            self._open_action: "open",
            self._save_action: "save",
            self._print_action: "print",
            self._undo_action: "undo",
            self._redo_action: "redo",
        }
        for item, name in icons.items():
            item.setIcon(self._theme.icon(name))
        self._ask_ai.setIcon(self._theme.icon("sparkles"))
        self._find_icon.setIcon(self._theme.icon("search"))
        if self._app_menu is not None:
            self._more_button.setIcon(self._theme.icon("more"))
        bar = self._tabs.tabBar()
        for index in range(bar.count()):
            if button := bar.tabButton(index, QTabBar.ButtonPosition.RightSide):
                button.setIcon(self._theme.icon("close"))

    def _refresh_recent(self) -> None:
        files = recent_files(self.settings)
        self._empty.set_recent(files)
        menu = self._recent_menu
        menu.clear()
        for path in files:
            item = menu.addAction(path.replace("&", "&&"))
            item.triggered.connect(lambda _checked=False, path=path: self.open_paths([path]))
        if not files:
            menu.addAction("No Recent Files").setEnabled(False)
            return
        menu.addSeparator()
        menu.addAction("Clear Recent Files", self._clear_recent)

    def _clear_recent(self) -> None:
        clear_recent_files(self.settings)
        self._refresh_recent()

    def _focus_find(self) -> None:
        search = self._panels.get("search")
        if hasattr(search, "focus_search") and self.current_area() is not None:
            self.show_panel("search")
        else:
            self._find.setFocus()
            self._find.selectAll()

    def _step_search(self, direction: int) -> None:
        """Go to the next or previous search result, or start a search when there is none."""
        search = self._panels.get("search")
        if self.current_area() is None or not hasattr(search, "next_hit"):
            return
        if not search.hits:
            self._focus_find()
            return
        self.show_panel("search")
        search.next_hit() if direction > 0 else search.previous_hit()

    def _view_call(self, method: str, *args: object) -> None:
        if (area := self.current_area()) is not None:
            getattr(area.view, method)(*args)

    def _current_view(self) -> PageView | None:
        area = self.current_area()
        return area.view if area is not None else None

    def _go_to_page_field(self) -> None:
        if (area := self.current_area()) is not None:
            area.zoom_bar.focus_page()

    def _toggle_auto_scroll(self) -> None:
        if (view := self._current_view()) is not None:
            view.set_auto_scroll(not view.auto_scrolling())

    def _display_changed(self, area: DocumentArea) -> None:
        """Page colors are a reading preference: keep them, and use them in every tab."""
        colors = area.view.page_colors()
        if colors != self.settings.value("view/pageColors", "normal"):
            self.settings.setValue("view/pageColors", colors)
        for other in self.areas():
            for view in other.views():
                view.set_page_colors(colors)

    def toggle_split(self) -> None:
        """Show the current document in two panes that scroll on their own."""
        if (area := self.current_area()) is not None:
            area.set_split(not area.is_split())
        self._update_actions()

    def toggle_read_mode(self) -> None:
        """Hide everything but the document; Escape brings it back."""
        self._set_read_mode(not self._read_mode)

    def _set_read_mode(self, on: bool, *, announce: bool = True) -> None:
        if on != self._read_mode:
            self._read_mode = on
            chrome = (self._toolbar, self._tool_pane, self._right, self._rail, self._tabs.tabBar())
            if on:
                self._chrome = [widget.isVisible() for widget in chrome]
                for widget in chrome:
                    widget.hide()
                if announce:
                    self.show_message("Read mode. Press Esc to leave.")
            else:
                for widget, visible in zip(chrome, self._chrome, strict=True):
                    widget.setVisible(visible)
        self._read_mode_action.setChecked(on)

    def toggle_full_screen(self) -> None:
        """Full screen shows one page at a time, fitted to the screen, like a presentation."""
        if self.isFullScreen():
            if self._presenting is not None and shiboken6.isValid(self._presenting):
                self._presenting.set_presenting(False)
            self._presenting = None
            self._set_read_mode(False)
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self._was_maximized = self.isMaximized()
            self._set_read_mode(True, announce=False)
            if (area := self.current_area()) is not None:
                area.set_presenting(True)
                self._presenting = area
            self.showFullScreen()
            self.show_message("Full screen. Press Esc to leave.")
        self._full_screen_action.setChecked(self.isFullScreen())

    def _current_changed(self, _index: int = -1) -> None:
        area = self.current_area()
        info = area.info if area else None
        self._update_area_title(area)
        self._update_actions()
        self._hub.set_document_open(area is not None)
        for panel in self._panels.values():
            if hasattr(panel, "set_document"):
                panel.set_document(info)
        if area is not None:
            self._page_changed(area, area.view.current_page())
        if (panel := self._tool_pane.panel()) is not None:
            panel.document_changed(info)

    def _update_area_title(self, area: DocumentArea | None) -> None:
        if area is not None:
            name = Path(area.info.path).name
            index = self._tabs.indexOf(area)
            if index >= 0:
                self._tabs.setTabText(index, f"• {name}" if area.state.dirty else name)
        current = self.current_area()
        if current is None:
            self.setWindowTitle(APP_NAME)
        else:
            marker = "• " if current.state.dirty else ""
            self.setWindowTitle(f"{marker}{Path(current.info.path).name} — {APP_NAME}")

    def _update_actions(self) -> None:
        area = self.current_area()
        has_document = area is not None
        for item in (
            self._save_action,
            self._save_as_action,
            self._print_action,
            self._close_tab_action,
            self._zoom_in_action,
            self._zoom_out_action,
            self._fit_page_action,
            self._fit_width_action,
            self._actual_action,
        ):
            item.setEnabled(has_document)
        self._back_action.setEnabled(bool(area and area.view.can_go_back()))
        self._forward_action.setEnabled(bool(area and area.view.can_go_forward()))
        self._go_to_action.setEnabled(has_document)
        self._split_action.setEnabled(has_document)
        self._split_action.setChecked(bool(area and area.is_split()))
        self._undo_action.setEnabled(bool(area and area.state.can_undo))
        self._redo_action.setEnabled(bool(area and area.state.can_redo))
        undo, redo = (area.state.undo_label, area.state.redo_label) if area else (None, None)
        self._undo_action.setText(f"&Undo {undo}" if undo else "&Undo")
        self._redo_action.setText(f"&Redo {redo}" if redo else "&Redo")

    def _restore_layout(self) -> None:
        if geometry := self.settings.value("window/geometry"):
            self.restoreGeometry(geometry)
        if splitter := self.settings.value("window/splitter"):
            self._splitter.restoreState(splitter)
        self._tool_pane.setVisible(self.settings.value("window/toolsVisible", "true") == "true")

    def _open_log_folder(self) -> None:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<h3>{APP_NAME} {__version__}</h3>"
            "<p>A PDF reader and editor with built-in AI chat.</p>"
            "<p>Free software under the GNU Affero General Public License, version 3 or "
            f'later. Source code: <a href="{SOURCE_URL}">{SOURCE_URL}</a></p>'
            f"<p>Built with Qt {qVersion()} (PySide6 {PySide6.__version__}) and PyMuPDF.</p>",
        )

    # Events

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if any(is_pdf_path(url.toLocalFile()) for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        self.open_paths([path for path in paths if is_pdf_path(path)])
        event.acceptProposedAction()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.toggle_full_screen()
        elif event.key() == Qt.Key.Key_Escape and self._read_mode:
            self._set_read_mode(False)
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        for area in self.areas():
            if not self._confirm_close(area):
                event.ignore()
                return
        for area in self.areas():
            remember_position(self.settings, area.info.path, area.position())
        self._recovery.close()
        current = self.current_area()
        save_session(
            self.settings,
            [area.info.path for area in self.areas()],
            current.info.path if current is not None else None,
        )
        if self.isFullScreen():
            self.toggle_full_screen()  # so that the normal window geometry is saved
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/splitter", self._splitter.saveState())
        self.settings.setValue(
            "window/toolsVisible", "true" if self._tool_pane.isVisible() else "false"
        )
        super().closeEvent(event)


def defer(callback) -> None:
    """Run ``callback`` from the event loop, after pending paint events."""
    QTimer.singleShot(0, callback)
