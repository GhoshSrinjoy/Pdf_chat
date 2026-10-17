"""Export documents to Word, PowerPoint, Excel, images, plain text, Markdown, HTML and RTF.

Word, Markdown, text and RTF share one reading of each page (:func:`read_page`): text in
reading order (columns before rows), paragraphs rebuilt from lines with end-of-line hyphens
removed, headings ranked by font size, lists, tables found by ``find_tables()``, form field
values and, for Word, images and vector figures. Every operation takes the output ``path`` and
optionally ``pages`` (zero-based indexes, all pages by default) and returns what it wrote.
"""

import datetime
import html
import io
import logging
import math
import os
import re
import statistics
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from itertools import groupby, pairwise
from pathlib import Path

import pymupdf

from pdfchat.core.engine.errors import EngineError

from . import OpContext, operation

log = logging.getLogger(__name__)

TEXT_FLAGS = (
    pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_LIGATURES & ~pymupdf.TEXT_PRESERVE_IMAGES
) | pymupdf.TEXT_COLLECT_STYLES
"""Ligatures become plain letters, and MuPDF reports underlined and struck-out text."""
STRIKEOUT, UNDERLINE, BOLD, FILLED, STROKED = 1, 2, 8, 16, 32
"""MuPDF's per-character style bits in a span's ``char_flags``."""
BOLD_NAMES = ("bold", "black", "heavy", "semibold", "demi")
BULLETS = (
    "\u2022\u25cf\u25cb\u25e6\u25aa\u25ab\u25a0\u25a1\u2023\u2043\u2219\u27a2\u25ba\u25b6"
    "\u2713\u2714\uf0b7\uf0a7\uf076\uf0d8\uf0fc"
)
"""Characters that mark a list item on their own (the last few are Symbol/Wingdings glyphs)."""
DASHES = "-*+\u2013\u2014\u00b7"
"""Characters that mark a list item when a space follows."""
NUMBERED = re.compile(
    r"(?:\(?(?:\d{1,3}|[a-zA-Z]|[ivxlcdmIVXLCDM]{2,6})[.)]|\d{1,3}(?:\.\d{1,3}){2,}\.?)\s+"
)
"""List markers like "1.", "a)", "(iv)" and outline numbers like "2.1.3"."""
CJK = re.compile("[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")
FONT_ALIASES = {
    "helvetica": "Arial", "helv": "Arial", "arial": "Arial", "nimbussans": "Arial",
    "liberationsans": "Arial", "times": "Times New Roman", "tiro": "Times New Roman",
    "timesnewroman": "Times New Roman", "nimbusroman": "Times New Roman",
    "liberationserif": "Times New Roman", "courier": "Courier New", "cour": "Courier New",
    "couriernew": "Courier New", "nimbusmono": "Courier New", "liberationmono": "Courier New",
}  # fmt: skip
"""PDF font names mapped to fonts every Word installation has."""
FIGURE_DPI = 200
MAX_FIGURE_PIXELS = 16_000_000
MAX_RENDER_PIXELS = 60_000_000
MAX_DRAWINGS = 3000
"""Above this many vector paths on a page, they are treated as one figure."""
LABEL_REACH = 20
MARGIN_ZONE = 0.075
"""Short text this close to the top or bottom edge (as a share of the page) is a running
header or footer: it is read first or last instead of joining a column."""
"""How far (in points) from a vector figure short labels still count as part of it."""
WORD_MAX_PAGE = 1584.0
"""Word's largest page side: 22 inches."""
EMU_PER_PT = 12700
MAX_SLIDE_SIDE = 4000
"""Pixels on the long side of a slide picture: 200 dpi for pages up to 20 inches."""
SLIDE_LIMITS = (914400, 51206400)
"""PowerPoint's smallest and largest slide side in EMU (1 and 56 inches)."""


@dataclass(slots=True)
class Run:
    """A stretch of text in one style."""

    text: str
    size: float = 11.0
    font: str = ""
    color: int = 0
    bold: bool = False
    italic: bool = False
    mono: bool = False
    superscript: bool = False
    underline: bool = False
    strike: bool = False
    link: str | None = None

    def style(self) -> tuple:
        return (round(self.size, 1), self.font, self.color, self.bold, self.italic, self.mono,
                self.superscript, self.underline, self.strike, self.link)  # fmt: skip


@dataclass(slots=True)
class Line:
    """One line of text on the page; ``left`` and ``right`` are its text block's edges."""

    rect: pymupdf.Rect
    runs: list[Run]
    size: float = 11.0
    left: float = 0.0
    right: float = 0.0

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)


@dataclass(slots=True)
class Paragraph:
    runs: list[Run]
    rect: pymupdf.Rect
    size: float
    """The font size most of its text uses."""
    lines: int = 1
    pitch: float = 0.0
    """Distance between baselines; 0 for a single line."""
    align: str = "left"
    """left, center, right or justify."""
    heading: int = 0
    """Heading level, 1 for the largest type; 0 for body text."""
    list_kind: str = ""
    """"bullet" or "number" for list items, whose marker is taken out of the runs."""
    marker: str = ""
    layout: tuple[int, float, int] = (1, 0.0, 0)
    """Its text area: (number of columns, gap between them, which column it is in)."""

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)


@dataclass(slots=True)
class TableData:
    rows: list[list[str | None]]
    """Cell text, row by row; None where a merged cell covers the grid position."""
    rect: pymupdf.Rect
    widths: list[float]
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    """Merged cells as (first row, first column, last row, last column)."""
    styles: dict[tuple[int, int], tuple[bool, bool]] = field(default_factory=dict)
    """(bold, italic) by (row, column)."""
    size: float = 0.0
    layout: tuple[int, float, int] = (1, 0.0, 0)
    """Its text area: (number of columns, gap between them, which column it is in)."""


@dataclass(slots=True)
class Figure:
    """An image, or a vector drawing rendered as one, as PNG or JPEG bytes."""

    data: bytes
    ext: str
    rect: pymupdf.Rect
    layout: tuple[int, float, int] = (1, 0.0, 0)
    """Its text area: (number of columns, gap between them, which column it is in)."""


Block = Paragraph | TableData | Figure


@dataclass(slots=True)
class PageContent:
    width: float
    height: float
    blocks: list[Block]
    """Everything on the page in reading order."""
    bounds: pymupdf.Rect
    """The area the content covers; empty for a blank page."""


@dataclass(slots=True, eq=False)
class _Item:
    """A text block, table or figure while the reading order is worked out."""

    rect: pymupdf.Rect
    lines: list[Line] = field(default_factory=list)
    block: TableData | Figure | None = None
    layout: tuple[int, float, int] = (1, 0.0, 0)


# Operations


