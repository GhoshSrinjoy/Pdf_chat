"""Page decorations: watermarks, headers and footers, and Bates numbers.

A watermark is drawn once per page size on a "stamp" laid out in displayed coordinates, then
shown on the pages as one form XObject shared by pages of the same geometry. Headers, footers
and Bates numbers are written into each page. Either way the content is tagged with an optional
content group (a layer) named after its kind, which is how it is found again to be replaced or
removed, in this session or a later one. :func:`remove_optional_content` also serves sanitizing,
which deletes hidden layers.
"""

import datetime
import inspect
import math
import os
import re
from collections.abc import Callable, Iterator

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import RenderedImage

from . import OpContext, operation

LAYERS = {
    "watermark": "PDF Chat watermark",
    "header_footer": "PDF Chat header and footer",
    "bates": "PDF Chat Bates numbering",
}
"""Kind of decoration: the name of the layer that holds it."""

POSITIONS = tuple(
    f"{row}-{col}" for row in ("header", "footer") for col in ("left", "center", "right")
)
CAP_HEIGHT = 0.72
"""Height of Helvetica's capitals as a fraction of the font size, for centering text."""

Color = tuple[float, float, float]
Margins = tuple[float, float, float, float]
Draw = Callable[[pymupdf.Page], None]
"""Draws a stamp: a page of the displayed size, in displayed coordinates."""


@operation("decorate.watermark", mutates=True, label="Add watermark")
def watermark(
    ctx: OpContext,
    *,
    text: str = "",
    image: bytes | str | None = None,
    font_size: float = 0,
    color: Color = (0.5, 0.5, 0.5),
    opacity: float = 0.3,
    rotation: float = 45,
    layout: str = "center",
    scale: float = 0.5,
    behind: bool = False,
    pages: list[int] | None = None,
    replace: bool = True,
) -> int:
    """Stamp ``text`` or an ``image`` (PNG/JPEG bytes or a file path) on pages; returns how many.

    ``font_size`` 0 fits the text to the page; ``scale`` is the image width as a fraction of the
    page width. ``layout`` is "center" or "tiled", ``rotation`` is in degrees counterclockwise,
    ``behind`` puts the watermark under the page content, and ``replace`` removes earlier
    watermarks first.
    """
    options = _options(locals())
    if replace:
        remove_kinds(ctx.doc, ["watermark"])
    return _watermark(ctx, _page_list(ctx, pages), options)


@operation("decorate.header_footer", mutates=True, label="Add header and footer")
def header_footer(
    ctx: OpContext,
    *,
    header: tuple[str, str, str] = ("", "", ""),
    footer: tuple[str, str, str] = ("", "", ""),
    font_size: float = 10,
    color: Color = (0, 0, 0),
    margins: Margins = (36, 30, 36, 30),
    first_number: int = 1,
    date: str | None = None,
    file_name: str | None = None,
    pages: list[int] | None = None,
    replace: bool = True,
) -> int:
    """Write header and footer text (left, center, right) on pages; returns how many.

    Text may contain {page} (counting from ``first_number``), {pages} (the page count), {date}
    (``date``, default today as YYYY-MM-DD) and {file} (``file_name``, default the document's).
    ``margins`` are (left, top, right, bottom) in points; ``replace`` removes earlier ones first.
    """
    options = _options(locals())
    if replace:
        remove_kinds(ctx.doc, ["header_footer"])
    return _header_footer(ctx, _page_list(ctx, pages), ctx.doc.page_count, options)


@operation("decorate.bates", mutates=True, label="Add Bates numbers")
def bates(
    ctx: OpContext,
    *,
    prefix: str = "",
    start: int = 1,
    digits: int = 6,
    suffix: str = "",
    position: str = "footer-right",
    font_size: float = 10,
    color: Color = (0, 0, 0),
    margins: Margins = (36, 30, 36, 30),
    pages: list[int] | None = None,
    replace: bool = True,
) -> tuple[str, str]:
    """Number pages consecutively ("ABC000001", …) at one of :data:`POSITIONS`; returns the first
    and last numbers. ``replace`` removes earlier Bates numbers first."""
    options = _options(locals())
    if replace:
        remove_kinds(ctx.doc, ["bates"])
    indexes = _page_list(ctx, pages)
    numbers = {index: start + offset for offset, index in enumerate(indexes)}
    _bates(ctx, indexes, numbers, options)
    return _bates_label(options, start), _bates_label(options, start + len(indexes) - 1)


