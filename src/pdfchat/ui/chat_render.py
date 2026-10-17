"""Chat answers as rich text: Markdown with typeset LaTeX math and page citations.

Qt's Markdown reader (md4c: CommonMark with GitHub tables, task lists and strikethrough) builds
the document. Formulas are cut out of the text first, so Markdown never sees their underscores
and backslashes, and come back as inline objects typeset with ziamath: inline math sits on the
text baseline, display math is centred on a line of its own, and both shrink to fit the width.
:func:`decorations` and :func:`paint_decorations` draw what Qt's text layout can't, such as
rounded code backgrounds, citation pills and task check boxes.
"""

import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QByteArray, QPointF, QRectF, QSizeF, Qt, QUrl
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontDatabase,
    QFontInfo,
    QFontMetrics,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPyTextObject,
    QTextBlock,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFrame,
    QTextFrameFormat,
    QTextLength,
    QTextList,
    QTextListFormat,
    QTextOption,
    QTextTable,
)
from PySide6.QtSvg import QSvgRenderer

from pdfchat.ui.theme import current_theme

log = logging.getLogger(__name__)

MARKDOWN = (
    QTextDocument.MarkdownFeature.MarkdownDialectGitHub
    | QTextDocument.MarkdownFeature.MarkdownNoHTML
)
EMOJI_FONTS = ("Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji")
CODE_FONTS = (
    "Cascadia Mono",
    "Consolas",
    "SF Mono",
    "Menlo",
    "JetBrains Mono",
    "DejaVu Sans Mono",
    "Noto Sans Mono",
    "Liberation Mono",
    "Courier New",
)
LINK_SCHEMES = ("http", "https", "mailto")

MATH_OBJECT = QTextFormat.ObjectTypes.UserObject.value + 1
"""Object type of a typeset formula in a rendered document."""
_USER = QTextFormat.Property.UserProperty.value
TEX = _USER + 1
"""Char property: the TeX of a formula object."""
DISPLAY = _USER + 2
"""Char property: whether a formula is display math."""
SOURCE = _USER + 3
"""Char property: what copying gives instead of the text shown (formulas, citations)."""
DECORATION = _USER + 4
"""Block or char property naming what :func:`paint_decorations` draws behind the text."""
MATH_SIZE = _USER + 5
MATH_COLOR = _USER + 6
SERIAL = _USER + 7
"""Char property, unique per object, so neighbouring formulas or pills never merge."""
CHECKED = _USER + 8
"""Block property: whether a task list item is done."""

PARAGRAPH = 10.0
"""Space between paragraphs, in pixels."""
ITEM = 4.0
INDENT = 20.0
QUOTE_INDENT = 14.0
CODE_PADDING = (10.0, 8.0)
"""Horizontal and vertical padding inside code blocks."""
MATH_SPACE = 8.0
HEADINGS = {1: (1.28, 18.0), 2: (1.16, 16.0), 3: (1.06, 14.0)}
"""Size relative to the text and space above, per heading level; deeper levels use 1.0, 12."""
MATH_SCALE = 1.15
"""Formula size relative to the text around it."""
FORMULA_CACHE = 512
IMAGE_CACHE = 256

CITATION = re.compile(r"\[(?:pp?|pages?)\.?\s*(\d+(?:\s*[^\w\s\]]{1,2}\s*\d+)*)\]", re.IGNORECASE)
"""[p. 4], [p. 4-5], [pp. 4-5] with any dash, or [p. 4, 6]; a range links to its first page."""
_CITATION_PART = re.compile(r"(\d+)(?:\s*[^\w\s]{1,2}\s*(\d+))?")
_OPEN, _CLOSE = "\ue000", "\ue001"
_PLACEHOLDER = re.compile(f"{_OPEN}(\\d+){_CLOSE}")
_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_OBJECT = "\ufffc"
_JOINER = "\u2060"
_PAD = "\u202f"
"""A narrow no-break space on each side of inline code, inside its pill."""
_FRAME_END = "\ufdd1"

_SPECIAL = re.compile(r"[`$\\]")
_FENCE = re.compile(
    r"^[ \t]*(?:>[ \t]?)*[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)?"
    r"(?P<fence>`{3,}|~{3,})(?P<info>.*)$"
)
_BLANK = re.compile(r"^[\s>]*$")
_QUOTED = re.compile(r"^[ \t]*>")
_QUOTE_MARKS = re.compile(r"\n[ \t]*(?:>[ \t]?)+")
_BEGIN = re.compile(r"\\begin\s*\{([A-Za-z]+\*?)\}")
_ENVIRONMENT_NAMES = (
    "equation align gather multline flalign alignat eqnarray displaymath split aligned "
    "gathered matrix pmatrix bmatrix Bmatrix vmatrix Vmatrix cases array"
).split()
ENVIRONMENTS = frozenset(_ENVIRONMENT_NAMES + [name + "*" for name in _ENVIRONMENT_NAMES])
"""LaTeX environments typeset as display math even without ``$$`` around them."""
_ALIASES = {
    "equation": "",
    "displaymath": "",
    "align": "aligned",
    "flalign": "aligned",
    "alignat": "aligned",
    "eqnarray": "aligned",
    "gather": "gathered",
    "multline": "gathered",
}
"""Numbered environments the typesetter lacks, as the unnumbered ones it has."""
_ENVIRONMENT = re.compile(r"\\(begin|end)\s*\{([A-Za-z]+)\*?\}")
_ALIGNAT_COLUMNS = re.compile(r"(\\begin\s*\{alignat\*?\})\s*\{\d+\}")
_TEX_CITATION = re.compile(
    r"\[\s*(?:pp?|pages?)\.?(?:\s|~|\\[ ,;:])*\d+(?:\s*[^\w\s\]]{1,2}\s*\d+)*\s*\]",
    re.IGNORECASE,
)
_EMPTY_TEXT = re.compile(
    r"\\(?:text|textrm|textup|textnormal|mathrm|mbox)\s*\{(?:\s|~|\\[ ,;:]|\\q?quad)*\}"
)
_SPACING = r"(?:\s|~|(?<!\\)\\[ ,;:!]|\\q?quad(?![A-Za-z]))"
_EDGE_SPACING = re.compile(f"^{_SPACING}+|{_SPACING}+$")
_NUMBERING = re.compile(r"\\(?:label|tag\*?)\s*\{[^{}]*\}|\\(?:nonumber|notag)(?![A-Za-z])")
_UNKNOWN_COMMAND = re.compile(r"\\[A-Za-z]")
_VIEW_BOX = re.compile(r'viewBox="([-\d.e]+) ([-\d.e]+) ([-\d.e]+) ([-\d.e]+)"')


