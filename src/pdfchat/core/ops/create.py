"""Create new PDFs: from images, from a plain-text or Markdown file, or with blank pages."""

import html
import io
import os
import re
from contextlib import suppress
from pathlib import Path

import pymupdf

from pdfchat.core.engine.errors import EngineError

from . import operation

PAPER = {
    "letter": (612.0, 792.0),
    "legal": (612.0, 1008.0),
    "tabloid": (792.0, 1224.0),
    "a3": (842.0, 1191.0),
    "a4": (595.0, 842.0),
    "a5": (420.0, 595.0),
}
"""Portrait page sizes in points."""
MAX_PAGE_SIDE = 14400.0
"""200 inches: the largest page side Acrobat and most viewers accept."""
MAX_PAGES = 10_000
FONTS = {"sans": "sans-serif", "serif": "serif", "mono": "monospace"}
MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdown", ".mkd"}
FAILURES = (OSError, RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase)
"""What PyMuPDF raises for unreadable input or unwritable output."""


@operation("create.blank", needs_document=False)
def blank(path: str, page_size: str = "letter", count: int = 1, landscape: bool = False) -> str:
    """A new PDF with ``count`` empty pages."""
    if not 1 <= count <= MAX_PAGES:
        raise EngineError(f"A new document needs between 1 and {MAX_PAGES:,} pages")
    width, height = _paper(page_size, landscape)
    doc = pymupdf.open()
    for _ in range(count):
        doc.new_page(width=width, height=height)
    _save(doc, path, "Untitled")
    return path


@operation("create.from_images", needs_document=False)
def from_images(paths: list[str], path: str, page_size: str = "fit", margin: float = 0.0) -> str:
    """One page per image, in the order given; multi-page TIFFs add a page per frame.

    With ``page_size`` "fit" each page takes the image's size at its resolution, plus
    ``margin``. With a paper size the image is centered inside the margins, shrunk to fit but
    never enlarged, on a page turned to landscape for wide images.
    """
    if not paths:
        raise EngineError("Choose at least one image")
    if page_size != "fit":
        _paper(page_size, False)  # check it before reading any image
    margin = max(0.0, float(margin))
    out = pymupdf.open()
    for source in paths:
        name = Path(source).name
        if not os.path.isfile(source):
            raise EngineError(f"Can't find {name}")
        try:
            with pymupdf.open(source) as image:
                pdf = pymupdf.open("pdf", image.convert_to_pdf())
        except FAILURES:
            raise EngineError(f"Can't read {name}: it isn't an image this app can open") from None
        with pdf:
            for number in range(pdf.page_count):
                _place(out, pdf, number, page_size, margin)
    _save(out, path, Path(paths[0]).stem)
    return path


@operation("create.from_text", needs_document=False)
def from_text(
    source: str,
    path: str,
    page_size: str = "letter",
    font: str = "sans",
    font_size: float = 11.0,
    margin: float = 72.0,
) -> str:
    """A paginated PDF of a text file. Markdown files keep headings, lists, tables and code.

    ``font`` is "sans", "serif" or "mono"; a form feed in a text file starts a new page.
    """
    if font not in FONTS:
        raise EngineError(f"Unknown font {font!r}; choose sans, serif or mono")
    if not 6 <= font_size <= 36:
        raise EngineError("The font size must be between 6 and 36 points")
    text = _read_text(source)
    if Path(source).suffix.lower() in MARKDOWN_SUFFIXES:
        body = markdown_to_html(text)
    else:
        chunks = (f"<pre>{html.escape(page)}</pre>" for page in text.split("\f"))
        body = '<div class="page-break"></div>'.join(chunks)
    width, height = _paper(page_size, False)
    page_rect = pymupdf.Rect(0, 0, width, height)
    margin = min(max(0.0, float(margin)), min(width, height) / 3)
    area = _inset(page_rect, margin)
    story = pymupdf.Story(html=body, user_css=_css(FONTS[font], font_size))
    buffer = io.BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    more, pages = True, 0
    while more and pages < MAX_PAGES:
        device = writer.begin_page(page_rect)
        more, _ = story.place(area)
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    if more:
        raise EngineError(f"{Path(source).name} would need more than {MAX_PAGES:,} pages")
    _save(pymupdf.open("pdf", buffer.getvalue()), path, Path(source).stem)
    return path


