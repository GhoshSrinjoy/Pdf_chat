"""Deterministic generator for the synthetic "nasty" PDF test corpus.

Usage::

    python tools/make_corpus.py OUT_DIR [--force]

Each case is a small builder function registered, in order, with ``@case``.  A
builder writes ``OUT_DIR/<case>.pdf`` (plus side files such as an expected CSV)
and returns the case's ``expect`` dict: facts about the file that
``tests/test_corpus.py`` verifies with PyMuPDF.  Only the standard library and
PyMuPDF are used, nothing is downloaded, randomness is seeded, and unencrypted
files are byte-for-byte reproducible (encryption always adds random salts).

``OUT_DIR/manifest.json`` looks like::

    {"corpus_version": 1,
     "cases": {"text-basic": {"file": "text-basic.pdf",
                              "description": "...",
                              "expect": {"opens": true, "page_count": 3, ...}}}}

Expect keys: opens, password (needed to open), page_count, text_contains
([page_index, substring] pairs), has_text_layer, rotations, page_sizes ([w, h]
of page.rect), toc_entries, repaired (MuPDF rebuilds the xref on open),
jpeg_sha256 (embedded JPEG stream) and csv (expected table cells, written next
to the PDF).
"""

import argparse
import csv
import hashlib
import json
import math
import random
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pymupdf

CORPUS_VERSION = 1  # bump whenever the generated output changes
MANIFEST = "manifest.json"
SEED = 20240611
FIXED_DATE = "D:20240101000000Z"

# no_new_id skips the random trailer /ID, which keeps unencrypted output reproducible.
SAVE_OPTIONS = {"garbage": 3, "deflate": True, "no_new_id": True}

LETTER = pymupdf.paper_size("letter")
TITLE = "Corpus Text Sample"
FOX = "The quick brown fox jumps over the lazy dog."
LOREM = (
    "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor "
    "incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud "
    "exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat. Duis aute irure "
    "dolor in reprehenderit in voluptate velit esse cillum dolore eu fugiat nulla pariatur. "
    "Excepteur sint occaecat cupidatat non proident, sunt in culpa qui officia deserunt "
    "mollit anim id est laborum."
)
LONG_PAGES = 1200
TABLE_HEADER = ["Col1", "Col2", "Col3", "Col4", "Col5"]
TABLE_BODY = [[f"R{row}C{col}" for col in range(1, 6)] for row in range(1, 8)]
MERGED_HEADER = ["Name", "", "Values", "", ""]  # an empty cell extends the span to its left
ATTACHMENT = b"attached notes"

Builder = Callable[[Path], dict]


@dataclass(frozen=True)
class Case:
    name: str
    description: str
    build: Builder


CASES: list[Case] = []


def case(name: str, description: str) -> Callable[[Builder], Builder]:
    """Register a builder; cases are generated in registration order."""

    def register(build: Builder) -> Builder:
        CASES.append(Case(name, description, build))
        return build

    return register


# --------------------------------------------------------------------------- helpers


def _new_page(doc: pymupdf.Document, size: Sequence[float] = LETTER) -> pymupdf.Page:
    return doc.new_page(width=size[0], height=size[1])


def _save(doc: pymupdf.Document, path: Path, **options: object) -> None:
    doc.save(path, **(SAVE_OPTIONS | options))
    doc.close()


def _textbox(page: pymupdf.Page, rect: pymupdf.Rect, text: str, **options: object) -> None:
    if page.insert_textbox(rect, text, **options) < 0:
        raise ValueError(f"text does not fit into {rect}")


def _expect(page_count: int, text: Sequence[tuple[int, str]] = (), **extra: object) -> dict:
    """Expectations shared by every valid file; ``extra`` adds or overrides keys."""
    expect = {
        "opens": True,
        "password": None,
        "repaired": False,
        "page_count": page_count,
        "has_text_layer": True,
    }
    if text:
        expect["text_contains"] = [[page, snippet] for page, snippet in text]
    return expect | extra


def _simple_pdf(pages: Sequence[str]) -> bytes:
    """A plain PDF with one text block per page, returned as bytes."""
    doc = pymupdf.open()
    for text in pages:
        _new_page(doc).insert_text((72, 72), text, fontsize=11)
    data = doc.tobytes(**SAVE_OPTIONS)
    doc.close()
    return data


# ------------------------------------------------------------------ pages and geometry


