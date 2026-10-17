"""Extract tables, images, vector figures (charts and diagrams) and text from pages.

The read-only operations behind the Extract tool (pdfchat.ui.tools.extract). Results are plain
dicts, lists, strings and bytes, so the UI process unpickles them without loading PyMuPDF, and
rectangles are in displayed-page coordinates. Listing operations take ``pages`` (zero-based
indexes, all pages by default) so a caller can ask for one page at a time and stay responsive.

Tables come from PyMuPDF's ``find_tables()``: ruled tables from drawn lines, borderless ones
from text alignment. Text alignment also lines up ordinary paragraphs, so a borderless table is
looked for only in runs of rows whose words sit in separate groups, its columns are worked out
again from those rows alone, and it is kept only if no column edge cuts through a word. Cells
are read the way the Word export reads them (pdfchat.core.ops.export), merged cells included.
``find_tables()`` works on the page as displayed, text extraction on the unrotated page; the
helpers here bring both into displayed coordinates. Figures are clusters of vector drawings
with their short text labels, without page backgrounds, rules across the page and table grids.
"""

import csv
import hashlib
import io
import logging
import os
import re
import statistics

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Rect

from . import OpContext, export, operation

log = logging.getLogger(__name__)

STRATEGIES = ("auto", "lines", "text")
"""Table detection: both kinds, ruled tables only, or borderless tables only."""
PREVIEW_SIZE = 240
"""Pixels on the long side of the preview pictures listing operations return."""
MAX_PREVIEW_SCALE = 2.0
MAX_PREVIEW_DECODE = 12_000_000
"""Images with more pixels than this are previewed from the page rather than decoded."""
FIGURE_GAP = 6.0
"""Drawings closer than this (in points) belong to the same figure."""
MIN_FIGURE_SIDE = 12.0
MIN_FIGURE_AREA = 900.0
LABEL_REACH = 20.0
"""How far (in points) from a figure short labels still count as part of it."""
FIGURE_PADDING = 2.0
GRID = 48.0
"""Points: drawings are compared with those in the same grid cells only."""
TEXT_BOX_SHARE = 0.4
"""A cluster of drawings whose area is more than this share text is a box around text."""
PROSE_CELL = 30
"""Cells this long on average, in two columns or more, are running text, not a table."""
JPEG_EXTENSIONS = {"jpeg": "jpg", "jpg": "jpg", "jpx": "jp2"}
"""Formats saved as they are stored in the PDF; every other image is saved as PNG."""
SHEET_NAME = re.compile(r"[\[\]:*?/\\]")


# Tables


@operation("extract.tables")
def tables(
    ctx: OpContext,
    pages: list[int] | None = None,
    strategy: str = "auto",
    area: Rect | None = None,
    preview: int = PREVIEW_SIZE,
) -> list[dict]:
    """Tables on the pages, in reading order; with ``area`` (one page only), the table in
    exactly that part of the page, found from its lines, its text alignment or its words.

    Each table is a dict: ``page``, ``number`` (its place on the page, from 1), ``rect``,
    ``rows`` (cell text, row by row; "" where a merged cell covers a position), ``merges``
    (first row, first column, last row, last column), ``strategy`` ("lines", "text" or
    "area"), ``markdown``, ``tsv`` (tab-separated, for pasting into spreadsheets) and
    ``preview`` (PNG bytes, or b"" when the table is off the page).
    """
    if strategy not in STRATEGIES:
        raise EngineError(f"Unknown table detection {strategy!r}")
    indexes = _indexes(ctx, pages)
    if area is not None and len(indexes) != 1:
        raise EngineError("A table area belongs to one page")
    found = []
    for index in indexes:
        page = ctx.page(index)
        if area is not None:
            detected = _area_table(page, pymupdf.Rect(area).normalize() & page.rect)
        else:
            detected = _page_tables(page, strategy)
        for number, (table, kind) in enumerate(detected, 1):
            found.append(_table_result(page, number, table, kind, preview))
    return found


@operation("extract.save_tables", needs_document=False)
def save_tables(path: str, tables: list[dict], format: str | None = None) -> str:
    """Write tables (dicts with ``rows``, optional ``merges`` and ``title``) to ``path`` as an
    Excel workbook with one sheet per table (numbers become numbers), CSV or Markdown.

    ``format`` ("xlsx", "csv" or "md") defaults to the file's extension. CSV is UTF-8 with a
    byte order mark, so Excel reads accents correctly; several tables are separated by an empty
    line there, and by their titles in Markdown.
    """
    kind = (format or os.path.splitext(path)[1].lstrip(".")).lower()
    kind = {"markdown": "md", "excel": "xlsx"}.get(kind, kind)
    if kind not in ("xlsx", "csv", "md"):
        raise EngineError(f"Can't save tables as {kind or 'this file type'!r}")
    tables = [table for table in tables if table.get("rows")]
    if not tables:
        raise EngineError("There are no tables to save")
    data = [_table_data(table) for table in tables]
    titles = [str(table.get("title") or f"Table {n}") for n, table in enumerate(tables, 1)]
    if kind == "xlsx":
        _write_workbook(path, data, titles)
    elif kind == "csv":
        text = "\r\n".join(_delimited(table.rows, ",") for table in data)
        export._write_text(path, text, encoding="utf-8-sig")
    else:
        if len(data) == 1:
            text = export._markdown_table(data[0])
        else:
            pairs = zip(titles, data, strict=True)
            text = "\n\n".join(f"## {title}\n\n{export._markdown_table(t)}" for title, t in pairs)
        export._write_text(path, text + "\n")
    return path


