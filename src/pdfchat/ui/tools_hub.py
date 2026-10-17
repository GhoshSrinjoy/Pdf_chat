"""The left pane: the "All tools" hub, or the panel of the tool in use."""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolPanel, ToolSpec

SPEC_ROLE = Qt.ItemDataRole.UserRole + 1


class ToolsHub(QWidget):
    tool_activated = Signal(object)
    """Emitted with the chosen ToolSpec."""

    def __init__(self, tools: list[ToolSpec], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tools = tools
        title = QLabel("All tools", objectName="paneTitle")
        self._filter = QLineEdit(placeholderText="Search tools")
        self._filter.setClearButtonEnabled(True)
        self._filter.textChanged.connect(self._apply_filter)
        self._list = QListWidget(objectName="toolList")
        self._list.setIconSize(QSize(20, 20))
        self._list.setFrameShape(QFrame.Shape.NoFrame)
        self._list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self._list.itemClicked.connect(self._clicked)
        self._list.itemActivated.connect(self._clicked)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 8, 8)
        layout.setSpacing(8)
        layout.addWidget(title)
        layout.addWidget(self._filter)
        layout.addWidget(self._list, 1)
        self._has_document = False
        self._populate()
        current_theme().changed.connect(self._populate)

    def tools(self) -> list[ToolSpec]:
        return list(self._tools)

    def set_document_open(self, open_: bool) -> None:
        self._has_document = open_
        self._populate()

    def _populate(self) -> None:
        self._list.clear()
        theme = current_theme()
        category = None
        for spec in self._tools:
            if spec.category != category:
                category = spec.category
                header = QListWidgetItem(category.upper())
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                header.setData(Qt.ItemDataRole.AccessibleTextRole, category)
                header.setSizeHint(QSize(0, 30))
                self._list.addItem(header)
            item = QListWidgetItem(theme.icon(spec.icon), spec.title)
            item.setToolTip(spec.description)
            item.setData(SPEC_ROLE, spec)
            item.setSizeHint(QSize(0, 34))
            if spec.needs_document and not self._has_document:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
            self._list.addItem(item)
        self._apply_filter(self._filter.text())
        colors = theme.colors
        self._list.setStyleSheet(
            f"QListWidget#toolList {{ background: transparent; outline: none; }}"
            f" QListWidget#toolList::item {{ border-radius: 7px; padding: 2px 6px; }}"
            f" QListWidget#toolList::item:hover {{ background: {colors.hover}; }}"
            f" QListWidget#toolList::item:selected {{ background: {colors.pressed};"
            f" color: {colors.text}; }}"
        )

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().lower()
        visible_categories: set[str] = set()
        for row in range(self._list.count()):
            item = self._list.item(row)
            spec = item.data(SPEC_ROLE)
            if spec is None:
                continue
            match = not needle or needle in spec.title.lower() or needle in spec.description.lower()
            item.setHidden(not match)
            if match:
                visible_categories.add(spec.category)
        for row in range(self._list.count()):
            item = self._list.item(row)
            if item.data(SPEC_ROLE) is None:
                name = item.data(Qt.ItemDataRole.AccessibleTextRole)
                item.setHidden(name not in visible_categories)

    def _clicked(self, item: QListWidgetItem) -> None:
        spec = item.data(SPEC_ROLE)
        if spec is not None and item.flags() & Qt.ItemFlag.ItemIsEnabled:
            self.tool_activated.emit(spec)


class ToolPane(QFrame):
    """Shows the hub, or one tool's panel under a header with Back and Close."""

    back_requested = Signal()
    close_requested = Signal()

    def __init__(self, hub: ToolsHub, parent: QWidget | None = None) -> None:
        super().__init__(parent, objectName="panel")
        self.hub = hub
        self._panel: ToolPanel | None = None
        self.spec: ToolSpec | None = None
        self._stack = QStackedWidget()
        self._stack.addWidget(hub)
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(6, 8, 6, 4)
        self._back = QToolButton(toolTip="All tools", autoRaise=True)
        self._back.setAccessibleName("All tools")
        self._back.clicked.connect(self.back_requested.emit)
        self._title = QLabel(objectName="paneTitle")
        self._close = QToolButton(toolTip="Close", autoRaise=True)
        self._close.setAccessibleName("Close tool")
        self._close.clicked.connect(self.close_requested.emit)
        header.addWidget(self._back)
        header.addWidget(self._title, 1)
        header.addWidget(self._close)
        holder_layout.addLayout(header)
        self._slot = QVBoxLayout()
        holder_layout.addLayout(self._slot, 1)
        self._stack.addWidget(holder)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._stack)
        current_theme().changed.connect(self._refresh_icons)
        self._refresh_icons()

    def panel(self) -> ToolPanel | None:
        return self._panel

    def show_panel(self, spec: ToolSpec, panel: ToolPanel) -> None:
        self._take_panel()
        self.spec = spec
        self._panel = panel
        self._title.setText(spec.title)
        self._slot.addWidget(panel)
        self._stack.setCurrentIndex(1)

    def show_hub(self) -> None:
        self._take_panel()
        self.spec = None
        self._stack.setCurrentIndex(0)

    def _take_panel(self) -> None:
        if self._panel is not None:
            self._panel.deactivated()
            self._slot.removeWidget(self._panel)
            self._panel.hide()  # deletion waits for the event loop; don't show it meanwhile
            self._panel.deleteLater()
            self._panel = None

    def _refresh_icons(self) -> None:
        theme = current_theme()
        self._back.setIcon(theme.icon("chevron-left"))
        self._close.setIcon(theme.icon("close"))
        self.setStyleSheet(
            f"QLabel#paneTitle {{ font-weight: 600; font-size: 11pt; color: {theme.colors.text}; }}"
        )