# Finding math


@dataclass(frozen=True)
class Math:
    """A formula in an answer."""

    source: str
    """As written, with its delimiters."""
    tex: str
    """What gets typeset: no delimiters, labels, equation numbers or page citations."""
    display: bool
    citations: tuple[str, ...] = ()
    """Page citations that were written inside the formula, such as ``[p. 6]``."""


def find_math(text: str) -> list[tuple[int, int, Math]]:
    """The complete formulas in ``text`` outside code, as ``(start, end, math)`` in order.

    ``$...$`` follows Pandoc's rule, so prices such as "$5 and $10" stay text: the opening
    ``$`` is followed by a non-space, the closing one follows a non-space and isn't followed
    by a digit. ``$$...$$``, ``\\(...\\)``, ``\\[...\\]`` and bare math environments count
    too. A formula still missing its closing delimiter, as while an answer streams in, stays
    text; so does one that would span a blank line.
    """
    found = []
    for offset, paragraph in _paragraphs(text):
        quoted = bool(_QUOTED.match(paragraph))
        for start, end, inner, display in _scan(paragraph):
            if quoted:
                inner = _QUOTE_MARKS.sub("\n", inner)
            tex, citations = _clean_tex(inner)
            if tex or citations:
                math_ = Math(paragraph[start:end], tex, display, citations)
                found.append((offset + start, offset + end, math_))
    return found


def _paragraphs(text: str) -> Iterator[tuple[int, str]]:
    """Runs of non-blank lines outside fenced code blocks, with their offsets."""
    fence: tuple[str, int] | None = None
    start: int | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        match = _FENCE.match(content)
        if fence is not None:
            if (
                match
                and match["fence"][0] == fence[0]
                and len(match["fence"]) >= fence[1]
                and not match["info"].strip()
            ):
                fence = None
        elif match and not (match["fence"][0] == "`" and "`" in match["info"]):
            if start is not None:
                yield start, text[start:offset]
                start = None
            fence = (match["fence"][0], len(match["fence"]))
        elif _BLANK.match(content):
            if start is not None:
                yield start, text[start:offset]
                start = None
        elif start is None:
            start = offset
        offset += len(line)
    if start is not None:
        yield start, text[start:]


def _scan(text: str) -> Iterator[tuple[int, int, str, bool]]:
    """Formulas in one paragraph: ``(start, end, TeX between the delimiters, display)``."""
    position = 0
    while match := _SPECIAL.search(text, position):
        start = match.start()
        char = text[start]
        if char == "`":  # code spans hide everything in them
            ticks = _run(text, start, "`")
            position = _code_span_end(text, start + ticks, ticks) or start + ticks
            continue
        found = _dollar_math(text, start) if char == "$" else _backslash_math(text, start)
        if found:
            yield found
            position = found[1]
        else:
            position = start + (_run(text, start, "$") if char == "$" else 2)


def _run(text: str, start: int, char: str) -> int:
    end = start
    while end < len(text) and text[end] == char:
        end += 1
    return end - start


def _code_span_end(text: str, position: int, ticks: int) -> int | None:
    while (found := text.find("`", position)) >= 0:
        length = _run(text, found, "`")
        if length == ticks:
            return found + length
        position = found + length
    return None


def _dollar_math(text: str, start: int) -> tuple[int, int, str, bool] | None:
    if text.startswith("$$$", start):  # "$$$" means money, not math
        return None
    if text.startswith("$$", start):
        position = start + 2
        while (end := text.find("$$", position)) >= 0:
            if text[end - 1] != "\\":
                inner = text[start + 2 : end]
                return (start, end + 2, inner, True) if inner.strip() else None
            position = end + 1
        return None
    following = text[start + 1 : start + 2]
    if not following or following.isspace():
        return None
    position = start + 1
    while (end := text.find("$", position)) >= 0:
        if text[end - 1] == "\\":  # a dollar sign inside the formula
            position = end + 1
            continue
        if text[end - 1].isspace() or text[end + 1 : end + 2].isdigit():
            return None  # "$5 and $10": a price, not math
        return start, end + 1, text[start + 1 : end], False
    return None


def _backslash_math(text: str, start: int) -> tuple[int, int, str, bool] | None:
    pair = text[start : start + 2]
    if pair in ("\\(", "\\["):
        end = text.find("\\)" if pair == "\\(" else "\\]", start + 2)
        inner = text[start + 2 : end]
        if end < 0 or not inner.strip() or CITATION.fullmatch(f"[{inner}]"):
            return None  # \[p. 6\] is an escaped citation, not math
        return start, end + 2, inner, pair == "\\["
    begin = _BEGIN.match(text, start)
    if begin and begin[1] in ENVIRONMENTS:
        end = re.compile(r"\\end\s*\{" + re.escape(begin[1]) + r"\}").search(text, begin.end())
        if end:
            return start, end.end(), text[start : end.end()], True
    return None


def _clean_tex(tex: str) -> tuple[str, tuple[str, ...]]:
    """TeX ready to typeset, and the page citations taken out of it."""
    citations = tuple(_tidy_citation(match[0]) for match in _TEX_CITATION.finditer(tex))
    if citations:
        tex = _EMPTY_TEXT.sub("", _TEX_CITATION.sub("", tex))
    tex = _ALIGNAT_COLUMNS.sub(r"\1", _NUMBERING.sub("", tex))
    tex = _ENVIRONMENT.sub(_alias, tex)
    return _EDGE_SPACING.sub("", tex).strip(), citations


def _tidy_citation(text: str) -> str:
    """``[ p.~6 ]`` as ``[p. 6]``."""
    words = re.sub(r"~|\\[ ,;:]", " ", text).strip("[] ").split()
    return f"[{' '.join(words)}]"


def _alias(match: re.Match) -> str:
    name = _ALIASES.get(match[2])
    if name is None:
        return match[0]
    return f"\\{match[1]}{{{name}}}" if name else ""


# Typesetting


@dataclass(frozen=True)
class Formula:
    """A typeset formula: SVG drawn in black, measured in pixels."""

    svg: bytes
    width: float
    height: float
    baseline: float
    """Distance from the top down to the baseline."""


_formulas: OrderedDict[tuple[str, bool, float], Formula | None] = OrderedDict()
_images: OrderedDict[tuple[Formula, int, float, float], QImage] = OrderedDict()
_lock = threading.Lock()


