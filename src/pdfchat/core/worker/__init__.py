"""Runs the PDF engine in its own process.

PyMuPDF isn't thread-safe and a malformed file can crash native code, so the UI talks to the
engine through :class:`EngineClient` instead of calling it directly.
"""

from .client import EngineClient

__all__ = ["EngineClient"]