@operation("export.docx")
def export_docx(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """Word document: paragraphs, headings, lists, tables, images and the page size."""
    from docx import Document

    contents = [read_page(ctx.page(index), visuals=True) for index in _indexes(ctx, pages)]
    body = _rank_headings(contents)
    document = Document()
    _WordWriter(document, body, _body_font(contents)).write(contents)
    _properties(document.core_properties, ctx)
    with _output(path) as temporary:
        document.save(temporary)
    return path


@operation("export.pptx")
def export_pptx(ctx: OpContext, path: str, pages: list[int] | None = None, dpi: int = 200) -> str:
    """PowerPoint: one slide per page showing the page as a picture, its text in the notes."""
    from pptx import Presentation
    from pptx.util import Emu

    indexes = _indexes(ctx, pages)
    presentation = Presentation()
    first = ctx.page(indexes[0]).rect
    width, height = _slide_size(first.width, first.height)
    presentation.slide_width, presentation.slide_height = Emu(width), Emu(height)
    layout = presentation.slide_layouts[6]  # "Blank" in python-pptx's default template
    for index in indexes:
        page = ctx.page(index)
        slide = presentation.slides.add_slide(layout)
        data = _page_picture(page, dpi)
        scale = min(width / page.rect.width, height / page.rect.height)
        w, h = page.rect.width * scale, page.rect.height * scale
        picture = slide.shapes.add_picture(
            io.BytesIO(data), Emu(round((width - w) / 2)), Emu(round((height - h) / 2)),
            Emu(round(w)), Emu(round(h)),
        )  # fmt: skip
        picture.name = f"Page {index + 1}"
        notes = _clean(_plain(read_page(page)))
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    _properties(presentation.core_properties, ctx)
    with _output(path) as temporary:
        presentation.save(temporary)
    return path


@operation("export.xlsx")
def export_xlsx(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """Excel workbook with one sheet per table found, named like "p3 table 1"."""
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for index in _indexes(ctx, pages):
        page = ctx.page(index)
        blocks = page.get_text("dict", flags=TEXT_FLAGS)["blocks"]
        for number, table in enumerate(_tables(page, blocks), 1):
            _fill_sheet(workbook.create_sheet(f"p{index + 1} table {number}"[:31]), table)
    if not workbook.sheetnames:
        raise EngineError("No tables were found on the selected pages.")
    workbook.properties.creator = _metadata(ctx, "author")
    workbook.properties.title = _title(ctx)
    with _output(path) as temporary:
        workbook.save(temporary)
    return path


@operation("export.images")
def export_images(
    ctx: OpContext,
    path: str,
    pages: list[int] | None = None,
    format: str = "png",
    dpi: int = 150,
    pattern: str = "{name}-{page}",
    stem: str | None = None,
    quality: int = 90,
) -> list[str]:
    """Each page as a PNG or JPEG file in the folder ``path``; returns the files written.

    ``pattern`` names the files: ``{page}`` is the page number (zero-padded so the files sort)
    and ``{name}`` is ``stem``, by default the document's file name without its extension.
    """
    ext = {"png": "png", "jpg": "jpg", "jpeg": "jpg"}.get(format.lower())
    if ext is None:
        raise EngineError(f"Can't export pages as {format!r}; choose PNG or JPEG")
    if not 36 <= dpi <= 1200:
        raise EngineError("The resolution must be between 36 and 1200 dpi")
    indexes = _indexes(ctx, pages)
    stem = stem or Path(ctx.doc.name or "").stem or "page"
    digits = len(str(ctx.doc.page_count))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise EngineError(f"Can't create the folder {path}: {exc.strerror or exc}") from None
    written = []
    for index in indexes:
        page = ctx.page(index)
        scale = _capped_scale(page.rect, dpi / 72, MAX_RENDER_PIXELS)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        pixmap.set_dpi(round(72 * scale), round(72 * scale))
        file_name = pattern.replace("{name}", stem).replace("{page}", f"{index + 1:0{digits}}")
        target = os.path.join(path, f"{_safe_name(file_name)}.{ext}")
        with _output(target) as temporary:
            if ext == "jpg":
                pixmap.save(temporary, output="jpeg", jpg_quality=quality)
            else:
                pixmap.save(temporary, output="png")
        written.append(target)
    return written


@operation("export.text")
def export_text(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """Plain UTF-8 text: one paragraph per line, blank lines between, pages split by \\f."""
    texts = [_plain(read_page(ctx.page(index))) for index in _indexes(ctx, pages)]
    _write_text(path, "\f".join(f"{text}\n" for text in texts))
    return path


@operation("export.markdown")
def export_markdown(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """Markdown with headings, emphasis, links, lists and tables."""
    contents = [read_page(ctx.page(index)) for index in _indexes(ctx, pages)]
    _rank_headings(contents)
    parts = [_markdown_block(block) for content in contents for block in content.blocks]
    _write_text(path, "\n\n".join(part for part in parts if part) + "\n")
    return path


@operation("export.html")
def export_html(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """A web page that reproduces each page's layout, images included."""
    divs = [
        ctx.page(index).get_text("html").replace('id="page0"', f'id="page{index + 1}"', 1)
        for index in _indexes(ctx, pages)
    ]
    _write_text(path, HTML_PAGE.format(title=html.escape(_title(ctx)), body="\n".join(divs)))
    return path


@operation("export.rtf")
def export_rtf(ctx: OpContext, path: str, pages: list[int] | None = None) -> str:
    """Rich Text Format with paragraphs, headings, emphasis, lists and tables."""
    contents = [read_page(ctx.page(index)) for index in _indexes(ctx, pages)]
    _rank_headings(contents)
    _write_text(path, _RtfWriter().write(contents), encoding="ascii")
    return path


HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ background: #e3e3e8; margin: 0; padding: 1px 0; }}
body > div {{ position: relative; background: #fff; margin: 24px auto; overflow: hidden;
  box-shadow: 0 1px 6px rgba(0, 0, 0, 0.25); }}
p {{ position: absolute; white-space: pre; margin: 0; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


# Reading a page


def read_page(page: pymupdf.Page, *, visuals: bool = False) -> PageContent:
    """The page's content in reading order; ``visuals`` adds images and vector figures."""
    flags = TEXT_FLAGS | (pymupdf.TEXT_PRESERVE_IMAGES if visuals else 0)
    raw = page.get_text("dict", flags=flags)["blocks"]
    tables = _tables(page, raw)
    covered = [table.rect for table in tables]
    field_lines, field_rects = _fields(page)
    links = _links(page)
    blocks = [
        _block_lines(page, block, links, covered + field_rects)
        for block in raw
        if block["type"] == 0
    ]
    blocks = [lines for lines in blocks if lines] + [[line] for line in field_lines]
    items = [_Item(table.rect, block=table) for table in tables]
    if visuals:
        has_text = bool(blocks)
        areas = _figure_areas(page, blocks, covered + field_rects)
        if areas:
            blocks = [[ln for ln in lines if not _inside_any(ln.rect, areas)] for lines in blocks]
            blocks = [lines for lines in blocks if lines]
            items += [_Item(area, block=_snapshot(page, area)) for area in areas]
        for block in raw:
            if block["type"] == 1 and (image := _image(page, block, areas + covered, has_text)):
                items.append(_Item(image.rect, block=image))
    for lines in blocks:
        rect = _union(line.rect for line in lines)
        for line in lines:
            line.left, line.right = rect.x0, rect.x1
        items.append(_Item(rect, lines))
    bounds = _union(item.rect for item in items)
    return PageContent(
        page.rect.width,
        page.rect.height,
        _paragraphs(_page_order(items, page.rect), bounds),
        bounds,
    )


def _block_lines(page: pymupdf.Page, block: dict, links: list, covered: list) -> list[Line]:
    lines: list[Line] = []
    for raw in block["lines"]:
        rect = _display(raw["bbox"], page)
        if _inside_any(rect, covered):
            continue
        runs = [run for span in raw["spans"] if span["text"] for run in _runs(span, page, links)]
        line = Line(rect, runs, _main_size(runs))
        if not line.text.strip():
            continue
        if lines and _same_row(lines[-1], line):
            _join_row(lines[-1], line)
        else:
            lines.append(line)
    return lines


def _runs(span: dict, page: pymupdf.Page, links: list) -> list[Run]:
    """The span as runs, split where a web link starts or ends inside it."""
    run = _run(span)
    rect = _display(span["bbox"], page)
    hits = [(area, uri) for area, uri in links if area.intersects(rect)]
    if not hits:
        return [run]
    text = run.text
    across = rect.width >= rect.height
    step = (rect.width if across else rect.height) / max(len(text), 1)
    owners: list[str | None] = []
    for index in range(len(text)):  # where each character is, assuming even widths
        offset = (index + 0.5) * step
        if across:
            point = pymupdf.Point(rect.x0 + offset, (rect.y0 + rect.y1) / 2)
        else:
            point = pymupdf.Point((rect.x0 + rect.x1) / 2, rect.y0 + offset)
        owners.append(next((uri for area, uri in hits if point in area), None))
    for word in re.finditer(r"\S+", text):  # estimates: links cover whole words
        start, end = word.span()
        owners[start:end] = [Counter(owners[start:end]).most_common(1)[0][0]] * (end - start)
    pieces = []
    for owner, group in groupby(range(len(text)), key=owners.__getitem__):
        indexes = list(group)
        pieces.append(replace(run, text=text[indexes[0] : indexes[-1] + 1], link=owner))
    return pieces


def _run(span: dict) -> Run:
    flags, style, font = span["flags"], span.get("char_flags", 0), span["font"]
    name = font.lower()
    return Run(
        span["text"],
        size=span["size"] or 1.0,
        font=font,
        color=span["color"],
        bold=bool(
            flags & pymupdf.TEXT_FONT_BOLD
            or style & BOLD
            or (style & FILLED and style & STROKED)
            or any(word in name for word in BOLD_NAMES)
        ),
        italic=bool(flags & pymupdf.TEXT_FONT_ITALIC or "italic" in name or "oblique" in name),
        mono=bool(flags & pymupdf.TEXT_FONT_MONOSPACED),
        superscript=bool(flags & pymupdf.TEXT_FONT_SUPERSCRIPT),
        underline=bool(style & UNDERLINE),
        strike=bool(style & STRIKEOUT),
    )


def _links(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, str]]:
    """Web links; PyMuPDF reports their areas in displayed coordinates already."""
    return [
        (pymupdf.Rect(link["from"]), link["uri"])
        for link in page.get_links()
        if link.get("kind") == pymupdf.LINK_URI and link.get("uri")
    ]


def _fields(page: pymupdf.Page) -> tuple[list[Line], list[pymupdf.Rect]]:
    """Form field values as lines of text, and the areas of all fields.

    Field appearances also show up in the page's text, but there a check mark is a "4" in
    ZapfDingbats and a list box shows every choice, so the values are used instead.
    """
    lines, rects = [], []
    for widget in page.widgets():
        rect = _display(widget.rect, page)
        rects.append(rect)
        text = _field_text(widget)
        if text:
            size = widget.text_fontsize or min(max(rect.height * 0.6, 6.0), 11.0)
            run = Run(text, size=size, font=widget.text_font or "Helvetica")
            lines.append(Line(rect, [run], size))
    return lines, rects


def _field_text(widget: pymupdf.Widget) -> str:
    kind, value = widget.field_type, widget.field_value
    checked = value not in (False, None, "", "Off")
    if kind == pymupdf.PDF_WIDGET_TYPE_CHECKBOX:
        return "\u2612" if checked else "\u2610"
    if kind == pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON:
        return "\u25c9" if checked else "\u25cb"
    if kind in (pymupdf.PDF_WIDGET_TYPE_TEXT, pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
                pymupdf.PDF_WIDGET_TYPE_LISTBOX):  # fmt: skip
        if isinstance(value, list | tuple):
            return ", ".join(str(item) for item in value)
        return str(value or "").strip()
    return ""


def _tables(page: pymupdf.Page, blocks: list[dict]) -> list[TableData]:
    try:
        found = page.find_tables().tables
    except Exception:  # detection is heuristic and must never fail an export
        log.warning("Table detection failed on page %d", page.number + 1, exc_info=True)
        return []
    spans = [
        # find_tables works in displayed coordinates, the text dictionary in unrotated ones
        dict(span, bbox=tuple(_display(span["bbox"], page))) if page.rotation else span
        for block in blocks
        if block["type"] == 0
        for line in block["lines"]
        for span in line["spans"]
        if span["text"].strip()
    ]
    return [table for table in (_table(page, found_table, spans) for found_table in found) if table]


def _table(page: pymupdf.Page, table, spans: list[dict]) -> TableData | None:
    rows: list[list[str | None]] = [list(row) for row in table.extract()]
    if not any(cell for row in rows for cell in row):
        return None
    grid = table.rows
    x0, y0, x1, y1 = table.bbox
    starts: list[float] = []
    for column in range(table.col_count):
        lefts = [r.cells[column][0] for r in grid if column < len(r.cells) and r.cells[column]]
        starts.append(min(lefts) if lefts else (starts[-1] if starts else x0))
    widths = [max(end - start, 1.0) for start, end in zip(starts, [*starts[1:], x1], strict=True)]
    tops = [r.bbox[1] for r in grid]
    merges = []
    cells: dict[tuple[int, int], tuple] = {}
    for r, row in enumerate(grid):
        for c, cell in enumerate(row.cells[: len(starts)]):
            if not cell:
                continue
            cells[r, c] = cell
            last_column = max(
                (k for k in range(c, len(starts)) if starts[k] < cell[2] - 1), default=c
            )
            last_row = max((k for k in range(r, len(tops)) if tops[k] < cell[3] - 1), default=r)
            if last_column > c or last_row > r:
                merges.append((r, c, last_row, last_column))
    styles, sizes = _cell_styles(cells, spans)
    rect = pymupdf.Rect(x0, y0, x1, y1)
    header = table.header
    if header.external and any(header.names):
        rows.insert(0, [name or "" for name in header.names])
        merges = [(a + 1, b, c + 1, d) for a, b, c, d in merges]
        styles = {(r + 1, c): style for (r, c), style in styles.items()}
        styles.update({(0, c): (True, False) for c in range(len(header.names))})
        rect |= header.bbox
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    widths = (widths + [widths[-1]] * width)[:width]
    size = sizes.most_common(1)[0][0] if sizes else 0.0
    return TableData(rows, rect, widths, merges, styles, size)  # already displayed coordinates


def _cell_styles(cells: dict, spans: list[dict]) -> tuple[dict, Counter]:
    """Each cell's (bold, italic), decided by most of its characters, and the font sizes."""
    counts: dict[tuple[int, int], list[int]] = {}
    sizes: Counter = Counter()
    if not cells:
        return {}, sizes
    left = min(cell[0] for cell in cells.values())
    top = min(cell[1] for cell in cells.values())
    right = max(cell[2] for cell in cells.values())
    bottom = max(cell[3] for cell in cells.values())
    for span in spans:
        x0, y0, x1, y1 = span["bbox"]
        x, y = (x0 + x1) / 2, (y0 + y1) / 2
        if not (left <= x <= right and top <= y <= bottom):
            continue
        key = next((k for k, (a, b, c, d) in cells.items() if a <= x <= c and b <= y <= d), None)
        if key is None:
            continue
        weight = len(span["text"].strip())
        run = _run(span)
        tally = counts.setdefault(key, [0, 0, 0])
        tally[0] += weight
        tally[1] += weight if run.bold else 0
        tally[2] += weight if run.italic else 0
        sizes[round(span["size"] * 2) / 2] += weight
    styles = {
        key: (bold * 2 > total, italic * 2 > total) for key, (total, bold, italic) in counts.items()
    }
    return styles, sizes


def _figure_areas(
    page: pymupdf.Page, blocks: list[list[Line]], blocked: list[pymupdf.Rect]
) -> list[pymupdf.Rect]:
    """Areas of vector drawings (charts, diagrams, shapes) worth keeping as pictures.

    Rules, underlines, page backgrounds, table grids, form fields and boxes around text are
    left out. Short labels next to a drawing (axis labels, legends) become part of it.
    """
    try:
        drawings = page.get_drawings()
        if len(drawings) > MAX_DRAWINGS:
            clusters = [_union(drawing["rect"] for drawing in drawings)]
        else:
            clusters = page.cluster_drawings(drawings=drawings) if drawings else []
    except Exception:
        log.warning("Reading drawings failed on page %d", page.number + 1, exc_info=True)
        return []
    lines = [line for block in blocks for line in block]
    page_area = abs(page.rect)
    areas = []
    for cluster in clusters:
        rect = _display(cluster, page) & page.rect
        area = abs(rect)
        if rect.is_empty or min(rect.width, rect.height) < 6 or not 500 <= area <= 0.6 * page_area:
            continue
        if any(abs(rect & other) > 0.5 * area for other in blocked):
            continue
        text_area = sum(abs(line.rect) for line in lines if _center(line.rect) in rect)
        if text_area <= 0.3 * area:
            areas.append(rect)
    labels = [block[0] for block in blocks if len(block) == 1 and _is_label(block[0])]
    for index, area in enumerate(areas):
        for _ in range(3):
            reach = pymupdf.Rect(area.x0 - LABEL_REACH, area.y0 - LABEL_REACH,
                                 area.x1 + LABEL_REACH, area.y1 + LABEL_REACH)  # fmt: skip
            grown = pymupdf.Rect(area)
            for line in labels:
                if line.rect.intersects(reach):
                    grown |= line.rect
            if grown == area:
                break
            area = grown
        areas[index] = area & page.rect
    return _merge_rects(areas)


def _is_label(line: Line) -> bool:
    text = line.text.strip()
    return len(text) <= 24 and len(text.split()) <= 4 and line.size <= 12


def _snapshot(page: pymupdf.Page, rect: pymupdf.Rect) -> Figure:
    """What the page shows inside ``rect``, as a PNG."""
    scale = _capped_scale(rect, FIGURE_DPI / 72, MAX_FIGURE_PIXELS)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect, alpha=False)
    return Figure(pixmap.tobytes("png"), "png", rect)


def _image(
    page: pymupdf.Page, block: dict, excluded: list[pymupdf.Rect], has_text: bool
) -> Figure | None:
    rect = _display(block["bbox"], page) & page.rect
    if rect.is_empty or min(rect.width, rect.height) < 4 or _inside_any(rect, excluded):
        return None
    if has_text and abs(rect) >= 0.85 * abs(page.rect):
        return None  # a page background, or a scan under its recognized text
    a, b, c, d = block["transform"][:4]
    if page.rotation or b or c or a <= 0 or d <= 0:
        return _snapshot(page, rect)  # turned or mirrored: copy what the page shows
    try:
        data, ext = _image_bytes(block, rect)
    except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        return _snapshot(page, rect)
    return Figure(data, ext, rect)


def _image_bytes(block: dict, rect: pymupdf.Rect) -> tuple[bytes, str]:
    """PNG or JPEG bytes Office can show, with soft masks applied and huge images reduced."""
    data, ext, mask = block["image"], block["ext"].lower(), block.get("mask")
    jpeg = ext in ("jpeg", "jpg")
    needed = rect.width / 72 * 300  # pixels across for 300 dpi
    oversized = block["width"] > max(2 * needed, 1200)
    if not (
        mask or oversized or block.get("colorspace") not in (1, 3) or not (jpeg or ext == "png")
    ):
        return data, "jpeg" if jpeg else "png"
    pixmap = pymupdf.Pixmap(data)
    if pixmap.colorspace is None:
        raise ValueError("stencil mask")
    if pixmap.colorspace.n > 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
    if mask:
        alpha = pymupdf.Pixmap(mask)
        if (alpha.width, alpha.height) == (pixmap.width, pixmap.height) and not pixmap.alpha:
            pixmap = pymupdf.Pixmap(pixmap, alpha)
    if oversized:
        pixmap.shrink(max(int(math.log2(pixmap.width / max(needed, 1))), 1))
    if jpeg and not pixmap.alpha:
        return pixmap.tobytes("jpeg", jpg_quality=88), "jpeg"
    return pixmap.tobytes("png"), "png"


# Reading order


def _page_order(items: list[_Item], area: pymupdf.Rect) -> list[_Item]:
    """Running headers first, then the body in reading order, then footers."""
    top, body, bottom = [], [], []
    for item in items:
        short = item.block is None and len(item.lines) <= 2
        if short and item.rect.y1 <= area.y0 + MARGIN_ZONE * area.height:
            top.append(item)
        elif short and item.rect.y0 >= area.y1 - MARGIN_ZONE * area.height:
            bottom.append(item)
        else:
            body.append(item)

    def by_position(item: _Item) -> tuple[float, float]:
        return item.rect.y0, item.rect.x0

    return sorted(top, key=by_position) + _order(body) + sorted(bottom, key=by_position)


def _order(items: list[_Item]) -> list[_Item]:
    """Reading order: columns of running text first, otherwise top to bottom, left to right.

    A recursive XY cut. Horizontal bands are joined into one region while they share columns,
    and a region is read column by column. Side-by-side groups count as columns only when each
    holds running text and every item lines up with the rest of its column, so table-like
    rows, label/value pairs and centered page numbers are still read row by row.
    """
    if len(items) <= 1:
        return list(items)
    bands = _split(items, across=False)
    regions: list[list[_Item]] = []
    region = bands[0]
    for band in bands[1:]:
        joined = region + band
        split = _split(joined, across=True)
        if len(split) > 1 and _columnar(split):
            region = joined
        else:
            regions.append(region)
            region = band
    regions.append(region)
    if len(regions) > 1:
        return [item for region in regions for item in _order(region)]
    columns = _split(items, across=True)
    columnar = len(columns) > 1 and _columnar(columns)
    if columnar:
        gutter = min(
            min(item.rect.x0 for item in right) - max(item.rect.x1 for item in left)
            for left, right in pairwise(columns)
        )
        for index, column in enumerate(columns):
            for item in column:
                if item.layout[0] == 1:  # an enclosing region's columns win
                    item.layout = (len(columns), gutter, index)
    if columnar or (len(columns) > 1 and len(bands) == 1):
        return [item for column in columns for item in _order(column)]
    return sorted(items, key=lambda item: (item.rect.y0, item.rect.x0))


def _split(items: list[_Item], *, across: bool) -> list[list[_Item]]:
    """Group items divided by empty vertical strips (``across``) or horizontal ones."""
    if across:
        start, end, gap = (lambda r: r.x0), (lambda r: r.x1), 2.0
    else:
        start, end, gap = (lambda r: r.y0), (lambda r: r.y1), 0.5
    groups: list[list[_Item]] = []
    reach = -math.inf
    for item in sorted(items, key=lambda item: start(item.rect)):
        if not groups or start(item.rect) > reach + gap:
            groups.append([])
        groups[-1].append(item)
        reach = max(reach, end(item.rect))
    return groups


def _columnar(columns: list[list[_Item]]) -> bool:
    left = min(item.rect.x0 for column in columns for item in column)
    right = max(item.rect.x1 for column in columns for item in column)
    for column in columns:
        width = max(item.rect.x1 for item in column) - min(item.rect.x0 for item in column)
        if width < 0.12 * (right - left):
            return False
        if not any(item.block is None and len(item.lines) >= 2 for item in column):
            return False
        if len(column) > 1 and not all(_lines_up(item, column) for item in column):
            return False  # e.g. a centered page number under the left column
    return True


def _lines_up(item: _Item, column: list[_Item]) -> bool:
    """Whether most of ``item`` lies within the horizontal extent of the rest of its column."""
    lefts = sorted(other.rect.x0 for other in column)
    rights = sorted(other.rect.x1 for other in column)
    left = lefts[1] if item.rect.x0 == lefts[0] else lefts[0]
    right = rights[-2] if item.rect.x1 == rights[-1] else rights[-1]
    return min(item.rect.x1, right) - max(item.rect.x0, left) >= 0.8 * item.rect.width


# Paragraphs


def _paragraphs(items: list[_Item], bounds: pymupdf.Rect) -> list[Block]:
    blocks: list[Block] = []
    current: list[Line] = []
    layout = (1, 0.0, 0)

    def close() -> None:
        if current:
            paragraph = _paragraph(current, bounds)
            paragraph.layout = layout
            blocks.append(paragraph)
            current.clear()

    for item in items:
        if item.block is not None:
            close()
            item.block.layout = item.layout
            blocks.append(item.block)
            continue
        for line in item.lines:
            if current and _same_row(current[-1], line):
                _join_row(current[-1], line)
            elif current and _continues(current, line):
                current.append(line)
            else:
                close()
                layout = item.layout
                current.append(line)
    close()
    return blocks


def _continues(lines: list[Line], line: Line) -> bool:
    """Whether ``line`` carries on the paragraph made of ``lines``."""
    previous = lines[-1]
    if _marker(line.text) or abs(line.size - previous.size) > max(0.6, 0.1 * previous.size):
        return False
    gap = line.rect.y0 - previous.rect.y1
    height = min(line.rect.height, previous.rect.height)
    if gap > 0.6 * height or gap < -0.5 * height:
        return False
    if "\t" in previous.text or "\t" in line.text:
        return False  # cells of a row: tabular, not running text
    left = min(ln.rect.x0 for ln in lines[1:]) if len(lines) > 1 else lines[0].rect.x0
    indent = line.rect.x0 - left
    centered = abs(_center(line.rect).x - _center(previous.rect).x) <= 2.5
    if not (
        abs(indent) <= 0.9 * line.size
        or (len(lines) == 1 and indent < 0)  # the first line was indented
        or (_marker(lines[0].text) and 0 < indent <= 4 * line.size)  # hanging indent
        or centered
        or abs(line.rect.x1 - previous.rect.x1) <= 2.5
    ):
        return False
    before, after = previous.text.rstrip(), line.text.lstrip()
    if before.endswith("\u00ad") or _hyphenated(before, after):
        return True
    words = after.split()
    first = after[:1] if CJK.match(after[:1]) else (words[0] if words else "")
    room = max(previous.right, line.right) - previous.rect.x1
    if first and room <= _text_width(first, line.size) + 0.5 * line.size and _long(before):
        return True  # the previous line is full: this one wraps
    return after[:1].islower() and before[-1:] not in ".!?:;"


def _long(text: str) -> bool:
    """Long enough to have wrapped: short lines (headings, addresses) end where they mean to."""
    return sum(2 if CJK.match(char) else 1 for char in text) >= 18


def _paragraph(lines: list[Line], bounds: pymupdf.Rect) -> Paragraph:
    runs: list[Run] = []
    for line in lines:
        _append_line(runs, line)
    if runs:
        runs[0].text = runs[0].text.lstrip()
        runs[-1].text = runs[-1].text.rstrip()
    runs = [run for run in runs if run.text]
    bottoms = [line.rect.y1 for line in lines]
    steps = [b - a for a, b in pairwise(bottoms) if b > a]
    paragraph = Paragraph(
        runs,
        _union(line.rect for line in lines),
        _main_size(runs),
        len(lines),
        statistics.median(steps) if steps else 0.0,
        _alignment(lines, bounds),
    )
    if found := _marker(paragraph.text):
        paragraph.list_kind, paragraph.marker, length = found
        _drop_prefix(paragraph.runs, length)
    return paragraph


def _append_line(runs: list[Run], line: Line) -> None:
    incoming = [replace(run) for run in line.runs]
    while runs and not runs[-1].text.strip():
        runs.pop()
    if runs and incoming:
        tail = runs[-1].text.rstrip()
        head = line.text.lstrip()
        incoming[0].text = incoming[0].text.lstrip()
        if tail.endswith("\u00ad") or _hyphenated(tail, head):
            runs[-1].text = tail[:-1]
        elif CJK.match(tail[-1:]) and CJK.match(head[:1]):
            runs[-1].text = tail
        else:
            runs[-1].text = tail + " "
    for run in incoming:
        if runs and runs[-1].style() == run.style():
            runs[-1].text += run.text
        else:
            runs.append(run)


def _hyphenated(before: str, after: str) -> bool:
    return (
        len(before) >= 2
        and before[-1] in "-\u2010"
        and before[-2].isalpha()
        and after[:1].islower()
    )


def _marker(text: str) -> tuple[str, str, int] | None:
    """("bullet" or "number", the marker, characters to drop) when ``text`` is a list item."""
    stripped = text.lstrip()
    lead = len(text) - len(stripped)
    if len(stripped) < 2:
        return None
    first, rest = stripped[0], stripped[1:]
    if first in BULLETS or (first in DASHES and rest[0].isspace()):
        if not rest.strip():
            return None
        return "bullet", first, lead + 1 + len(rest) - len(rest.lstrip())
    if (match := NUMBERED.match(stripped)) and stripped[match.end() :].strip():
        return "number", match.group().strip(), lead + match.end()
    return None


def _drop_prefix(runs: list[Run], count: int) -> None:
    while runs and count > 0:
        if len(runs[0].text) <= count:
            count -= len(runs.pop(0).text)
        else:
            runs[0].text = runs[0].text[count:]
            count = 0
    if runs:
        runs[0].text = runs[0].text.lstrip()


def _alignment(lines: list[Line], bounds: pymupdf.Rect) -> str:
    tolerance = 2.5
    if len(lines) == 1:
        rect = lines[0].rect
        middle = (bounds.x0 + bounds.x1) / 2
        if abs(_center(rect).x - middle) <= 4 and rect.x0 - bounds.x0 > 24:
            return "center"
        return "left"
    lefts = [line.rect.x0 for line in lines]
    rights = [line.rect.x1 for line in lines]
    centers = [(a + b) / 2 for a, b in zip(lefts, rights, strict=True)]
    if max(lefts[1:]) - min(lefts[1:]) <= tolerance:  # the first line may be indented
        if len(lines) >= 3 and max(rights[:-1]) - min(rights[:-1]) <= tolerance:
            return "justify"
        return "left"
    if max(centers) - min(centers) <= tolerance:
        return "center"
    if max(rights) - min(rights) <= tolerance:
        return "right"
    return "left"


def _rank_headings(contents: list[PageContent]) -> float:
    """Mark paragraphs set in clearly larger type as headings; returns the body text size."""
    paragraphs = [b for content in contents for b in content.blocks if isinstance(b, Paragraph)]
    weights: Counter = Counter()
    for paragraph in paragraphs:
        for run in paragraph.runs:
            weights[round(run.size * 2) / 2] += len(run.text.strip())
    for content in contents:
        for table in (b for b in content.blocks if isinstance(b, TableData) and b.size):
            weights[round(table.size * 2) / 2] += sum(
                len(c or "") for row in table.rows for c in row
            )
    if not weights:
        return 11.0
    body = weights.most_common(1)[0][0]
    headings = [p for p in paragraphs if _heading_like(p, body)]
    sizes = sorted({round(p.size * 2) / 2 for p in headings}, reverse=True)
    levels = {size: min(rank, 6) for rank, size in enumerate(sizes, 1)}
    for paragraph in headings:
        paragraph.heading = levels[round(paragraph.size * 2) / 2]
    return body


def _heading_like(paragraph: Paragraph, body: float) -> bool:
    text = paragraph.text.strip()
    return (
        paragraph.size >= body * 1.15
        and paragraph.size - body >= 1.0
        and 2 <= len(text) <= 160
        and paragraph.lines <= 3
        and not paragraph.list_kind
        and any(char.isalpha() for char in text)
    )


def _body_font(contents: list[PageContent]) -> str:
    weights: Counter = Counter()
    for content in contents:
        for block in content.blocks:
            if isinstance(block, Paragraph):
                for run in block.runs:
                    weights[_font_family(run.font, run.mono)] += len(run.text)
    return weights.most_common(1)[0][0] if weights else "Arial"


# Writers


class _WordWriter:
    """Builds a python-docx document: one section per page size, a page break per page."""

    def __init__(self, document, body: float, font: str) -> None:
        from docx.shared import Pt

        self.document = document
        self.body = body
        self.font = font
        self.page_break = False
        self.text_width = 468.0
        self.text_height = 648.0
        self.layout = (1, 0.0)
        self.fresh = True
        self.column_break = False
        """Nothing has been added to the current section yet."""
        normal = document.styles["Normal"]
        normal.font.name = font
        normal.font.size = Pt(body)
        normal.paragraph_format.space_after = Pt(0)
        normal.paragraph_format.line_spacing = 1.0

    def write(self, contents: list[PageContent]) -> None:
        from docx.enum.section import WD_SECTION

        groups: list[list[PageContent]] = []  # consecutive pages of one size share a section
        for content in contents:
            if groups and _size(groups[-1][0]) == _size(content):
                groups[-1].append(content)
            else:
                groups.append([content])
        for number, pages in enumerate(groups):
            if number == 0:
                section = self.document.sections[0]
            else:
                section = self._section_break(WD_SECTION.NEW_PAGE)
            self._section(section, pages)
            for page_number, content in enumerate(pages):
                self.page_break = page_number > 0
                self._page(content)

    def _page(self, content: PageContent) -> None:
        previous = None
        column, top = 0, 0.0
        for block in content.blocks:
            count, spacing, index = block.layout
            gap = self._gap(previous, block.rect)
            if self._use_layout(count, spacing):
                column, top = 0, previous.y1 if previous else block.rect.y0
            if index > column:  # keep the page's columns instead of letting Word balance them
                self.column_break = True
                column, gap = index, _clamp(block.rect.y0 - top, 0, 72)
            self.fresh = False
            if isinstance(block, Paragraph):
                self._paragraph(block, gap)
            elif isinstance(block, TableData):
                self._table(block)
            else:
                self._figure(block, content, gap)
            previous = block.rect
        if not content.blocks:  # keep blank pages
            self._new_paragraph()

    def _use_layout(self, count: int, gap: float) -> bool:
        """Switch to a section with ``count`` columns on the same page; True if it did."""
        from docx.enum.section import WD_SECTION

        if _layout_key(count, gap) == _layout_key(*self.layout):
            return False
        if self.fresh:
            section = self.document.sections[-1]
        else:
            section = self._section_break(WD_SECTION.CONTINUOUS)
        self._columns(section, count, gap)
        return True

    def _columns(self, section, count: int, gap: float) -> None:
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        properties = section._sectPr
        columns = properties.find(qn("w:cols"))
        if columns is None:
            columns = OxmlElement("w:cols")
            grid = properties.find(qn("w:docGrid"))
            if grid is not None:
                grid.addprevious(columns)
            else:
                properties.append(columns)
        columns.set(qn("w:num"), str(count))
        columns.set(qn("w:space"), str(round(max(gap, 12.0) * 20)))
        self.layout = (count, gap)
        self.fresh = True

    def _section_break(self, start):
        """A new section, its break kept in the last paragraph rather than an empty one."""
        from docx.oxml.ns import qn

        section = self.document.add_section(start)
        holder = self.document.element.body[-2]  # the paragraph python-docx added for the break
        previous = holder.getprevious()
        if previous is not None and previous.tag == qn("w:p"):
            properties = previous.pPr
            if properties is None or properties.sectPr is None:
                previous.set_sectPr(holder.pPr.sectPr)
                holder.getparent().remove(holder)
        return section

    def _section(self, section, pages: list[PageContent]) -> None:
        from docx.enum.section import WD_ORIENT
        from docx.shared import Pt

        first = pages[0]
        scale = min(1.0, WORD_MAX_PAGE / max(first.width, first.height))
        width, height = first.width * scale, first.height * scale
        lefts, tops, rights, bottoms = zip(*(_margins(c) for c in pages), strict=True)
        left, right = _low(lefts) * scale, _low(rights) * scale  # room for wide pages
        top, bottom = statistics.median(tops) * scale, statistics.median(bottoms) * scale
        left, right = _clamp(left, 18, width * 0.25), _clamp(right, 18, width * 0.25)
        top, bottom = _clamp(top, 18, height * 0.2), _clamp(bottom, 18, height * 0.2)
        section.orientation = WD_ORIENT.LANDSCAPE if width > height else WD_ORIENT.PORTRAIT
        section.page_width, section.page_height = Pt(width), Pt(height)
        section.left_margin, section.right_margin = Pt(left), Pt(right)
        section.top_margin, section.bottom_margin = Pt(top), Pt(bottom)
        section.header_distance = section.footer_distance = Pt(min(top, bottom, 36) / 2)
        self.text_width = width - left - right
        self.text_height = height - top - bottom - 2
        self._columns(section, 1, 0.0)

    def _column_width(self) -> float:
        count, gap = self.layout
        return (self.text_width - max(gap, 12.0) * (count - 1)) / count

    @staticmethod
    def _gap(previous: pymupdf.Rect | None, rect: pymupdf.Rect) -> float:
        if previous is None:
            return 0.0
        overlap = min(previous.x1, rect.x1) - max(previous.x0, rect.x0)
        if overlap > 0 and rect.y0 >= previous.y1 - 1:
            return _clamp(rect.y0 - previous.y1, 0, 36)
        return 6.0

    def _new_paragraph(self, style: str | None = None):
        from docx.enum.text import WD_BREAK

        paragraph = self.document.add_paragraph(style=style)
        if self.page_break:
            paragraph.paragraph_format.page_break_before = True
        elif self.column_break:
            paragraph.add_run().add_break(WD_BREAK.COLUMN)
        self.page_break = self.column_break = False
        return paragraph

    def _paragraph(self, block: Paragraph, gap: float) -> None:
        from docx.enum.text import WD_LINE_SPACING
        from docx.shared import Pt

        style = None
        if block.heading:
            style = f"Heading {block.heading}"
        elif block.list_kind == "bullet":
            style = "List Bullet"
        paragraph = self._new_paragraph(style)
        layout = paragraph.paragraph_format
        layout.space_before, layout.space_after = Pt(gap), Pt(0)
        layout.alignment = _word_alignment(block.align)
        if block.pitch:
            layout.line_spacing = Pt(block.pitch)
            layout.line_spacing_rule = WD_LINE_SPACING.AT_LEAST
        else:
            layout.line_spacing = 1.0
        if block.list_kind == "number":
            layout.left_indent, layout.first_line_indent = Pt(22), Pt(-22)
            template = block.runs[0] if block.runs else Run("", size=block.size)
            marker = replace(template, text=f"{block.marker}\t", link=None)
            self._run(paragraph, marker, bool(block.heading))
        link: tuple[str, object] | None = None
        for run in block.runs:
            link = self._run(paragraph, run, bool(block.heading), link)

    def _run(self, paragraph, run: Run, explicit: bool, link=None):
        """Add ``run``; consecutive runs with the same link share one hyperlink."""
        from docx.opc.constants import RELATIONSHIP_TYPE
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Pt, RGBColor

        text = _clean(run.text)
        if not text:
            return link
        added = paragraph.add_run(text)
        font = added.font
        if run.bold or explicit:
            added.bold = run.bold
        if run.italic or explicit:
            added.italic = run.italic
        if run.underline:
            added.underline = True
        if run.strike:
            font.strike = True
        if run.superscript:
            font.superscript = True
        if explicit or abs(run.size - self.body) >= 0.5:
            font.size = Pt(round(run.size * 2) / 2)
        family = _font_family(run.font, run.mono)
        if explicit or family != self.font:
            font.name = family
        if CJK.search(text):
            added._r.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), family)
        light = _light(run.color)
        if explicit or (run.color and not light):
            color = 0 if light else run.color
            font.color.rgb = RGBColor(color >> 16 & 255, color >> 8 & 255, color & 255)
        if not run.link:
            return None
        if link is None or link[0] != run.link:
            relation = paragraph.part.relate_to(
                run.link, RELATIONSHIP_TYPE.HYPERLINK, is_external=True
            )
            element = OxmlElement("w:hyperlink")
            element.set(qn("r:id"), relation)
            paragraph._p.append(element)
            link = (run.link, element)
        link[1].append(added._r)
        return link

    def _table(self, table: TableData) -> None:
        from docx.exceptions import InvalidSpanError
        from docx.shared import Pt

        if self.page_break or self.column_break:
            self._new_paragraph()
        width = max(len(row) for row in table.rows)
        created = self.document.add_table(rows=len(table.rows), cols=width)
        created.style = "Table Grid"
        created.autofit = False
        scale = min(1.0, self._column_width() / max(sum(table.widths), 1))
        size = table.size if abs(table.size - self.body) >= 0.5 and table.size else None
        for r, (row, cells) in enumerate(zip(table.rows, created.rows, strict=True)):
            for c, cell in enumerate(cells.cells):
                cell.width = Pt(table.widths[c] * scale)
                text = _clean(row[c] or "")
                if not text:
                    continue
                bold, italic = table.styles.get((r, c), (False, False))
                run = cell.paragraphs[0].add_run(text)
                run.bold, run.italic = bold or None, italic or None
                if size:
                    run.font.size = Pt(round(size * 2) / 2)
        for first_row, first_column, last_row, last_column in table.merges:
            with suppress(InvalidSpanError):  # overlapping spans from an odd detection
                created.cell(first_row, first_column).merge(created.cell(last_row, last_column))
        if table.styles.get((0, 0), (False, False))[0]:
            self._repeat_header(created.rows[0])

    @staticmethod
    def _repeat_header(row) -> None:
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        mark = OxmlElement("w:tblHeader")
        mark.set(qn("w:val"), "true")
        row._tr.get_or_add_trPr().append(mark)

    def _figure(self, figure: Figure, content: PageContent, gap: float) -> None:
        from docx.shared import Pt

        paragraph = self._new_paragraph()
        layout = paragraph.paragraph_format
        layout.space_before, layout.space_after = Pt(gap), Pt(0)
        if abs(_center(figure.rect).x - content.width / 2) < 0.08 * content.width:
            layout.alignment = _word_alignment("center")
        width, height = self._column_width(), self.text_height
        scale = min(1.0, width / figure.rect.width, height / figure.rect.height)
        paragraph.add_run().add_picture(
            io.BytesIO(figure.data),
            width=Pt(figure.rect.width * scale),
            height=Pt(figure.rect.height * scale),
        )


def _layout_key(count: int, gap: float) -> tuple[int, int]:
    return count, round(gap) if count > 1 else 0


def _size(content: PageContent) -> tuple[int, int]:
    return round(content.width), round(content.height)


def _low(values: tuple[float, ...]) -> float:
    """A low value that ignores a few outliers: the 20th percentile."""
    return sorted(values)[len(values) // 5]


def _margins(content: PageContent) -> tuple[float, float, float, float]:
    """(left, top, right, bottom) space around the page's content; 72 points if it's blank."""
    bounds = content.bounds
    if bounds.is_empty:
        return 72.0, 72.0, 72.0, 72.0
    return bounds.x0, bounds.y0, content.width - bounds.x1, content.height - bounds.y1


def _word_alignment(name: str):
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    return {
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }.get(name, WD_ALIGN_PARAGRAPH.LEFT)


class _RtfWriter:
    def __init__(self) -> None:
        self.fonts: dict[str, int] = {"Arial": 0}
        self.colors: dict[int, int] = {}

    def write(self, contents: list[PageContent]) -> str:
        parts = []
        for number, content in enumerate(contents):
            if number:
                parts.append("\\page\n")
            for block in content.blocks:
                if isinstance(block, Paragraph):
                    parts.append(self._paragraph(block))
                elif isinstance(block, TableData):
                    parts.append(self._table(block))
        fonts = "".join(f"{{\\f{index}\\fnil {name};}}" for name, index in self.fonts.items())
        colors = "".join(
            f"\\red{color >> 16 & 255}\\green{color >> 8 & 255}\\blue{color & 255};"
            for color in self.colors
        )
        first = contents[0] if contents else None
        size = ""
        if first is not None:
            width, height = round(first.width * 20), round(first.height * 20)
            size = f"\\paperw{width}\\paperh{height}\\margl1080\\margr1080\\margt1080\\margb1080"
            if first.width > first.height:
                size += "\\landscape"
        header = f"{{\\rtf1\\ansi\\ansicpg1252\\deff0\\uc1\n{{\\fonttbl{fonts}}}\n"
        header += f"{{\\colortbl;{colors}}}\n{size}\\widowctrl\n"
        return header + "".join(parts) + "}\n"

    def _paragraph(self, block: Paragraph) -> str:
        align = {"left": "\\ql", "center": "\\qc", "right": "\\qr", "justify": "\\qj"}
        start = f"\\pard\\plain{align[block.align]}\\sa120"
        if block.heading:
            start += f"\\outlinelevel{block.heading - 1}\\keepn\\sb240"
        prefix = ""
        if block.list_kind:
            start += "\\fi-360\\li360"
            marker = "\u2022" if block.list_kind == "bullet" else block.marker
            prefix = f"{_rtf_text(marker)}\\tab "
        runs = "".join(self._run(run, block.heading > 0) for run in block.runs)
        return f"{start} {prefix}{runs}\\par\n"

    def _run(self, run: Run, heading: bool) -> str:
        family = _font_family(run.font, run.mono)
        font = self.fonts.setdefault(family, len(self.fonts))
        codes = f"\\f{font}\\fs{round(run.size * 2)}"
        if run.bold or heading:
            codes += "\\b" if run.bold else "\\b0"
        if run.italic:
            codes += "\\i"
        if run.underline or run.link:
            codes += "\\ul"
        if run.strike:
            codes += "\\strike"
        if run.superscript:
            codes += "\\super"
        if run.color and not _light(run.color):
            codes += f"\\cf{self.colors.setdefault(run.color, len(self.colors) + 1)}"
        return f"{{{codes} {_rtf_text(run.text)}}}"

    def _table(self, table: TableData) -> str:
        scale = min(1.0, 9360 / max(sum(table.widths) * 20, 1))  # fit 6.5 inches
        edges, right = [], 0.0
        for width in table.widths:
            right += width * 20 * scale
            edges.append(round(right))
        border = "".join(f"\\clbrdr{side}\\brdrs\\brdrw10" for side in "tlbr")
        definition = "\\trowd\\trgaph108\\trleft0" + "".join(
            f"{border}\\cellx{edge}" for edge in edges
        )
        rows = []
        for r, row in enumerate(table.rows):
            cells = []
            for c, text in enumerate(row):
                bold = "\\b" if table.styles.get((r, c), (False, False))[0] else ""
                cells.append(f"\\pard\\intbl{{{bold} {_rtf_text(text or '')}}}\\cell")
            rows.append(f"{definition}\n{''.join(cells)}\\row\n")
        return "".join(rows) + "\\pard\n"


def _rtf_text(text: str) -> str:
    out = []
    for char in text:
        code = ord(char)
        if char in "\\{}":
            out.append("\\" + char)
        elif char == "\t":
            out.append("\\tab ")
        elif char == "\n":
            out.append("\\line ")
        elif code < 32:
            continue
        elif code < 128:
            out.append(char)
        elif code < 0x10000:
            out.append(f"\\u{code - 65536 if code > 32767 else code}?")
        else:
            code -= 0x10000
            for half in (0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)):
                out.append(f"\\u{half - 65536}?")
    return "".join(out)


def _markdown_block(block: Block) -> str:
    if isinstance(block, TableData):
        return _markdown_table(block)
    if not isinstance(block, Paragraph):
        return ""
    text = _markdown_runs(block.runs, heading=bool(block.heading))
    if not text:
        return ""
    if block.heading:
        return f"{'#' * block.heading} {text}"
    if block.list_kind == "bullet":
        return f"- {text}"
    if block.list_kind == "number":
        if block.marker.rstrip(".)").isdigit():
            return f"{block.marker.rstrip('.)')}. {text}"
        return f"{_markdown_escape(block.marker)} {text}"
    if match := re.match(r"(\d+)([.)])(\s|$)", text):
        return f"{match.group(1)}\\{text[match.end(1) :]}"
    if re.match(r"(#{1,6}|[-+])(\s|$)", text):
        return "\\" + text
    return text


def _markdown_runs(runs: list[Run], *, heading: bool = False) -> str:
    """Runs as Markdown; headings are bold already, so they get no bold markers."""
    merged: list[Run] = []
    for run in runs:  # emphasis markers can't touch: join runs Markdown can't tell apart
        run = replace(run, bold=run.bold and not heading)
        if merged and _markdown_style(merged[-1]) == _markdown_style(run):
            merged[-1] = replace(merged[-1], text=merged[-1].text + run.text)
        else:
            merged.append(run)
    parts = []
    for run in merged:
        text = _markdown_escape(run.text.replace("\n", " "))
        core = text.strip()
        if not core:
            parts.append(text)
            continue
        if run.mono:
            core = f"`{run.text.strip().replace('`', '')}`"
        if run.bold and run.italic:
            core = f"***{core}***"
        elif run.bold:
            core = f"**{core}**"
        elif run.italic:
            core = f"*{core}*"
        if run.strike:
            core = f"~~{core}~~"
        if run.link:
            core = f"[{core}]({run.link.replace(' ', '%20').replace(')', '%29')})"
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()) :]
        parts.append(f"{lead}{core}{trail}")
    return "".join(parts).strip()


def _markdown_style(run: Run) -> tuple:
    return run.bold, run.italic, run.mono, run.strike, run.link


def _markdown_escape(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|~])", r"\\\1", text)


