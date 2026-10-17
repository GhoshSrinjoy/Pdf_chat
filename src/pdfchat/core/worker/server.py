"""The engine process: owns the open documents and answers EngineClient requests.

Requests are ``(request_id, method, kwargs)`` tuples and replies are
``(request_id, ok, result_or_exception)``; everything sent must be picklable.
"""

import logging
import os
from multiprocessing.connection import Connection
from multiprocessing.shared_memory import SharedMemory

from pdfchat.core.engine import EngineError
from pdfchat.core.log import setup_logging

from .shm import ShmImage, attach

log = logging.getLogger(__name__)

METHODS = frozenset(
    {
        "open",
        "close",
        "render",
        "page_text",
        "outline",
        "pages",
        "run",
        "undo",
        "redo",
        "edit_state",
        "save",
    }
)


def serve(conn: Connection, slot_names: list[str], slot_size: int, log_level: int) -> None:
    """Process entry point: handle requests until the pipe closes or ``shutdown`` arrives."""
    setup_logging(log_level, filename="engine.log")
    # Imported here so the UI process, which only needs this module's name, never loads PyMuPDF.
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine

    slots = [attach(name) for name in slot_names]
    engine = PyMuPDFEngine()
    try:
        _serve_requests(conn, engine, slots, slot_size)
    finally:
        engine.close_all()
        for slot in slots:
            slot.close()


def _serve_requests(conn, engine, slots: list[SharedMemory], slot_size: int) -> None:
    while True:
        try:
            request_id, method, kwargs = conn.recv()
        except (EOFError, OSError):
            return
        if method == "shutdown":
            conn.send((request_id, True, None))
            return
        try:
            result = _dispatch(engine, slots, slot_size, method, kwargs)
        except EngineError as exc:
            reply = (request_id, False, exc)
        except Exception as exc:
            log.exception("Engine request %r failed", method)
            reply = (request_id, False, EngineError(f"{type(exc).__name__}: {exc}"))
        else:
            reply = (request_id, True, result)
        conn.send(reply)


def _dispatch(engine, slots: list[SharedMemory], slot_size: int, method: str, kwargs: dict):
    if method == "render":
        slot = kwargs.pop("slot", None)
        image = engine.render(**kwargs)
        if slot is None or len(image.data) > slot_size:
            return image
        slots[slot].buf[: len(image.data)] = image.data
        return ShmImage(image.width, image.height, image.stride, slot, len(image.data))
    if method == "crash_for_testing":
        os._exit(70)
    if method not in METHODS:
        raise EngineError(f"Unknown engine method {method!r}")
    return getattr(engine, method)(**kwargs)