def typeset(tex: str, *, display: bool, size: float) -> Formula | None:
    """``tex`` typeset at ``size`` pixels, or ``None`` when it isn't LaTeX the typesetter
    understands. Results are cached; this never raises."""
    key = (tex, display, round(size, 2))
    with _lock:
        if key in _formulas:
            _formulas.move_to_end(key)
            return _formulas[key]
        formula = _typeset(*key)
        _formulas[key] = formula
        while len(_formulas) > FORMULA_CACHE:
            _formulas.popitem(last=False)
        return formula


def warm_up() -> None:
    """Load the typesetter and its math font ahead of the first formula; for a worker thread."""
    typeset("x", display=False, size=16)


def _typeset(tex: str, display: bool, size: float) -> Formula | None:
    try:
        import ziamath

        ziamath.config.svg2 = False  # Qt's SVG renderer can't draw <symbol> and <use> glyphs
        typeset_math = ziamath.Latex(tex, size=size, inline=not display)
        if _unsupported(typeset_math):
            return None
        svg = typeset_math.svg()
    except Exception as exc:  # any malformed TeX: show the source instead
        log.debug("Can't typeset %r: %s", tex, exc)
        return None
    box = _VIEW_BOX.search(svg)
    if box is None:
        return None
    width, height = float(box[3]), float(box[4])
    if not (0 < width < 100_000 and 0 < height < 100_000):
        return None
    return Formula(svg.encode(), width, height, -float(box[2]))


def _unsupported(typeset_math: object) -> bool:
    """Whether the formula has unknown commands, which come out as literal text, or
    characters its font lacks."""
    font = typeset_math.font
    for element in typeset_math.mathml.iter():
        text = element.text or ""
        if _UNKNOWN_COMMAND.search(text):
            return True
        if any(not char.isspace() and font.glyphindex(char) == 0 for char in text):
            return True
    return False


def formula_image(
    formula: Formula, color: QColor, scale: float = 1.0, ratio: float = 1.0
) -> QImage:
    """``formula`` drawn in ``color`` at ``scale``, for a screen of device pixel ``ratio``."""
    key = (formula, QColor(color).rgba(), round(scale, 3), round(ratio, 3))
    image = _images.get(key)
    if image is not None:
        _images.move_to_end(key)
        return image
    width, height = formula.width * key[2] * key[3], formula.height * key[2] * key[3]
    image = QImage(
        max(1, math.ceil(width)),
        max(1, math.ceil(height)),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(formula.svg)).render(painter, QRectF(0, 0, width, height))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(image.rect(), QColor(color))  # the SVG is black: recolour every stroke
    painter.end()
    image.setDevicePixelRatio(key[3])
    _images[key] = image
    while len(_images) > IMAGE_CACHE:
        _images.popitem(last=False)
    return image


def math_size(font: QFont) -> float:
    """The pixel size for formulas in text set in ``font``: a little larger than the text,
    since the math font is lighter and smaller on the body than interface fonts."""
    return QFontInfo(font).pixelSize() * MATH_SCALE


class _FormulaObject(QPyTextObject):
    """Draws formula objects: inline ones on the text baseline, all fitted to the width."""

    def intrinsicSize(self, document: QTextDocument, position: int, fmt: QTextFormat) -> QSizeF:
        box = _box(document, position, fmt)
        return QSizeF(box[0], box[1]) if box else QSizeF(0, 0)

    def drawObject(
        self,
        painter: QPainter,
        rect: QRectF,
        document: QTextDocument,
        position: int,
        fmt: QTextFormat,
    ) -> None:
        box = _box(document, position, fmt)
        if box is None:
            return
        _width, _height, scale, formula = box
        top = rect.y()
        if not fmt.boolProperty(DISPLAY):  # Qt centres the object in its line: use the baseline
            top = _baseline(document, position, rect) - formula.baseline * scale
        device = painter.device()
        ratio = device.devicePixelRatioF() if device is not None else 1.0
        image = formula_image(formula, fmt.colorProperty(MATH_COLOR), scale, ratio)
        # At its own size and on whole device pixels: any resampling drops thin strokes.
        x = round(rect.x() * ratio) / ratio
        y = round(top * ratio) / ratio
        painter.drawImage(QPointF(x, y), image)


_handler: _FormulaObject | None = None


def _formula_handler() -> _FormulaObject:
    global _handler
    if _handler is None:
        _handler = _FormulaObject()
    return _handler


def _box(
    document: QTextDocument, position: int, fmt: QTextFormat
) -> tuple[float, float, float, Formula] | None:
    """Width and height of the object at ``position``, and the formula's scale.

    An inline object with vertical alignment "middle" reaches half an x-height further above
    the baseline than below it. Its height is chosen so the line grows only where the formula
    reaches beyond the text's own ascent and descent; the formula is then drawn with its
    baseline on the text's, spilling out of the object but never out of the line. A word
    joiner after every inline formula guarantees the line has text, and so those metrics.
    """
    display = fmt.boolProperty(DISPLAY)
    formula = typeset(fmt.stringProperty(TEX), display=display, size=fmt.doubleProperty(MATH_SIZE))
    if formula is None:
        return None
    room = _room(document, position)
    scale = min(1.0, room / formula.width) if room > 0 else 1.0
    width, height = formula.width * scale, formula.height * scale
    if display:
        return width, height, scale, formula
    font = fmt.toCharFormat().font()
    text = QFontMetricsF(font)
    half_x = QFontMetrics(font).xHeight() / 2  # exactly what Qt's layout uses
    ascent = formula.baseline * scale
    descent = height - ascent
    below = descent if descent > text.descent() else 0.0
    if ascent > text.ascent():
        below = max(below, ascent - half_x)
    return width, 2 * below + half_x, scale, formula


def _baseline(document: QTextDocument, position: int, rect: QRectF) -> float:
    """The baseline of the line that holds ``position``, in document coordinates."""
    block = document.findBlock(position)
    layout = block.layout()
    line = layout.lineForTextPosition(position - block.position()) if layout else None
    if line is None or not line.isValid():
        return rect.bottom()
    return document.documentLayout().blockBoundingRect(block).top() + line.y() + line.ascent()


def _room(document: QTextDocument, position: int) -> float:
    """The width a formula at ``position`` may take, or 0 for no limit."""
    width = document.textWidth()
    if width <= 0:
        return 0.0
    block = document.findBlock(position)
    fmt = block.blockFormat()
    indent = fmt.indent()
    if (text_list := block.textList()) is not None:
        indent += text_list.format().indent()
    width -= 2 * document.documentMargin() + fmt.leftMargin() + fmt.rightMargin()
    width -= indent * document.indentWidth() + abs(fmt.textIndent())
    frame = document.frameAt(position)
    if isinstance(frame, QTextTable):  # a rough share of the width for one column
        width = width / max(1, frame.columns()) - 16
    return max(width - 2, 16.0)