@operation("decorate.remove", mutates=True, label="Remove decorations")
def remove(ctx: OpContext, kinds: list[str] | None = None) -> int:
    """Remove watermarks, headers and footers and/or Bates numbers added by this app (every
    kind when ``kinds`` is None); returns how many pages changed."""
    return remove_kinds(ctx.doc, list(LAYERS) if kinds is None else kinds)


@operation("decorate.list")
def present(ctx: OpContext) -> list[str]:
    """The kinds of decoration (keys of :data:`LAYERS`) the document has."""
    names = {info["name"] for info in ctx.doc.get_ocgs().values()}
    return [kind for kind, name in LAYERS.items() if name in names]


@operation("decorate.preview")
def preview(
    ctx: OpContext, kind: str, page: int, width: int = 280, options: dict | None = None
) -> RenderedImage:
    """Page ``page`` rendered ``width`` pixels wide as decorate.<kind> with these options would
    leave it, without changing the document."""
    adders = {"watermark": watermark, "header_footer": header_footer, "bates": bates}
    if kind not in adders:
        raise EngineError(f"Unknown decoration {kind!r}")
    defaults = {
        name: parameter.default
        for name, parameter in inspect.signature(adders[kind]).parameters.items()
        if parameter.default is not inspect.Parameter.empty
    }
    if unknown := set(options or {}) - set(defaults):
        raise EngineError(f"Unknown {kind} options: {', '.join(sorted(unknown))}")
    settings = {**defaults, **(options or {})}
    indexes = _page_list(ctx, settings.pop("pages"))
    replace = settings.pop("replace")
    ctx.page(page)
    scratch = pymupdf.open()
    try:
        scratch.insert_pdf(ctx.doc, from_page=page, to_page=page)
        copy = OpContext(scratch)
        if replace:  # the copied page's layers aren't registered in the scratch catalog
            remove_optional_content(scratch, _layer_xrefs(scratch, [kind], scan=True))
        if page in indexes:
            if kind == "watermark":
                _watermark(copy, [0], settings)
            elif kind == "header_footer":
                settings["file_name"] = settings["file_name"] or os.path.basename(ctx.doc.name)
                _header_footer(copy, [0], ctx.doc.page_count, settings, numbers=[page])
            else:
                _bates(copy, [0], {0: settings["start"] + indexes.index(page)}, settings)
        sheet = scratch[0]
        zoom = min(max(width, 16), 2000) / sheet.rect.width
        pixmap = sheet.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False, annots=True)
        return RenderedImage(pixmap.width, pixmap.height, pixmap.stride, pixmap.samples)
    finally:
        scratch.close()


# Watermarks


def _watermark(ctx: OpContext, indexes: list[int], options: dict) -> int:
    rotation = float(options["rotation"])
    tiled = options["layout"] == "tiled"
    opacity = min(max(float(options["opacity"]), 0.0), 1.0)
    if options["image"] is None:
        text = " ".join(str(options["text"]).split())
        if not text:
            raise EngineError("A watermark needs some text or an image")
        draw = _text_stamp(text, float(options["font_size"]), tuple(options["color"]),
                           opacity, rotation, tiled)  # fmt: skip
        return _stamp(ctx, "watermark", indexes, draw, behind=options["behind"])
    source, aspect = _image_source(options["image"], opacity)
    try:
        scale = min(max(float(options["scale"]), 0.02), 1.0)
        draw = _image_stamp(source, aspect, scale, rotation, tiled)
        return _stamp(ctx, "watermark", indexes, draw, behind=options["behind"])
    finally:
        source.close()


def _text_stamp(
    text: str, font_size: float, color: Color, opacity: float, rotation: float, tiled: bool
) -> Draw:
    font = _font_for(text)

    def draw(sheet: pymupdf.Page) -> None:
        box = sheet.rect
        size = font_size if font_size > 0 else _fitting_size(text, font, box, rotation, tiled)
        width = pymupdf.get_text_length(text, fontname=font, fontsize=size)
        shape = sheet.new_shape()
        for center in _tiles(box, width, size, rotation) if tiled else [_middle(box)]:
            origin = pymupdf.Point(center.x - width / 2, center.y + size * CAP_HEIGHT / 2)
            shape.insert_text(
                origin, text, fontsize=size, fontname=font, color=color, fill_opacity=opacity,
                morph=(center, pymupdf.Matrix(rotation)),
            )  # fmt: skip
        shape.commit()

    return draw