def _markdown_table(table: TableData) -> str:
    def cell(text: str | None) -> str:
        return _markdown_escape((text or "").strip()).replace("\n", "<br>")

    width = max(len(row) for row in table.rows)
    lines = ["| " + " | ".join(cell(text) for text in row) + " |" for row in table.rows]
    lines.insert(1, "|" + " --- |" * width)
    return "\n".join(lines)


def _plain(content: PageContent) -> str:
    parts = []
    for block in content.blocks:
        if isinstance(block, Paragraph):
            parts.append(f"{block.marker} {block.text}" if block.marker else block.text)
        elif isinstance(block, TableData):
            rows = (
                "\t".join((text or "").replace("\n", " ") for text in row) for row in block.rows
            )
            parts.append("\n".join(rows))
    return "\n\n".join(part for part in parts if part.strip())


def _fill_sheet(sheet, table: TableData) -> None:
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    longest = [0] * max(len(row) for row in table.rows)
    for r, row in enumerate(table.rows):
        for c, text in enumerate(row):
            text = _clean(text or "")
            if not text.strip():
                continue
            value, number_format = _cell_value(text)
            cell = sheet.cell(row=r + 1, column=c + 1, value=value)
            if number_format:
                cell.number_format = number_format
            bold, italic = table.styles.get((r, c), (False, False))
            if r == 0 or bold or italic:
                cell.font = Font(bold=r == 0 or bold, italic=italic)
            if "\n" in text:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            longest[c] = max(longest[c], *(len(part) for part in text.split("\n")))
    for first_row, first_column, last_row, last_column in table.merges:
        sheet.merge_cells(start_row=first_row + 1, start_column=first_column + 1,
                          end_row=last_row + 1, end_column=last_column + 1)  # fmt: skip
    for c, length in enumerate(longest, 1):
        sheet.column_dimensions[get_column_letter(c)].width = _clamp(length * 1.15 + 2, 8, 60)
    sheet.freeze_panes = "A2"