# Rendering


@dataclass(frozen=True, eq=False)
class RenderStyle:
    """Fonts and colours of a rendered answer."""

    font: QFont
    code_font: QFont
    text: QColor
    secondary: QColor
    link: QColor
    link_text: QColor
    """Colour of a check mark drawn on ``link``."""
    separator: QColor
    fill: QColor
    """Background of code, table headers and empty check boxes."""
    citation: QColor
    """Background of citation pills."""

    @classmethod
    def from_theme(cls, font: QFont) -> "RenderStyle":
        """The current light or dark theme's colours, with text in ``font``."""
        theme = current_theme()
        colors = theme.colors
        text = font_with_emoji(font)
        accent = _color(colors.accent)
        citation = QColor(accent)
        citation.setAlpha(56 if theme.dark else 30)
        fill = QColor(255, 255, 255, 18) if theme.dark else QColor(0, 0, 0, 13)
        return cls(
            font=text,
            code_font=code_font(text),
            text=_color(colors.text),
            secondary=_color(colors.secondary),
            link=QColor("#4aa3ff") if theme.dark else accent,
            link_text=_color(colors.accent_text),
            separator=_color(colors.separator_strong),
            fill=fill,
            citation=citation,
        )


def font_with_emoji(font: QFont) -> QFont:
    """``font`` falling back to a colour emoji font for emoji."""
    result = QFont(font)
    families = list(font.families()) or [font.family()]
    result.setFamilies([*families, *(name for name in EMOJI_FONTS if name not in families)])
    return result


def code_font(font: QFont) -> QFont:
    """A monospaced font a little smaller than ``font``."""
    available = set(QFontDatabase.families())
    families = [name for name in CODE_FONTS if name in available]
    families.append(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family())
    result = QFont(font)
    result.setFamilies([*families, *EMOJI_FONTS])
    result.setStyleHint(QFont.StyleHint.Monospace)
    result.setFixedPitch(True)
    result.setPointSizeF(_points(font) * 0.9)
    return result


def render(text: str, page_count: int, style: RenderStyle) -> QTextDocument:
    """``text`` as a document for a ``QTextBrowser``: Markdown, typeset math, and page
    citations such as [p. 6] as ``page:N`` links (pages outside ``1..page_count`` stay text).
    """
    text = text.replace(_OPEN, "").replace(_CLOSE, "")
    found = find_math(text)
    parts, last = [], 0
    for index, (start, end, _math) in enumerate(found):
        parts += [text[last:start], f"{_OPEN}{index}{_CLOSE}"]
        last = end
    parts.append(text[last:])

    document = QTextDocument()
    document.setUndoRedoEnabled(False)
    document.setDefaultFont(style.font)
    document.setMarkdown("".join(parts), MARKDOWN)
    document.setDefaultFont(style.font)
    document.setDocumentMargin(0)
    document.setIndentWidth(INDENT)
    option = document.defaultTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    option.setTabStopDistance(4 * QFontMetricsF(style.code_font).horizontalAdvance(" "))
    document.setDefaultTextOption(option)
    _Styler(document, [math_ for *_span, math_ in found], page_count, style).run()
    document.documentLayout().registerHandler(MATH_OBJECT, _formula_handler())
    return document


