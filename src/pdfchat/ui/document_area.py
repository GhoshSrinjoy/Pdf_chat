"""One document tab: the page view with its floating quick tools and page/zoom bar."""

from collections.abc import Callable
from concurrent.futures import Future

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QResizeEvent
from PySide6.QtWidgets import QMenu, QSplitter, QWidget

from pdfchat.core.engine import DocumentInfo
from pdfchat.core.engine.types import EditState
from pdfchat.core.worker import EngineClient
from pdfchat.ui.page_view import LAYOUTS, PageView
from pdfchat.ui.quick_tools import QuickTools, ZoomBar
from pdfchat.ui.widgets import NoticeBar

INSET = 14
LAYOUT_CHOICES = (
    ("single", "Single Page"),
    ("two", "Two Pages"),
    ("cover", "Two Pages with Cover Page"),
)
COLOR_CHOICES = (("normal", "Original Colors"), ("night", "Night"), ("sepia", "Sepia"))


def display_menu(parent: QWidget, target: Callable[[], PageView | None]) -> QMenu:
    """Page layout, scrolling and page colors, for whichever view ``target`` returns."""
    menu = QMenu("Page &Display", parent)
    checks: list[tuple[QAction, Callable[[PageView], bool]]] = []

    def run(apply: Callable[[PageView], None]) -> None:
        if (view := target()) is not None:
            apply(view)

    def choice(
        title: str,
        apply: Callable[[PageView], None],
        checked: Callable[[PageView], bool],
        group: QActionGroup | None = None,
    ) -> None:
        action = menu.addAction(title)
        action.setCheckable(True)
        if group is not None:
            group.addAction(action)
        action.triggered.connect(lambda _checked=False: run(apply))
        checks.append((action, checked))

    layouts = QActionGroup(menu)
    for layout, title in LAYOUT_CHOICES:
        choice(
            title,
            lambda view, layout=layout: view.set_layout(layout),
            lambda view, layout=layout: view.layout() == layout,
            layouts,
        )
    choice(
        "Scroll Continuously",
        lambda view: view.set_layout(continuous=not view.continuous()),
        PageView.continuous,
    )
    menu.addSeparator()
    colors = QActionGroup(menu)
    for mode, title in COLOR_CHOICES:
        choice(
            title,
            lambda view, mode=mode: view.set_page_colors(mode),
            lambda view, mode=mode: view.page_colors() == mode,
            colors,
        )
    menu.addSeparator()
    choice(
        "Scroll Automatically",
        lambda view: view.set_auto_scroll(not view.auto_scrolling()),
        PageView.auto_scrolling,
    )

    def sync() -> None:
        view = target()
        for action, checked in checks:
            action.setEnabled(view is not None)
            action.setChecked(view is not None and checked(view))

    menu.aboutToShow.connect(sync)
    return menu