def _image_stamp(
    source: pymupdf.Document, aspect: float, scale: float, rotation: float, tiled: bool
) -> Draw:
    def draw(sheet: pymupdf.Page) -> None:
        box = sheet.rect
        width = box.width * scale
        height = width / aspect
        across, down = _rotated_size(width, height, rotation)
        for center in _tiles(box, width, height, rotation) if tiled else [_middle(box)]:
            place = pymupdf.Rect(center.x - across / 2, center.y - down / 2,
                                 center.x + across / 2, center.y + down / 2)  # fmt: skip
            sheet.show_pdf_page(place, source, 0, rotate=rotation)

    return draw


def _stamp(ctx: OpContext, kind: str, indexes: list[int], draw: Draw, *, behind: bool) -> int:
    """Draw the stamp once per page size and show it on the pages in the kind's layer, as one
    form XObject for all pages of the same geometry. Returns how many pages got it.

    show_pdf_page() is used once per geometry only: it scans the page's resources to name the
    XObject, and pages often share one resource dictionary, which every call would enlarge.
    """
    doc = ctx.doc
    layer = _layer(doc, kind)
    stamps = pymupdf.open()
    try:
        sheets: dict[tuple[float, float], int] = {}
        groups: dict[tuple, list[int]] = {}
        for index in indexes:  # every stamp must exist before the first is shown
            page = ctx.page(index)
            size = (page.rect.width, page.rect.height)
            if size not in sheets:
                sheet = stamps.new_page(width=size[0], height=size[1])
                draw(sheet)
                sheets[size] = sheet.number
            geometry = (sheets[size], page.rotation, tuple(page.rect),
                        tuple(page.transformation_matrix))  # fmt: skip
            groups.setdefault(geometry, []).append(index)
        for (number, *_geometry), members in groups.items():
            first = ctx.page(members[0])
            first.show_pdf_page(
                first.rect * first.derotation_matrix, stamps, number,
                overlay=not behind, oc=layer, rotate=first.rotation,
            )  # fmt: skip
            if len(members) > 1:
                name, xobject = _shown_xobject(doc, first, layer, behind)
                for index in members[1:]:
                    _show_xobject(doc, ctx.page(index), name, xobject, behind)
        return len(indexes)
    finally:
        stamps.close()


def _shown_xobject(
    doc: pymupdf.Document, page: pymupdf.Page, layer: int, behind: bool
) -> tuple[str, int]:
    """The name and xref of the XObject that show_pdf_page() just put on the page."""
    xobjects = _named_refs(doc, _resource_owner(doc, page.xref), "Resources/XObject")
    streams = page.get_contents()
    for stream in streams if behind else reversed(streams):
        match = _PLACEMENT.fullmatch(doc.xref_stream(stream) or b"")
        name = match[1].decode() if match else ""
        if name in xobjects and _layer_of(doc, xobjects[name]) == layer:
            return name, xobjects[name]
    raise EngineError("Couldn't place the watermark on the pages")


def _show_xobject(
    doc: pymupdf.Document, page: pymupdf.Page, name: str, xobject: int, behind: bool
) -> None:
    """Show an XObject of this document over or behind the page's content."""
    owner = _resource_owner(doc, page.xref)
    xobjects = _named_refs(doc, owner, "Resources/XObject")
    if xobjects.get(name) != xobject:
        while name in xobjects:  # taken by something else on this page
            name += "x"
        _add_resource(doc, owner, "XObject", name, f"{xobject} 0 R")
    if not behind:
        page.wrap_contents()  # balance the page's graphics state first
    _add_content(doc, page, f" q /{name} Do Q ".encode(), overlay=not behind)


def _add_resource(doc: pymupdf.Document, owner: int, category: str, name: str, value: str) -> None:
    """Set ``name`` to ``value`` (PDF syntax) in a resource dictionary such as /XObject."""
    kind, resources = doc.xref_get_key(owner, "Resources")
    if kind == "xref":
        holder, path = int(resources.split()[0]), category
    else:
        holder, path = owner, f"Resources/{category}"
    kind, entries = doc.xref_get_key(holder, path)
    if kind == "xref":  # xref_set_key can't follow a path through an indirect object
        doc.xref_set_key(int(entries.split()[0]), name, value)
    else:
        doc.xref_set_key(holder, f"{path}/{name}", value)