@case("text-basic", "Three Letter pages of Helvetica text with title and author metadata.")
def text_basic(path: Path) -> dict:
    doc = pymupdf.open()
    _new_page(doc).insert_text((72, 120), TITLE, fontsize=28)
    _new_page(doc).insert_text((72, 100), FOX, fontsize=12)
    _textbox(_new_page(doc), pymupdf.Rect(72, 72, 540, 720), LOREM, fontsize=11)
    doc.set_metadata({"title": TITLE, "author": "pdfchat tests"})
    _save(doc, path)
    return _expect(3, [(0, TITLE), (1, FOX), (2, "Lorem ipsum dolor sit amet")])


@case("long-1200-pages", "1,200 Letter pages, each 'Page N of 1200' plus a few filler lines.")
def long_1200_pages(path: Path) -> dict:
    doc = pymupdf.open()
    for n in range(1, LONG_PAGES + 1):
        lines = [
            f"Page {n} of {LONG_PAGES}",
            f"Chapter {(n - 1) // 100 + 1}, entry {n:04d}.",
            "Filler text so that every page carries a little body copy.",
            f"Unique token P{n:04d}X.",
        ]
        _new_page(doc).insert_text((72, 72), "\n".join(lines), fontsize=12)
    _save(doc, path)
    hits = [(0, "Page 1 of 1200"), (599, "Page 600 of 1200"), (1199, "Page 1200 of 1200")]
    return _expect(LONG_PAGES, hits)


@case(
    "rotated",
    "Four portrait Letter pages with /Rotate 0, 90, 180, 270; red marker square "
    "at the top-left of the unrotated page.",
)
def rotated(path: Path) -> dict:
    rotations = [0, 90, 180, 270]
    doc = pymupdf.open()
    for degrees in rotations:
        page = _new_page(doc)
        page.draw_rect(pymupdf.Rect(36, 36, 96, 96), color=(1, 0, 0), fill=(1, 0, 0))
        page.insert_text((120, 80), f"Rotation {degrees}", fontsize=24)
        page.set_rotation(degrees)  # content above uses unrotated coordinates
    _save(doc, path)
    width, height = LETTER
    sizes = [[width, height] if deg % 180 == 0 else [height, width] for deg in rotations]
    text = [(i, f"Rotation {deg}") for i, deg in enumerate(rotations)]
    return _expect(4, text, rotations=rotations, page_sizes=sizes)


@case(
    "mixed-page-sizes",
    "A4 portrait, Letter portrait, A3 landscape, 144x144 pt and 3000x2000 pt pages, each labeled.",
)
def mixed_page_sizes(path: Path) -> dict:
    sizes = [
        ("A4 portrait", pymupdf.paper_size("a4")),
        ("Letter portrait", LETTER),
        ("A3 landscape", pymupdf.paper_size("a3-l")),
        ("Small 144x144", (144, 144)),
        ("Huge 3000x2000", (3000, 2000)),
    ]
    doc = pymupdf.open()
    for label, size in sizes:
        _new_page(doc, size).insert_text((12, 30), label, fontsize=12)
    _save(doc, path)
    text = [(i, label) for i, (label, _) in enumerate(sizes)]
    return _expect(5, text, page_sizes=[list(size) for _, size in sizes])


# ------------------------------------------------------------- navigation and security


@case(
    "outline-links",
    "Six pages with a nested three-level outline, an internal link to page 5 "
    "and an external link to https://example.com on page 1.",
)
def outline_links(path: Path) -> dict:
    toc = [
        [1, "1 Introduction", 1],
        [2, "1.1 Background", 2],
        [3, "1.1.1 History", 2],
        [2, "1.2 Scope", 3],
        [1, "2 Methods", 4],
        [2, "2.1 Setup", 4],
        [3, "2.1.1 Hardware", 5],
        [1, "3 Results", 6],
    ]
    doc = pymupdf.open()
    for n in range(1, 7):
        page = _new_page(doc)
        headings = [title for _, title, target in toc if target == n]
        page.insert_text((72, 80), "\n".join(headings), fontsize=16, lineheight=1.5)
    doc.set_toc(toc)
    first = doc[0]
    first.insert_text((72, 200), "Jump to page 5", fontsize=12)
    first.insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": pymupdf.Rect(70, 186, 170, 204),
            "page": 4,
            "to": pymupdf.Point(72, 72),
        }
    )
    first.insert_text((72, 230), "Visit https://example.com", fontsize=12)
    first.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": pymupdf.Rect(70, 216, 230, 234),
            "uri": "https://example.com",
        }
    )
    _save(doc, path)
    text = [(0, "1 Introduction"), (0, "Jump to page 5"), (4, "2.1.1 Hardware")]
    return _expect(6, text, toc_entries=len(toc))


@case(
    "encrypted-user-password",
    "AES-256 encrypted; user password 'user-pass', owner password 'owner-pass'.",
)
def encrypted_user_password(path: Path) -> dict:
    doc = pymupdf.open()
    _new_page(doc).insert_text((72, 100), "Secret content", fontsize=14)
    _save(
        doc,
        path,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="user-pass",
        owner_pw="owner-pass",
    )
    return _expect(1, [(0, "Secret content")], password="user-pass")


