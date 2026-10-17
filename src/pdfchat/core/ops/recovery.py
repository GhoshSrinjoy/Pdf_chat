"""Recovery copies: the document as it is now, written aside without touching the original."""

import os
from pathlib import Path

import pymupdf

from pdfchat.core.ops import OpContext, operation


@operation("recovery.save_copy")
def save_copy(ctx: OpContext, path: str) -> str:
    """Write the document, unsaved changes included, to ``path``; the open document and its
    file stay as they are."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    ctx.doc.save(str(partial), garbage=0, encryption=pymupdf.PDF_ENCRYPT_KEEP)
    os.replace(partial, target)
    return str(target)