def _add_content(doc: pymupdf.Document, page: pymupdf.Page, data: bytes, overlay: bool) -> None:
    """Add a content stream after (``overlay``) or before the page's own."""
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, data)
    streams = page.get_contents()
    order = [*streams, xref] if overlay else [xref, *streams]
    doc.xref_set_key(page.xref, "Contents", f"[{' '.join(f'{x} 0 R' for x in order)}]")


def _image_source(image: bytes | str, opacity: float) -> tuple[pymupdf.Document, float]:
    """A one-page document showing the image at the given opacity, and the image's aspect."""
    if isinstance(image, str):
        try:
            with open(image, "rb") as handle:
                image = handle.read()
        except OSError as exc:
            raise EngineError(f"Can't read the image: {exc}") from None
    try:
        pixmap = pymupdf.Pixmap(image)
    except Exception:
        raise EngineError("That file isn't an image this app can read") from None
    aspect = pixmap.width / max(pixmap.height, 1)
    source = pymupdf.open()
    sheet = source.new_page(width=min(600, 600 * aspect), height=min(600, 600 / aspect))
    sheet.insert_image(sheet.rect, stream=image)
    if opacity < 1:
        content = sheet.get_contents()[0]
        source.update_stream(content, b"/PDFChatOpacity gs\n" + source.xref_stream(content))
        state = f"<</Type/ExtGState/ca {opacity:.3f}/CA {opacity:.3f}>>"
        _add_resource(source, sheet.xref, "ExtGState", "PDFChatOpacity", state)
    return source, aspect


# Headers, footers and Bates numbers


def _header_footer(
    ctx: OpContext,
    indexes: list[int],
    total: int,
    options: dict,
    numbers: list[int] | None = None,
) -> int:
    """``numbers`` are the pages' indexes in the real document (when ``ctx`` holds a copy)."""
    header, footer = tuple(options["header"]), tuple(options["footer"])
    if len(header) != 3 or len(footer) != 3:
        raise EngineError("Headers and footers have three parts: left, center and right")
    real = dict(zip(indexes, numbers or indexes, strict=True))
    first = int(options["first_number"])
    date = options["date"] or datetime.date.today().isoformat()
    file_name = options["file_name"] or os.path.basename(ctx.doc.name)
    templates = dict(zip(POSITIONS, (*header, *footer), strict=True))

    def texts(index: int) -> dict[str, str]:
        values = {"{page}": str(real[index] + first), "{pages}": str(total), "{date}": date,
                  "{file}": file_name}  # fmt: skip
        return {where: _expand(text, values) for where, text in templates.items()}

    return _write(ctx, "header_footer", indexes, texts, options)


def _bates(ctx: OpContext, indexes: list[int], numbers: dict[int, int], options: dict) -> int:
    position = options["position"]
    if position not in POSITIONS:
        raise EngineError(f"Unknown position {position!r}; use one of {', '.join(POSITIONS)}")

    def texts(index: int) -> dict[str, str]:
        return {position: _bates_label(options, numbers[index])}

    return _write(ctx, "bates", indexes, texts, options)


def _bates_label(options: dict, number: int) -> str:
    digits = min(max(int(options["digits"]), 1), 12)
    return f"{options['prefix']}{number:0{digits}d}{options['suffix']}"


def _write(
    ctx: OpContext,
    kind: str,
    indexes: list[int],
    texts: Callable[[int], dict[str, str]],
    options: dict,
) -> int:
    """Write short texts at :data:`POSITIONS` inside the margins of each page, in the kind's
    layer and upright on the page as shown; returns how many pages got some."""
    layer = _layer(ctx.doc, kind)
    size = min(max(float(options["font_size"]), 4.0), 144.0)
    color = tuple(options["color"])
    left, top, right, bottom = (float(margin) for margin in options["margins"])
    written = 0
    for index in indexes:
        page = ctx.page(index)
        box = page.rect
        shape = page.new_shape()
        drawn = False
        for where, text in texts(index).items():
            if not (text := " ".join(text.split())):
                continue
            row, column = where.split("-")
            font = _font_for(text)
            width = pymupdf.get_text_length(text, fontname=font, fontsize=size)
            x = {"left": left, "center": (box.width - width) / 2,
                 "right": box.width - right - width}[column]  # fmt: skip
            y = top + size * CAP_HEIGHT if row == "header" else box.height - bottom
            shape.insert_text(
                pymupdf.Point(x, y) * page.derotation_matrix, text, fontsize=size,
                fontname=font, color=color, rotate=page.rotation, oc=layer,
            )  # fmt: skip
            drawn = True
        if drawn:
            shape.commit()
            written += 1
    return written


