"""Comments: every annotation in the document, grouped by page and filterable by kind."""

import weakref

from PySide6.QtCore import QEvent, QLocale, QModelIndex, QObject, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QColorDialog,
    QInputDialog,
    QMenu,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QWidget,
)

from pdfchat.core.engine.types import Annotation
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import (
    HEADER,
    ApplyEdit,
    ListView,
    Panel,
    Picker,
    SectionModel,
    count_text,
    friendly_date,
    full_date,
    grouped_rows,
    paint_header,
    paint_row_background,
    qcolor,
    render_icon,
    row_state,
    themed_icon,
    wrap_text,
)
from pdfchat.ui.theme import current_theme

KINDS = {
    # PDF subtype: (icon, label, filter group)
    "Text": ("note", "Note", "Notes"),
    "FreeText": ("text", "Text box", "Text boxes"),
    "Highlight": ("highlight", "Highlight", "Highlights"),
    "Underline": ("underline", "Underline", "Underlines"),
    "Squiggly": ("underline", "Squiggly underline", "Underlines"),
    "StrikeOut": ("strikethrough", "Strikethrough", "Strikethroughs"),
    "Ink": ("draw", "Drawing", "Drawings"),
    "PolyLine": ("draw", "Polyline", "Drawings"),
    "Square": ("shape", "Rectangle", "Shapes"),
    "Circle": ("ellipse", "Ellipse", "Shapes"),
    "Polygon": ("shape", "Polygon", "Shapes"),
    "Line": ("line", "Line", "Shapes"),
    "Stamp": ("stamp", "Stamp", "Stamps"),
    "FileAttachment": ("paperclip", "Attached file", "Attachments"),
    "Redact": ("redact", "Redaction", "Redactions"),
    "Caret": ("text", "Text insertion", "Other"),
}
GROUPS = (
    "Notes", "Highlights", "Underlines", "Strikethroughs", "Text boxes", "Drawings", "Shapes",
    "Stamps", "Attachments", "Redactions", "Other",
)  # fmt: skip
"""Filter groups in menu order."""
COLORS = (
    ("Yellow", (1.0, 0.84, 0.0)),
    ("Green", (0.3, 0.8, 0.35)),
    ("Blue", (0.2, 0.55, 1.0)),
    ("Pink", (1.0, 0.42, 0.7)),
    ("Red", (0.93, 0.2, 0.2)),
    ("Purple", (0.62, 0.38, 0.95)),
)
FIXED_COLOR = {"FreeText", "Stamp"}
"""Kinds whose color can't be changed: text boxes refuse, stamps keep their artwork."""
BADGE, PADDING, ROW_INSET = 24, 8, 8


def kind_of(annotation: Annotation) -> tuple[str, str, str]:
    """``(icon, label, filter group)`` for an annotation's PDF subtype."""
    return KINDS.get(annotation.kind, ("annotate", annotation.kind or "Annotation", "Other"))


def _describe(annotation: Annotation) -> str:
    label = kind_of(annotation)[1]
    return f"{label}: {annotation.contents}" if annotation.contents else label


def _tooltip(annotation: Annotation) -> str:
    parts = [kind_of(annotation)[1], annotation.author, full_date(annotation.modified)]
    return " · ".join(part for part in parts if part)