def _page_tables(page: pymupdf.Page, strategy: str) -> list[tuple[export.TableData, str]]:
    blocks = page.get_text("dict", flags=export.TEXT_FLAGS)["blocks"]
    spans = _spans(page, blocks)
    found: list[tuple[export.TableData, str]] = []
    if strategy in ("auto", "lines"):
        found += [(table, "lines") for table in _ruled(page, spans)]
    if strategy in ("auto", "text"):
        taken = [table.rect for table, _ in found]
        for table in _borderless(page, spans, _words(page)):
            if not any(table.rect.intersects(other) for other in taken):
                found.append((table, "text"))
                taken.append(table.rect)
    return sorted(found, key=lambda item: (round(item[0].rect.y0), item[0].rect.x0))


def _ruled(
    page: pymupdf.Page, spans: list[dict], clip: pymupdf.Rect | None = None
) -> list[export.TableData]:
    options = {"clip": clip} if clip is not None else {}
    found = []
    for table in _find(page, strategy="lines", **options):
        data = _read(page, table, spans)
        if data is not None and sum(1 for row in data.rows for cell in row if cell) >= 2:
            found.append(data)
    return found


def _borderless(page: pymupdf.Page, spans: list[dict], words: list) -> list[export.TableData]:
    """Tables told apart by text alignment alone.

    The text strategy lines up any text, paragraphs included, so its tables are first cut into
    runs of rows whose words fall into two or more groups with wide gaps between them, as cells
    do (lines of a paragraph have only narrow gaps). Each run is then read again on its own, so
    the paragraphs around it don't decide where its columns are, and kept if no column edge
    cuts through a word and it isn't two columns of running text.
    """
    found = []
    for band in _clean_bands(_find(page, strategy="text"), words):
        for table in _find(page, strategy="text", clip=band):
            data = _compact(_read(page, table, spans))
            if data is None or len(data.rows) < 2 or len(data.rows[0]) < 2:
                continue
            if any(_split_words(row, words) for row in table.rows) or _prose(data.rows):
                continue
            found.append(data)
    return found


def _clean_bands(found: list, words: list) -> list[pymupdf.Rect]:
    bands = []
    for table in found:
        run: list = []
        for row, cells in [*zip(table.rows, table.extract(), strict=False), (None, None)]:
            if row is not None:
                filled = sum(1 for cell in cells if cell and cell.strip())
                if not filled:
                    continue  # the text strategy puts empty rows between lines
                if filled >= 2 and _groups(row, words) >= 2:
                    run.append(row)
                    continue
            if len(run) >= 2:
                band = pymupdf.Rect(run[0].bbox) | pymupdf.Rect(run[-1].bbox)
                bands.append(_inflate(band, 2))
            run = []
    return bands


def _groups(row, words: list) -> int:
    """How many groups the row's words make, split where the gap is wider than the text is
    tall."""
    top, bottom = row.bbox[1], row.bbox[3]
    inside = sorted((w for w in words if top <= (w[1] + w[3]) / 2 <= bottom), key=lambda w: w[0])
    if not inside:
        return 0
    height = statistics.median(w[3] - w[1] for w in inside)
    groups, reach = 1, inside[0][2]
    for x0, _, x1, *_ in inside[1:]:
        if x0 - reach > height:
            groups += 1
        reach = max(reach, x1)
    return groups


def _split_words(row, words: list) -> bool:
    """Whether a column edge of the row cuts through a word: a sign of running text."""
    cells = [cell for cell in row.cells if cell]
    top, bottom = row.bbox[1], row.bbox[3]
    for x0, y0, x1, y1, _ in words:
        middle = (y0 + y1) / 2
        if (
            top <= middle <= bottom
            and sum(1 for cell in cells if min(x1, cell[2]) - max(x0, cell[0]) > 0.5) > 1
        ):
            return True
    return False


def _prose(rows: list[list[str | None]]) -> bool:
    """Two or more columns of long cells: lines of running text side by side."""
    long_columns = 0
    for column in range(len(rows[0])):
        cells = [row[column] for row in rows if row[column]]
        if cells and statistics.median(len(cell) for cell in cells) >= PROSE_CELL:
            long_columns += 1
    return long_columns >= 2


def _area_table(page: pymupdf.Page, area: pymupdf.Rect) -> list[tuple[export.TableData, str]]:
    """The table inside ``area``: from its ruled lines if it has them, else from text
    alignment, else from where its words are."""
    clip = area * page.derotation_matrix
    blocks = page.get_text("dict", flags=export.TEXT_FLAGS, clip=clip)["blocks"]
    spans = _spans(page, blocks)
    ruled = _ruled(page, spans, area)
    if ruled:
        return [(max(ruled, key=lambda table: abs(table.rect)), "lines")]
    words = _words(page, area)
    aligned = []
    for table in _find(page, strategy="text", clip=area):
        if not any(_split_words(row, words) for row in table.rows):
            data = _compact(_read(page, table, spans))
            if data is not None:
                aligned.append(data)
    best = max(aligned, key=lambda table: len(table.rows) * len(table.rows[0]), default=None)
    grid = _word_grid(words, area)
    if grid is not None and (best is None or len(grid.rows[0]) > len(best.rows[0])):
        best = grid
    if best is None:
        return []
    best.rect = pymupdf.Rect(area)
    return [(best, "area")]