def markdown_to_html(text: str) -> str:
    """Convert common Markdown: headings, emphasis, links, lists, quotes, code, tables, rules."""
    lines = text.split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    lists: list[tuple[str, int]] = []  # open lists: (tag, indent)

    def close_paragraph() -> None:
        if paragraph:
            out.append(f"<p>{'<br>'.join(_inline(line) for line in _hard_breaks(paragraph))}</p>")
            paragraph.clear()

    def close_lists(indent: int = -1) -> None:
        while lists and lists[-1][1] > indent:
            out.append(f"</li></{lists.pop()[0]}>")

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        item = re.match(r"( *)([-*+]|\d{1,9}[.)])\s+(.*)", line)
        if stripped.startswith(("```", "~~~")):
            close_paragraph()
            close_lists()
            fence, code = stripped[:3], []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith(fence):
                code.append(lines[index])
                index += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code))}</code></pre>")
        elif not stripped:
            close_paragraph()
        elif heading := re.match(r"(#{1,6})\s+(.*?)\s*#*$", stripped):
            close_paragraph()
            close_lists()
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif re.fullmatch(r"(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,}", stripped) and not paragraph:
            close_lists()
            out.append("<hr>")
        elif paragraph and re.fullmatch(r"=+|-+", stripped):
            level = 1 if stripped[0] == "=" else 2
            title = " ".join(paragraph)
            paragraph.clear()
            out.append(f"<h{level}>{_inline(title)}</h{level}>")
        elif stripped.startswith(">"):
            close_paragraph()
            close_lists()
            quoted = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quoted.append(re.sub(r"^\s*> ?", "", lines[index]))
                index += 1
            out.append(f"<blockquote>{markdown_to_html(chr(10).join(quoted))}</blockquote>")
            continue
        elif item:
            close_paragraph()
            indent, marker, content = len(item.group(1)), item.group(2), item.group(3)
            tag = "ul" if marker in "-*+" else "ol"
            close_lists(indent)
            if lists and lists[-1][1] == indent and lists[-1][0] == tag:
                out.append("</li><li>")
            else:
                if lists and lists[-1][1] == indent:
                    out.append(f"</li></{lists.pop()[0]}>")
                start = f' start="{int(marker[:-1])}"' if tag == "ol" and marker[:-1] != "1" else ""
                out.append(f"<{tag}{start}><li>")
                lists.append((tag, indent))
            out.append(_inline(re.sub(r"^\[([ xX])\]\s+", _task_box, content)))
        elif "|" in stripped and index + 1 < len(lines) and _table_rule(lines[index + 1]):
            close_paragraph()
            close_lists()
            rows = [_cells(line)]
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(_cells(lines[index]))
                index += 1
            out.append(_html_table(rows))
            continue
        elif lists and line.startswith(" ") and not paragraph:
            out.append(" " + _inline(stripped))  # an item's continuation line
        elif _indented(line) and not paragraph:
            close_lists()
            code = []
            while index < len(lines) and (_indented(lines[index]) or not lines[index].strip()):
                code.append(
                    lines[index][4:] if lines[index].startswith("    ") else lines[index][1:]
                )
                index += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code).rstrip())}</code></pre>")
            continue
        else:
            close_lists()
            paragraph.append(line)
        index += 1
    close_paragraph()
    close_lists()
    return "\n".join(out)


def _indented(line: str) -> bool:
    return line.startswith(("    ", "\t"))


def _place(out: pymupdf.Document, pdf: pymupdf.Document, number: int, size: str, margin: float):
    native = pdf[number].rect
    if size == "fit":
        scale = min(1.0, MAX_PAGE_SIDE / max(native.width, native.height))
        page = out.new_page(
            width=native.width * scale + 2 * margin, height=native.height * scale + 2 * margin
        )
    else:
        width, height = _paper(size, native.width > native.height)
        page = out.new_page(width=width, height=height)
    area = _inset(page.rect, margin)
    if area.is_empty:
        raise EngineError("The margins leave no room for the image")
    scale = min(1.0, area.width / native.width, area.height / native.height)
    width, height = native.width * scale, native.height * scale
    left, top = area.x0 + (area.width - width) / 2, area.y0 + (area.height - height) / 2
    page.show_pdf_page(pymupdf.Rect(left, top, left + width, top + height), pdf, number)


def _inset(rect: pymupdf.Rect, margin: float) -> pymupdf.Rect:
    return pymupdf.Rect(rect.x0 + margin, rect.y0 + margin, rect.x1 - margin, rect.y1 - margin)