class _Styler:
    """Restyles the document Qt's Markdown reader built, for a narrow chat panel."""

    def __init__(
        self, document: QTextDocument, maths: list[Math], page_count: int, style: RenderStyle
    ) -> None:
        self.document = document
        self.maths = maths
        self.page_count = page_count
        self.style = style
        self.points = _points(style.font)
        self.line_gap = max(2.0, round(QFontInfo(style.font).pixelSize() * 0.22))
        self.formats: list[tuple[int, int, QTextCharFormat]] = []
        self.edits: list[tuple[int, int, Callable[[int, int], None]]] = []
        self.task_lists: list[QTextList] = []
        self.serial = 0

    def run(self) -> None:
        block, previous = self.document.begin(), QTextBlock()
        while block.isValid():
            following = block.next()
            self._block(block, previous, following)
            previous, block = block, following
        for start, end, fmt in self.formats:
            self._select(start, end).mergeCharFormat(fmt)
        for table in _tables(self.document.rootFrame()):
            self._table(table)
        for text_list in self.task_lists:
            self._task_list(text_list)
        for start, end, edit in sorted(self.edits, key=lambda e: (e[0], e[1]), reverse=True):
            edit(start, end)

    # Blocks

    def _kind(self, block: QTextBlock) -> str:
        if not block.isValid():
            return ""
        fmt = block.blockFormat()
        if (
            fmt.stringProperty(DECORATION) == "code"
            or fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            or fmt.nonBreakableLines()
        ):
            return "code"
        if fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth):
            return "rule"
        if fmt.headingLevel():
            return "heading"
        if isinstance(self.document.frameAt(block.position()), QTextTable):
            return "cell"
        if block.textList() is not None:
            return "item"
        return "paragraph"

    def _block(self, block: QTextBlock, previous: QTextBlock, following: QTextBlock) -> None:
        kind = self._kind(block)
        fmt = QTextBlockFormat(block.blockFormat())
        start, end = block.position(), block.position() + block.length() - 1
        collapse = False
        fmt.setLineHeight(self.line_gap, QTextBlockFormat.LineHeightTypes.LineDistanceHeight.value)
        if kind != "item":
            fmt.clearProperty(QTextFormat.Property.BlockMarker)  # Qt leaks it past task lists
        if kind == "code":
            self._code_block(fmt, self._kind(previous) != "code", self._kind(following) != "code")
            self.formats.append((start, end, self._code_format(self.points)))
        elif kind == "heading":
            level = fmt.headingLevel()
            scale, space = HEADINGS.get(level, (1.0, 12.0))
            fmt.setTopMargin(space)
            fmt.setBottomMargin(4.0)
            heading = QTextCharFormat()
            heading.setFontPointSize(self.points * scale)
            heading.setProperty(QTextFormat.Property.FontSizeAdjustment, 0)
            heading.setFontWeight(QFont.Weight.DemiBold)
            if level >= 5:
                heading.setForeground(self.style.secondary)
            self.formats.append((start, end, heading))
        elif kind == "rule":
            fmt.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            fmt.setProperty(DECORATION, "rule")
            fmt.setTopMargin(2)
            fmt.setBottomMargin(2)
        elif kind == "cell":
            fmt.setTopMargin(0)
            fmt.setBottomMargin(0)
            fmt.setLineHeight(2, QTextBlockFormat.LineHeightTypes.LineDistanceHeight.value)
        elif kind == "item":
            fmt.setTopMargin(0)
            fmt.setBottomMargin(PARAGRAPH if self._kind(following) != "item" else ITEM)
            marker = fmt.marker()
            text_list = block.textList()
            if marker != QTextBlockFormat.MarkerType.NoMarker and text_list not in self.task_lists:
                self.task_lists.append(text_list)
            list_format = text_list.format()
            disc = QTextListFormat.Style.ListDisc
            if list_format.style() == disc and list_format.indent() % 2 == 0:
                list_format.setStyle(QTextListFormat.Style.ListCircle)  # nested: hollow bullets
                text_list.setFormat(list_format)
        else:
            fmt.setTopMargin(0)
            fmt.setBottomMargin(PARAGRAPH)
            collapse = not block.text() and self.document.characterAt(start - 1) == _FRAME_END
            if collapse:  # Qt's empty block after a table: make it a hairline
                fmt.setBottomMargin(0)
        if quote_level := fmt.intProperty(QTextFormat.Property.BlockQuoteLevel):
            indent = QUOTE_INDENT * quote_level
            fmt.setLeftMargin(indent + (fmt.leftMargin() if kind == "code" else 0))
            fmt.setRightMargin(fmt.rightMargin() if kind == "code" else 0)
            fmt.setProperty(DECORATION, "code" if kind == "code" else "quote")
            if kind != "code":
                quote = QTextCharFormat()
                quote.setForeground(self.style.secondary)
                self.formats.append((start, end, quote))
        if not following.isValid():
            fmt.setBottomMargin(CODE_PADDING[1] if kind == "code" else 0)
        cursor = QTextCursor(self.document)
        cursor.setPosition(start)
        cursor.setBlockFormat(fmt)
        if collapse:
            tiny = QTextCharFormat()
            tiny.setFontPointSize(1)
            cursor.setBlockCharFormat(tiny)
        self._fragments(block, kind)

    def _code_block(self, fmt: QTextBlockFormat, first: bool, last: bool) -> None:
        pad_x, pad_y = CODE_PADDING
        fmt.setNonBreakableLines(False)  # long lines wrap instead of running off the panel
        fmt.setProperty(DECORATION, "code")
        fmt.setLeftMargin(pad_x)
        fmt.setRightMargin(pad_x)
        fmt.setTopMargin(PARAGRAPH + pad_y if first else 0)
        fmt.setBottomMargin(PARAGRAPH + pad_y if last else 0)
        fmt.setLineHeight(2, QTextBlockFormat.LineHeightTypes.LineDistanceHeight.value)
        fmt.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)

    def _code_format(self, points: float, span: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        font = self.style.code_font
        fmt.setFontFamilies(font.families())
        fmt.setFontFixedPitch(True)
        fmt.setFontStyleHint(QFont.StyleHint.Monospace)
        fmt.setFontPointSize(points * 0.9)
        fmt.setFontWeight(QFont.Weight.Normal)
        fmt.setFontItalic(False)
        fmt.setFontUnderline(False)
        if span:
            fmt.setProperty(DECORATION, "code")
            fmt.setForeground(self.style.text)
        return fmt

    def _fragments(self, block: QTextBlock, kind: str) -> None:
        code_block = kind == "code"
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            iterator += 1
            if not fragment.isValid():
                continue
            fmt, text, start = fragment.charFormat(), fragment.text(), fragment.position()
            end = start + len(text)
            if fmt.isImageFormat():
                self.edits.append((start, end, partial(self._image, fmt.toImageFormat())))
                continue
            span = fmt.fontFixedPitch() and not code_block
            if span:
                points = _points(fmt.font().resolve(self.style.font))
                self.formats.append((start, end, self._code_format(points, span=True)))
                self.edits.append((start, start, self._pad))
                self.edits.append((end, end, self._pad))
            if fmt.isAnchor():
                self._link(fmt, start, end)
            elif not (span or code_block):
                for match in CITATION.finditer(text):
                    edit = partial(self._citation, match[0])
                    self.edits.append((start + match.start(), start + match.end(), edit))
                for match in _BREAK.finditer(text):
                    edit = partial(self._replace_text, "\u2028")
                    self.edits.append((start + match.start(), start + match.end(), edit))
            for match in _PLACEHOLDER.finditer(text):
                math_ = self.maths[int(match[1])]
                edit = partial(self._source if span or code_block else self._math, math_)
                self.edits.append((start + match.start(), start + match.end(), edit))

    def _link(self, fmt: QTextCharFormat, start: int, end: int) -> None:
        href = fmt.anchorHref()
        scheme = QUrl(href).scheme().lower()
        link = QTextCharFormat()
        link.setFontUnderline(False)
        if scheme in LINK_SCHEMES or (scheme == "page" and self._page(href[5:]) is not None):
            link.setForeground(self.style.link)
        else:  # never a way to open local files or run anything
            link.setAnchor(False)
            link.setAnchorHref("")
            link.setForeground(self.style.text)
        self.formats.append((start, end, link))

    def _table(self, table: QTextTable) -> None:
        fmt = table.format()
        fmt.setBorder(1)
        fmt.setBorderBrush(QBrush(self.style.separator))
        fmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
        fmt.setBorderCollapse(True)
        fmt.setCellSpacing(0)
        fmt.setCellPadding(0)
        fmt.setMargin(0)
        fmt.setTopMargin(PARAGRAPH - 4)  # the block above keeps its own bottom margin to itself
        fmt.setBottomMargin(PARAGRAPH)
        fmt.setWidth(QTextLength())
        fmt.setAlignment(Qt.AlignmentFlag.AlignLeft)
        table.setFormat(fmt)
        bold = QTextCharFormat()
        bold.setFontWeight(QFont.Weight.DemiBold)
        for row in range(table.rows()):
            for column in range(table.columns()):
                cell = table.cellAt(row, column)
                cell_format = cell.format().toTableCellFormat()
                cell_format.setLeftPadding(8)
                cell_format.setRightPadding(8)
                cell_format.setTopPadding(4)
                cell_format.setBottomPadding(4)
                cell_format.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
                if row == 0:
                    cell_format.setBackground(self.style.fill)
                cell.setFormat(cell_format)
                if row == 0:
                    cursor = cell.firstCursorPosition()
                    cursor.setPosition(
                        cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor
                    )
                    cursor.mergeCharFormat(bold)

    def _task_list(self, text_list: QTextList) -> None:
        """Draw check boxes instead of bullets, when every item of the list is a task."""
        items = [text_list.item(index) for index in range(text_list.count())]
        none = QTextBlockFormat.MarkerType.NoMarker
        if any(item.blockFormat().marker() == none for item in items):
            return
        list_format = text_list.format()
        list_format.setStyle(QTextListFormat.Style.ListStyleUndefined)
        text_list.setFormat(list_format)
        cursor = QTextCursor(self.document)
        for item in items:
            fmt = item.blockFormat()
            checked = fmt.marker() == QTextBlockFormat.MarkerType.Checked
            fmt.setMarker(none)
            fmt.setProperty(DECORATION, "task")
            fmt.setProperty(CHECKED, checked)
            cursor.setPosition(item.position())
            cursor.setBlockFormat(fmt)

    # Edits, applied from the end of the document backwards

    def _math(self, math_: Math, start: int, end: int) -> None:
        glue_before = not math_.display and not _breaks(self.document.characterAt(start - 1))
        base = self._format_at(start)
        if glue_before:  # keep "(x" or "x:" from breaking between the formula and its neighbour
            cursor = QTextCursor(self.document)
            cursor.setPosition(start)
            cursor.insertText(_JOINER, self._joiner(base))
            start, end = start + 1, end + 1
        cursor = self._select(start, end)
        if math_.tex:
            font = base.font().resolve(self.style.font)
            size = math_size(font)
            if typeset(math_.tex, display=math_.display, size=size) is None:
                self._bad_math(cursor, math_, base, start)
                return
            fmt = QTextCharFormat(base)
            fmt.setObjectType(MATH_OBJECT)
            fmt.setProperty(TEX, math_.tex)
            fmt.setProperty(DISPLAY, math_.display)
            fmt.setProperty(SOURCE, math_.source)
            fmt.setProperty(MATH_SIZE, size)
            fmt.setProperty(MATH_COLOR, _foreground(base, self.style.text))
            fmt.setProperty(SERIAL, self._next())
            fmt.setFont(font)
            fmt.setVerticalAlignment(
                QTextCharFormat.VerticalAlignment.AlignBaseline
                if math_.display
                else QTextCharFormat.VerticalAlignment.AlignMiddle
            )
            cursor.insertText(_OBJECT, fmt)
            if not math_.display:  # text on the formula's line, whatever the wrapping
                cursor.insertText(_JOINER, self._joiner(base))
        else:
            cursor.removeSelectedText()
        for index, citation in enumerate(math_.citations):  # the formula's source has them
            if index or math_.tex:
                quiet = self._plain(base)
                quiet.setProperty(SOURCE, "")
                cursor.insertText(" ", quiet)
            self._insert_citation(cursor, citation, base, copied=not math_.tex and not index)
        if math_.display:
            self._isolate(start, cursor.position())

    def _bad_math(
        self, cursor: QTextCursor, math_: Math, base: QTextCharFormat, start: int
    ) -> None:
        """Show TeX the typesetter can't handle as code."""
        source = " ".join(math_.source.split()) if not math_.display else math_.source
        points = _points(base.font().resolve(self.style.font))
        if not math_.display:
            cursor.insertText(_PAD, self._pad_format())
            cursor.insertText(source, _merged(base, self._code_format(points, span=True)))
            cursor.insertText(_PAD, self._pad_format())
            return
        cursor.insertText(source.strip(), _merged(base, self._code_format(points)))
        block = self.document.findBlock(self._isolate(start, cursor.position()))
        fmt = block.blockFormat()
        fmt.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignAbsolute)
        self._code_block(fmt, True, True)
        cursor = QTextCursor(block)
        cursor.setBlockFormat(fmt)

    def _source(self, math_: Math, start: int, end: int) -> None:
        """A formula that turned out to be inside code: put back what was written."""
        self._replace_text(math_.source, start, end)

    def _citation(self, written: str, start: int, end: int) -> None:
        if not any(page is not None for _label, page in self._citation_parts(written)):
            return  # pages the document doesn't have stay plain text
        cursor = self._select(start, end)
        base = self._format_at(start)
        cursor.removeSelectedText()
        self._insert_citation(cursor, written, base)

    def _insert_citation(
        self, cursor: QTextCursor, written: str, base: QTextCharFormat, *, copied: bool = True
    ) -> None:
        """Pills for ``written``; copying them gives ``written`` unless ``copied`` is false."""
        parts = self._citation_parts(written)
        if not parts:
            plain = self._plain(base)
            if not copied:
                plain.setProperty(SOURCE, "")
            cursor.insertText(written, plain)
            return
        for index, (label, page) in enumerate(parts):
            source = written if index == 0 and copied else ""
            if index:
                quiet = self._plain(base)
                quiet.setProperty(SOURCE, "")
                cursor.insertText(" ", quiet)
            if page is None:
                plain = self._plain(base)
                plain.setProperty(SOURCE, source)
                cursor.insertText(label, plain)
                continue
            pill = self._plain(base)
            pill.setAnchor(True)
            pill.setAnchorHref(f"page:{page}")
            pill.setForeground(self.style.link)
            pill.setFontUnderline(False)
            pill.setFontPointSize(_points(base.font().resolve(self.style.font)) * 0.84)
            pill.setFontWeight(QFont.Weight.Medium)
            pill.setProperty(DECORATION, "cite")
            pill.setProperty(SOURCE, source)
            pill.setProperty(SERIAL, self._next())
            pill.setToolTip(f"Go to page {page}")
            cursor.insertText(f"\u00a0{label}\u00a0", pill)

    def _citation_parts(self, written: str) -> list[tuple[str, int | None]]:
        """Label and page of each citation in ``written``; the page is None if out of range."""
        match = CITATION.fullmatch(written)
        if match is None:
            return []
        parts = []
        for part in re.split(r"\s*[,;]\s*", match[1]):
            numbers = _CITATION_PART.fullmatch(part.strip())
            if numbers is None:
                continue
            first = numbers[1]
            label = f"pp.\u00a0{first}\u2013{numbers[2]}" if numbers[2] else f"p.\u00a0{first}"
            parts.append((label, self._page(first)))
        return parts

    def _page(self, number: str) -> int | None:
        with_digits = number.isdigit()
        return int(number) if with_digits and 1 <= int(number) <= self.page_count else None

    def _image(self, fmt: QTextCharFormat, start: int, end: int) -> None:
        """Images aren't fetched; their description is shown instead."""
        alt = fmt.stringProperty(QTextFormat.Property.ImageAltText).strip()
        text = alt or fmt.stringProperty(QTextFormat.Property.ImageTitle).strip() or "image"
        plain = QTextCharFormat()
        plain.setForeground(self.style.secondary)
        plain.setFontItalic(True)
        self._select(start, end).insertText(text, plain)

    def _pad(self, start: int, _end: int) -> None:
        cursor = QTextCursor(self.document)
        cursor.setPosition(start)
        cursor.insertText(_PAD, self._pad_format())

    def _pad_format(self) -> QTextCharFormat:
        """A space inside a code pill, in the text's font so it stays narrow."""
        fmt = QTextCharFormat()
        fmt.setProperty(DECORATION, "code")
        fmt.setProperty(SOURCE, "")
        return fmt

    def _replace_text(self, text: str, start: int, end: int) -> None:
        cursor = self._select(start, end)
        cursor.insertText(text, self._format_at(start))

    def _isolate(self, start: int, end: int) -> int:
        """Give the display formula at ``start..end`` a centred block of its own; returns
        where the formula now starts."""
        block = self.document.findBlock(start)
        fmt = block.blockFormat()
        text_list = block.textList()
        text = block.text()
        before, after = text[: start - block.position()], text[end - block.position() :]
        cursor = QTextCursor(self.document)
        gap = len(after) - len(after.lstrip())
        if gap:
            cursor.setPosition(end)
            cursor.setPosition(end + gap, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        if after.strip():
            cursor.setPosition(end)
            cursor.insertBlock(self._loose(fmt, text_list))
        gap = len(before) - len(before.rstrip())
        if gap:
            cursor.setPosition(start - gap)
            cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            start -= gap
        alone = self._loose(fmt, text_list) if before.strip() else QTextBlockFormat(fmt)
        alone.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        alone.setTopMargin(MATH_SPACE)
        alone.setBottomMargin(MATH_SPACE if after.strip() else max(MATH_SPACE, fmt.bottomMargin()))
        cursor.setPosition(start)
        if not before.strip():
            cursor.setBlockFormat(alone)
            return start
        cursor.insertBlock(alone)
        rest = QTextBlockFormat(fmt)
        rest.setBottomMargin(MATH_SPACE)
        cursor.setPosition(start - 1)
        cursor.setBlockFormat(rest)
        return start + 1

    def _loose(self, fmt: QTextBlockFormat, text_list: QTextList | None) -> QTextBlockFormat:
        """``fmt`` for a block split off a list item: indented like it, without a bullet."""
        loose = QTextBlockFormat(fmt)
        if text_list is not None:
            loose.setObjectIndex(-1)
            loose.setIndent(fmt.indent() + text_list.format().indent())
            loose.setMarker(QTextBlockFormat.MarkerType.NoMarker)
        loose.setTopMargin(0)
        return loose

    # Helpers

    def _select(self, start: int, end: int) -> QTextCursor:
        cursor = QTextCursor(self.document)
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        return cursor

    def _format_at(self, position: int) -> QTextCharFormat:
        cursor = QTextCursor(self.document)
        cursor.setPosition(position + 1)
        return cursor.charFormat()

    def _plain(self, base: QTextCharFormat) -> QTextCharFormat:
        """``base`` without the properties of formulas, pills and code."""
        fmt = QTextCharFormat(base)
        fmt.setObjectType(0)
        for prop in (TEX, DISPLAY, SOURCE, DECORATION, MATH_SIZE, MATH_COLOR, SERIAL):
            fmt.clearProperty(prop)
        return fmt

    def _joiner(self, base: QTextCharFormat) -> QTextCharFormat:
        """``base`` for a word joiner: most fonts lack one, and a fallback font found for it
        could have far taller lines."""
        fmt = self._plain(base)
        fmt.setFontStyleStrategy(QFont.StyleStrategy.NoFontMerging)
        return fmt

    def _next(self) -> int:
        self.serial += 1
        return self.serial


def _breaks(char: str) -> bool:
    """Whether a line may break next to ``char`` anyway: spaces, block ends, nothing."""
    return not char or char.isspace() or char in "\u2029\ufdd0\ufdd1\x00"


def _merged(base: QTextCharFormat, fmt: QTextCharFormat) -> QTextCharFormat:
    merged = QTextCharFormat(base)
    merged.merge(fmt)
    return merged


def _foreground(fmt: QTextCharFormat, default: QColor) -> QColor:
    if fmt.hasProperty(QTextFormat.Property.ForegroundBrush):
        brush = fmt.foreground()
        if brush.style() == Qt.BrushStyle.SolidPattern:
            return brush.color()
    return QColor(default)


def _tables(frame: QTextFrame) -> Iterator[QTextTable]:
    for child in frame.childFrames():
        if isinstance(child, QTextTable):
            yield child
        yield from _tables(child)


def _points(font: QFont) -> float:
    if font.pointSizeF() > 0:
        return font.pointSizeF()
    return QFontInfo(font).pointSizeF()


def _color(value: str) -> QColor:
    """A colour from a theme token: a name, ``#rrggbb`` or ``rgba(r, g, b, a)``."""
    if value.startswith("rgba"):
        red, green, blue, alpha = (int(part) for part in re.findall(r"\d+", value)[:4])
        return QColor(red, green, blue, alpha)
    return QColor(value)


# Decorations


@dataclass(frozen=True)
class Decoration:
    """Something drawn behind the text of a rendered document, in document coordinates."""

    kind: str
    """``code``, ``code-span``, ``cite``, ``quote``, ``rule`` or ``task``."""
    rect: QRectF
    checked: bool = False


def decorations(document: QTextDocument) -> list[Decoration]:
    """Where :func:`paint_decorations` draws, for ``document`` as currently laid out."""
    layout = document.documentLayout()
    found: list[Decoration] = []
    code: QRectF | None = None
    quotes: dict[int, QRectF] = {}
    block = document.begin()
    while block.isValid():
        fmt = block.blockFormat()
        kind = fmt.stringProperty(DECORATION)
        text_layout = block.layout()
        if text_layout is None or text_layout.lineCount() == 0:
            block = block.next()
            continue
        origin = layout.blockBoundingRect(block).topLeft()
        first, last = text_layout.lineAt(0), text_layout.lineAt(text_layout.lineCount() - 1)
        left = origin.x() + first.x()
        top, bottom = origin.y() + first.y(), origin.y() + last.y() + last.height()
        if kind == "code":
            pad_x, pad_y = CODE_PADDING
            rect = QRectF(left - pad_x, top - pad_y, first.width() + 2 * pad_x, 0)
            rect.setBottom(bottom + pad_y)
            starts = code is None or fmt.topMargin() > 0
            if starts:
                if code is not None:
                    found.append(Decoration("code", code))
                code = rect
            else:
                code = code.united(rect)
        elif code is not None:
            found.append(Decoration("code", code))
            code = None
        level = fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)
        for depth in sorted(quotes):
            if depth > level:
                found.append(Decoration("quote", quotes.pop(depth)))
        for depth in range(1, level + 1):
            x = origin.x() + _indent(document, block) + (depth - 1) * QUOTE_INDENT
            rect = QRectF(x, top, 3, bottom - top)
            quotes[depth] = quotes[depth].united(rect) if depth in quotes else rect
        if kind == "rule":
            middle = origin.y() + text_layout.boundingRect().height() / 2
            found.append(Decoration("rule", QRectF(left, middle, first.width(), 0)))
        elif kind == "task":
            found.append(_task_box(document, block, QPointF(left, origin.y() + first.y()), first))
        found.extend(_pills(block, origin))
        block = block.next()
    if code is not None:
        found.append(Decoration("code", code))
    found.extend(Decoration("quote", rect) for rect in quotes.values())
    return found