@case(
    "encrypted-owner-only",
    "AES-256 with only an owner password; printing and copying are "
    "not permitted, but it opens without a password.",
)
def encrypted_owner_only(path: Path) -> dict:
    allowed = (
        pymupdf.PDF_PERM_MODIFY
        | pymupdf.PDF_PERM_ANNOTATE
        | pymupdf.PDF_PERM_FORM
        | pymupdf.PDF_PERM_ACCESSIBILITY
        | pymupdf.PDF_PERM_ASSEMBLE
    )
    doc = pymupdf.open()
    _new_page(doc).insert_text((72, 100), "Restricted but readable content", fontsize=14)
    _save(
        doc,
        path,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner-pass",
        user_pw="",
        permissions=allowed,
    )
    return _expect(1, [(0, "Restricted but readable content")])


# --------------------------------------------------------------- forms and annotations


def _drop_keys(doc: pymupdf.Document, xref: int, *keys: str) -> None:
    """Delete dictionary entries (xref_set_key can only set them to null)."""
    for key in keys:
        doc.xref_set_key(xref, key, "null")
    source = doc.xref_object(xref, compressed=True)
    doc.update_object(xref, re.sub(rf"/(?:{'|'.join(keys)}) null", "", source))


def _widget(
    page: pymupdf.Page, kind: int, name: str, rect: Sequence[float], **attrs: object
) -> pymupdf.Annot:
    widget = pymupdf.Widget()
    widget.field_type = kind
    widget.field_name = name
    widget.rect = pymupdf.Rect(rect)
    widget.border_width = 1
    widget.border_color = (0.4, 0.4, 0.4)
    for key, value in attrs.items():
        setattr(widget, key, value)
    return page.add_widget(widget)  # also generates the appearance streams


def _radio_group(
    page: pymupdf.Page, name: str, options: Sequence[str], selected: str, x: float, y: float
) -> None:
    """PyMuPDF makes every radio button its own field: regroup them under one parent.

    Buttons are created switched off (switching one on during creation trips a PyMuPDF bug);
    the selection is applied afterwards through /V and /AS.
    """
    doc = page.parent
    kids = []
    for i, option in enumerate(options):
        rect = (x + 80 * i, y, x + 80 * i + 14, y + 14)
        radio = _widget(page, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON, name, rect, field_value=False)
        kids.append(radio.xref)
        page.insert_text((x + 80 * i + 18, y + 11), option, fontsize=11)
    parent = doc.get_new_xref()
    refs = " ".join(f"{kid} 0 R" for kid in kids)
    doc.update_object(parent, f"<</FT/Btn/Ff 49152/T({name})/V/{selected}/Kids[{refs}]>>")
    for kid, option in zip(kids, options, strict=True):
        on, off = (doc.xref_get_key(kid, f"AP/N/{state}")[1] for state in ("Yes", "Off"))
        doc.xref_set_key(kid, "AP", f"<</N<</{option} {on}/Off {off}>>>>")
        doc.xref_set_key(kid, "AS", f"/{option}" if option == selected else "/Off")
        doc.xref_set_key(kid, "Parent", f"{parent} 0 R")
        _drop_keys(doc, kid, "T", "FT", "Ff", "V")  # inherited from the parent field now
    catalog = doc.pdf_catalog()
    field_refs = doc.xref_get_key(catalog, "AcroForm/Fields")[1]
    fields = [int(n) for n in re.findall(r"(\d+) 0 R", field_refs)]
    fields[fields.index(kids[0])] = parent  # the group takes the place of its first button
    refs = " ".join(f"{field} 0 R" for field in fields if field not in kids)
    doc.xref_set_key(catalog, "AcroForm/Fields", f"[{refs}]")


