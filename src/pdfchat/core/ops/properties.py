"""Document properties: metadata, PDF version, page sizes, security and fonts."""

import os
import re

import pymupdf

from pdfchat.core.engine.errors import EngineError

from . import OpContext, operation
from .security import PERMISSIONS, has_full_access

FIELDS = ("title", "author", "subject", "keywords", "creator", "producer")
"""The editable text fields of the document information dictionary."""

_DATE = re.compile(
    r"(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?\s*(?:([Zz])|([+-])(\d{2})'?(\d{2})?)?"
)
_SUBSET = re.compile(r"[A-Z]{6}\+")


@operation("doc.properties")
def properties(ctx: OpContext) -> dict:
    """Everything the Properties panel shows. Dates are ISO 8601 ("" when unknown), page sizes
    are distinct displayed sizes in points as (width, height, page count)."""
    doc = ctx.doc
    meta = doc.metadata or {}
    sizes: dict[tuple[float, float], int] = {}
    for page in ctx.pages():
        size = (round(page.rect.width, 2), round(page.rect.height, 2))
        sizes[size] = sizes.get(size, 0) + 1
    catalog = doc.pdf_catalog()
    return {
        **{field: meta.get(field) or "" for field in FIELDS},
        "created": iso_date(meta.get("creationDate") or ""),
        "modified": iso_date(meta.get("modDate") or ""),
        "pdf_version": (meta.get("format") or "").removeprefix("PDF").strip(),
        "page_count": doc.page_count,
        "page_sizes": [(width, height, count) for (width, height), count in sizes.items()],
        "file_size": _file_size(doc.name),
        "encryption": _describe_encryption(meta.get("encryption")),
        "permissions": {name: bool(doc.permissions & bits) for name, bits in PERMISSIONS.items()},
        "full_access": has_full_access(doc),
        "fonts": _fonts(doc),
        "tagged": doc.xref_get_key(catalog, "MarkInfo/Marked")[1] == "true",
        "fast_web_view": bool(doc.is_fast_webaccess),
        "form_fields": int(doc.is_form_pdf or 0),
        "attachments": doc.embfile_count(),
        "layers": len(doc.get_ocgs()),
    }


@operation("doc.set_metadata", mutates=True, undo="custom", label="Edit document properties")
def set_metadata(
    ctx: OpContext,
    *,
    title: str | None = None,
    author: str | None = None,
    subject: str | None = None,
    keywords: str | None = None,
    creator: str | None = None,
    producer: str | None = None,
) -> dict[str, str]:
    """Change the given fields (None leaves one alone, "" clears it); returns all of them.

    The modification date moves to now, which also tells readers that prefer XMP metadata
    that these values are the newer ones.
    """
    given = {"title": title, "author": author, "subject": subject, "keywords": keywords,
             "creator": creator, "producer": producer}  # fmt: skip
    changes = {key: value.strip() for key, value in given.items() if value is not None}
    if not changes:
        raise EngineError("No document properties to change")
    meta = ctx.doc.metadata or {}
    previous = {key: meta.get(key) or "" for key in [*changes, "modDate"]}
    ctx.doc.set_metadata({**changes, "modDate": pymupdf.get_pdf_now()})  # "" removes a key
    ctx.on_undo(lambda c: c.doc.set_metadata(previous))
    current = ctx.doc.metadata or {}
    return {field: current.get(field) or "" for field in FIELDS}


def iso_date(value: str) -> str:
    """A PDF date ("D:20240131120000+01'00'") as ISO 8601, or "" when it can't be read."""
    match = _DATE.match(value.strip())
    if not match:
        return ""
    year, month, day, hour, minute, second, utc, sign, tz_hour, tz_minute = match.groups()
    text = f"{year}-{month or '01'}-{day or '01'}T{hour or '00'}:{minute or '00'}:{second or '00'}"
    if utc:
        return text + "Z"
    if sign:
        return f"{text}{sign}{tz_hour}:{tz_minute or '00'}"
    return text


def _describe_encryption(method: str | None) -> str | None:
    """ "Standard V5 R6 256-bit AES" becomes "256-bit AES"."""
    if not method:
        return None
    match = re.search(r"(\d+)-bit\s+(\w+)", method)
    return f"{match[1]}-bit {match[2]}" if match else method


def _fonts(doc: pymupdf.Document) -> list[dict]:
    """Fonts used anywhere, merged by name and kind, each with embedded/subset flags."""
    seen: set[int] = set()
    fonts: dict[tuple, dict] = {}
    for number in range(doc.page_count):
        for xref, extension, kind, basefont, *_rest in doc.get_page_fonts(number, full=True):
            if xref in seen:
                continue
            seen.add(xref)
            subset = bool(_SUBSET.match(basefont))
            name = (basefont[7:] if subset else basefont) or "Unnamed font"
            embedded = extension != "n/a" or kind == "Type3"
            fonts.setdefault((name, kind, embedded, subset), {
                "name": name, "type": kind, "embedded": embedded, "subset": subset
            })  # fmt: skip
    return sorted(fonts.values(), key=lambda font: (font["name"].lower(), font["type"]))


def _file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path) if path else None
    except OSError:
        return None
