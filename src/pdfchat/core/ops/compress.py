"""Reduce file size: downsample and recompress images, subset fonts and rewrite the file."""

import logging
import os

import pymupdf

from pdfchat.core.engine.errors import EngineError, InvalidPassword, PasswordRequired

from . import OpContext, operation
from .security import check_target, write_copy

log = logging.getLogger(__name__)

PRESETS = {
    "high-quality": (400, 300, 90),
    "balanced": (200, 150, 75),
    "smallest": (110, 72, 50),
}
"""Preset: (images above this many dpi are downsampled, to about this dpi, JPEG quality).

MuPDF downsamples by whole factors, so an image ends up between the target and twice it.
"""


@operation("compress.save_as")
def save_as(
    ctx: OpContext, path: str, preset: str = "balanced", password: str | None = None
) -> tuple[int, int]:
    """Save a smaller copy at ``path``; returns (size before, size after) in bytes.

    An encrypted document's copy keeps its protection, which takes the document's ``password``
    when it needs one to open.
    """
    if preset not in PRESETS:
        raise EngineError(f"Unknown preset {preset!r}; use one of {', '.join(PRESETS)}")
    target = check_target(ctx, path)
    data = ctx.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP, no_new_id=True)
    before = _file_size(ctx.doc.name) or len(data)
    work = pymupdf.open(stream=data, filetype="pdf")
    try:
        if work.needs_pass:  # a fresh copy: asking before authenticating is safe
            if password is None:
                raise PasswordRequired("The copy stays protected. Enter the document's password")
            if not work.authenticate(password):
                raise InvalidPassword("Wrong password")
        threshold, target_dpi, quality = PRESETS[preset]
        try:
            work.rewrite_images(dpi_threshold=threshold, dpi_target=target_dpi, quality=quality)
        except Exception:
            log.warning("Could not recompress the images of %s", ctx.doc.name, exc_info=True)
        try:
            work.subset_fonts()
        except Exception:
            log.warning("Could not subset the fonts of %s", ctx.doc.name, exc_info=True)
        after = write_copy(
            work,
            target,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            use_objstms=1,
            encryption=pymupdf.PDF_ENCRYPT_KEEP,
            no_new_id=True,
        )
    finally:
        work.close()
    return before, after


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0