@case(
    "form-fields",
    "AcroForm with text, multiline text, checkbox, radio group, combo box, "
    "list box and unsigned signature fields, all with appearance streams.",
)
def form_fields(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 70), "Registration form", fontsize=18)
    labels = ["Name:", "Comments:", "I agree:", "Color:", "Country:", "Languages:", "Signature:"]
    for label, y in zip(labels, (100, 140, 220, 260, 300, 340, 420), strict=True):
        page.insert_text((72, y + 12), label, fontsize=11)
    _widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_TEXT,
        "name",
        (180, 100, 450, 120),
        field_value="Ada Lovelace",
        text_fontsize=11,
    )
    _widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_TEXT,
        "comments",
        (180, 140, 450, 200),
        field_value="First line\nSecond line",
        text_fontsize=10,
        field_flags=pymupdf.PDF_TX_FIELD_IS_MULTILINE,
    )
    _widget(page, pymupdf.PDF_WIDGET_TYPE_CHECKBOX, "agree", (180, 220, 194, 234), field_value=True)
    _radio_group(page, "color", ["red", "green", "blue"], "green", 180, 260)
    _widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
        "country",
        (180, 300, 450, 320),
        choice_values=["Germany", "India", "Japan", "United States"],
        field_value="India",
        text_fontsize=11,
    )
    _widget(
        page,
        pymupdf.PDF_WIDGET_TYPE_LISTBOX,
        "languages",
        (180, 340, 450, 400),
        choice_values=["English", "German", "Hindi", "Japanese"],
        field_value="English",
        text_fontsize=11,
    )
    _widget(page, pymupdf.PDF_WIDGET_TYPE_SIGNATURE, "signature", (180, 420, 450, 470))
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/SigFlags", "1")  # a field exists, none signed
    _save(doc, path)
    return _expect(1, [(0, "Registration form"), (0, "Signature:")])


@case(
    "annotations",
    "Highlight, underline, strikeout and squiggly markup over known phrases, plus "
    "sticky note, ink, free text and square annotations.",
)
def annotations(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 70), "Annotation sampler", fontsize=18)
    markups = [
        (page.add_highlight_annot, "highlighted phrase"),
        (page.add_underline_annot, "underlined phrase"),
        (page.add_strikeout_annot, "struck-out phrase"),
        (page.add_squiggly_annot, "squiggly phrase"),
    ]
    for i, (add_markup, phrase) in enumerate(markups):
        line = f"This line holds the {phrase} under test."
        page.insert_text((72, 110 + 30 * i), line, fontsize=12)
        add_markup(page.search_for(phrase, quads=True))
    page.add_text_annot((500, 100), "Sticky note text")
    page.add_ink_annot([[(80, 300), (120, 260), (160, 320), (200, 270), (240, 310)]])
    page.add_freetext_annot(pymupdf.Rect(72, 360, 300, 400), "Free text annotation", fontsize=12)
    page.add_rect_annot(pymupdf.Rect(340, 260, 480, 340))
    _save(doc, path)
    return _expect(1, [(0, "highlighted phrase"), (0, "squiggly phrase")])


# ------------------------------------------------------------------------------ images


def _alpha_disc(size: int) -> pymupdf.Pixmap:
    """Orange disc, opaque in the middle and fading to fully transparent at the rim."""
    center = (size - 1) / 2
    alpha = bytes(
        round(255 * min(1.0, max(0.0, 2 * (1 - math.hypot(x - center, y - center) / center))))
        for y in range(size)
        for x in range(size)
    )
    pix = pymupdf.Pixmap(pymupdf.Pixmap(pymupdf.csRGB, size, size, b"\xff\x8c\x00" * size**2, 0), 1)
    pix.set_alpha(alpha, premultiply=True)
    return pix


def _cmyk_bands(width: int, height: int) -> pymupdf.Pixmap:
    """Four horizontal bands (C, M, Y, K), each ramping from 0 to 100% left to right."""
    samples = bytearray()
    for y in range(height):
        ink = y * 4 // height
        for x in range(width):
            pixel = [0, 0, 0, 0]
            pixel[ink] = x * 255 // (width - 1)
            samples += bytes(pixel)
    return pymupdf.Pixmap(pymupdf.csCMYK, width, height, bytes(samples), 0)


def _rgb_gradient(width: int, height: int) -> pymupdf.Pixmap:
    samples = bytes(
        channel
        for y in range(height)
        for x in range(width)
        for channel in (x * 255 // (width - 1), y * 255 // (height - 1), 160)
    )
    return pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, 0)


@case(
    "scanned-image-only",
    "Two pages that are only 150 dpi grayscale JPEG scans of rendered "
    "text with light speckle noise; no text layer.",
)
def scanned_image_only(path: Path) -> dict:
    rng = random.Random(SEED)
    doc = pymupdf.open()
    with pymupdf.open() as source:
        for n in (1, 2):
            page = _new_page(source)
            page.insert_text((72, 90), f"Scanned page {n}", fontsize=20)
            _textbox(page, pymupdf.Rect(72, 120, 540, 700), LOREM, fontsize=13)
            pix = page.get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
            for _ in range(400):
                pix.set_pixel(
                    rng.randrange(pix.width), rng.randrange(pix.height), (rng.randrange(60, 200),)
                )
            _new_page(doc).insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=70))
    _save(doc, path)
    return _expect(2, has_text_layer=False)


