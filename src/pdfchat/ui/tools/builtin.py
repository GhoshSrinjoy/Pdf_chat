"""Built-in tools: Fill & Sign, Add comments, Edit a PDF, and the AI entries."""

from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.ui.quick_tools import PALETTE, _swatch
from pdfchat.ui.theme import current_theme
from pdfchat.ui.tools import ToolHost, ToolPanel, ToolSpec


class _Section(QLabel):
    def __init__(self, text: str) -> None:
        super().__init__(text.upper(), objectName="toolSection")


class _ActionPanel(ToolPanel):
    """A panel made of sections of icon buttons, in the style of Acrobat's tool panes."""

    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(14, 10, 14, 14)
        self._layout.setSpacing(6)
        self._icons: list[tuple[QToolButton | QPushButton, str]] = []
        current_theme().changed.connect(self._restyle)
        self._restyle()

    def section(self, title: str) -> None:
        self._layout.addSpacing(8)
        self._layout.addWidget(_Section(title))

    def row(self, items: list[tuple[str, str, object]], columns: int = 4) -> None:
        """A grid of icon buttons: (icon, tooltip, callback)."""
        grid = QGridLayout()
        grid.setSpacing(4)
        for index, (icon, tip, callback) in enumerate(items):
            button = QToolButton(toolTip=tip, objectName="toolGridButton")
            button.setIconSize(QSize(20, 20))
            button.setFixedSize(40, 36)
            button.clicked.connect(callback)
            self._icons.append((button, icon))
            grid.addWidget(button, index // columns, index % columns)
        self._layout.addLayout(grid)
        self._refresh_icons()

    def action(self, icon: str, text: str, callback) -> QPushButton:
        button = QPushButton(text, objectName="toolAction")
        button.setIconSize(QSize(18, 18))
        button.clicked.connect(callback)
        self._icons.append((button, icon))
        self._layout.addWidget(button)
        self._refresh_icons()
        return button

    def finish(self) -> None:
        self._layout.addStretch(1)

    def _refresh_icons(self) -> None:
        for button, icon in self._icons:
            button.setIcon(current_theme().icon(icon))

    def _restyle(self) -> None:
        colors = current_theme().colors
        self.setStyleSheet(
            f"QLabel#toolSection {{ color: {colors.secondary}; font-weight: 600;"
            f" font-size: 8.5pt; }}"
            f" QToolButton#toolGridButton {{ border: none; border-radius: 7px; }}"
            f" QToolButton#toolGridButton:hover {{ background: {colors.hover}; }}"
            f" QPushButton#toolAction {{ text-align: left; padding: 7px 10px; border: none;"
            f" border-radius: 7px; background: transparent; }}"
            f" QPushButton#toolAction:hover {{ background: {colors.hover}; }}"
        )
        self._refresh_icons()


class FillSignPanel(_ActionPanel):
    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self.section("Fill and sign yourself")
        tool = host.set_view_tool  # type: ignore[attr-defined]
        self.row(
            [
                ("text", "Add text", lambda: tool("freetext", font_size=11.0)),
                ("close", "Cross mark", lambda: tool("mark-x")),
                ("check", "Check mark", lambda: tool("mark-check")),
                ("minus", "Line", lambda: tool("mark-line")),
                ("shape", "Box", lambda: tool("mark-box")),
                ("dot", "Dot", lambda: tool("mark-dot")),
            ]
        )
        self.action("signature", "Add signature", lambda: host.request_signature())  # type: ignore[attr-defined]
        self.action("signature", "Add initials", lambda: host.request_signature(initials=True))  # type: ignore[attr-defined]
        hint = QLabel(
            "Click a form field to fill it in. Signatures are saved for next time; "
            "place one by clicking or dragging on the page.",
            wordWrap=True,
        )
        hint.setObjectName("hint")
        self._layout.addSpacing(8)
        self._layout.addWidget(hint)
        self.finish()


class CommentPanel(_ActionPanel):
    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self._color: tuple[float, float, float] | None = None
        self._width = 2.0
        self.section("Markup")
        self.row(
            [
                ("highlight", "Highlight", lambda: self._tool("highlight")),
                ("underline", "Underline", lambda: self._tool("underline")),
                ("strikethrough", "Strikethrough", lambda: self._tool("strikeout")),
                ("note", "Sticky note", lambda: self._tool("note")),
                ("text", "Text box", lambda: self._tool("freetext")),
                ("draw", "Pen", lambda: self._tool("ink")),
                ("shape", "Rectangle", lambda: self._tool("rect")),
                ("ellipse", "Ellipse", lambda: self._tool("ellipse")),
                ("arrow", "Arrow", lambda: self._tool("arrow")),
                ("line", "Line", lambda: self._tool("line")),
                ("eraser", "Eraser", lambda: self._tool("eraser")),
                ("snapshot", "Copy area as image", lambda: self._tool("area")),
            ]
        )
        self.section("Color")
        swatches = QGridLayout()
        for index, (name, rgb) in enumerate(PALETTE):
            button = QToolButton(toolTip=name)
            button.setIcon(_swatch(rgb, 18))
            button.setAutoRaise(True)
            button.clicked.connect(lambda _c=False, rgb=rgb: self._set_color(rgb))
            swatches.addWidget(button, index // 8, index % 8)
        self._layout.addLayout(swatches)
        self.section("Line width")
        slider = QSlider(Qt.Orientation.Horizontal, minimum=1, maximum=12, value=2)
        slider.valueChanged.connect(lambda value: setattr(self, "_width", float(value)))
        self._layout.addWidget(slider)
        self._layout.addSpacing(10)
        self.action("note", "Show all comments", lambda: host.show_panel("comments"))  # type: ignore[attr-defined]
        self.finish()

    def _tool(self, name: str) -> None:
        options = {"width": self._width}
        if self._color is not None:
            options["color"] = self._color
        self.host.set_view_tool(name, **options)  # type: ignore[attr-defined]

    def _set_color(self, rgb: tuple[float, float, float]) -> None:
        self._color = rgb


class EditPanel(_ActionPanel):
    def __init__(self, host: ToolHost) -> None:
        super().__init__(host)
        self.section("Modify page")
        self.row(
            [
                (
                    "rotate-left",
                    "Rotate page left",
                    lambda: self._pages("pages.rotate", degrees=-90),
                ),
                (
                    "rotate-right",
                    "Rotate page right",
                    lambda: self._pages("pages.rotate", degrees=90),
                ),
                ("insert", "Insert blank page after", self._insert_blank),
                ("trash", "Delete page", lambda: self._pages("pages.delete")),
                ("extract", "Extract page…", self._extract),
            ],
            columns=5,
        )
        self.action("thumbnails", "Organize pages", lambda: host.open_tool("organize"))  # type: ignore[attr-defined]
        self.section("Edit content")
        self.action(
            "annotate",
            "Edit text",
            lambda: host.set_view_tool("edit-text"),  # type: ignore[attr-defined]
        )
        self.section("Add content")
        self.action("text", "Text", lambda: host.set_view_tool("freetext", font_size=12.0))  # type: ignore[attr-defined]
        self.action("image", "Image", self._add_image)
        self.action("link", "Link", self._add_link)
        self.action("stamp", "Stamp", lambda: host.open_tool("stamps"))  # type: ignore[attr-defined]
        self.action("text", "Header, footer and watermark", lambda: host.open_tool("decorate"))  # type: ignore[attr-defined]
        self.section("Other options")
        self.action("merge", "Combine files", lambda: host.open_tool("combine"))  # type: ignore[attr-defined]
        self.action("redact", "Redact a PDF", lambda: host.open_tool("redact"))  # type: ignore[attr-defined]
        self.action("form", "Prepare a form", lambda: host.open_tool("prepare-form"))  # type: ignore[attr-defined]
        self.finish()

    def _pages(self, operation: str, **kwargs: object) -> None:
        info = self.host.document()
        if info is None:
            return
        self.host.apply_edit(
            self.host.engine.run(
                info.doc_id, operation, indexes=[self.host.current_page()], **kwargs
            )
        )

    def _insert_blank(self) -> None:
        info = self.host.document()
        if info is not None:
            self.host.apply_edit(
                self.host.engine.run(
                    info.doc_id, "pages.insert_blank", at=self.host.current_page() + 1
                )
            )

    def _extract(self) -> None:
        info = self.host.document()
        if info is None:
            return
        page = self.host.current_page()
        default = str(Path(info.path).with_name(f"{Path(info.path).stem} - page {page + 1}.pdf"))
        path, _ = QFileDialog.getSaveFileName(self, "Extract page", default, "PDF files (*.pdf)")
        if path:
            future = self.host.engine.run(info.doc_id, "pages.extract", indexes=[page], path=path)
            future.add_done_callback(lambda _f: None)
            self.host.show_message(f"Saved page {page + 1} as {Path(path).name}")

    def _add_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Add image", "", "Images (*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff)"
        )
        if path:
            self.host.place_image(Path(path).read_bytes(), "stamp")  # type: ignore[attr-defined]

    def _add_link(self) -> None:
        def chosen(page: int, rect) -> None:
            target, ok = QInputDialog.getText(
                self, "Add link", "Web address, or a page number to jump to:"
            )
            info = self.host.document()
            if not ok or not target.strip() or info is None:
                return
            target = target.strip()
            kwargs = (
                {"target_page": int(target) - 1}
                if target.isdigit()
                else {
                    "uri": target
                    if "://" in target or target.startswith("mailto:")
                    else f"https://{target}"
                }
            )
            self.host.apply_edit(
                self.host.engine.run(info.doc_id, "links.add", page=page, rect=rect, **kwargs)
            )

        self.host.request_area("Drag over the area that should become a link", chosen)


def _open_chat(prompt: str | None):
    return lambda host: host.open_chat(prompt)  # type: ignore[attr-defined]


TOOL = [
    ToolSpec(
        "fill-sign",
        "Fill & Sign",
        "signature",
        "Review & sign",
        "Fill in forms, add text and marks, and sign.",
        FillSignPanel,
        order=10,
    ),
    ToolSpec(
        "comment",
        "Add comments",
        "note",
        "Review & sign",
        "Highlight, underline, add notes, draw and add text boxes.",
        CommentPanel,
        order=20,
    ),
    ToolSpec(
        "edit",
        "Edit a PDF",
        "annotate",
        "Edit",
        "Add text, images and links; rotate, insert and delete pages.",
        EditPanel,
        order=10,
    ),
    ToolSpec(
        "ai-assistant",
        "AI Assistant",
        "sparkles",
        "AI",
        "Ask questions about this document and get answers with page references.",
        action=_open_chat(None),
        order=10,
    ),
    ToolSpec(
        "ai-summary",
        "Generative summary",
        "sparkles",
        "AI",
        "Summarize the whole document in a few paragraphs.",
        action=_open_chat("Summarize this document."),
        order=20,
    ),
]

_ = (QFrame, QWidget)