def _word_grid(words: list, area: pymupdf.Rect) -> export.TableData | None:
    """A table made from words: a row per line of text, a column wherever every row leaves a
    wide gap."""
    words = [word for word in words if word[4].strip()]
    if not words:
        return None
    height = statistics.median(w[3] - w[1] for w in words)
    rows: list[list[tuple]] = []
    for word in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        middle = (word[1] + word[3]) / 2
        if rows and middle - statistics.fmean((w[1] + w[3]) / 2 for w in rows[-1]) <= height / 2:
            rows[-1].append(word)
        else:
            rows.append([word])
    gap = max(4.0, 0.8 * height)
    columns: list[list[float]] = []
    for x0, _, x1, *_ in sorted(words, key=lambda w: w[0]):
        if columns and x0 <= columns[-1][1] + gap:
            columns[-1][1] = max(columns[-1][1], x1)
        else:
            columns.append([x0, x1])
    grid: list[list[str | None]] = []
    for row in rows:
        cells = [""] * len(columns)
        for word in sorted(row, key=lambda w: w[0]):
            middle = (word[0] + word[2]) / 2
            column = next((i for i, (a, b) in enumerate(columns) if a <= middle <= b), 0)
            cells[column] = f"{cells[column]} {word[4]}".strip()
        grid.append(cells)
    widths = [max(b - a, 1.0) for a, b in columns]
    return export.TableData(grid, pymupdf.Rect(area), widths)


def _read(page: pymupdf.Page, table, spans: list[dict]) -> export.TableData | None:
    """The Word export's reading of a found table, its area in displayed coordinates (as
    ``find_tables()`` reports it; ``spans`` must be in displayed coordinates too)."""
    return export._table(page, table, spans)


def _spans(page: pymupdf.Page, blocks: list[dict]) -> list[dict]:
    """Text spans with their boxes in displayed coordinates, like find_tables' cells."""
    spans = [
        span
        for block in blocks
        if block["type"] == 0
        for line in block["lines"]
        for span in line["spans"]
        if span["text"].strip()
    ]
    if not page.rotation:
        return spans
    turn = page.rotation_matrix
    return [dict(span, bbox=tuple(pymupdf.Rect(span["bbox"]) * turn)) for span in spans]


def _words(page: pymupdf.Page, area: pymupdf.Rect | None = None) -> list[tuple]:
    """(x0, y0, x1, y1, text) of the words on the page, or in ``area``, in displayed
    coordinates (text extraction itself reports unrotated ones)."""
    options = {"clip": area * page.derotation_matrix} if area is not None else {}
    words = page.get_text("words", **options)
    if not page.rotation:
        return [tuple(word[:5]) for word in words]
    turn = page.rotation_matrix
    return [(*(pymupdf.Rect(word[:4]) * turn), word[4]) for word in words]


def _find(page: pymupdf.Page, **options) -> list:
    try:
        return list(page.find_tables(**options).tables)
    except Exception:  # detection is heuristic: a page it can't read just has no tables
        log.warning("Table detection failed on page %d", page.number + 1, exc_info=True)
        return []


def _compact(table: export.TableData | None) -> export.TableData | None:
    """The table without rows and columns that are empty throughout (the text strategy's
    spacing); merges and styles move with their cells."""
    if table is None:
        return None
    rows = [r for r, row in enumerate(table.rows) if any((cell or "").strip() for cell in row)]
    if not rows:
        return None
    width = max(len(row) for row in table.rows)
    columns = [c for c in range(width) if any((table.rows[r][c] or "").strip() for r in rows)]
    row_at = {old: new for new, old in enumerate(rows)}
    column_at = {old: new for new, old in enumerate(columns)}
    table.rows = [[table.rows[r][c] for c in columns] for r in rows]
    table.widths = [table.widths[c] for c in columns if c < len(table.widths)] or [1.0]
    table.merges = [
        (row_at[a], column_at[b], row_at[c], column_at[d])
        for a, b, c, d in table.merges
        if {a, c} <= row_at.keys() and {b, d} <= column_at.keys()
    ]
    table.styles = {
        (row_at[r], column_at[c]): style
        for (r, c), style in table.styles.items()
        if r in row_at and c in column_at
    }
    return table


def _table_result(
    page: pymupdf.Page, number: int, table: export.TableData, kind: str, preview: int
) -> dict:
    rows = [["" if cell is None else str(cell) for cell in row] for row in table.rows]
    rect = pymupdf.Rect(table.rect) & page.rect
    return {
        "page": page.number,
        "number": number,
        "rect": (rect.x0, rect.y0, rect.x1, rect.y1),
        "rows": rows,
        "merges": list(table.merges),
        "strategy": kind,
        "markdown": export._markdown_table(table),
        "tsv": _delimited(rows, "\t"),
        "preview": _preview(page, rect, preview),
    }