class DocumentArea(QWidget):
    read_mode_requested = Signal()
    full_screen_requested = Signal()

    def __init__(
        self,
        engine: EngineClient,
        info: DocumentInfo,
        apply_edit: Callable[[Future], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._apply_edit = apply_edit
        self._splitter = QSplitter(Qt.Orientation.Vertical, self)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.splitterMoved.connect(lambda *_args: self._place_controls())
        self.view = PageView(engine, info, apply_edit)
        self._splitter.addWidget(self.view)
        self.second: PageView | None = None
        """The lower pane of a split view: the same document, scrolled on its own."""
        self.state = EditState(dirty=False, undo_label=None, redo_label=None)
        self.autosaved: EditState | None = None
        """The state last written to the recovery copy."""
        self.tools = QuickTools(self)
        self.zoom_bar = ZoomBar(self)
        self.notice = NoticeBar(self)
        self._before_presenting: tuple[str, bool, str, float] | None = None

        view = self.view
        self.tools.tool_selected.connect(lambda tool: view.set_tool(tool))
        self.tools.color_selected.connect(self._set_color)
        view.tool_changed.connect(self.tools.set_active)
        view.current_page_changed.connect(self._update_bar)
        view.zoom_changed.connect(self._update_bar)
        bar = self.zoom_bar
        bar.page_requested.connect(view.jump_to)
        bar.previous_requested.connect(view.previous_page)
        bar.next_requested.connect(view.next_page)
        bar.rotate_requested.connect(lambda: view.rotate_current_page(90))
        bar.fit_requested.connect(view.set_fit)
        bar.zoom_in_requested.connect(view.zoom_in)
        bar.zoom_out_requested.connect(view.zoom_out)
        bar.zoom_requested.connect(view.set_zoom)
        bar.zoom_tool_requested.connect(lambda: view.set_tool("zoom"))
        menu = display_menu(self, lambda: self.view)
        menu.addSeparator()
        menu.addAction("Read Mode", self.read_mode_requested.emit)
        menu.addAction("Full Screen", self.full_screen_requested.emit)
        bar.set_display_menu(menu)
        self._color: tuple[float, float, float] | None = None
        self._labelled: tuple = ()
        self._update_bar()

    @property
    def info(self) -> DocumentInfo:
        return self.view.info

    def views(self) -> list[PageView]:
        return [self.view] if self.second is None else [self.view, self.second]

    def content_changed(self, pages: tuple | None = None) -> None:
        """The document changed: show its new ``pages`` (when they changed) in every pane."""
        for view in self.views():
            if pages is not None and pages != view.pages:
                view.set_pages(pages)
            else:
                view.refresh()

    def is_split(self) -> bool:
        return self.second is not None

    def set_split(self, split: bool) -> None:
        """Show the document in two panes, one above the other, or in one again."""
        if split == self.is_split():
            return
        if split:
            second = PageView(self._engine, self.view.info, self._apply_edit)
            second.author = self.view.author
            second.set_page_colors(self.view.page_colors())
            self._splitter.addWidget(second)
            self._splitter.setSizes([1, 1])
            second.go_to_page(self.view.current_page())
            for signal in ("message", "ask_ai_requested", "signature_needed"):
                getattr(second, signal).connect(getattr(self.view, signal))
            self.second = second
        else:
            second, self.second = self.second, None
            second.hide()
            second.deleteLater()
        self._place_controls()

    def position(self) -> dict:
        """Where the reader is, to reopen the document there next time."""
        view = self.view
        return {
            "page": view.current_page(),
            "fit": view.fit_mode(),
            "zoom": round(view.zoom(), 4),
            "layout": view.layout(),
            "continuous": view.continuous(),
        }

    def restore_position(self, position: dict) -> None:
        view = self.view
        layout = position.get("layout")
        continuous = position.get("continuous")
        view.set_layout(
            layout if layout in LAYOUTS else None,
            continuous if isinstance(continuous, bool) else None,
        )
        fit, zoom = position.get("fit"), position.get("zoom")
        if fit in ("width", "page"):
            view.set_fit(fit)
        elif isinstance(zoom, int | float) and zoom > 0 and fit == "custom":
            view.set_zoom(float(zoom))
        page = position.get("page")
        if isinstance(page, int) and 0 < page < view.page_count:
            view.go_to_page(page)

    def show_notice(self, text: str, action: str, callback: Callable[[], None]) -> None:
        """Suggest something about this document, e.g. recognizing the text of a scan."""
        self.notice.show_notice(text, action, callback)
        self._place_controls()

    def set_presenting(self, presenting: bool) -> None:
        """Full screen: one page at a time, fitted, on black, without the floating controls."""
        view = self.view
        if presenting and self._before_presenting is None:
            self._before_presenting = (
                view.layout(),
                view.continuous(),
                view.fit_mode(),
                view.zoom(),
            )
            view.set_layout("single", continuous=False)
            view.set_fit("page")
        elif not presenting and self._before_presenting is not None:
            layout, continuous, fit, zoom = self._before_presenting
            self._before_presenting = None
            view.set_layout(layout, continuous)
            if fit == "custom":
                view.set_zoom(zoom)
            else:
                view.set_fit(fit)
        view.set_presenting(presenting)
        self.tools.setVisible(not presenting)
        self.zoom_bar.setVisible(not presenting)
        self._place_controls()

    def _set_color(self, rgb: tuple[float, float, float]) -> None:
        self._color = rgb
        self.view.set_tool(self.view.tool(), color=rgb)

    def _update_bar(self, *_args: object) -> None:
        view = self.view
        if view.pages is not self._labelled:
            self._labelled = view.pages
            labels = [page.label for page in view.pages]
            self.zoom_bar.set_labels(labels if any(labels) else [])
        page = view.current_page()
        label = view.pages[page].label if view.pages else ""
        self.zoom_bar.set_page(page, view.page_count, label)
        self.zoom_bar.set_zoom(view.zoom(), view.fit_mode())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._splitter.setGeometry(self.rect())
        self._place_controls()

    def _place_controls(self) -> None:
        """Float the tools and the page bar over the upper (or only) pane, which they control."""
        scrollbar = self.view.verticalScrollBar().sizeHint().width()
        pane = self.view.geometry() if self.second is not None else self.rect()
        self.tools.adjustSize()
        self.tools.move(self.width() - self.tools.width() - INSET - scrollbar, INSET)
        self.zoom_bar.adjustSize()
        self.zoom_bar.move(
            self.width() - self.zoom_bar.width() - INSET - scrollbar,
            pane.bottom() + 1 - self.zoom_bar.height() - INSET,
        )
        self.tools.raise_()
        self.zoom_bar.raise_()
        if self.notice.isVisibleTo(self):
            room = self.width() - self.tools.width() - 3 * INSET - scrollbar
            self.notice.adjustSize()
            self.notice.resize(min(self.notice.sizeHint().width(), room), self.notice.height())
            self.notice.move(max(INSET, (room - self.notice.width()) // 2), INSET)
            self.notice.raise_()
        reserve = self.tools.width() + INSET if self.tools.isVisibleTo(self) else 0
        if self.view._reserve != reserve:
            self.view.set_reserved_right(reserve)