@case(
    "images-alpha",
    "RGBA image with a smooth alpha falloff (soft mask) over a blue page background.",
)
def images_alpha(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.draw_rect(page.rect, color=None, fill=(0.15, 0.35, 0.75))
    page.insert_text(
        (72, 80), "Transparent image over a colored background", fontsize=16, color=(1, 1, 1)
    )
    page.insert_image(pymupdf.Rect(156, 200, 456, 500), pixmap=_alpha_disc(128))
    _save(doc, path)
    return _expect(1, [(0, "Transparent image")])


@case(
    "images-cmyk-jpeg",
    "A DeviceCMYK image (Flate) and an RGB JPEG embedded unchanged as a DCTDecode stream.",
)
def images_cmyk_jpeg(path: Path) -> dict:
    jpeg = _rgb_gradient(160, 120).tobytes("jpeg", jpg_quality=90)
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 80), "CMYK image (left) and RGB JPEG (right)", fontsize=14)
    cmyk = page.insert_image(pymupdf.Rect(72, 110, 272, 310), pixmap=_cmyk_bands(64, 64))
    rgb = page.insert_image(pymupdf.Rect(300, 110, 540, 290), stream=jpeg)
    # MuPDF tags both with embedded ICC profiles (the CMYK one is ~140 KB); use device spaces.
    doc.xref_set_key(cmyk, "ColorSpace", "/DeviceCMYK")
    doc.xref_set_key(rgb, "ColorSpace", "/DeviceRGB")
    _save(doc, path)
    return _expect(1, [(0, "CMYK image")], jpeg_sha256=hashlib.sha256(jpeg).hexdigest())


# ------------------------------------------------------------------------------ tables

TABLE_X, TABLE_Y, CELL_W, CELL_H = 72, 100, 90, 24


def _spans(row: Sequence[str]) -> list[tuple[int, int]]:
    """(first_column, width) for each cell of a row; empty cells widen the span to the left."""
    spans: list[list[int]] = []
    for col, text in enumerate(row):
        if text or not spans:
            spans.append([col, 1])
        else:
            spans[-1][1] += 1
    return [(first, width) for first, width in spans]


def _draw_table(
    page: pymupdf.Page, rows: Sequence[Sequence[str]], *, ruled: bool, merged_header: bool = False
) -> None:
    n_rows, n_cols = len(rows), len(rows[0])
    single = [(col, 1) for col in range(n_cols)]
    header_spans = _spans(rows[0]) if merged_header else single
    for r, row in enumerate(rows):
        for first, width in header_spans if r == 0 else single:
            text = row[first]
            x = TABLE_X + first * CELL_W + 6
            if width > 1:  # merged cells are centered over their span
                text_width = pymupdf.get_text_length(text, fontsize=10)
                x = TABLE_X + (first + width / 2) * CELL_W - text_width / 2
            page.insert_text((x, TABLE_Y + r * CELL_H + 16), text, fontsize=10)
    if not ruled:
        return
    header_edges = {first for first, _ in header_spans} | {n_cols}
    shape = page.new_shape()
    for r in range(n_rows + 1):
        y = TABLE_Y + r * CELL_H
        shape.draw_line((TABLE_X, y), (TABLE_X + n_cols * CELL_W, y))
    for col in range(n_cols + 1):
        top = TABLE_Y if col in header_edges else TABLE_Y + CELL_H  # skip inside merged cells
        x = TABLE_X + col * CELL_W
        shape.draw_line((x, top), (x, TABLE_Y + n_rows * CELL_H))
    shape.finish(color=(0, 0, 0), width=0.8)
    shape.commit()


def _table_case(path: Path, title: str, rows: list[list[str]], **style: bool) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((TABLE_X, 70), title, fontsize=14)
    _draw_table(page, rows, **style)
    _save(doc, path)
    csv_path = path.with_suffix(".csv")
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle, lineterminator="\n").writerows(rows)
    return _expect(1, [(0, rows[0][0]), (0, "R7C5")], csv=csv_path.name)


@case("table-ruled", "5 x 8 table (header + 7 rows) with full grid lines; cells like R1C1.")
def table_ruled(path: Path) -> dict:
    return _table_case(path, "Ruled table", [TABLE_HEADER, *TABLE_BODY], ruled=True)


@case("table-borderless", "Same 5 x 8 table without any lines; columns aligned by x only.")
def table_borderless(path: Path) -> dict:
    return _table_case(path, "Borderless table", [TABLE_HEADER, *TABLE_BODY], ruled=False)


@case(
    "table-merged-cells",
    "Ruled table whose header cells span columns (Name: 2, Values: 3); "
    "the CSV puts merged text in the first spanned column.",
)
def table_merged_cells(path: Path) -> dict:
    rows = [MERGED_HEADER, *TABLE_BODY]
    return _table_case(path, "Table with merged header cells", rows, ruled=True, merged_header=True)