def _table_data(table: dict) -> export.TableData:
    rows = [[export._clean(str(cell or "")) for cell in row] for row in table["rows"]]
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    merges = [tuple(merge) for merge in table.get("merges") or []]
    return export.TableData(rows, pymupdf.Rect(), [1.0] * width, merges)


def _write_workbook(path: str, data: list[export.TableData], titles: list[str]) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    used: set[str] = set()
    for table, title in zip(data, titles, strict=False):
        export._fill_sheet(workbook.create_sheet(_sheet_name(title, used)), table)
    with export._output(path) as temporary:
        workbook.save(temporary)


def _sheet_name(title: str, used: set[str]) -> str:
    """A unique worksheet name: at most 31 characters, none of the ones Excel forbids."""
    base = SHEET_NAME.sub(" ", title).strip(" '") or "Table"
    name, number = base[:31], 1
    while name.lower() in used:
        number += 1
        suffix = f" ({number})"
        name = base[: 31 - len(suffix)] + suffix
    used.add(name.lower())
    return name


def _delimited(rows: list[list[str]], delimiter: str) -> str:
    """Rows as CSV or, with a tab, as text spreadsheets paste into cells."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator="\r\n")
    for row in rows:
        writer.writerow([export._clean(cell or "") for cell in row])
    return buffer.getvalue()


# Images


@operation("extract.images")
def images(
    ctx: OpContext,
    pages: list[int] | None = None,
    min_size: int = 0,
    unique: bool = False,
    preview: int = PREVIEW_SIZE,
) -> list[dict]:
    """Images shown on the pages, each a dict: ``page``, ``number`` (its place among the
    images on the page, from 1), ``xref`` (0 for an inline image), ``rect``, ``width`` and
    ``height`` in pixels, ``format`` ("jpeg", "jpx" or "png": what saving it writes),
    ``stored`` (bytes in the PDF), ``digest`` (equal for identical image data) and
    ``preview`` (JPEG bytes, or PNG for a picture with transparency).

    Images narrower or shorter than ``min_size`` pixels are left out, and with ``unique`` an
    image shown more than once on a page is listed once. Numbers don't change with these
    choices, so file names made from them don't either.
    """
    found = []
    for index in _indexes(ctx, pages):
        page = ctx.page(index)
        seen: set[str] = set()
        number = 0
        for info in page.get_image_info(xrefs=True):
            rect = export._display(info["bbox"], page) & page.rect
            if rect.is_empty or rect.width < 1 or rect.height < 1:
                continue  # placed outside the visible page
            number += 1
            width, height, xref = info["width"], info["height"], info.get("xref", 0)
            if min_size and (width < min_size or height < min_size):
                continue
            kind, stored, digest = _image_facts(ctx.doc, xref, info)
            if unique and digest in seen:
                continue
            seen.add(digest)
            found.append({
                "page": index, "number": number, "xref": xref,
                "rect": (rect.x0, rect.y0, rect.x1, rect.y1), "width": width,
                "height": height, "format": kind, "stored": stored, "digest": digest,
                "preview": _image_preview(ctx.doc, xref, width * height, preview)
                or _preview(page, rect, preview, photo=True),
            })  # fmt: skip
    return found


@operation("extract.image")
def image(
    ctx: OpContext,
    page: int,
    xref: int = 0,
    rect: Rect | None = None,
    width: int = 0,
    png: bool = False,
) -> tuple[bytes, str]:
    """One image's bytes and file extension: as stored for JPEG and JPEG 2000, else PNG
    (``png`` always gives PNG). An inline image (``xref`` 0) is rendered from ``rect`` at its
    own resolution, ``width`` pixels across."""
    _indexes(ctx, [page])
    return _image_bytes(ctx, page, xref, rect, width, png)


@operation("extract.save_images")
def save_images(
    ctx: OpContext, folder: str, images: list[dict], stem: str | None = None
) -> list[str]:
    """Save images listed by ``extract.images`` into ``folder``, named like
    "report-p03-1.jpg" (document name, page, place on the page); returns the files written.
    Existing files are never replaced: a number is added to the name instead."""
    if not images:
        raise EngineError("No images were chosen")
    _indexes(ctx, sorted({int(item["page"]) for item in images}))
    default = os.path.splitext(os.path.basename(ctx.doc.name or ""))[0]
    stem = export._safe_name(stem or default or "image")
    digits = len(str(ctx.doc.page_count))
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise EngineError(f"Can't create the folder {folder}: {exc.strerror or exc}") from None
    written: list[str] = []
    saved: set[int] = set()
    for item in images:
        xref = int(item.get("xref") or 0)
        if xref and xref in saved:
            continue  # the same picture shown twice is saved once
        saved.add(xref)
        page = int(item["page"])
        data, ext = _image_bytes(
            ctx, page, xref, item.get("rect"), int(item.get("width") or 0), False
        )
        label = f"p{page + 1:0{digits}}-{item.get('number') or len(written) + 1}"
        target = _unused(os.path.join(folder, f"{stem}-{label}"), ext)
        with export._output(target) as temporary, open(temporary, "wb") as handle:
            handle.write(data)
        written.append(target)
    return written


@operation("extract.save_image")
def save_image(
    ctx: OpContext,
    path: str,
    page: int,
    xref: int = 0,
    rect: Rect | None = None,
    width: int = 0,
) -> str:
    """Save one image as ``path``: as stored when the extension matches its format, as PNG
    for ".png", otherwise with its own format's extension in place of the one given. Returns
    the file written."""
    _indexes(ctx, [page])
    suffix = os.path.splitext(path)[1].lower().lstrip(".")
    data, ext = _image_bytes(ctx, page, xref, rect, width, suffix == "png")
    if {"jpeg": "jpg"}.get(suffix, suffix) != ext:
        path = f"{os.path.splitext(path)[0]}.{ext}"
    with export._output(path) as temporary, open(temporary, "wb") as handle:
        handle.write(data)
    return path


def _image_facts(doc: pymupdf.Document, xref: int, info: dict) -> tuple[str, int, str]:
    """(format it saves as, stored bytes, digest), read without decoding the image."""
    if not xref:
        digest = hashlib.md5(repr(info.get("bbox")).encode(), usedforsecurity=False).hexdigest()
        return "png", 0, f"inline-{digest}"
    try:
        raw = doc.xref_stream_raw(xref) or b""
        filters = doc.xref_get_key(xref, "Filter")[1]
        masked = doc.xref_get_key(xref, "SMask")[0] == "xref"
    except Exception:  # a damaged image object: still listed, saved by rendering it
        return "png", 0, f"xref-{xref}"
    kind = "png"
    if "DCTDecode" in filters and not masked:
        kind = "jpeg"
    elif "JPXDecode" in filters and not masked:
        kind = "jpx"
    return kind, len(raw), hashlib.md5(raw, usedforsecurity=False).hexdigest()


def _image_bytes(
    ctx: OpContext, index: int, xref: int, rect: Rect | None, width: int, png: bool
) -> tuple[bytes, str]:
    if xref > 0:
        try:
            data = ctx.doc.extract_image(xref)
        except Exception:
            data = None
        if data and data.get("image"):
            ext = str(data.get("ext", "")).lower()
            if not png and ext in JPEG_EXTENSIONS and not data.get("smask"):
                return data["image"], JPEG_EXTENSIONS[ext]
            if ext == "png" and not data.get("smask"):
                return data["image"], "png"
            try:
                return _decoded_png(ctx.doc, xref, data.get("smask") or 0), "png"
            except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
                log.info("Image %d can't be decoded; rendering it instead", xref)
    if rect is None:
        raise EngineError("This image can't be read")
    page = ctx.page(index)
    area = pymupdf.Rect(rect) & page.rect
    if area.is_empty:
        raise EngineError("This image isn't on the visible page")
    scale = min(max(width / area.width, 1.0), 8.0) if width else 2.0
    scale = export._capped_scale(area, scale, export.MAX_FIGURE_PIXELS)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False)
    return pixmap.tobytes("png"), "png"


def _decoded_png(doc: pymupdf.Document, xref: int, smask: int) -> bytes:
    pixmap = pymupdf.Pixmap(doc, xref)
    if pixmap.colorspace is None:
        raise ValueError("stencil mask")
    if pixmap.colorspace.n > 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
    if smask:
        mask = pymupdf.Pixmap(doc, smask)
        if (mask.width, mask.height) == (pixmap.width, pixmap.height) and not pixmap.alpha:
            pixmap = pymupdf.Pixmap(pixmap, mask)
    return pixmap.tobytes("png")


def _unused(base: str, ext: str) -> str:
    target, number = f"{base}.{ext}", 1
    while os.path.exists(target):
        number += 1
        target = f"{base}-{number}.{ext}"
    return target


# Figures


@operation("extract.figures")
def figures(
    ctx: OpContext, pages: list[int] | None = None, preview: int = PREVIEW_SIZE
) -> list[dict]:
    """Charts, diagrams and other vector drawings on the pages, each a dict: ``page``,
    ``number`` (its place on the page, from 1), ``rect`` (labels included) and ``preview``."""
    found = []
    for index in _indexes(ctx, pages):
        page = ctx.page(index)
        for number, rect in enumerate(figure_areas(page), 1):
            found.append({
                "page": index, "number": number, "rect": (rect.x0, rect.y0, rect.x1, rect.y1),
                "preview": _preview(page, rect, preview),
            })  # fmt: skip
    return found


@operation("extract.figure_png")
def figure_png(ctx: OpContext, page: int, rect: Rect, dpi: int = 300) -> bytes:
    """What the page shows inside ``rect``, as a PNG at ``dpi``."""
    _indexes(ctx, [page])
    return _render(ctx.page(page), rect, dpi).tobytes("png")


@operation("extract.figure_svg")
def figure_svg(ctx: OpContext, page: int, rect: Rect) -> str:
    """What the page shows inside ``rect``, as an SVG drawing of just that area."""
    _indexes(ctx, [page])
    return _region_svg(ctx.doc, page, _area(ctx.page(page), rect))


@operation("extract.save_figure")
def save_figure(ctx: OpContext, path: str, page: int, rect: Rect, dpi: int = 300) -> str:
    """Save the area ``rect`` of a page as PNG (at ``dpi``) or SVG, chosen by the extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".png", ".svg"):
        raise EngineError("Choose a file name ending in .png or .svg")
    if ext == ".svg":
        export._write_text(path, figure_svg(ctx, page, rect))
        return path
    _indexes(ctx, [page])
    pixmap = _render(ctx.page(page), rect, dpi)
    with export._output(path) as temporary:
        pixmap.save(temporary, output="png")
    return path