def _indent(document: QTextDocument, block: QTextBlock) -> float:
    indent = block.blockFormat().indent()
    if (text_list := block.textList()) is not None:
        indent += text_list.format().indent()
    return indent * document.indentWidth()


def _task_box(document: QTextDocument, block: QTextBlock, origin: QPointF, line) -> Decoration:
    metrics = QFontMetricsF(document.defaultFont())
    size = min(round(metrics.xHeight() * 1.8), document.indentWidth() - 6)
    middle = origin.y() + line.ascent() - metrics.xHeight() / 2
    x = max(0.0, origin.x() - (document.indentWidth() + size) / 2 - 1)
    rect = QRectF(x, middle - size / 2, size, size)
    return Decoration("task", rect, block.blockFormat().boolProperty(CHECKED))


def _pills(block: QTextBlock, origin: QPointF) -> list[Decoration]:
    """Rounded backgrounds of the inline code and citations in ``block``, line by line."""
    runs: list[list] = []  # [kind, start, end, ascent, descent] in block positions
    iterator = block.begin()
    while not iterator.atEnd():
        fragment = iterator.fragment()
        iterator += 1
        if not fragment.isValid():
            continue
        fmt = fragment.charFormat()
        kind = fmt.stringProperty(DECORATION)
        if kind not in ("code", "cite"):
            continue
        metrics = QFontMetricsF(fmt.font().resolve(block.document().defaultFont()))
        start = fragment.position() - block.position()
        end = start + fragment.length()
        if runs and runs[-1][0] == kind and runs[-1][2] == start:
            run = runs[-1]
            run[2] = end
            if kind == "code" and fmt.fontFixedPitch():
                run[3], run[4] = metrics.ascent(), metrics.descent()
        else:
            runs.append([kind, start, end, metrics.ascent(), metrics.descent()])
    if not runs:
        return []
    found = []
    text_layout = block.layout()
    for kind, start, end, ascent, descent in runs:
        for index in range(text_layout.lineCount()):
            line = text_layout.lineAt(index)
            first, last = line.textStart(), line.textStart() + line.textLength()
            if end <= first or start >= last:
                continue
            x1 = line.cursorToX(max(start, first))[0]
            x2 = line.cursorToX(min(end, last))[0]
            if x2 - x1 < 1:
                continue
            baseline = origin.y() + line.y() + line.ascent()
            pad = 1.0 if kind == "code" else 0.5
            rect = QRectF(
                origin.x() + x1, baseline - ascent - pad, x2 - x1, ascent + descent + 2 * pad
            )
            found.append(Decoration("code-span" if kind == "code" else "cite", rect))
    return found