class _CommentDelegate(QStyledItemDelegate):
    """Page headers, and comments: a kind badge in the annotation's color, the author (or the
    kind) and date, then up to two lines of the comment."""

    def __init__(self, panel: "CommentsPanel") -> None:
        super().__init__(panel)
        self._panel = weakref.proxy(panel)  # no cycle: panels must be freed by refcount
        self._icons: dict[tuple[str, str, float], QPixmap] = {}

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        kind, annotation = self._panel.model.rows[index.row()]
        metrics = option.fontMetrics
        if kind == HEADER:
            return QSize(100, metrics.height() + 14)
        lines = len(self._preview(annotation, option.font, self._text_width())[0])
        text_height = metrics.height() + lines * metrics.lineSpacing() + (2 if lines else 0)
        return QSize(100, 2 * PADDING + max(BADGE, text_height))

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        colors = current_theme().colors
        kind, item = self._panel.model.rows[index.row()]
        if kind == HEADER:
            page, count = item
            title, count = f"Page {page + 1}", QLocale().toString(count)
            paint_header(painter, option.rect, option.font, colors, title, count)
            return
        annotation: Annotation = item
        selected, focused, hovered = row_state(option, self._panel.list)
        rect = option.rect.adjusted(ROW_INSET, 1, -ROW_INSET, -1)
        paint_row_background(painter, rect, colors, selected, focused, hovered)
        icon, label, _ = kind_of(annotation)
        text_color = qcolor(colors.accent_text if focused else colors.text)
        quiet_color = qcolor(colors.accent_text if focused else colors.secondary)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        badge = QRect(rect.x() + 10, rect.y() + PADDING - 1, BADGE, BADGE)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_badge_color(annotation, colors.hover, focused))
        painter.drawEllipse(badge)
        ratio = painter.device().devicePixelRatioF()
        pixmap = self._icon(icon, text_color, ratio)
        painter.drawPixmap(badge.x() + (BADGE - 14) // 2, badge.y() + (BADGE - 14) // 2, pixmap)

        metrics = option.fontMetrics
        left = badge.right() + 11
        width = rect.right() - 10 - left
        date = friendly_date(annotation.modified)
        date_width = metrics.horizontalAdvance(date) + 8 if date else 0
        title_font = QFont(option.font)
        title_font.setWeight(QFont.Weight.DemiBold)
        title = annotation.author or label
        title_box = QRect(left, rect.y() + PADDING - 2, width - date_width, metrics.height())
        painter.setFont(title_font)
        painter.setPen(text_color)
        elided = QFontMetrics(title_font).elidedText(
            title, Qt.TextElideMode.ElideRight, title_box.width()
        )
        align = Qt.AlignmentFlag.AlignVCenter
        painter.drawText(title_box, align | Qt.AlignmentFlag.AlignLeft, elided)
        painter.setFont(option.font)
        if date:
            painter.setPen(quiet_color)
            date_box = QRect(left + width - date_width, title_box.y(), date_width, metrics.height())
            painter.drawText(date_box, align | Qt.AlignmentFlag.AlignRight, date)
        lines, is_comment = self._preview(annotation, option.font, width)
        painter.setPen(text_color if is_comment else quiet_color)
        y = title_box.bottom() + 3
        for line in lines:
            box = QRect(left, y, width, metrics.lineSpacing())
            painter.drawText(box, align | Qt.AlignmentFlag.AlignLeft, line)
            y += metrics.lineSpacing()
        painter.restore()

    def clear_icons(self) -> None:
        self._icons.clear()

    def _preview(self, annotation: Annotation, font: QFont, width: int) -> tuple[list[str], bool]:
        """The lines under the title, and whether they are the comment (or just the kind)."""
        if annotation.contents.strip():
            return wrap_text(annotation.contents, font, width, 2), True
        if annotation.author:  # the title shows the author; say what kind of mark it is
            return [kind_of(annotation)[1]], False
        return [], False

    def _text_width(self) -> int:
        """Matches the text column :meth:`paint` lays out."""
        return self._panel.list.viewport().width() - 2 * ROW_INSET - BADGE - 31

    def _icon(self, name: str, color: QColor, ratio: float) -> QPixmap:
        key = (name, color.name(), ratio)
        if key not in self._icons:
            self._icons[key] = render_icon(name, 14, color, ratio)
        return self._icons[key]


def _badge_color(annotation: Annotation, fallback: str, focused: bool) -> QColor:
    if focused:
        return QColor(255, 255, 255, 60)
    if not annotation.color or len(annotation.color) < 3:
        return qcolor(fallback)
    if len(annotation.color) == 4:  # CMYK
        c, m, y, k = annotation.color
        rgb = ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    else:
        rgb = annotation.color[:3]
    red, green, blue = (round(255 * max(0.0, min(1.0, part))) for part in rgb)
    return QColor(red, green, blue, 90)


class CommentsPanel(Panel):
    """Every annotation, grouped by page, with an icon per kind, the author, the date and the
    start of the comment; a popup filters by kind. Picking one emits ``page_requested`` and
    ``annotation_activated``. With ``apply_edit``, the context menu (and the Delete key)
    edits the comment, changes the color or deletes it."""

    annotation_activated = Signal(int, int)
    """Page and xref of the annotation the user picked."""

    title = "Comments"
    no_document = ("note", "No document", "Open a PDF to see its comments here.")

    def __init__(
        self,
        engine: EngineClient,
        parent: QWidget | None = None,
        *,
        apply_edit: ApplyEdit | None = None,
    ) -> None:
        super().__init__(engine, parent, apply_edit=apply_edit)
        self._annotations: list[Annotation] = []
        self._filter: str | None = None
        self._filter_button = QToolButton(objectName="panelPopup")
        self._filter_button.setProperty("icon_name", "chevron-down")
        self._filter_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._filter_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._filter_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)  # chevron last
        self._filter_button.setToolTip("Show only some kinds of comments")
        self._filter_menu = QMenu(self)
        self._filter_menu.triggered.connect(self._filter_chosen)
        self._filter_button.setMenu(self._filter_menu)
        self.header.addWidget(self._filter_button)

        self.model = SectionModel(_describe, self, tooltip=_tooltip)
        self.list = ListView()
        self.list.setModel(self.model)
        self._delegate = _CommentDelegate(self)
        self.list.setItemDelegate(self._delegate)
        self.list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._menu_requested)
        self.list.installEventFilter(self)
        self._picker = Picker(self.list)
        self._picker.picked.connect(self._picked)
        self.stack.addWidget(self.list)
        self.setFocusProxy(self.list)
        self._update_filter_menu()
        self.apply_theme()

    @property
    def annotations(self) -> list[Annotation]:
        """Every annotation in the document, filtered or not."""
        return list(self._annotations)

    @property
    def shown(self) -> list[Annotation]:
        """The annotations the list shows under the current filter."""
        return [item for kind, item in self.model.rows if kind != HEADER]

    @property
    def filter(self) -> str | None:
        return self._filter

    def set_filter(self, group: str | None) -> None:
        """Show only one group of :data:`GROUPS` (e.g. "Highlights"), or everything."""
        self._filter = group
        self._show(keep=self.selected())

    def selected(self) -> Annotation | None:
        index = self.list.currentIndex()
        if not index.isValid() or not self.list.selectionModel().isSelected(index):
            return None
        kind, item = self.model.rows[index.row()]
        return None if kind == HEADER else item

    def edit_comment(self, annotation: Annotation) -> None:
        text, ok = QInputDialog.getMultiLineText(
            self, "Edit Comment", f"Comment on this {kind_of(annotation)[1].lower()}:",
            annotation.contents,
        )  # fmt: skip
        if ok and text != annotation.contents:
            self.set_comment(annotation, text)

    def set_comment(self, annotation: Annotation, text: str) -> None:
        self._update(annotation, contents=text)

    def set_color(self, annotation: Annotation, color: tuple[float, float, float]) -> None:
        self._update(annotation, color=tuple(color))

    def delete_annotation(self, annotation: Annotation) -> None:
        if self.can_edit:
            self.edit(
                self.engine.run(
                    self.info.doc_id, "annots.delete", page=annotation.page, xref=annotation.xref
                )
            )

    # Panel hooks

    def reset(self) -> None:
        self._annotations = []
        self._filter = None
        self.model.set_rows([])
        self._update_filter_menu()

    def load(self) -> None:
        self.request(
            self.engine.run(self.info.doc_id, "annots.list"), self._loaded, self.selected()
        )

    def theme_changed(self) -> None:
        self._delegate.clear_icons()
        self.list.viewport().update()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.KeyPress
            and watched is self.list
            and event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
            and self.can_edit
            and (annotation := self.selected()) is not None
        ):
            self.delete_annotation(annotation)
            return True
        return False

    # Helpers

    def _loaded(self, annotations: list[Annotation], keep: Annotation | None) -> None:
        self._annotations = sorted(annotations, key=lambda a: a.page)  # stable within a page
        groups = {kind_of(a)[2] for a in self._annotations}
        if self._filter not in groups:
            self._filter = None
        self._show(keep)

    def _show(self, keep: Annotation | None = None) -> None:
        self._update_filter_menu()
        if not self._annotations:
            self.model.set_rows([])
            self.show_empty(
                "note", "No comments", "Highlights, notes and drawings in this document show here."
            )
            return
        shown = [
            a for a in self._annotations if self._filter is None or kind_of(a)[2] == self._filter
        ]
        rows = grouped_rows(shown, lambda a: a.page)
        self.model.set_rows(rows)
        self.stack.setCurrentWidget(self.list)
        entries = [row for row, (kind, _) in enumerate(rows) if kind != HEADER]
        target = None
        if keep is not None:
            target = next(
                (row for row in entries if _same(rows[row][1], keep)),
                None,
            )
        if target is not None:
            self._picker.set_current(self.model.index(target))
            self.list.scrollTo(self.model.index(target))
        elif entries:  # a current row, unselected, so focusing the list doesn't pick one
            self._picker.set_current(
                self.model.index(entries[0]), self.list.selectionModel().SelectionFlag.NoUpdate
            )

    def _update_filter_menu(self) -> None:
        menu = self._filter_menu
        menu.clear()
        counts: dict[str, int] = {}
        for annotation in self._annotations:
            group = kind_of(annotation)[2]
            counts[group] = counts.get(group, 0) + 1
        everything = menu.addAction(f"All Comments ({QLocale().toString(len(self._annotations))})")
        everything.setCheckable(True)
        everything.setChecked(self._filter is None)
        everything.setData("")
        if counts:
            menu.addSeparator()
        for group in GROUPS:
            if group in counts:
                action = menu.addAction(f"{group} ({QLocale().toString(counts[group])})")
                action.setCheckable(True)
                action.setChecked(group == self._filter)
                action.setData(group)
        self._filter_button.setText(self._filter or "All")
        self._filter_button.setEnabled(bool(self._annotations))
        tip = count_text(len(self.shown), "comment") if self._annotations else ""
        self._filter_button.setToolTip(f"Show only some kinds of comments\n{tip}".strip())

    def _filter_chosen(self, action: QAction) -> None:
        self.set_filter(action.data() or None)

    def _update(self, annotation: Annotation, **changes: object) -> None:
        if self.can_edit:
            self.edit(
                self.engine.run(
                    self.info.doc_id,
                    "annots.update",
                    page=annotation.page,
                    xref=annotation.xref,
                    **changes,
                )
            )

    def _picked(self, index: QModelIndex) -> None:
        kind, annotation = self.model.rows[index.row()]
        if kind != HEADER:
            self.page_requested.emit(annotation.page)
            self.annotation_activated.emit(annotation.page, annotation.xref)

    def _menu_requested(self, position: QPoint) -> None:
        index = self.list.indexAt(position)
        if not index.isValid() or self.model.rows[index.row()][0] == HEADER:
            return
        self._picker.set_current(index)
        menu = self.annotation_menu(self.model.rows[index.row()][1])
        if not menu.isEmpty():
            menu.exec(self.list.viewport().mapToGlobal(position))
        menu.deleteLater()

    def annotation_menu(self, annotation: Annotation) -> QMenu:
        """The context menu for ``annotation``."""
        menu = QMenu(self)
        if annotation.contents:
            menu.addAction(
                themed_icon("copy", menu=True),
                "Copy Comment",
                lambda: QGuiApplication.clipboard().setText(annotation.contents),
            )
        if not self.can_edit:
            return menu
        if annotation.contents:
            menu.addSeparator()
        menu.addAction(
            themed_icon("note", menu=True), "Edit Comment…", lambda: self.edit_comment(annotation)
        )
        if annotation.kind not in FIXED_COLOR:
            colors = menu.addMenu("Change Color")
            for name, rgb in COLORS:
                colors.addAction(
                    _swatch(rgb), name, lambda rgb=rgb: self.set_color(annotation, rgb)
                )
            colors.addSeparator()
            colors.addAction("Other…", lambda: self._pick_color(annotation))
        menu.addSeparator()
        menu.addAction(
            themed_icon("trash", menu=True), "Delete", lambda: self.delete_annotation(annotation)
        )
        return menu

    def _pick_color(self, annotation: Annotation) -> None:
        start = _badge_color(annotation, "#ffd60a", False)
        start.setAlpha(255)
        color = QColorDialog.getColor(start, self, "Comment Color")
        if color.isValid():
            self.set_color(annotation, (color.redF(), color.greenF(), color.blueF()))


def _same(a: Annotation, b: Annotation) -> bool:
    return (a.page, a.xref) == (b.page, b.xref)


def _swatch(rgb: tuple[float, float, float]) -> QIcon:
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QColor(0, 0, 0, 60))
    painter.setBrush(QColor.fromRgbF(*rgb))
    painter.drawEllipse(1, 1, 14, 14)
    painter.end()
    return QIcon(pixmap)