def _paper(name: str, landscape: bool) -> tuple[float, float]:
    try:
        width, height = PAPER[name.lower()]
    except KeyError:
        raise EngineError(f"Unknown page size {name!r}") from None
    return (height, width) if landscape else (width, height)


def _read_text(source: str) -> str:
    try:
        data = Path(source).read_bytes()
    except OSError as exc:
        raise EngineError(f"Can't read {Path(source).name}: {exc.strerror or exc}") from None
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    return re.sub("[\x00-\x08\x0b\x0e-\x1f]", "", text)


def _save(doc: pymupdf.Document, path: str, title: str) -> None:
    """Write ``doc`` to ``path`` through a temporary file, so a failure leaves nothing behind."""
    target = os.path.abspath(path)
    temporary = f"{target}.part"
    if not os.path.isdir(os.path.dirname(target)):
        raise EngineError(f"The folder {os.path.dirname(target)} doesn't exist")
    doc.set_metadata({"title": title, "creator": "PDF Chat", "producer": "PDF Chat"})
    try:
        doc.save(temporary, garbage=3, deflate=True)
        doc.close()
        os.replace(temporary, target)
    except FAILURES as exc:
        raise EngineError(f"Couldn't save {Path(target).name}: {exc}") from None
    finally:
        with suppress(OSError):
            os.remove(temporary)


def _css(family: str, size: float) -> str:
    return f"""
body {{ font-family: {family}; font-size: {size}pt; line-height: 1.45; color: #1d1d1f; }}
pre {{ font-family: {family}; white-space: pre-wrap; margin: 0; }}
pre code, code {{ font-family: monospace; font-size: 0.92em; }}
pre code {{ display: block; background-color: #f2f2f4; padding: 6pt; }}
h1 {{ font-size: 1.9em; margin: 0.4em 0 0.35em 0; }}
h2 {{ font-size: 1.5em; margin: 0.9em 0 0.3em 0; }}
h3 {{ font-size: 1.25em; margin: 0.8em 0 0.25em 0; }}
h4, h5, h6 {{ font-size: 1em; margin: 0.8em 0 0.2em 0; }}
p {{ margin: 0 0 0.6em 0; }}
ul, ol {{ margin: 0 0 0.6em 0; }}
blockquote {{ margin: 0 0 0.6em 1.2em; color: #555555; }}
table {{ border-collapse: collapse; margin: 0 0 0.8em 0; }}
th, td {{ border: 0.5pt solid #b0b0b5; padding: 3pt 6pt; }}
th {{ background-color: #f2f2f4; }}
a {{ color: #0a60c2; }}
.page-break {{ page-break-before: always; }}
"""


def _inline(text: str) -> str:
    """Markdown inline syntax to HTML; code spans are left untouched."""
    parts = re.split(r"(`+)(.+?)\1", text)
    out = []
    for index in range(0, len(parts), 3):
        out.append(_emphasis(html.escape(parts[index])))  # quotes too: URLs go in href
        if index + 2 < len(parts):
            out.append(f"<code>{html.escape(parts[index + 2].strip())}</code>")
    return "".join(out)


def _emphasis(text: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"<i>\1</i>", text)  # images: show the alt text
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^)]*&quot;)?\)", r'<a href="\2">\1</a>', text
    )
    text = re.sub(r"&lt;((?:https?|mailto):[^\s&]+)&gt;", r'<a href="\1">\1</a>', text)
    text = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"<b>\2</b>", text)
    text = re.sub(r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", text)
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|~<>])", r"\1", text)


def _hard_breaks(lines: list[str]) -> list[str]:
    """Paragraph lines joined with spaces, except after a hard break (two spaces or "\\")."""
    joined = [""]
    for line in lines:
        breaks = line.endswith("  ") or line.endswith("\\")
        joined[-1] = f"{joined[-1]} {line.strip().rstrip(chr(92))}".strip()
        if breaks:
            joined.append("")
    return [line for line in joined if line] or [""]


def _task_box(match: re.Match) -> str:
    return "☑ " if match.group(1) in "xX" else "☐ "


def _table_rule(line: str) -> bool:
    return bool(re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*", line))


def _cells(line: str) -> list[str]:
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", line)]


def _html_table(rows: list[list[str]]) -> str:
    width = max(len(row) for row in rows)
    head = "".join(f"<th>{_inline(cell)}</th>" for cell in _padded(rows[0], width))
    body = "".join(
        "<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in _padded(row, width)) + "</tr>"
        for row in rows[1:]
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def _padded(row: list[str], width: int) -> list[str]:
    return row + [""] * (width - len(row))
