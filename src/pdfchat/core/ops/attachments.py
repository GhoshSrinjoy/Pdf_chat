"""Attached files: list, extract, add and delete them.

Document attachments live in the catalog's EmbeddedFiles name tree; operations find one by its
``name`` there, passed as ``key`` (``EngineClient.run`` already uses ``name`` for the operation).
Files carried by file attachment annotations are listed too; those are found by their page and
the annotation's xref.
"""

import os
import unicodedata

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Attachment

from . import OpContext, operation

MAX_ADD_BYTES = 512 * 1024 * 1024
"""Largest file "attachments.add" embeds; bigger ones would strain the engine's memory."""


@operation("attachments.list")
def list_attachments(ctx: OpContext) -> list[Attachment]:
    """Document attachments first, then files attached to annotations in page order."""
    doc = ctx.doc
    found = [_describe(doc, index, name) for index, name in enumerate(_names(doc))]
    for page in ctx.pages():
        for annot in page.annots(types=[pymupdf.PDF_ANNOT_FILE_ATTACHMENT]):
            if (attachment := _describe_annotation(page, annot)) is not None:
                found.append(attachment)
    return found


@operation("attachments.extract")
def extract(ctx: OpContext, key: str = "", page: int | None = None, xref: int = 0) -> bytes:
    """A file's contents: the document attachment named ``key``, or with ``page`` and ``xref``,
    the file of that file attachment annotation."""
    if page is not None:
        p = ctx.page(page)  # keeps the annotation bound while it is read
        return _annotation(p, xref).get_file()
    return ctx.doc.embfile_get(_index(ctx.doc, key))


@operation("attachments.add", mutates=True, undo="custom", label="Add attachment")
def add(ctx: OpContext, path: str, description: str = "") -> Attachment:
    """Attach the file at ``path`` to the document, under a name no other attachment has."""
    try:
        if os.path.getsize(path) > MAX_ADD_BYTES:
            raise EngineError(
                f"{os.path.basename(path)} is too large to attach "
                f"(the limit is {MAX_ADD_BYTES // (1024 * 1024)} MB)"
            )
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError as exc:
        raise EngineError(f"Can't read {path}: {exc.strerror or exc}") from None
    filename = os.path.basename(path)
    doc = ctx.doc
    name = _unique(_names(doc), filename)
    doc.embfile_add(name, data, filename=_ascii(filename), ufilename=filename, desc=description)
    ctx.on_undo(lambda c: c.doc.embfile_del(_index(c.doc, name)))
    return _describe(doc, _index(doc, name), name)


@operation("attachments.delete", mutates=True, label="Delete attachment")
def delete(ctx: OpContext, key: str = "", page: int | None = None, xref: int = 0) -> None:
    """Remove the document attachment named ``key``, or with ``page`` and ``xref``, that file
    attachment annotation."""
    if page is not None:
        p = ctx.page(page)
        p.delete_annot(_annotation(p, xref))
        return
    ctx.doc.embfile_del(_index(ctx.doc, key))


def _names(doc: pymupdf.Document) -> list[str]:
    return [_repair(name) for name in doc.embfile_names()]


def _repair(text: str) -> str:
    """PyMuPDF spells non-ASCII names as their UTF-8 bytes, one character per byte."""
    try:
        return text.encode("latin-1").decode("utf-8")
    except UnicodeError:  # already proper text
        return text


def _index(doc: pymupdf.Document, name: str) -> int:
    """Position in the name tree. PyMuPDF can't look non-ASCII names up itself."""
    try:
        return _names(doc).index(name)
    except ValueError:
        raise EngineError(f"No attachment named {name!r}") from None


def _describe(doc: pymupdf.Document, index: int, name: str) -> Attachment:
    info = doc.embfile_info(index)
    size = info.get("size", -1)
    return Attachment(
        name=name,
        filename=_repair(info.get("ufilename") or info.get("filename") or "") or name,
        size=size if size >= 0 else None,
        description=info.get("description") or "",
        modified=info.get("modDate") or info.get("creationDate") or "",
    )


def _describe_annotation(page: pymupdf.Page, annot: pymupdf.Annot) -> Attachment | None:
    try:
        info = annot.file_info
    except Exception:  # the annotation points outside the PDF, or its file entry is broken
        return None
    filename = info.get("filename") or "attachment"
    size = info.get("size", -1)
    return Attachment(
        name=filename,
        filename=filename,
        size=size if size >= 0 else None,
        description=info.get("description") or "",
        page=page.number,
        xref=annot.xref,
        modified=annot.info.get("modDate", ""),
    )


def _annotation(page: pymupdf.Page, xref: int) -> pymupdf.Annot:
    try:
        annot = page.load_annot(xref)
    except Exception:  # PyMuPDF raises a bare Exception for an xref that isn't on the page
        annot = None
    if annot is None or annot.type[0] != pymupdf.PDF_ANNOT_FILE_ATTACHMENT:
        raise EngineError(f"No file attachment {xref} on page {page.number + 1}")
    return annot


def _unique(names: list[str], wanted: str) -> str:
    stem, extension = os.path.splitext(wanted)
    candidate, number = wanted, 2
    while candidate in names:
        candidate = f"{stem} ({number}){extension}"
        number += 1
    return candidate


def _ascii(filename: str) -> str:
    """The plain-ASCII spelling older readers expect in /F (/UF keeps the real name)."""
    stem, extension = (
        unicodedata.normalize("NFKD", part).encode("ascii", "ignore").decode()
        for part in os.path.splitext(filename)
    )
    return f"{stem if stem.strip() else 'attachment'}{extension}"
