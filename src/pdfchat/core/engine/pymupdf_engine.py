"""DocumentEngine implementation on PyMuPDF (MuPDF)."""

import os
from collections.abc import Callable
from dataclasses import dataclass

import pymupdf

from pdfchat.core.ops import OpContext, Operation, get_operation

from .errors import DocumentOpenError, EngineError, InvalidPassword, PasswordRequired
from .types import DocumentInfo, EditResult, EditState, OutlineItem, PageInfo, Rect, RenderedImage

MAX_RENDER_PIXELS = 64_000_000
"""Upper bound for one render (about 190 MB of RGB) so a huge page or zoom can't exhaust RAM."""

MAX_SCALE = 64.0
RECOLOR = {"night": (True, 0x1E1E1E, 0xE1E1E1), "sepia": (False, 0x3C2D1E, 0xF7EFDD)}
"""Page color modes: whether to invert, then the colors black and white become. Pictures
keep their own colors."""
MAX_UNDO_STEPS = 100
MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024
"""Memory allowed for whole-document copies kept by undo; the oldest steps are dropped first."""


@dataclass
class _Step:
    label: str
    operation: Operation
    kwargs: dict
    undo: Callable[[OpContext], None]
    snapshot_bytes: int = 0


class _Document:
    """An open document with its undo/redo history and unsaved-changes flag.

    PyMuPDF's own journal can't be used: with it enabled, even reading text from a rotated page
    fails. Each change instead records how to reverse itself (see pdfchat.core.ops).
    """

    def __init__(self, doc: pymupdf.Document, path: str, password: str | None) -> None:
        self.doc = doc
        self.path = path
        self.password = password
        self.dirty = False
        self.undo_steps: list[_Step] = []
        self.redo_steps: list[_Step] = []

    def context(self) -> OpContext:
        return OpContext(self.doc)

    def apply(self, op: Operation, kwargs: dict) -> object:
        value, step = self._execute(op, kwargs)
        self.undo_steps.append(step)
        self.redo_steps.clear()
        self.dirty = True
        self._trim()
        return value

    def undo(self) -> None:
        if not self.undo_steps:
            raise EngineError("Nothing to undo")
        step = self.undo_steps.pop()
        step.undo(self.context())
        self.redo_steps.append(step)
        self.dirty = True

    def redo(self) -> None:
        if not self.redo_steps:
            raise EngineError("Nothing to redo")
        step = self.redo_steps.pop()
        _, again = self._execute(step.operation, step.kwargs)
        self.undo_steps.append(again)
        self.dirty = True

    def state(self) -> EditState:
        return EditState(
            dirty=self.dirty,
            undo_label=self.undo_steps[-1].label if self.undo_steps else None,
            redo_label=self.redo_steps[-1].label if self.redo_steps else None,
        )

    def save(self, path: str | None) -> str:
        target = os.path.abspath(path) if path else self.path
        in_place = os.path.normcase(target) == os.path.normcase(self.path)
        if in_place and self.doc.can_save_incrementally():
            self.doc.saveIncr()  # fast, and keeps existing digital signatures valid
            # Saving the same open document incrementally a second time damages the file, so
            # carry on from the file just written. Undo steps stay valid: object numbers are
            # unchanged by an incremental save.
            self.doc.close()
            self.doc, _ = _open(target, self.password)
        else:
            temporary = target + ".pdfchat-saving"
            self.doc.save(temporary, garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            self.doc.close()  # Windows won't replace a file that is still open
            os.replace(temporary, target)
            self.doc, _ = _open(target, self.password)
            self.path = target
            # A full save renumbers objects, which the recorded undo steps refer to.
            self.undo_steps.clear()
            self.redo_steps.clear()
        self.dirty = False
        return target

    def close(self) -> None:
        self.doc.close()

    def _execute(self, op: Operation, kwargs: dict) -> tuple[object, _Step]:
        ctx = self.context()
        if op.undo == "snapshot":
            snapshot = self.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP)
            try:
                value = op.func(ctx, **kwargs)
            except BaseException:
                self._restore(snapshot)
                raise
            return value, _Step(
                op.label, op, kwargs, lambda _ctx: self._restore(snapshot), len(snapshot)
            )
        value = op.func(ctx, **kwargs)
        if ctx.undo is None:
            raise EngineError(f"Operation {op.name!r} did not say how to undo it")
        return value, _Step(op.label, op, kwargs, ctx.undo)

    def _restore(self, snapshot: bytes) -> None:
        restored = pymupdf.open(stream=snapshot, filetype="pdf")
        if restored.needs_pass:
            restored.authenticate(self.password or "")
        self.doc.close()
        self.doc = restored

    def _trim(self) -> None:
        while len(self.undo_steps) > MAX_UNDO_STEPS:
            self.undo_steps.pop(0)
        while sum(s.snapshot_bytes for s in self.undo_steps) > MAX_SNAPSHOT_BYTES:
            self.undo_steps.pop(0)