# --------------------------------------------------------------------- text and layout


@case(
    "cjk",
    "Simplified Chinese, Japanese and Korean lines in PyMuPDF's built-in, non-embedded "
    "CJK fonts (china-s, japan, korea); all three round-trip through text extraction.",
)
def cjk(path: Path) -> dict:
    lines = [
        # The fullwidth comma is part of the sample text.
        ("china-s", "你好，世界"),  # noqa: RUF001
        ("japan", "こんにちは世界"),
        ("korea", "안녕하세요 세계"),
    ]
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 72), "CJK text in built-in fonts", fontsize=14)
    for i, (font, text) in enumerate(lines):
        page.insert_text((72, 130 + 50 * i), text, fontname=font, fontsize=24)
    _save(doc, path)
    return _expect(1, [(0, text) for _, text in lines])


@case("multi-column", "Two-column article: paragraphs 1-5 fill the left column, 6-10 the right.")
def multi_column(path: Path) -> dict:
    filler = (
        "Columns force a reader to decide where one line of thought ends and the next begins. "
        "Extraction that ignores the gutter interleaves halves of unrelated sentences, which "
        "is exactly what this page is meant to catch."
    )
    paragraphs = [f"Paragraph {n}. {filler}" for n in range(1, 11)]
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((54, 64), "A Two-Column Article", fontsize=20)
    for column, x0 in enumerate((54, 316)):
        text = "\n\n".join(paragraphs[5 * column : 5 * column + 5])
        _textbox(page, pymupdf.Rect(x0, 90, x0 + 242, 740), text, fontsize=10)
    _save(doc, path)
    return _expect(1, [(0, "Paragraph 1."), (0, "Paragraph 6."), (0, "Paragraph 10.")])


@case(
    "headers-footers-hyphenation",
    "Five pages with header 'ACME Quarterly Report', footer "
    "'Page N' and words hyphenated across line breaks (docu-/ment).",
)
def headers_footers_hyphenation(path: Path) -> dict:
    body = [
        "Revenue grew in every region this quarter. The docu-",
        "ment control team finished the imple-",
        "mentation of the new archive, and the infor-",
        "mation security group completed its annual assess-",
        "ment ahead of schedule.",
    ]
    doc = pymupdf.open()
    for n in range(1, 6):
        page = _new_page(doc)
        page.insert_text((72, 40), "ACME Quarterly Report", fontsize=9)
        page.draw_line((72, 46), (540, 46), width=0.5)
        footer = f"Page {n}"
        page.insert_text(
            ((LETTER[0] - pymupdf.get_text_length(footer, fontsize=9)) / 2, 760), footer, fontsize=9
        )
        page.insert_text((72, 100), f"Section {n}", fontsize=14)
        page.insert_text((72, 130), "\n".join(body), fontsize=11, lineheight=1.4)
    _save(doc, path)
    text = [
        (0, "ACME Quarterly Report"),
        (4, "ACME Quarterly Report"),
        (0, "Page 1"),
        (4, "Page 5"),
        (0, "docu-"),
        (0, "ment control"),
    ]
    return _expect(5, text)


@case("vector-chart", "Bar chart drawn only with vector paths, with text axis labels; no images.")
def vector_chart(path: Path) -> dict:
    bars = [
        ("Q1", 42, (0.20, 0.45, 0.75)),
        ("Q2", 67, (0.85, 0.45, 0.15)),
        ("Q3", 55, (0.25, 0.60, 0.30)),
        ("Q4", 81, (0.60, 0.30, 0.65)),
    ]
    left, base, height, bar_width, gap = 120, 520, 320, 60, 36
    doc = pymupdf.open()
    page = _new_page(doc)
    shape = page.new_shape()
    for i, (_, value, color) in enumerate(bars):
        x = left + gap + i * (bar_width + gap)
        shape.draw_rect(pymupdf.Rect(x, base - value / 100 * height, x + bar_width, base))
        shape.finish(color=None, fill=color)
    right = left + gap + len(bars) * (bar_width + gap)
    shape.draw_polyline([(left, base - height - 20), (left, base), (right, base)])
    for tick in range(20, 101, 20):
        y = base - tick / 100 * height
        shape.draw_line((left - 5, y), (left, y))
    shape.finish(color=(0, 0, 0), width=1, closePath=False)
    shape.commit()
    page.insert_text((left, 120), "Quarterly Revenue", fontsize=18)
    for tick in range(0, 101, 20):
        page.insert_text((left - 28, base - tick / 100 * height + 3), str(tick), fontsize=9)
    for i, (label, _, _) in enumerate(bars):
        page.insert_text((left + gap + i * (bar_width + gap) + 22, base + 18), label, fontsize=11)
    page.insert_text((left + 150, base + 45), "Quarter", fontsize=11)
    page.insert_text((left - 40, base - 90), "Revenue (USD millions)", fontsize=11, rotate=90)
    _save(doc, path)
    return _expect(1, [(0, "Quarterly Revenue"), (0, "Q1"), (0, "Q4"), (0, "Quarter")])


