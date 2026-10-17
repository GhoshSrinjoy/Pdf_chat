"""Thread-safe, future-based front end to the engine process."""

import contextlib
import itertools
import logging
import multiprocessing
import threading
from concurrent.futures import Future, InvalidStateError
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path

from pdfchat.core.engine import (
    DocumentInfo,
    EngineCrashed,
    EngineError,
    OutlineItem,
    PageInfo,
    Rect,
    RenderedImage,
)
from pdfchat.core.engine.types import EditResult, EditState

from .server import serve
from .shm import ShmImage, SlotPool

log = logging.getLogger(__name__)

SLOT_COUNT = 4
SLOT_SIZE = 16 * 1024 * 1024


@dataclass(eq=False)
class _Session:
    """One engine process and the requests waiting on it."""

    process: BaseProcess
    conn: Connection
    reader: threading.Thread | None = None
    pending: dict[int, tuple[Future, int | None]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    alive: bool = True


class EngineClient:
    """Runs a :class:`~pdfchat.core.engine.DocumentEngine` in a child process.

    Every method returns a :class:`~concurrent.futures.Future` and may be called from any
    thread. If the process dies, waiting futures fail with :class:`EngineCrashed` and the next
    request starts a fresh process that reopens the documents that were open.
    """

    def __init__(self, *, slot_count: int = SLOT_COUNT, slot_size: int = SLOT_SIZE) -> None:
        self._context = multiprocessing.get_context("spawn")
        # _lock serializes process start-up and sends; _docs_lock only guards _documents, so the
        # reader thread never waits on a thread that is blocked sending.
        self._lock = threading.Lock()
        self._docs_lock = threading.Lock()
        self._session: _Session | None = None
        self._documents: dict[int, tuple[str, str | None]] = {}
        self._request_ids = itertools.count(1)
        self._doc_ids = itertools.count(1)
        self._shut_down = False
        self.restarts = 0
        try:
            self._slots: SlotPool | None = SlotPool(slot_count, slot_size) if slot_count else None
        except OSError:
            log.warning("Shared memory unavailable; renders will use the pipe", exc_info=True)
            self._slots = None

    def __enter__(self) -> "EngineClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.shutdown()

    def start(self) -> None:
        """Start the engine process now instead of on the first request."""
        with self._lock:
            self._ensure_session()

    def open(self, path: str | Path, password: str | None = None) -> "Future[DocumentInfo]":
        doc_id = next(self._doc_ids)
        future = self._submit("open", path=str(path), password=password, doc_id=doc_id)

        def remember(done: Future) -> None:
            if not done.cancelled() and done.exception() is None:
                with self._docs_lock:
                    self._documents[doc_id] = (str(path), password)

        future.add_done_callback(remember)
        return future

    def close_document(self, doc_id: int) -> "Future[None]":
        with self._docs_lock:
            self._documents.pop(doc_id, None)
        return self._submit("close", doc_id=doc_id)

    def render(
        self,
        doc_id: int,
        index: int,
        scale: float,
        clip: Rect | None = None,
        *,
        annots: bool = True,
        colors: str = "normal",
    ) -> "Future[RenderedImage]":
        return self._submit(
            "render",
            use_slot=True,
            doc_id=doc_id,
            index=index,
            scale=scale,
            clip=clip,
            annots=annots,
            colors=colors,
        )

    def page_text(self, doc_id: int, index: int) -> "Future[str]":
        return self._submit("page_text", doc_id=doc_id, index=index)

    def outline(self, doc_id: int) -> "Future[list[OutlineItem]]":
        return self._submit("outline", doc_id=doc_id)

    def pages(self, doc_id: int) -> "Future[tuple[PageInfo, ...]]":
        return self._submit("pages", doc_id=doc_id)

    def run(self, doc_id: int | None, name: str, **kwargs: object) -> Future:
        """Run an operation from pdfchat.core.ops (e.g. "annots.add", "text.search").

        Operations that change the document resolve to an EditResult; others to their value.
        """
        return self._submit("run", doc_id=doc_id, name=name, kwargs=kwargs)

    def undo(self, doc_id: int) -> "Future[EditResult]":
        return self._submit("undo", doc_id=doc_id)

    def redo(self, doc_id: int) -> "Future[EditResult]":
        return self._submit("redo", doc_id=doc_id)

    def edit_state(self, doc_id: int) -> "Future[EditState]":
        return self._submit("edit_state", doc_id=doc_id)

    def save(self, doc_id: int, path: str | Path | None = None) -> "Future[EditResult]":
        """Save in place, or to ``path``; the result's value is the saved file's path."""
        future = self._submit("save", doc_id=doc_id, path=None if path is None else str(path))

        def remember(done: Future) -> None:
            if not done.cancelled() and done.exception() is None:
                with self._docs_lock:
                    if doc_id in self._documents:
                        password = self._documents[doc_id][1]
                        self._documents[doc_id] = (str(done.result().value), password)

        future.add_done_callback(remember)
        return future

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop the engine process and release shared memory. Idempotent."""
        with self._lock:
            self._shut_down = True
            session, self._session = self._session, None
        if session is not None:
            self._stop(session, timeout)
        if self._slots is not None:
            self._slots.close()
            self._slots = None

    def _submit(self, method: str, *, use_slot: bool = False, **kwargs: object) -> Future:
        future: Future = Future()
        with self._lock:
            if self._shut_down:
                future.set_exception(EngineError("The engine client has been shut down"))
                return future
            session = self._ensure_session()
            slot = self._slots.acquire() if use_slot and self._slots is not None else None
            if use_slot:
                kwargs["slot"] = slot
            request_id = next(self._request_ids)
            with session.lock:
                registered = session.alive
                if registered:
                    session.pending[request_id] = (future, slot)
            if not registered:
                self._release(slot)
                future.set_exception(EngineCrashed("The PDF engine stopped unexpectedly"))
                return future
            try:
                session.conn.send((request_id, method, kwargs))
            except (OSError, ValueError):
                with session.lock:
                    entry = session.pending.pop(request_id, None)
                if entry is not None:
                    self._release(slot)
                    _resolve(future, False, EngineCrashed("The PDF engine stopped unexpectedly"))
        return future

    def _ensure_session(self) -> _Session:
        session = self._session
        if session is not None and session.alive and session.process.is_alive():
            return session
        if session is not None:
            self.restarts += 1
            log.warning("Engine process exited (code %s); restarting", session.process.exitcode)
            self._stop(session, timeout=0)
        session = self._start_session()
        self._session = session
        with self._docs_lock:
            documents = list(self._documents.items())
        for doc_id, (path, password) in documents:
            request_id = next(self._request_ids)
            future: Future = Future()
            future.add_done_callback(_log_reopen_failure(path))
            with session.lock:
                session.pending[request_id] = (future, None)
            kwargs = {"path": path, "password": password, "doc_id": doc_id}
            session.conn.send((request_id, "open", kwargs))
        return session

    def _start_session(self) -> _Session:
        parent_conn, child_conn = self._context.Pipe(duplex=True)
        slots = self._slots
        process = self._context.Process(
            target=serve,
            args=(
                child_conn,
                slots.names if slots else [],
                slots.size if slots else 0,
                logging.getLogger().getEffectiveLevel(),
            ),
            name="pdfchat-engine",
            daemon=True,
        )
        process.start()
        child_conn.close()
        session = _Session(process, parent_conn)
        session.reader = threading.Thread(
            target=self._read_replies, args=(session,), name="pdfchat-engine-reader", daemon=True
        )
        session.reader.start()
        return session

    def _read_replies(self, session: _Session) -> None:
        while True:
            try:
                request_id, ok, payload = session.conn.recv()
            except (EOFError, OSError):
                break
            with session.lock:
                entry = session.pending.pop(request_id, None)
            if entry is None:
                continue
            future, slot = entry
            if isinstance(payload, ShmImage):
                ok, payload = self._take_image(payload)
            self._release(slot)
            _resolve(future, ok, payload)
            future = entry = payload = None  # let the GUI thread hold the last references

        with session.lock:
            session.alive = False
            pending, session.pending = session.pending, {}
        for future, slot in pending.values():
            self._release(slot)
            _resolve(future, False, EngineCrashed("The PDF engine stopped unexpectedly"))

    def _stop(self, session: _Session, timeout: float) -> None:
        if session.process.is_alive():
            with contextlib.suppress(OSError, ValueError):
                session.conn.send((0, "shutdown", {}))
            session.process.join(timeout)
        if session.process.is_alive():
            session.process.terminate()
            session.process.join(2)
        if session.reader is not None and session.reader is not threading.current_thread():
            session.reader.join(2)
        session.conn.close()

    def _take_image(self, image: ShmImage) -> tuple[bool, object]:
        if self._slots is None:
            return False, EngineError("The engine client has been shut down")
        data = self._slots.read(image.slot, image.nbytes)
        return True, RenderedImage(image.width, image.height, image.stride, data)

    def _release(self, slot: int | None) -> None:
        if slot is not None and self._slots is not None:
            self._slots.release(slot)


def _resolve(future: Future, ok: bool, payload: object) -> None:
    try:
        if ok:
            future.set_result(payload)
        else:
            future.set_exception(payload)  # type: ignore[arg-type]
    except InvalidStateError:
        pass  # the caller cancelled it


def _log_reopen_failure(path: str):
    def callback(future: Future) -> None:
        if not future.cancelled() and future.exception() is not None:
            log.warning("Could not reopen %s after an engine restart: %s", path, future.exception())

    return callback