def paint_decorations(
    painter: QPainter, items: list[Decoration], style: RenderStyle, clip: QRectF
) -> None:
    """Draw ``items`` (from :func:`decorations`) that touch ``clip``, under the text."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    area = clip.adjusted(-4, -4, 4, 4)
    for item in items:
        rect = item.rect
        if not rect.adjusted(0, -1, 0, 1).intersects(area):
            continue
        painter.setPen(Qt.PenStyle.NoPen)
        if item.kind == "code":
            painter.setBrush(style.fill)
            painter.drawRoundedRect(rect, 8, 8)
        elif item.kind == "code-span":
            painter.setBrush(style.fill)
            painter.drawRoundedRect(rect, 4, 4)
        elif item.kind == "cite":
            painter.setBrush(style.citation)
            radius = rect.height() / 2
            painter.drawRoundedRect(rect, radius, radius)
        elif item.kind == "quote":
            painter.setBrush(style.separator)
            painter.drawRoundedRect(rect, 1.5, 1.5)
        elif item.kind == "rule":
            painter.setPen(QPen(style.separator, 1))
            y = math.floor(rect.top()) + 0.5
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        elif item.kind == "task":
            _paint_check_box(painter, rect, item.checked, style)
    painter.restore()


def _paint_check_box(painter: QPainter, rect: QRectF, checked: bool, style: RenderStyle) -> None:
    radius = rect.width() * 0.28
    if not checked:
        painter.setPen(QPen(style.secondary, 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.6, 0.6, -0.6, -0.6), radius, radius)
        return
    painter.setBrush(style.link)
    painter.drawRoundedRect(rect, radius, radius)
    pen = QPen(style.link_text, max(1.4, rect.width() * 0.13))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    path.moveTo(rect.x() + rect.width() * 0.26, rect.y() + rect.height() * 0.52)
    path.lineTo(rect.x() + rect.width() * 0.43, rect.y() + rect.height() * 0.69)
    path.lineTo(rect.x() + rect.width() * 0.75, rect.y() + rect.height() * 0.33)
    painter.drawPath(path)


# Copying


def document_text(document: QTextDocument, start: int = 0, end: int | None = None) -> str:
    """The text between two positions as the reader would copy it: formulas as their TeX,
    citations as written."""
    end = document.characterCount() - 1 if end is None else end
    parts: list[str] = []
    block = document.findBlock(start)
    while block.isValid() and block.position() < end:
        if parts:
            parts.append("\n")
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            iterator += 1
            first = fragment.position()
            low, high = max(start, first), min(end, first + fragment.length())
            if low >= high:
                continue
            fmt = fragment.charFormat()
            if fmt.hasProperty(SOURCE):
                if low == first:
                    parts.append(fmt.stringProperty(SOURCE))
                continue
            parts.append(fragment.text()[low - first : high - first])
        block = block.next()
    text = "".join(parts).replace("\u2028", "\n").replace("\u00a0", " ")
    return re.sub("[\ufffc\ufdd0\ufdd1\u2060]", "", text)
