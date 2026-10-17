"""PDF engine interface and the types it exchanges.

The PyMuPDF implementation lives in :mod:`pdfchat.core.engine.pymupdf_engine` and is imported
explicitly where it is needed, so the UI process never loads PyMuPDF.
"""

from .base import DocumentEngine
from .errors import (
    DocumentOpenError,
    EngineCrashed,
    EngineError,
    InvalidPassword,
    PasswordRequired,
)
from .types import DocumentInfo, OutlineItem, PageInfo, Rect, RenderedImage

__all__ = [
    "DocumentEngine",
    "DocumentInfo",
    "DocumentOpenError",
    "EngineCrashed",
    "EngineError",
    "InvalidPassword",
    "OutlineItem",
    "PageInfo",
    "PasswordRequired",
    "Rect",
    "RenderedImage",
]