def _cell_value(text: str) -> tuple[object, str | None]:
    """Numbers become numbers (with a matching display format); everything else stays text."""
    match = re.fullmatch(r"([-+]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(%?)", text.strip())
    if not match or (match.group(2).startswith("0") and len(match.group(2)) > 1):
        return text, None
    sign, digits, decimals, percent = match.groups()
    number = float(f"{sign}{digits.replace(',', '')}.{decimals or 0}")
    places = "." + "0" * len(decimals) if decimals else ""
    if percent:
        return number / 100, f"0{places}%"
    grouping = "#,##0" if "," in digits else "0"
    if not decimals and abs(number) < 2**53:
        return int(number), grouping if "," in digits else None
    return number, f"{grouping}{places}"


# Helpers


def _indexes(ctx: OpContext, pages: list[int] | None) -> list[int]:
    """The pages to export, after checking the document allows copying its content."""
    if not ctx.doc.permissions & pymupdf.PDF_PERM_COPY:
        raise EngineError(
            "This PDF's security settings don't allow copying its content, so it can't be exported"
        )
    if pages is None:
        if not ctx.doc.page_count:
            raise EngineError("This document has no pages")
        return list(range(ctx.doc.page_count))
    if not pages:
        raise EngineError("No pages were chosen")
    for index in pages:
        ctx.page(index)  # validates the index
    return list(pages)