class PyMuPDFEngine:
    """Not thread-safe, like PyMuPDF itself: use one instance from one thread."""

    def __init__(self) -> None:
        self._docs: dict[int, _Document] = {}
        self._next_id = 1

    def open(
        self, path: str, password: str | None = None, *, doc_id: int | None = None
    ) -> DocumentInfo:
        doc, needed_password = _open(path, password)
        if doc_id is None:
            doc_id = self._next_id
        if doc_id in self._docs:
            self._docs.pop(doc_id).close()
        self._next_id = max(self._next_id, doc_id + 1)
        self._docs[doc_id] = _Document(doc, str(path), password)
        return DocumentInfo(
            doc_id=doc_id,
            path=str(path),
            pages=_pages(doc),
            metadata={key: value for key, value in (doc.metadata or {}).items() if value},
            password_protected=needed_password,
            repaired=bool(doc.is_repaired),
        )

    def close(self, doc_id: int) -> None:
        document = self._docs.pop(doc_id, None)
        if document is not None:
            document.close()

    def close_all(self) -> None:
        for doc_id in list(self._docs):
            self.close(doc_id)

    def render(
        self,
        doc_id: int,
        index: int,
        scale: float,
        clip: Rect | None = None,
        annots: bool = True,
        colors: str = "normal",
    ) -> RenderedImage:
        """Render a page (or the ``clip`` part of it). ``annots=False`` leaves out comments
        and form fields, e.g. for printing; ``colors`` is ``"normal"``, ``"night"`` or
        ``"sepia"``."""
        if colors != "normal" and colors not in RECOLOR:
            raise EngineError(f"Unknown page colors {colors!r}")
        page = self._page(doc_id, index)
        if not 0 < scale <= MAX_SCALE:
            raise EngineError(f"Render scale must be in (0, {MAX_SCALE}], got {scale}")
        area = page.rect if clip is None else pymupdf.Rect(clip) & page.rect
        if area.is_empty:
            raise EngineError(f"Clip {clip} lies outside page {index + 1}")
        if area.width * area.height * scale * scale > MAX_RENDER_PIXELS:
            raise EngineError(f"Render of page {index + 1} at scale {scale} is too large")
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale),
            clip=None if clip is None else area,
            alpha=False,
            annots=annots,
        )
        if colors != "normal":
            _recolor(pixmap, page, colors, scale)
        return RenderedImage(pixmap.width, pixmap.height, pixmap.stride, pixmap.samples)

    def page_text(self, doc_id: int, index: int) -> str:
        return self._page(doc_id, index).get_text("text")

    def outline(self, doc_id: int) -> list[OutlineItem]:
        return [
            OutlineItem(level, title, page - 1 if page >= 1 else None)
            for level, title, page in self._document(doc_id).doc.get_toc(simple=True)
        ]

    def pages(self, doc_id: int) -> tuple[PageInfo, ...]:
        return _pages(self._document(doc_id).doc)

    def run(self, doc_id: int | None, name: str, kwargs: dict) -> object:
        """Run an operation from pdfchat.core.ops; changes return an EditResult."""
        op = get_operation(name)
        if not op.needs_document:
            return op.func(**kwargs)
        document = self._document(doc_id)
        if not op.mutates:
            return op.func(document.context(), **kwargs)
        value = document.apply(op, kwargs)
        return self._result(document, value)

    def undo(self, doc_id: int) -> EditResult:
        document = self._document(doc_id)
        document.undo()
        return self._result(document, None)

    def redo(self, doc_id: int) -> EditResult:
        document = self._document(doc_id)
        document.redo()
        return self._result(document, None)

    def edit_state(self, doc_id: int) -> EditState:
        return self._document(doc_id).state()

    def save(self, doc_id: int, path: str | None = None) -> EditResult:
        """Save in place (incrementally when possible) or, with ``path``, to a new file."""
        document = self._document(doc_id)
        try:
            saved = document.save(path)
        except (RuntimeError, OSError, ValueError) as exc:
            raise EngineError(f"Could not save: {exc}") from None
        return self._result(document, saved)

    def _result(self, document: _Document, value: object) -> EditResult:
        return EditResult(value, _pages(document.doc), document.state())

    def _document(self, doc_id: int | None) -> _Document:
        try:
            return self._docs[doc_id]
        except KeyError:
            raise EngineError(f"No open document with id {doc_id}") from None

    def _page(self, doc_id: int, index: int) -> pymupdf.Page:
        return self._document(doc_id).context().page(index)


def _open(path: str, password: str | None) -> tuple[pymupdf.Document, bool]:
    """Open and unlock a PDF; also says whether it needed a password."""
    try:
        doc = pymupdf.open(path)
    except (RuntimeError, OSError, ValueError, pymupdf.FileNotFoundError) as exc:
        raise DocumentOpenError(str(exc)) from None
    try:
        if not doc.is_pdf:
            raise DocumentOpenError(f"Not a PDF file: {path}")
        needed_password = bool(doc.needs_pass)
        if needed_password:
            if password is None:
                raise PasswordRequired(f"{path} is password protected")
            if not doc.authenticate(password):
                raise InvalidPassword(f"Wrong password for {path}")
    except BaseException:
        doc.close()
        raise
    return doc, needed_password


def _recolor(pixmap: pymupdf.Pixmap, page: pymupdf.Page, mode: str, scale: float) -> None:
    """Recolor a rendered page in place, then put its pictures back as they were."""
    invert, black, white = RECOLOR[mode]
    original = pymupdf.Pixmap(pixmap, 0)
    if invert:
        pixmap.invert_irect()
    pixmap.tint_with(black, white)
    box = pymupdf.IRect(pixmap.irect)
    to_pixels = page.rotation_matrix * pymupdf.Matrix(scale, scale)
    for image in page.get_image_info():
        area = (pymupdf.Rect(image["bbox"]) * to_pixels).irect & box
        if not area.is_empty:
            pixmap.copy(original, area)


def _pages(doc: pymupdf.Document) -> tuple[PageInfo, ...]:
    labels = doc.is_pdf and bool(doc.get_page_labels())
    return tuple(_page_info(doc.load_page(i), labels) for i in range(doc.page_count))


def _page_info(page: pymupdf.Page, labels: bool = False) -> PageInfo:
    rect = page.rect
    label = page.get_label() if labels else ""
    return PageInfo(page.number, rect.width, rect.height, page.rotation, label, page.xref)