# Geometry and text


def _tiles(box: pymupdf.Rect, width: float, height: float, rotation: float) -> list:
    """Centers for repeating a ``width`` x ``height`` item over ``box`` in rows that follow the
    rotation, every other row shifted by half a step."""
    angle = math.radians(rotation)
    along = (math.cos(angle), -math.sin(angle))  # counterclockwise, in top-down coordinates
    across = (math.sin(angle), math.cos(angle))
    step_along = width + max(height, 12) * 2.5
    step_across = height * 4
    reach = math.hypot(box.width, box.height) / 2 + step_along
    extent = pymupdf.Rect(box.x0 - width, box.y0 - width, box.x1 + width, box.y1 + width)
    rows, columns = int(reach / step_across) + 1, int(reach / step_along) + 1
    middle = _middle(box)
    centers = []
    for row in range(-rows, rows + 1):
        shift = step_along / 2 if row % 2 else 0
        for column in range(-columns, columns + 1):
            distance = column * step_along + shift
            point = pymupdf.Point(
                middle.x + distance * along[0] + row * step_across * across[0],
                middle.y + distance * along[1] + row * step_across * across[1],
            )
            if extent.contains(point):
                centers.append(point)
    return centers


def _middle(box: pymupdf.Rect) -> pymupdf.Point:
    return (box.tl + box.br) / 2


def _rotated_size(width: float, height: float, rotation: float) -> tuple[float, float]:
    """Width and height of the box around a rotated ``width`` x ``height`` rectangle."""
    angle = math.radians(rotation)
    cos, sin = abs(math.cos(angle)), abs(math.sin(angle))
    return width * cos + height * sin, width * sin + height * cos


def _fitting_size(text: str, font: str, box: pymupdf.Rect, rotation: float, tiled: bool) -> float:
    """A font size at which the rotated text spans most of the page (a third when tiled)."""
    unit = pymupdf.get_text_length(text, fontname=font, fontsize=1) or 1
    angle = math.radians(rotation)
    cos, sin = abs(math.cos(angle)), abs(math.sin(angle))
    share = 0.33 if tiled else 0.8
    size = min(box.width * share / (unit * cos + sin), box.height * share / (unit * sin + cos))
    return min(max(size, 6.0), 300.0)


def _font_for(text: str) -> str:
    """Helvetica for Western text, else MuPDF's built-in CJK font."""
    try:
        text.encode("cp1252")
    except UnicodeEncodeError:
        return "china-s"
    return "helv"


def _expand(template: str, values: dict[str, str]) -> str:
    for token, value in values.items():
        template = template.replace(token, value)
    return template


def _options(values: dict) -> dict:
    """An operation's own arguments, minus the document, page selection and replace flag."""
    return {k: v for k, v in values.items() if k not in ("ctx", "pages", "replace")}


def _page_list(ctx: OpContext, pages: list[int] | None) -> list[int]:
    if pages is None:
        return list(range(ctx.doc.page_count))
    indexes = sorted(set(pages))
    if not indexes:
        raise EngineError("No pages selected")
    for index in indexes:
        ctx.page(index)  # validates
    return indexes


# Layers


def _layer(doc: pymupdf.Document, kind: str) -> int:
    """The layer for a kind of decoration, created (and switched on) when missing."""
    if found := _layer_xrefs(doc, [kind]):
        return min(found)
    xref = doc.add_ocg(LAYERS[kind], on=True)
    element = "WM" if kind == "watermark" else "HF"
    usage = (
        f"<</CreatorInfo<</Creator(PDF Chat)/Subtype/Artwork>>/PageElement<</Subtype/{element}>>>>"
    )
    doc.xref_set_key(xref, "Usage", usage)
    return xref


def _layer_xrefs(doc: pymupdf.Document, kinds: list[str], *, scan: bool = False) -> set[int]:
    """Layers holding these kinds of decoration. ``scan`` also finds layers missing from the
    catalog, as on a page copied into another document."""
    if unknown := [kind for kind in kinds if kind not in LAYERS]:
        raise EngineError(f"Unknown decoration {unknown[0]!r}")
    names = {LAYERS[kind] for kind in kinds}
    if not scan:
        return {xref for xref, info in doc.get_ocgs().items() if info["name"] in names}
    return {
        xref
        for xref in range(1, doc.xref_length())
        if doc.xref_get_key(xref, "Type") == ("name", "/OCG")
        and doc.xref_get_key(xref, "Name")[1] in names
    }