@contextmanager
def _output(path: str) -> Iterator[str]:
    """A temporary file next to ``path`` that replaces it once completely written."""
    target = os.path.abspath(path)
    temporary = f"{target}.part"
    try:
        yield temporary
        os.replace(temporary, target)
    except OSError as exc:
        name = os.path.basename(target)
        raise EngineError(f"Couldn't write {name}: {exc.strerror or exc}") from None
    finally:
        with suppress(OSError):
            os.remove(temporary)


def _write_text(path: str, text: str, encoding: str = "utf-8") -> None:
    with _output(path) as temporary, open(temporary, "w", encoding=encoding, newline="\n") as f:
        f.write(text)


def _page_picture(page: pymupdf.Page, dpi: int) -> bytes:
    """The page rendered at ``dpi``: PNG for crisp text, JPEG when photos cover most of it."""
    scale = min(dpi / 72, MAX_SLIDE_SIDE / max(page.rect.width, page.rect.height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    pixmap.set_dpi(round(72 * scale), round(72 * scale))
    photos = sum(abs(_display(info["bbox"], page) & page.rect) for info in page.get_image_info())
    if photos > 0.5 * abs(page.rect):
        return pixmap.tobytes("jpeg", jpg_quality=90)
    return pixmap.tobytes("png")


def _slide_size(width: float, height: float) -> tuple[int, int]:
    """The page's size in EMU, scaled into PowerPoint's limits keeping its proportions."""
    low, high = SLIDE_LIMITS
    w, h = width * EMU_PER_PT, height * EMU_PER_PT
    scale = min(1.0, high / max(w, h))
    scale = max(scale, low / min(w, h)) if min(w, h) * scale < low else scale
    return min(round(w * scale), high), min(round(h * scale), high)


def _properties(properties, ctx: OpContext) -> None:
    """Document properties for Office files, from the PDF's metadata."""
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    properties.title = _title(ctx)
    properties.author = _metadata(ctx, "author")
    properties.subject = _metadata(ctx, "subject")
    properties.last_modified_by = ""
    properties.created = properties.modified = now
    properties.revision = 1


def _title(ctx: OpContext) -> str:
    return _metadata(ctx, "title") or Path(ctx.doc.name or "").stem or "Document"


def _metadata(ctx: OpContext, key: str) -> str:
    return _clean(str((ctx.doc.metadata or {}).get(key) or "")).strip()


def _display(rect, page: pymupdf.Page | None) -> pymupdf.Rect:
    """An unrotated page-space rectangle in displayed coordinates."""
    if page is None or not page.rotation:
        return pymupdf.Rect(rect)
    return pymupdf.Rect(rect) * page.rotation_matrix


def _center(rect: pymupdf.Rect) -> pymupdf.Point:
    return pymupdf.Point((rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2)


def _inside_any(rect: pymupdf.Rect, areas: list[pymupdf.Rect]) -> bool:
    center = _center(rect)
    return any(center in area for area in areas)


def _union(rects) -> pymupdf.Rect:
    total = pymupdf.EMPTY_RECT()
    for rect in rects:
        total |= rect
    return total


def _merge_rects(rects: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    merged: list[pymupdf.Rect] = []
    for rect in rects:
        rect = pymupdf.Rect(rect)
        for other in [m for m in merged if m.intersects(rect)]:
            merged.remove(other)
            rect |= other
        merged.append(rect)
    return merged


def _same_row(line: Line, other: Line) -> bool:
    """Whether ``other`` sits to the right of ``line``, on the same baseline."""
    overlap = min(line.rect.y1, other.rect.y1) - max(line.rect.y0, other.rect.y0)
    height = min(line.rect.height, other.rect.height)
    return overlap > 0.5 * height and other.rect.x0 >= line.rect.x1 - 1


def _join_row(line: Line, other: Line) -> None:
    gap = other.rect.x0 - line.rect.x1
    if gap > 1.5 * max(line.size, other.size):
        separator = "\t"
    elif line.text.endswith((" ", "\t")) or other.text.startswith((" ", "\t")):
        separator = ""
    else:
        separator = " "
    if line.runs and separator:
        line.runs[-1].text += separator
    line.runs += other.runs
    line.rect = line.rect | other.rect
    line.size = _main_size(line.runs)


def _main_size(runs: list[Run]) -> float:
    weights: Counter = Counter()
    for run in runs:
        weights[round(run.size, 1)] += len(run.text.strip()) or 0.1
    return weights.most_common(1)[0][0] if weights else 11.0


def _text_width(word: str, size: float) -> float:
    return sum(1.0 if CJK.match(char) else 0.55 for char in word) * size


def _font_family(name: str, mono: bool = False) -> str:
    """A font family Word knows, from a PDF font name like "ABCDEF+TimesNewRomanPS-BoldMT"."""
    base = re.sub(r"^[A-Z]{6}\+", "", name)
    base = re.split(r"[-,]", base, maxsplit=1)[0]
    base = re.sub(r"(PSMT|PS|MT)$", "", base)
    if alias := FONT_ALIASES.get(base.lower().replace(" ", "")):
        return alias
    if len(base) < 3 or not re.search("[a-z]", base):
        return "Courier New" if mono else "Arial"
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base).strip()


def _light(color: int) -> bool:
    """Too pale to read on a white page."""
    red, green, blue = color >> 16 & 255, color >> 8 & 255, color & 255
    return 0.299 * red + 0.587 * green + 0.114 * blue > 225


def _clean(text: str) -> str:
    """Text without the control characters XML (and so Office files) can't hold."""
    return NOT_XML.sub("", text)


def _safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "page"


def _capped_scale(rect: pymupdf.Rect, scale: float, limit: float) -> float:
    pixels = rect.width * rect.height * scale * scale
    return scale * math.sqrt(limit / pixels) if pixels > limit else scale


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, max(low, high)))