def figure_areas(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Areas of vector figures on the page in displayed coordinates, labels included."""
    try:
        drawings = page.get_drawings()
    except Exception:
        log.warning("Reading drawings failed on page %d", page.number + 1, exc_info=True)
        return []
    if not drawings:
        return []
    blocks = page.get_text("dict", flags=export.TEXT_FLAGS)["blocks"]
    lines = _text_lines(page, blocks)
    tables = [table.rect for table in _ruled(page, _spans(page, blocks))]
    widgets = [export._display(widget.rect, page) for widget in page.widgets()]
    pictures = [export._display(info["bbox"], page) for info in page.get_image_info()]
    boxes = [box for d in drawings if (box := _drawing_box(page, d, tables + widgets))]
    if len(boxes) > export.MAX_DRAWINGS:
        clusters = [_Cluster(_union(box[0] for box in boxes), len(boxes), False)]
    else:
        clusters = _cluster(boxes)
    areas = [cluster.rect for cluster in clusters if _is_figure(cluster, lines, tables, pictures)]
    labels = [
        rect
        for rect, text, size in lines
        if _is_label(text, size) and not any(export._center(rect) in table for table in tables)
    ]
    grown = [_with_labels(area, labels) & page.rect for area in areas]
    padded = [_inflate(area, FIGURE_PADDING) & page.rect for area in export._merge_rects(grown)]
    return sorted(padded, key=lambda rect: (round(rect.y0), rect.x0))


class _Cluster:
    __slots__ = ("count", "plain", "rect")

    def __init__(self, rect: pymupdf.Rect, count: int, plain: bool) -> None:
        self.rect = rect
        self.count = count
        self.plain = plain
        """Made of one plain rectangle: a frame or a box, not a drawing."""


def _drawing_box(
    page: pymupdf.Page, drawing: dict, blocked: list[pymupdf.Rect]
) -> tuple[pymupdf.Rect, bool] | None:
    """The drawing's displayed area and whether it is a plain rectangle, or None when it is
    a background, a rule across the page, invisible, or part of a table or form field."""
    rect = pymupdf.Rect(drawing["rect"])
    if page.rotation:
        rect = (rect * page.rotation_matrix).normalize()
    full = page.rect
    if rect.x1 < full.x0 or rect.x0 > full.x1 or rect.y1 < full.y0 or rect.y0 > full.y1:
        return None
    visible = pymupdf.Rect(
        max(rect.x0, full.x0), max(rect.y0, full.y0), min(rect.x1, full.x1), min(rect.y1, full.y1)
    )
    if visible.width * visible.height >= 0.5 * abs(full):
        return None  # a page background
    if (visible.height <= 3 and visible.width >= 0.6 * full.width) or (
        visible.width <= 3 and visible.height >= 0.6 * full.height
    ):
        return None  # a rule across the page
    fill, stroke = drawing.get("fill"), drawing.get("color")
    if stroke is None and fill is not None and min(fill) >= 0.99:
        return None  # white on white
    if stroke is None and fill is None:
        return None
    middle = pymupdf.Point((visible.x0 + visible.x1) / 2, (visible.y0 + visible.y1) / 2)
    if any(middle in area for area in blocked):
        return None
    items = drawing.get("items") or []
    plain = len(items) == 1 and items[0][0] in ("re", "qu")
    return visible, plain


def _cluster(boxes: list[tuple[pymupdf.Rect, bool]]) -> list[_Cluster]:
    """Group drawings that touch or nearly touch (rectangles may be lines: zero wide), then
    join groups whose areas touch.

    Drawings are bucketed on a grid so each is compared only with its neighbors, which keeps
    pages with thousands of separate shapes fast.
    """
    parent = list(range(len(boxes)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    grid: dict[tuple[int, int], list[int]] = {}
    for index, (rect, _plain) in enumerate(boxes):
        compared: set[int] = set()
        columns = range(
            int((rect.x0 - FIGURE_GAP) // GRID), int((rect.x1 + FIGURE_GAP) // GRID) + 1
        )
        rows = range(int((rect.y0 - FIGURE_GAP) // GRID), int((rect.y1 + FIGURE_GAP) // GRID) + 1)
        for cell in ((column, row) for column in columns for row in rows):
            bucket = grid.setdefault(cell, [])
            for other in bucket:
                if other not in compared:
                    compared.add(other)
                    if _near(boxes[other][0], rect):
                        parent[root(other)] = root(index)
            bucket.append(index)
    groups: dict[int, list[int]] = {}
    for index in range(len(boxes)):
        groups.setdefault(root(index), []).append(index)
    clusters = [
        _Cluster(
            _union(boxes[i][0] for i in members),
            len(members),
            len(members) == 1 and boxes[members[0]][1],
        )
        for members in groups.values()
    ]
    joined: list[_Cluster] = []
    merging = True
    while merging:  # a group's area can reach another group's
        merging = False
        joined = []
        for cluster in clusters:
            for other in [c for c in joined if _near(c.rect, cluster.rect)]:
                joined.remove(other)
                cluster = _joined(cluster, other)
                merging = True
            joined.append(cluster)
        clusters = joined
    return joined


def _near(a: pymupdf.Rect, b: pymupdf.Rect, gap: float = FIGURE_GAP) -> bool:
    return a.x0 <= b.x1 + gap and b.x0 <= a.x1 + gap and a.y0 <= b.y1 + gap and b.y0 <= a.y1 + gap


def _joined(a: _Cluster, b: _Cluster) -> _Cluster:
    rect = pymupdf.Rect(
        min(a.rect.x0, b.rect.x0), min(a.rect.y0, b.rect.y0),
        max(a.rect.x1, b.rect.x1), max(a.rect.y1, b.rect.y1),
    )  # fmt: skip
    return _Cluster(rect, a.count + b.count, False)


def _is_figure(
    cluster: _Cluster,
    lines: list[tuple[pymupdf.Rect, str, float]],
    tables: list[pymupdf.Rect],
    pictures: list[pymupdf.Rect],
) -> bool:
    rect = cluster.rect
    area = rect.width * rect.height
    if min(rect.width, rect.height) < MIN_FIGURE_SIDE or area < MIN_FIGURE_AREA:
        return False  # bullets, underlines, small icons
    if cluster.count == 1 and cluster.plain:
        return False  # a frame or a colored box
    if any(abs(rect & table) > 0.5 * area for table in tables):
        return False
    if any(abs(rect & picture) > 0.85 * area for picture in pictures) and cluster.count <= 4:
        return False  # a frame around a picture
    text = sum(abs(line) for line, _, _ in lines if export._center(line) in rect)
    return text <= TEXT_BOX_SHARE * area


def _text_lines(page: pymupdf.Page, blocks: list[dict]) -> list[tuple[pymupdf.Rect, str, float]]:
    lines = []
    for block in blocks:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                size = max((span["size"] for span in line["spans"]), default=0.0)
                lines.append((export._display(line["bbox"], page), text, size))
    return lines


def _is_label(text: str, size: float) -> bool:
    """Short text like an axis label, a legend entry or a caption number (as export does)."""
    return len(text) <= 24 and len(text.split()) <= 4 and size <= 12


def _with_labels(area: pymupdf.Rect, labels: list[pymupdf.Rect]) -> pymupdf.Rect:
    for _ in range(3):
        reach = _inflate(area, LABEL_REACH)
        grown = pymupdf.Rect(area)
        for label in labels:
            if label.intersects(reach):
                grown |= label
        if grown == area:
            break
        area = grown
    return area


def _area(page: pymupdf.Page, rect: Rect) -> pymupdf.Rect:
    area = pymupdf.Rect(rect).normalize() & page.rect
    if area.is_empty or area.width < 1 or area.height < 1:
        raise EngineError("The area is outside the page")
    return area


def _render(page: pymupdf.Page, rect: Rect, dpi: int) -> pymupdf.Pixmap:
    if not 36 <= dpi <= 1200:
        raise EngineError("The resolution must be between 36 and 1200 dpi")
    area = _area(page, rect)
    scale = export._capped_scale(area, dpi / 72, export.MAX_RENDER_PIXELS)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False)
    pixmap.set_dpi(round(72 * scale), round(72 * scale))
    return pixmap


def _region_svg(doc: pymupdf.Document, index: int, area: pymupdf.Rect) -> str:
    """An SVG of the page cut down to ``area``.

    The page is copied into a scratch document whose crop box is the area. Text and drawings
    entirely outside it are removed first, so the file holds little more than the figure.
    """
    scratch = pymupdf.open()
    try:
        scratch.insert_pdf(doc, from_page=index, to_page=index)
        page = scratch[0]
        full = page.rect * page.derotation_matrix
        region = (area * page.derotation_matrix).normalize() & full
        try:
            _remove_outside(page, full, region)
        except Exception:  # only makes the file smaller; it's correct without
            log.info("Couldn't trim the drawing around a figure", exc_info=True)
        box = page.cropbox
        page.set_cropbox(region + pymupdf.Rect(box.x0, box.y0, box.x0, box.y0))
        return page.get_svg_image()
    except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        log.info("Cropping the page for an SVG failed; showing part of the page", exc_info=True)
        return _viewbox(doc[index].get_svg_image(), area)
    finally:
        scratch.close()


def _remove_outside(page: pymupdf.Page, full: pymupdf.Rect, region: pymupdf.Rect) -> None:
    bands = (
        pymupdf.Rect(full.x0, full.y0, full.x1, region.y0),
        pymupdf.Rect(full.x0, region.y1, full.x1, full.y1),
        pymupdf.Rect(full.x0, region.y0, region.x0, region.y1),
        pymupdf.Rect(region.x1, region.y0, full.x1, region.y1),
    )
    added = False
    for band in bands:
        if band.width > 0.5 and band.height > 0.5:
            page.add_redact_annot(band, fill=False, cross_out=False)
            added = True
    if added:
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_NONE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )


def _viewbox(svg: str, area: pymupdf.Rect) -> str:
    """The whole page's SVG showing only ``area``."""
    size = f'width="{area.width:g}" height="{area.height:g}" '
    box = f'viewBox="{area.x0:g} {area.y0:g} {area.width:g} {area.height:g}"'
    return re.sub(r'width="[^"]*" height="[^"]*" viewBox="[^"]*"', size + box, svg, count=1)


# Text


@operation("extract.text")
def text(ctx: OpContext, pages: list[int] | None = None, format: str = "text") -> str:
    """The pages' text in reading order, as plain text or ``format="markdown"``: paragraphs
    separated by blank lines, tables as tab-separated rows or Markdown tables."""
    if format not in ("text", "markdown"):
        raise EngineError(f"Unknown text format {format!r}")
    contents = [_read_page(ctx.page(index)) for index in _indexes(ctx, pages)]
    if format == "markdown":
        export._rank_headings(contents)
        parts = [export._markdown_block(block) for content in contents for block in content.blocks]
    else:
        parts = [export._plain(content) for content in contents]
    return export._clean("\n\n".join(part for part in parts if part.strip()))


def _read_page(page: pymupdf.Page) -> export.PageContent:
    """export.read_page's reading of the page (text only).

    On a turned page export places tables as if the page weren't turned, so their text came
    out twice, as paragraphs and as the table; this reading places them where they are.
    """
    if not page.rotation:
        return export.read_page(page)
    raw = page.get_text("dict", flags=export.TEXT_FLAGS)["blocks"]
    found = _ruled(page, _spans(page, raw))
    field_lines, field_rects = export._fields(page)
    covered = [table.rect for table in found] + field_rects
    links = export._links(page)
    blocks = [
        lines
        for block in raw
        if block["type"] == 0 and (lines := export._block_lines(page, block, links, covered))
    ] + [[line] for line in field_lines]
    items = [export._Item(table.rect, block=table) for table in found]
    for lines in blocks:
        rect = export._union(line.rect for line in lines)
        for line in lines:
            line.left, line.right = rect.x0, rect.x1
        items.append(export._Item(rect, lines))
    bounds = export._union(item.rect for item in items)
    ordered = export._page_order(items, page.rect)
    return export.PageContent(
        page.rect.width, page.rect.height, export._paragraphs(ordered, bounds), bounds
    )


@operation("extract.save_text", needs_document=False)
def save_text(path: str, text: str) -> str:
    """Write ``text`` to ``path`` as UTF-8."""
    export._write_text(path, text if text.endswith("\n") else text + "\n")
    return path


# Helpers


def _indexes(ctx: OpContext, pages: list[int] | None) -> list[int]:
    """The pages to read (all by default), once the document allows copying its content."""
    if not ctx.doc.permissions & pymupdf.PDF_PERM_COPY:
        raise EngineError(
            "This PDF's security settings don't allow copying its content, so nothing can be "
            "extracted from it"
        )
    return export._indexes(ctx, pages)


def _image_preview(doc: pymupdf.Document, xref: int, pixels: int, size: int) -> bytes:
    """A small picture of the image itself (not of the page around it), or b"" when it is
    inline, too big to decode quickly, or can't be decoded."""
    if not xref or size <= 0 or pixels > MAX_PREVIEW_DECODE:
        return b""
    try:
        pixmap = pymupdf.Pixmap(doc, xref)
        if pixmap.colorspace is None:
            return b""  # a stencil mask: the page shows it better
        if pixmap.colorspace.n > 3:
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
        smask = doc.xref_get_key(xref, "SMask")
        if smask[0] == "xref" and not pixmap.alpha:
            mask = pymupdf.Pixmap(doc, int(smask[1].split()[0]))
            if (mask.width, mask.height) == (pixmap.width, pixmap.height):
                pixmap = pymupdf.Pixmap(pixmap, mask)
        factor = 0
        while max(pixmap.width, pixmap.height) >> (factor + 1) >= size:
            factor += 1
        if factor:
            pixmap.shrink(factor)
        if pixmap.alpha:
            return pixmap.tobytes("png")
        return pixmap.tobytes("jpeg", jpg_quality=85)
    except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        return b""


def _preview(page: pymupdf.Page, rect: pymupdf.Rect, size: int, photo: bool = False) -> bytes:
    """A small picture of what the page shows in ``rect``: PNG, or JPEG for a ``photo``; b""
    when there's nothing to show."""
    area = pymupdf.Rect(rect) & page.rect
    if size <= 0 or area.is_empty or area.width < 1 or area.height < 1:
        return b""
    scale = min(size / area.width, size / area.height, MAX_PREVIEW_SCALE)
    try:
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, alpha=False)
        return pixmap.tobytes("jpeg", jpg_quality=85) if photo else pixmap.tobytes("png")
    except (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase):
        log.info("Preview failed on page %d", page.number + 1, exc_info=True)
        return b""


def _inflate(rect: pymupdf.Rect, by: float) -> pymupdf.Rect:
    return pymupdf.Rect(rect.x0 - by, rect.y0 - by, rect.x1 + by, rect.y1 + by)


def _union(rects) -> pymupdf.Rect:
    rects = list(rects)
    return pymupdf.Rect(
        min(r.x0 for r in rects), min(r.y0 for r in rects),
        max(r.x1 for r in rects), max(r.y1 for r in rects),
    )  # fmt: skip