# ------------------------------------------------------------ actions and attachments


@case("javascript-openaction", "Catalog /OpenAction runs JavaScript app.alert('pdfchat test').")
def javascript_openaction(path: Path) -> dict:
    doc = pymupdf.open()
    _new_page(doc).insert_text((72, 100), "This file runs JavaScript when opened.", fontsize=12)
    action = doc.get_new_xref()
    doc.update_object(action, "<</Type/Action/S/JavaScript/JS(app.alert\\('pdfchat test'\\))>>")
    doc.xref_set_key(doc.pdf_catalog(), "OpenAction", f"{action} 0 R")
    _save(doc, path)
    return _expect(1, [(0, "runs JavaScript")])


@case(
    "launch-action",
    "Link annotations with a /Launch action targeting calc.exe and a /GoToR "
    "link to page 3 of other.pdf.",
)
def launch_action(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 72), "Links with risky actions", fontsize=16)
    page.insert_text((72, 115), "Launch calc.exe", fontsize=12)
    page.insert_link(
        {"kind": pymupdf.LINK_LAUNCH, "from": pymupdf.Rect(70, 101, 170, 119), "file": "calc.exe"}
    )
    page.insert_text((72, 145), "Open page 3 of other.pdf", fontsize=12)
    page.insert_link(
        {
            "kind": pymupdf.LINK_GOTOR,
            "from": pymupdf.Rect(70, 131, 220, 149),
            "file": "other.pdf",
            "page": 2,
            "to": pymupdf.Point(72, 72),
        }
    )
    _save(doc, path)
    return _expect(1, [(0, "Launch calc.exe"), (0, "other.pdf")])


@case(
    "embedded-file",
    "Document attachment notes.txt ('attached notes') plus a file attachment "
    "annotation carrying the same file.",
)
def embedded_file(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 72), "This document carries an attached file.", fontsize=14)
    doc.embfile_add("notes.txt", ATTACHMENT, filename="notes.txt", desc="Test notes")
    page.add_file_annot(pymupdf.Point(72, 100), ATTACHMENT, "notes.txt", desc="Test notes")
    for xref in range(1, doc.xref_length()):  # attachments are stamped with the current time
        if doc.xref_get_key(xref, "Type") == ("name", "/EmbeddedFile"):
            for key in ("CreationDate", "ModDate"):
                doc.xref_set_key(xref, f"Params/{key}", f"({FIXED_DATE})")
    _save(doc, path)
    return _expect(1, [(0, "attached file")])


@case(
    "optional-content",
    "Two optional content groups: 'Layer A' (on) and 'Layer B' (off), each "
    "with its own line of text.",
)
def optional_content(path: Path) -> dict:
    doc = pymupdf.open()
    page = _new_page(doc)
    page.insert_text((72, 72), "Optional content test page", fontsize=16)
    layer_a = doc.add_ocg("Layer A", on=True)
    layer_b = doc.add_ocg("Layer B", on=False)
    page.insert_text((72, 120), "Text in Layer A (visible by default)", fontsize=12, oc=layer_a)
    page.insert_text((72, 150), "Text in Layer B (hidden by default)", fontsize=12, oc=layer_b)
    _save(doc, path)
    return _expect(1, [(0, "Text in Layer A")])


# ------------------------------------------------------------------- file-level damage


@case(
    "incremental-updates",
    "Base file plus two incremental saves: three revisions and three %%EOF markers.",
)
def incremental_updates(path: Path) -> dict:
    doc = pymupdf.open()
    _new_page(doc).insert_text((72, 72), "Revision 1: original text", fontsize=14)
    _save(doc, path)
    for revision in (2, 3):
        with pymupdf.open(path) as doc:
            if revision == 2:
                doc[0].insert_text((72, 110), "Revision 2: text added incrementally", fontsize=14)
            else:
                _new_page(doc).insert_text((72, 72), "Revision 3: page appended", fontsize=14)
            doc.save(path, incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP, no_new_id=True)
    text = [(0, "Revision 1"), (0, "Revision 2"), (1, "Revision 3")]
    return _expect(2, text)


