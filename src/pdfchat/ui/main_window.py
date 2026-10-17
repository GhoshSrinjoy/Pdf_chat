"""The main window: toolbar, document tabs, sidebar, inspector and the empty state."""

import os
import sys
from concurrent.futures import Future
from pathlib import Path

import PySide6
import shiboken6
from PySide6.QtCore import QSettings, QSize, Qt, QTimer, QUrl, Signal, qVersion
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSizePolicy,
    QStackedWidget,
    QTabBar,
    QTabWidget,
    QToolBar,
    QToolButton,
    QWidget,
)

from pdfchat import APP_NAME, SOURCE_URL, __version__
from pdfchat.core.engine import DocumentInfo, EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.paths import log_dir
from pdfchat.core.worker import EngineClient
from pdfchat.ui.document_view import DocumentView
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import add_recent_file, clear_recent_files, recent_files
from pdfchat.ui.theme import current_theme
from pdfchat.ui.widgets import EmptyState, SegmentedPanel, Toast, placeholder

IS_MAC = sys.platform == "darwin"

# (tab, icon, title, text) for panel pages whose features are still being built.
SIDEBAR_PAGES = (
    ("Pages", "thumbnails", "Page thumbnails", "Coming soon."),
    ("Bookmarks", "bookmark", "Bookmarks", "Coming soon."),
    ("Search", "search", "Find in document", "Coming soon."),
)
INSPECTOR_PAGES = (
    (
        "Chat",
        "sparkles",
        "Chat with this PDF",
        "Ask questions and get summaries with page citations. Coming soon.",
    ),
    ("Notes", "annotate", "Annotations", "All your highlights and notes in one list. Coming soon."),
)


def is_pdf_path(path: str) -> bool:
    return path.lower().endswith(".pdf")