def remove_kinds(doc: pymupdf.Document, kinds: list[str]) -> int:
    """Remove these kinds of decoration; returns how many pages changed."""
    layers = _layer_xrefs(doc, kinds)
    return remove_optional_content(doc, layers) if layers else 0


# Removing optional content

_WHITESPACE = b" \t\r\n\f\x00"
_DELIMITERS = b"()<>[]{}/%"
_TOKEN = re.compile(
    rb"[ \t\r\n\f\x00]+|%[^\r\n]*|/[^ \t\r\n\f\x00()<>\[\]{}/%]*|<<|>>|<[^>]*>|[\[\]{}]"
    rb"|[^ \t\r\n\f\x00()<>\[\]{}/%]+|.",
    re.S,
)
_NUMBER = re.compile(rb"[+-]?(?:\d+\.?\d*|\.\d+)")
_INLINE_DATA_END = re.compile(rb"[ \t\r\n\f\x00]EI(?=[ \t\r\n\f\x00/<\[(%]|\Z)")
_NAMED_REF = re.compile(r"/([^\s/<>\[\]()]+)\s*(\d+)\s+\d+\s+R")
_OPERAND_KEYWORDS = frozenset({b"true", b"false", b"null"})
_EMPTY_CONTENT = re.compile(rb"\s*(?:q\s*Q\s*)*")
_PLACEMENT = re.compile(rb"\s*q\s+/(\S+)\s+Do\s+Q\s*")


def remove_optional_content(doc: pymupdf.Document, layers: set[int]) -> int:
    """Delete everything drawn in the given layers (optional content groups or membership
    dictionaries): marked-content sections, XObjects tagged with them, and annotations in them;
    then take the layers out of the catalog. Returns how many pages changed."""
    if not layers:
        return 0
    changed = 0
    visited: set[int] = set()
    tagged: set[int] = set()  # emptied last: pages sharing resources still need to see the tags
    for page in doc:
        owner = _resource_owner(doc, page.xref)
        streams = page.get_contents()
        touched = False
        for stream in streams:
            touched |= _strip(doc, stream, owner, layers)
        if touched:  # drop streams left with nothing but "q Q"
            kept = [x for x in streams if not _EMPTY_CONTENT.fullmatch(doc.xref_stream(x) or b"")]
            if kept and len(kept) < len(streams):
                doc.xref_set_key(page.xref, "Contents", f"[{' '.join(f'{x} 0 R' for x in kept)}]")
        touched |= _strip_forms(doc, owner, layers, visited, tagged)
        doomed = [annot.xref for annot in page.annots() if _layer_of(doc, annot.xref) in layers]
        for xref in doomed:
            page.delete_annot(page.load_annot(xref))
        changed += touched or bool(doomed)
    for xref in tagged:
        doc.update_object(xref, "<</Type/XObject/Subtype/Form/BBox[0 0 0 0]>>")
        doc.update_stream(xref, b"", new=True)
    _drop_layers(doc, layers)
    return changed


def _strip_forms(
    doc: pymupdf.Document, owner: int, layers: set[int], visited: set[int], tagged: set[int]
) -> bool:
    """Strip the form XObjects reachable from a resource owner; collect those in the layers."""
    touched = False
    pending = [owner]
    while pending:
        current = pending.pop()
        for xref in _named_refs(doc, current, "Resources/XObject").values():
            if xref in visited:
                continue
            visited.add(xref)
            if _layer_of(doc, xref) in layers:
                tagged.add(xref)
            elif doc.xref_get_key(xref, "Subtype")[1] == "/Form":
                resources = xref if doc.xref_get_key(xref, "Resources")[0] != "null" else current
                touched |= _strip(doc, xref, resources, layers)
                pending.append(xref)
    return touched