@case(
    "broken-xref",
    "Valid three-page PDF whose startxref offset is corrupted, so MuPDF must "
    "rebuild the xref table.",
)
def broken_xref(path: Path) -> dict:
    data = _simple_pdf([f"Broken xref page {n}\nThe text must survive repair." for n in (1, 2, 3)])
    match = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", data)
    if match is None:
        raise ValueError("no startxref found")
    bogus = str(int(match[1]) // 2).encode()  # points into the middle of some object
    path.write_bytes(data[: match.start(1)] + bogus + data[match.end(1) :])
    return _expect(3, [(0, "Broken xref page 1"), (2, "Broken xref page 3")], repaired=True)


@case(
    "truncated",
    "Ten-page PDF cut to 60% of its bytes (no xref or trailer); MuPDF repairs "
    "it, still lists 10 pages, pages 1-6 keep their text and pages 7-10 come back blank.",
)
def truncated(path: Path) -> dict:
    pages = []
    for n in range(1, 11):
        lines = [
            f"Line {i} of page {n}: the quick brown fox jumps over the lazy dog."
            for i in range(1, 31)
        ]
        pages.append("\n".join([f"Truncated page {n}", *lines]))
    data = _simple_pdf(pages)
    path.write_bytes(data[: len(data) * 60 // 100])  # the cut lands inside page 6's stream
    # Observed with MuPDF 1.28: the repair keeps the page tree but loses objects past the cut.
    return _expect(10, [(0, "Truncated page 1"), (5, "Truncated page 6")], repaired=True)


@case("not-a-pdf", "Plain text bytes with a .pdf extension.")
def not_a_pdf(path: Path) -> dict:
    path.write_bytes(b"This is not a PDF file\n")
    return {"opens": False}


@case("empty", "Zero-byte file.")
def empty(path: Path) -> dict:
    path.write_bytes(b"")
    return {"opens": False}


# --------------------------------------------------------------------- corpus building


def _file_names(cases: dict[str, dict]) -> list[str]:
    """Every file a manifest refers to: the PDFs plus their side files."""
    names = []
    for entry in cases.values():
        names.append(entry["file"])
        if "csv" in entry["expect"]:
            names.append(entry["expect"]["csv"])
    return names


def _is_up_to_date(out_dir: Path) -> bool:
    try:
        data = json.loads((out_dir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("corpus_version") != CORPUS_VERSION:
        return False
    cases = data.get("cases", {})
    if list(cases) != [item.name for item in CASES]:
        return False
    return all((out_dir / name).is_file() for name in _file_names(cases))


def build_corpus(out_dir: Path, *, force: bool = False) -> dict[str, Path]:
    """Generate all cases into out_dir; return {case_name: path}.

    Regeneration is skipped when out_dir/manifest.json was written by the same
    CORPUS_VERSION for the same cases and all files exist, unless ``force`` is set.
    """
    out_dir = Path(out_dir)
    if not force and _is_up_to_date(out_dir):
        return {name: out_dir / entry["file"] for name, entry in load_manifest(out_dir).items()}
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = out_dir / MANIFEST
    manifest.unlink(missing_ok=True)  # an interrupted run must never look complete
    cases = {}
    for item in CASES:
        path = out_dir / f"{item.name}.pdf"
        path.unlink(missing_ok=True)
        cases[item.name] = {
            "file": path.name,
            "description": item.description,
            "expect": item.build(path),
        }
    payload = json.dumps(
        {"corpus_version": CORPUS_VERSION, "cases": cases}, indent=2, ensure_ascii=False
    )
    partial = manifest.with_name(MANIFEST + ".partial")
    partial.write_text(payload + "\n", encoding="utf-8", newline="\n")
    partial.replace(manifest)
    return {name: out_dir / entry["file"] for name, entry in cases.items()}


def load_manifest(out_dir: Path) -> dict[str, dict]:
    """Return {case_name: entry} from out_dir/manifest.json."""
    data = json.loads((Path(out_dir) / MANIFEST).read_text(encoding="utf-8"))
    return data["cases"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the synthetic PDF test corpus.")
    parser.add_argument("out_dir", type=Path, help="directory to write the corpus into")
    parser.add_argument("--force", action="store_true", help="regenerate even if up to date")
    args = parser.parse_args(argv)
    reused = not args.force and _is_up_to_date(args.out_dir)
    start = time.perf_counter()
    build_corpus(args.out_dir, force=args.force)
    for name in _file_names(load_manifest(args.out_dir)):
        path = args.out_dir / name
        print(f"{path.stat().st_size:>12,}  {path}")
    status = "already up to date" if reused else f"generated in {time.perf_counter() - start:.1f}s"
    sys.stdout.flush()  # keep the summary after the file list when both streams share a console
    print(f"{len(CASES)} cases {status}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