class MainWindow(QMainWindow):
    document_opened = Signal(object)
    """Emitted with the new DocumentView once a document has opened."""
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

        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)
        self.resize(1280, 860)
        self.setUnifiedTitleAndToolBarOnMac(True)

        self._tabs = QTabWidget(documentMode=True, movable=True)
        self._tabs.setTabBarAutoHide(True)
        self._tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self._tabs.currentChanged.connect(self._current_changed)
        self._empty = EmptyState(self.open_dialog, lambda path: self.open_paths([path]))
        self._stack = QStackedWidget()
        self._stack.addWidget(self._empty)
        self._stack.addWidget(self._tabs)
        self.setCentralWidget(self._stack)
        self._toast = Toast(self._stack)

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

    def current_view(self) -> DocumentView | None:
        widget = self._tabs.currentWidget()
        return widget if isinstance(widget, DocumentView) else None

    def views(self) -> list[DocumentView]:
        return [self._tabs.widget(i) for i in range(self._tabs.count())]

    def open_dialog(self) -> None:
        start = str(self.settings.value("lastFolder", str(Path.home())))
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

    def open_path(self, path: str, password: str | None = None) -> None:
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        for index, view in enumerate(self.views()):
            if os.path.normcase(view.info.path) == key:
                self._tabs.setCurrentIndex(index)
                return
        if key in self._opening and password is None:
            return
        self._opening.add(key)
        on_done(self.engine.open(path, password), lambda done: self._opened(done, path))

    def close_tab(self, index: int) -> None:
        view = self._tabs.widget(index)
        if not isinstance(view, DocumentView):
            return
        self._tabs.removeTab(index)
        self.engine.close_document(view.info.doc_id)
        view.deleteLater()
        if not self._tabs.count():
            self._stack.setCurrentWidget(self._empty)
            self._current_changed()

    def close_current_tab(self) -> None:
        if self._tabs.count():
            self.close_tab(self._tabs.currentIndex())

    def show_message(self, text: str) -> None:
        self._toast.show_message(text)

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
        self._add_view(info)
        add_recent_file(self.settings, path)
        self._refresh_recent()
        if info.repaired:
            self.show_message(f"{Path(path).name} is damaged; showing a repaired copy.")

    def _add_view(self, info: DocumentInfo) -> None:
        view = DocumentView(self.engine, info)
        view.page_changed.connect(self._update_page_label)
        index = self._tabs.addTab(view, Path(info.path).name)
        self._tabs.setTabToolTip(index, info.path)
        close = QToolButton(objectName="tabClose", autoRaise=True)
        close.setIconSize(QSize(12, 12))
        close.setIcon(self._theme.icon("close"))
        close.setToolTip("Close")
        close.clicked.connect(lambda: self.close_tab(self._tabs.indexOf(view)))
        self._tabs.tabBar().setTabButton(index, QTabBar.ButtonPosition.RightSide, close)
        self._tabs.setCurrentIndex(index)
        self._stack.setCurrentWidget(self._tabs)
        view.setFocus()
        self.document_opened.emit(view)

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

    # Window furniture

    def _create_panels(self) -> None:
        sidebar = SegmentedPanel([(tab, placeholder(*page)) for tab, *page in SIDEBAR_PAGES])
        inspector = SegmentedPanel([(tab, placeholder(*page)) for tab, *page in INSPECTOR_PAGES])
        self._sidebar = self._dock(
            "sidebar", "Sidebar", sidebar, Qt.DockWidgetArea.LeftDockWidgetArea
        )
        self._inspector = self._dock(
            "inspector", "Inspector", inspector, Qt.DockWidgetArea.RightDockWidgetArea
        )
        self._inspector.hide()
        self.resizeDocks([self._sidebar, self._inspector], [230, 340], Qt.Orientation.Horizontal)

    def _dock(self, name: str, title: str, widget: QWidget, area: Qt.DockWidgetArea) -> QDockWidget:
        dock = QDockWidget(title, self, objectName=f"dock-{name}")
        dock.setTitleBarWidget(QWidget())  # no title bar; the toolbar toggles the panel
        dock.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        dock.setWidget(widget)
        self.addDockWidget(area, dock)
        return dock

    def _create_actions(self) -> None:
        def action(text: str, slot, shortcut=None) -> QAction:
            created = QAction(text, self, triggered=slot)
            if shortcut is not None:
                created.setShortcut(shortcut)
            self.addAction(created)  # shortcuts work even where no menu bar is shown
            return created

        self._open_action = action("&Open…", self.open_dialog, QKeySequence.StandardKey.Open)
        self._close_tab_action = action(
            "&Close Tab", self.close_current_tab, QKeySequence.StandardKey.Close
        )
        self._quit_action = action("&Quit", self.close, QKeySequence("Ctrl+Q"))
        self._quit_action.setMenuRole(QAction.MenuRole.QuitRole)
        self._previous_action = action(
            "&Previous Page", lambda: self._with_view(DocumentView.previous_page)
        )
        self._next_action = action("&Next Page", lambda: self._with_view(DocumentView.next_page))
        self._log_action = action("Open &Log Folder", self._open_log_folder)
        self._about_action = action(f"&About {APP_NAME}", self._show_about)
        self._about_action.setMenuRole(QAction.MenuRole.AboutRole)

        self._sidebar_action = self._sidebar.toggleViewAction()
        self._sidebar_action.setText("Show &Sidebar")
        self._sidebar_action.setShortcut(QKeySequence("Ctrl+Alt+S"))
        self._inspector_action = self._inspector.toggleViewAction()
        self._inspector_action.setText("Show &AI Chat")
        self._inspector_action.setShortcut(QKeySequence("Ctrl+Alt+I"))
        for toggle in (self._sidebar_action, self._inspector_action):
            self.addAction(toggle)

        tips = {
            self._open_action: "Open a PDF",
            self._previous_action: "Previous page",
            self._next_action: "Next page",
            self._sidebar_action: "Show or hide the sidebar",
            self._inspector_action: "Show or hide AI chat and notes",
        }
        for item, tip in tips.items():
            item.setToolTip(tip)

    def _create_menus(self) -> None:
        self._recent_menu = QMenu("Open &Recent", self)
        file_actions = [self._open_action, self._recent_menu, None, self._close_tab_action]
        view_actions = [
            self._previous_action,
            self._next_action,
            None,
            self._sidebar_action,
            self._inspector_action,
        ]
        help_actions = [self._log_action, self._about_action]
        if IS_MAC:  # the native global menu bar
            for title, items in (
                ("&File", file_actions),
                ("&View", view_actions),
                ("&Help", help_actions),
            ):
                self._fill(self.menuBar().addMenu(title), items)
            self._fill(self.menuBar().actions()[0].menu(), [None, self._quit_action])
            self._app_menu = None
        else:  # one "more" menu in the toolbar instead of a dated menu bar
            self._app_menu = QMenu(self)
            self._fill(
                self._app_menu,
                [
                    *file_actions,
                    None,
                    *view_actions[3:],
                    None,
                    *help_actions,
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

        toolbar.addAction(self._sidebar_action)
        toolbar.addAction(self._open_action)
        toolbar.addWidget(_spacer())
        toolbar.addAction(self._previous_action)
        self._page_label = QLabel(objectName="pageLabel")
        toolbar.addWidget(self._page_label)
        toolbar.addAction(self._next_action)
        toolbar.addWidget(_spacer())
        toolbar.addAction(self._inspector_action)
        if self._app_menu is not None:
            self._more_button = QToolButton(toolTip="More")
            self._more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            self._more_button.setMenu(self._app_menu)
            toolbar.addWidget(self._more_button)

    def _refresh_icons(self) -> None:
        icons = {
            self._sidebar_action: "sidebar",
            self._open_action: "open",
            self._previous_action: "chevron-left",
            self._next_action: "chevron-right",
            self._inspector_action: "sparkles",
        }
        for item, name in icons.items():
            item.setIcon(self._theme.icon(name))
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

    def _with_view(self, method) -> None:
        if view := self.current_view():
            method(view)

    def _current_changed(self, _index: int = -1) -> None:
        view = self.current_view()
        self.setWindowTitle(f"{Path(view.info.path).name} — {APP_NAME}" if view else APP_NAME)
        for item in (self._close_tab_action, self._previous_action, self._next_action):
            item.setEnabled(view is not None)
        self._update_page_label()

    def _update_page_label(self) -> None:
        view = self.current_view()
        self._page_label.setText(
            f"Page {view.current_page + 1} of {view.page_count}" if view else ""
        )

    def _restore_layout(self) -> None:
        if geometry := self.settings.value("window/geometry"):
            self.restoreGeometry(geometry)
        if state := self.settings.value("window/state"):
            self.restoreState(state)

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

    def closeEvent(self, event: QCloseEvent) -> None:
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/state", self.saveState())
        super().closeEvent(event)


def _spacer() -> QWidget:
    spacer = QWidget()
    spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return spacer


def defer(callback) -> None:
    """Run ``callback`` from the event loop, after pending paint events."""
    QTimer.singleShot(0, callback)