def _strip(doc: pymupdf.Document, stream: int, owner: int, layers: set[int]) -> bool:
    """Take the layers' content out of a content stream whose resources belong to ``owner``."""
    properties = {
        f"/{name}".encode()
        for name, xref in _named_refs(doc, owner, "Resources/Properties").items()
        if xref in layers
    }
    xobjects = {
        f"/{name}".encode()
        for name, xref in _named_refs(doc, owner, "Resources/XObject").items()
        if _layer_of(doc, xref) in layers
    }
    if not properties and not xobjects:
        return False
    data = doc.xref_stream(stream) or b""
    if not any(name in data for name in properties | xobjects):  # cheap test before parsing
        return False
    stripped = _strip_stream(data, properties, xobjects)
    if stripped is None:
        return False
    doc.update_stream(stream, stripped)
    return True


def _strip_stream(data: bytes, properties: set[bytes], xobjects: set[bytes]) -> bytes | None:
    """``data`` without "/OC /<property> BDC … EMC" sections and "/<xobject> Do" operations;
    None when nothing matches or the marked sections don't balance."""
    cuts: list[tuple[int, int]] = []
    operands: list[tuple[int, bytes]] = []
    skip_from, depth = -1, 0
    for start, end, token in _tokens(data):
        if token[0] in _DELIMITERS or token in _OPERAND_KEYWORDS or _NUMBER.fullmatch(token):
            operands.append((start, token))
            continue
        if skip_from >= 0:
            if token in (b"BDC", b"BMC"):
                depth += 1
            elif token == b"EMC":
                depth -= 1
                if not depth:
                    cuts.append((skip_from, end))
                    skip_from = -1
        elif (
            token == b"BDC"
            and len(operands) >= 2
            and operands[-2][1] == b"/OC"
            and operands[-1][1] in properties
        ):
            skip_from, depth = operands[-2][0], 1
        elif token == b"Do" and operands and operands[-1][1] in xobjects:
            cuts.append((operands[-1][0], end))
        operands = []
    if skip_from >= 0 or not cuts:
        return None
    pieces, last = [], 0
    for start, end in cuts:
        pieces.append(data[last:start])
        last = end
    pieces.append(data[last:])
    return b"\n".join(pieces)


def _tokens(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """(start, end, token) for each token of a content stream. A string comes whole as a "("
    token, and an inline image's data, through its closing EI, as an "EI" token."""
    position, end = 0, len(data)
    while position < end:
        if data[position] == 0x28:  # "(": parentheses nest and backslashes escape
            start, depth, position = position, 1, position + 1
            while position < end and depth:
                byte = data[position]
                position += 2 if byte == 0x5C else 1
                depth += (byte == 0x28) - (byte == 0x29)
            yield start, min(position, end), b"("
            continue
        match = _TOKEN.match(data, position)
        start, position = match.span()
        token = match.group()
        if token[0] in _WHITESPACE or token[0] == 0x25:
            continue
        yield start, position, token
        if token == b"ID":
            found = _INLINE_DATA_END.search(data, position)
            start, position = position, found.end() if found else end
            yield start, position, b"EI"


def _resource_owner(doc: pymupdf.Document, page_xref: int) -> int:
    """The page, or the page-tree node it inherits /Resources from."""
    xref = page_xref
    for _ in range(64):
        if doc.xref_get_key(xref, "Resources")[0] != "null":
            return xref
        kind, parent = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            break
        xref = int(parent.split()[0])
    return page_xref


def _named_refs(doc: pymupdf.Document, xref: int, key: str) -> dict[str, int]:
    """The entries of a dictionary of indirect references, such as Resources/XObject."""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    elif kind != "dict":
        return {}
    return {name: int(number) for name, number in _NAMED_REF.findall(value)}


def _layer_of(doc: pymupdf.Document, xref: int) -> int:
    kind, value = doc.xref_get_key(xref, "OC")
    return int(value.split()[0]) if kind == "xref" else 0


def _drop_layers(doc: pymupdf.Document, layers: set[int]) -> None:
    """Take layers out of the catalog's optional content configuration."""
    catalog = doc.pdf_catalog()
    kind, value = doc.xref_get_key(catalog, "OCProperties")
    if kind not in ("dict", "xref"):
        return
    numbers = "|".join(str(xref) for xref in sorted(layers))
    reference = re.compile(rf"(?<!\d)(?:{numbers})\s+\d+\s+R")
    if kind == "xref":
        target = int(value.split()[0])
        doc.update_object(target, reference.sub("", doc.xref_object(target, compressed=True)))
    else:
        doc.xref_set_key(catalog, "OCProperties", reference.sub("", value))
    if not doc.get_ocgs():
        doc.xref_set_key(catalog, "OCProperties", "null")
