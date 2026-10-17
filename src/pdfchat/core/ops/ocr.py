"""Text recognition (OCR): make scanned pages searchable, selectable and copyable.

Recognizers ("backends") read an image of a page as displayed and report words with boxes in
displayed-page points. In order of preference: RapidOCR from the OCR add-on (installed on demand
into its own environment, see pdfchat.core.addons, and reached through a helper process), RapidOCR
in this process when the ``ocr`` extra is installed (development), and Tesseract through PyMuPDF
when its language data is installed. Each word is then written as invisible text (render mode 3)
in a font whose glyphs are empty, sized to the word's box and stretched to its width, so search
hits and selections line up with the scan while the page looks exactly as before.

``ocr.status`` lists the recognizers and ``ocr.scanned_pages`` the pages worth recognizing. The UI
then runs ``ocr.plan``, ``ocr.recognize`` page by page (for progress and cancelling) and
``ocr.add_text_layer`` once (one undo step); ``ocr.run`` does all of that in one call, and
``ocr.release`` frees the models' memory afterwards (and stops the helper, so the add-on can be
removed). Results are plain lists, tuples and dicts: the UI process never imports this module,
which loads PyMuPDF.
"""

import contextlib
import functools
import importlib.util
import itertools
import logging
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple, Protocol

import pymupdf

from pdfchat.core import addons
from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import Rect
from pdfchat.core.ocr_helper import ProtocolError, read_message, write_message

from . import OpContext, operation

log = logging.getLogger(__name__)

DEFAULT_DPI = 300
MIN_DPI, MAX_DPI = 72, 600
MAX_PIXELS = 25_000_000
"""Upper bound for one page image, so a poster-sized page can't exhaust memory."""
RAPIDOCR_MAX_SIDE = 2000
"""RapidOCR shrinks larger images itself, which reads worse than rendering them smaller."""
SCANNED_IMAGE_SHARE = 0.5
"""A page is "mostly covered by images" from this share of its area."""
SCANNED_TEXT_SHARE = 0.05
"""On such a page, text covering less than this share (a stamp, a header added to a scan) still
counts as "almost no text"."""
MIN_TEXT_CHARS = 5
"""Pages with fewer legible characters than this have no text layer worth keeping."""
MIN_WORD_SIZE = 1.0
"""Boxes narrower or lower than this many points are specks, not words."""
NOT_LANGUAGES = frozenset({"osd", "equ"})
"""Tesseract data files that aren't languages (orientation detection, equations)."""
RAPIDOCR_ALIASES = frozenset({"french", "german"})
"""Duplicate names RapidOCR lists next to "fr" and "de"."""
NO_BACKEND = (
    "Text recognition needs Tesseract (with its language data) or the optional RapidOCR "
    "package, and neither was found on this computer"
)

LAYER_MARKER = b"%pdfchat-ocr"
"""First line of the content streams that hold (and open) a text layer written here."""
FONT_NAME = "GlyphLessFont"
ASCENT, DESCENT, ADVANCE = 0.8, -0.2, 0.5
"""The invisible font's metrics in ems: every glyph is half an em wide."""


class OcrWord(NamedTuple):
    """A recognized word: its box in displayed-page points, its text, the recognizer's confidence
    (0-1, None when it doesn't say) and its line number. A trailing space in ``text`` means a
    space follows the word on its line."""

    rect: Rect
    text: str
    confidence: float | None = None
    line: int = 0

    def plain(self) -> tuple:
        """The word as plain tuples, which unpickle without importing this module."""
        return (tuple(float(v) for v in self.rect), self.text, self.confidence, self.line)


class Backend(Protocol):
    """A text recognizer."""

    id: str
    name: str
    summary: str
    """How it runs, for people: "RapidOCR on your graphics card (DirectML)"."""
    detail: str
    accelerator: str | None
    languages: list[str]
    default_language: str

    def recognize(self, page: pymupdf.Page, language: str, dpi: int) -> list[OcrWord]:
        """The words on ``page`` as displayed, in reading order."""
        ...


class RapidOcrBackend:
    """RapidOCR with the ONNX models bundled in its package, on the CPU."""

    id = "rapidocr"
    name = "RapidOCR"
    summary = "RapidOCR on the CPU"
    detail = "RapidOCR installed with PDF Chat's own Python packages"
    accelerator = "cpu"

    def __init__(self) -> None:
        import onnxruntime  # noqa: F401  (fails here, not mid-job, when the runtime can't load)
        import rapidocr
        from rapidocr import RapidOCR

        models = Path(rapidocr.__file__).parent / "models"
        if not any(models.glob("*.onnx")):  # RapidOCR would download them on first use
            raise RuntimeError(f"its models are missing from {models}")
        self._factory = RapidOCR
        self._engine = None
        self._language = ""
        try:
            rec = RapidOCR(params=self._params(None)).cfg.Rec
            listed = RapidOCR.list_supported_langs("rec", rec.ocr_version, rec.model_type)
            self.languages = [str(code) for code in listed if code not in RAPIDOCR_ALIASES]
        except Exception:
            log.warning("Couldn't list RapidOCR's languages", exc_info=True)
            self.languages = []
        self.languages = self.languages or ["en"]
        self.default_language = "en" if "en" in self.languages else self.languages[0]

    def recognize(self, page: pymupdf.Page, language: str, dpi: int) -> list[OcrWord]:
        import numpy

        long_side = max(page.rect.width, page.rect.height)
        scale = min(_scale(page, dpi), RAPIDOCR_MAX_SIDE / long_side)
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale),
            colorspace=pymupdf.csGRAY,
            alpha=False,
            annots=False,
        )
        image = numpy.frombuffer(pixmap.samples_mv, dtype=numpy.uint8)
        result = self._engine_for(language)(image.reshape(pixmap.height, pixmap.width))
        return list(_rapidocr_words(result, scale))

    def unload(self) -> None:
        """Free the models' memory; the next recognition loads them again."""
        self._engine = None

    def _engine_for(self, language: str):
        if self._engine is None or self._language != language:
            self._engine = None  # one set of models in memory at a time
            self._engine = self._factory(params=self._params(language))
            self._language = language
        return self._engine

    @staticmethod
    def _params(language: str | None) -> dict:
        params = {
            "Global.log_level": "error",
            "Global.max_side_len": RAPIDOCR_MAX_SIDE,
            "Global.return_word_box": True,
        }
        if language:
            params["Rec.lang_type"] = language
        return params


class AddonOcrBackend:
    """RapidOCR in the OCR add-on's environment, run by a helper process that stays up between
    pages (see pdfchat.core.addons and pdfchat.core.ocr_helper)."""

    id = "rapidocr"
    name = "RapidOCR"

    def __init__(self, manifest: dict, folder: Path) -> None:
        self.manifest = manifest
        self.folder = folder
        self.accelerator = str(manifest.get("accelerator") or "cpu")
        self.summary = str(manifest.get("summary") or "RapidOCR")
        self.detail = str(manifest.get("note") or f"Add-on in {folder}")
        self.languages = [str(code) for code in manifest.get("languages") or []] or ["en"]
        self.default_language = "en" if "en" in self.languages else self.languages[0]
        self._helper: HelperProcess | None = None

    def recognize(self, page: pymupdf.Page, language: str, dpi: int) -> list[OcrWord]:
        long_side = max(page.rect.width, page.rect.height)
        scale = min(_scale(page, dpi), RAPIDOCR_MAX_SIDE / long_side)
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale),
            colorspace=pymupdf.csGRAY,
            alpha=False,
            annots=False,
        )
        request = {"op": "recognize", "width": pixmap.width, "height": pixmap.height}
        reply = self._process().request({**request, "language": language}, pixmap.samples_mv)
        result = SimpleNamespace(
            txts=reply.get("txts"),
            boxes=reply.get("boxes"),
            scores=reply.get("scores"),
            word_results=reply.get("words"),
        )
        return list(_rapidocr_words(result, scale))

    def unload(self) -> None:
        """Stop the helper, which gives back all of its memory."""
        if self._helper is not None:
            self._helper.stop()
            self._helper = None

    def _process(self) -> "HelperProcess":
        if self._helper is None or not self._helper.running():
            python = addons.env_python(self.folder)
            if not python.is_file():
                raise EngineError(
                    "The text recognition engine was removed. Install it again from Add-ons."
                )
            helper = addons.write_helper(self.folder)
            command = [str(python), str(helper), "serve", "--accelerator", self.accelerator]
            self._helper = HelperProcess(command, self.folder)
        return self._helper


class HelperProcess:
    """A helper program answering length-prefixed requests on its stdin, one at a time."""

    TIMEOUT = 300.0
    """Seconds to wait for one reply; the first also loads the models (and compiles them for a
    graphics card)."""

    def __init__(self, command: list[str], folder: Path) -> None:
        self._log_path = folder / "helper.log"
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            with open(self._log_path, "wb") as log_file:
                self.process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=log_file,
                    cwd=folder,
                    env=addons.helper_environment(),
                    creationflags=flags,
                )
        except OSError as exc:
            raise EngineError(f"The text recognition engine couldn't start: {exc}") from None

    def running(self) -> bool:
        return self.process.poll() is None

    def request(self, header: dict, payload: bytes | memoryview = b"") -> dict:
        """Send a request and wait for the reply; EngineError if the helper fails."""
        try:
            write_message(self.process.stdin, header, payload)
        except OSError:
            self.stop()
            raise EngineError(self._failure("stopped")) from None
        outcome: dict = {}

        def read() -> None:
            try:
                outcome["message"] = read_message(self.process.stdout)
            except (OSError, ProtocolError, ValueError) as exc:
                outcome["error"] = exc

        reader = threading.Thread(target=read, name="ocr-helper-reply", daemon=True)
        reader.start()
        reader.join(self.TIMEOUT)
        if reader.is_alive():
            self.stop()
            raise EngineError("Text recognition took too long and was stopped")
        message = outcome.get("message")
        if message is None:
            self.stop()
            raise EngineError(self._failure("stopped unexpectedly"))
        reply = message[0]
        if not reply.get("ok"):
            raise EngineError(f"Text recognition failed: {reply.get('error', 'unknown error')}")
        return reply

    def stop(self) -> None:
        with contextlib.suppress(OSError):
            self.process.stdin.close()  # the helper exits when its input ends
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def _failure(self, what: str) -> str:
        try:
            lines = self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        last = next((line.strip() for line in reversed(lines) if line.strip()), "")
        return f"The text recognition engine {what}" + (f": {last[-300:]}" if last else "")


class TesseractBackend:
    """Tesseract as built into PyMuPDF, reading the language data of a Tesseract install."""

    id = "tesseract"
    name = "Tesseract"
    summary = "Tesseract"
    accelerator = None

    def __init__(self, tessdata: str) -> None:
        self.tessdata = tessdata
        self.detail = f"Language data in {tessdata}"
        self.languages = tesseract_languages(tessdata)
        if not self.languages:
            raise RuntimeError(f"no language data in {tessdata}")
        self.default_language = "eng" if "eng" in self.languages else self.languages[0]

    def recognize(self, page: pymupdf.Page, language: str, dpi: int) -> list[OcrWord]:
        scale = _scale(page, dpi)
        # RGB on purpose: MuPDF's Tesseract finds nothing in grayscale images.
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, annots=False)
        pixmap.set_dpi(round(72 * scale), round(72 * scale))
        data = pixmap.pdfocr_tobytes(compress=False, language=language, tessdata=self.tessdata)
        with pymupdf.open(stream=data, filetype="pdf") as result:
            sheet = result[0]
            sx = page.rect.width / sheet.rect.width
            sy = page.rect.height / sheet.rect.height
            found = sheet.get_text("words", sort=False)
        lines: dict[tuple[int, int], int] = {}
        words = []
        for index, (x0, y0, x1, y1, text, block, line, _number) in enumerate(found):
            number = lines.setdefault((block, line), len(lines))
            last = index + 1 == len(found) or found[index + 1][5:7] != (block, line)
            rect = (x0 * sx, y0 * sy, x1 * sx, y1 * sy)
            words.append(OcrWord(rect, text if last else f"{text} ", None, number))
        return words


# Finding recognizers


def tesseract_languages(folder: str | Path) -> list[str]:
    """The languages a tessdata folder has data for, like ["deu", "eng"]."""
    try:
        files = Path(folder).glob("*.traineddata")
        return sorted(p.stem for p in files if p.stem not in NOT_LANGUAGES)
    except OSError:
        return []


def find_tessdata() -> str | None:
    """Tesseract's language folder: $TESSDATA_PREFIX, next to the tesseract program, or a usual
    install location. Unlike ``pymupdf.get_tessdata()`` this starts no process, which would flash
    a console window on Windows; that is only the last resort elsewhere."""
    for folder in _tessdata_candidates():
        if tesseract_languages(folder):
            return str(folder)
    if sys.platform != "win32" and shutil.which("tesseract"):
        try:
            folder = pymupdf.get_tessdata()
        except Exception:
            return None
        return folder if tesseract_languages(folder) else None
    return None


def _tessdata_candidates() -> Iterator[Path]:
    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix:
        yield Path(prefix)
        yield Path(prefix) / "tessdata"
    program = shutil.which("tesseract")
    roots = [Path(program).resolve().parent] if program else []
    if sys.platform == "win32":
        for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if base := os.environ.get(variable):
                roots += [Path(base, "Tesseract-OCR"), Path(base, "Programs", "Tesseract-OCR")]
    else:
        roots += [Path(p) for p in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")]
        roots.append(Path("/usr/bin"))
    for root in roots:
        yield root / "tessdata"
        share = root.parent / "share"
        yield share / "tessdata"
        yield from sorted(share.glob("tesseract-ocr/*/tessdata"), reverse=True)


def detect_backends(previous: Sequence[Backend] = ()) -> tuple[list[Backend], list[str]]:
    """The recognizers that work here, preferred first, and why others that seem installed
    don't. RapidOCR backends in ``previous`` are reused, keeping their loaded models."""
    found: list[Backend] = []
    problems: list[str] = []
    addon = _addon_backend(previous)
    try:
        has_rapidocr = addon is None and importlib.util.find_spec("rapidocr") is not None
    except (ImportError, ValueError):
        has_rapidocr = False
    if addon is not None:
        found.append(addon)
    elif has_rapidocr:
        kept = next((b for b in previous if isinstance(b, RapidOcrBackend)), None)
        try:
            found.append(kept or RapidOcrBackend())
        except Exception as exc:
            log.warning("RapidOCR is installed but can't run", exc_info=True)
            problems.append(f"RapidOCR is installed but couldn't start: {exc}")
    tessdata = find_tessdata()
    if tessdata:
        found.append(TesseractBackend(tessdata))
    elif shutil.which("tesseract"):
        problems.append(
            "Tesseract is installed, but its language data wasn't found. Set the "
            "TESSDATA_PREFIX environment variable to its tessdata folder."
        )
    return found, problems


def _addon_backend(previous: Sequence[Backend]) -> AddonOcrBackend | None:
    """The OCR add-on's backend when it's installed; the one in ``previous`` if unchanged."""
    try:
        manifest = addons.manifest("ocr")
    except Exception:
        log.warning("Couldn't read the OCR add-on's manifest", exc_info=True)
        manifest = None
    for backend in previous:
        if isinstance(backend, AddonOcrBackend):
            if backend.manifest == manifest:
                return backend
            backend.unload()  # reinstalled or removed: stop the old helper
    return AddonOcrBackend(manifest, addons.addon_dir("ocr")) if manifest else None


_detected: tuple[list[Backend], list[str]] | None = None


def backends(refresh: bool = False) -> tuple[list[Backend], list[str]]:
    """:func:`detect_backends`, remembered after the first call (or until ``refresh``)."""
    global _detected
    if _detected is None or refresh:
        _detected = detect_backends(_detected[0] if _detected else ())
    return _detected


def get_backend(backend: str | None = None) -> Backend:
    """The recognizer called ``backend``, or the preferred one."""
    found, _problems = backends()
    if not found:
        raise EngineError(NO_BACKEND)
    for candidate in found:
        if backend in (None, candidate.id):
            return candidate
    raise EngineError(f"The text recognizer {backend!r} isn't available on this computer")


def check_language(backend: Backend, language: str | None) -> str:
    """``language`` if ``backend`` reads it (Tesseract also takes "eng+deu"), else an error."""
    if not language:
        return backend.default_language
    codes = language.split("+") if backend.id == TesseractBackend.id else [language]
    missing = [code for code in codes if code not in backend.languages]
    if missing:
        raise EngineError(f"{backend.name} has no data for the language {missing[0]!r}")
    return language


# Operations


@operation("ocr.status", needs_document=False)
def status(refresh: bool = False) -> dict:
    """Available recognizers, preferred first, with their languages; plus problems found."""
    found, problems = backends(refresh)
    return {
        "backends": [
            {
                "id": backend.id,
                "name": backend.name,
                "summary": backend.summary,
                "detail": backend.detail,
                "accelerator": backend.accelerator,
                "addon": isinstance(backend, AddonOcrBackend),
                "languages": list(backend.languages),
                "default_language": backend.default_language,
            }
            for backend in found
        ],
        "problems": list(problems),
    }


@operation("ocr.release", needs_document=False)
def release() -> None:
    """Unload recognition models until they are needed again, freeing their memory; the OCR
    add-on's helper process exits."""
    for backend in _detected[0] if _detected else ():
        if isinstance(backend, RapidOcrBackend | AddonOcrBackend):
            backend.unload()


@operation("ocr.scanned_pages")
def scanned_pages(ctx: OpContext) -> list[int]:
    """Pages with (almost) no text that are mostly covered by images."""
    return [page.number for page in ctx.pages() if survey(page)[1]]


@operation("ocr.plan")
def plan(ctx: OpContext, pages: list[int] | None = None, *, force: bool = False) -> list[int]:
    """The pages ``ocr.run`` would recognize: the scanned ones when ``pages`` is None, otherwise
    those of ``pages`` without a text layer (all of them with ``force``). Blank pages are left
    out either way."""
    if pages is None:
        return scanned_pages(ctx)
    chosen = list(dict.fromkeys(pages))
    result = []
    for index in chosen:
        page = ctx.page(index)
        has_text, _scanned = survey(page)
        if (force or not has_text) and not _blank(page):
            result.append(index)
    return result


@operation("ocr.recognize")
def recognize(
    ctx: OpContext,
    page: int,
    *,
    language: str | None = None,
    dpi: int = DEFAULT_DPI,
    backend: str | None = None,
) -> list[tuple]:
    """The words on one page, as plain ``OcrWord`` tuples; the document doesn't change."""
    recognizer = get_backend(backend)
    language = check_language(recognizer, language)
    return [word.plain() for word in _recognize(recognizer, ctx.page(page), language, dpi)]


@operation("ocr.add_text_layer", mutates=True, label="Recognize text")
def add_text_layer(ctx: OpContext, words: dict[int, list]) -> dict[int, int]:
    """Give pages invisible text from recognized words (``OcrWord`` tuples by page index),
    replacing text layers this module added before. Returns the words written per page."""
    parsed = {int(index): [_parse_word(item) for item in items] for index, items in words.items()}
    layer = TextLayer(ctx.doc)
    counts = {index: layer.write(ctx.page(index), parsed[index]) for index in sorted(parsed)}
    if not any(counts.values()):
        raise EngineError("There are no recognized words to add")
    return counts


@operation("ocr.run", mutates=True, label="Recognize text")
def run(
    ctx: OpContext,
    pages: list[int] | None = None,
    *,
    language: str | None = None,
    dpi: int = DEFAULT_DPI,
    force: bool = False,
    backend: str | None = None,
) -> dict[int, int]:
    """Recognize the text of ``pages`` (None: the scanned pages) and add it as an invisible text
    layer. Pages that already have text are skipped unless ``force``. Returns the words added
    per page recognized."""
    recognizer = get_backend(backend)
    language = check_language(recognizer, language)
    targets = plan(ctx, pages, force=force)
    if not targets:
        raise EngineError(
            "No pages look scanned" if pages is None else "Those pages already have text"
        )
    layer = TextLayer(ctx.doc)
    counts = {}
    for index in targets:
        page = ctx.page(index)
        counts[index] = layer.write(page, _recognize(recognizer, page, language, dpi))
    if not any(counts.values()):
        raise EngineError("No text was found on the pages")
    return counts


# Page analysis


def survey(page: pymupdf.Page) -> tuple[bool, bool]:
    """Whether a page has a text layer worth keeping, and whether it looks scanned: (almost) no
    text on a page mostly covered by images."""
    flags = pymupdf.TEXT_PRESERVE_IMAGES | pymupdf.TEXT_MEDIABOX_CLIP
    bounds = page.rect * page.derotation_matrix  # text and image boxes are unrotated
    area = max(page.rect.get_area(), 1.0)
    images: list[pymupdf.Rect] = []
    characters, text_area = 0, 0.0
    for x0, y0, x1, y1, text, _number, kind in page.get_textpage(flags=flags).extractBLOCKS():
        box = pymupdf.Rect(x0, y0, x1, y1) & bounds
        if box.is_empty:
            continue
        if kind == 1:
            images.append(box)
            continue
        legible = sum(1 for c in text if not c.isspace() and c != "\ufffd")
        if legible:
            characters += legible
            text_area += box.get_area()
    mostly_images = _union_area(images) / area >= SCANNED_IMAGE_SHARE
    little_text = characters < MIN_TEXT_CHARS or (
        mostly_images and text_area / area < SCANNED_TEXT_SHARE
    )
    if little_text and _has_layer(page):  # recognized before, even if only a few words
        return True, False
    return not little_text, mostly_images and little_text


def _has_layer(page: pymupdf.Page) -> bool:
    return any(_is_layer(page.parent, xref) for xref in page.get_contents())


def _blank(page: pymupdf.Page) -> bool:
    """Nothing visible at all, so there is nothing to read."""
    if page.get_images() or page.get_text("text").strip():
        return False
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(0.25, 0.25), alpha=False, annots=False)
    return pixmap.is_unicolor


def _union_area(rects: list[pymupdf.Rect]) -> float:
    """The area covered by rectangles that may overlap."""
    if len(rects) > 200:  # tiles or strips: their sum is close enough, and fast
        return sum(r.get_area() for r in rects)
    area = 0.0
    edges = sorted({x for r in rects for x in (r.x0, r.x1)})
    for left, right in itertools.pairwise(edges):
        spans = sorted((r.y0, r.y1) for r in rects if r.x0 <= left and r.x1 >= right)
        covered, reach = 0.0, -math.inf
        for top, bottom in spans:
            if bottom > reach:
                covered += bottom - max(top, reach)
                reach = bottom
        area += covered * (right - left)
    return area


# Recognition


def _scale(page: pymupdf.Page, dpi: int) -> float:
    if not MIN_DPI <= dpi <= MAX_DPI:
        raise EngineError(f"The resolution must be {MIN_DPI} to {MAX_DPI} dpi, not {dpi}")
    area = max(page.rect.width * page.rect.height, 1.0)
    return min(dpi / 72, math.sqrt(MAX_PIXELS / area))


def _recognize(backend: Backend, page: pymupdf.Page, language: str, dpi: int) -> list[OcrWord]:
    _scale(page, dpi)  # validates dpi before any rendering
    try:
        return backend.recognize(page, language, dpi)
    except EngineError:
        raise
    except Exception as exc:
        log.warning("%s failed on page %d", backend.name, page.number + 1, exc_info=True)
        raise EngineError(
            f"{backend.name} couldn't read page {page.number + 1}: {exc or type(exc).__name__}"
        ) from None


def _rapidocr_words(result, scale: float) -> Iterator[OcrWord]:
    """Words from a RapidOCR result; ``scale`` is pixels per point of the image it read."""
    texts = getattr(result, "txts", None)
    boxes = getattr(result, "boxes", None)
    if not texts or boxes is None:
        return
    scores = getattr(result, "scores", None) or [None] * len(texts)
    per_line = getattr(result, "word_results", None) or ()
    if len(per_line) != len(texts):  # RapidOCR drops lines it couldn't split into words
        per_line = [()] * len(texts)
    lines = zip(boxes, texts, scores, per_line, strict=False)
    for line, (box, text, score, items) in enumerate(lines):
        words = _word_items(items)
        if not words:
            if str(text).strip():
                yield OcrWord(_bounds(box, scale), str(text).strip(), _confidence(score), line)
            continue
        spaces = _spaces_after(str(text), [word for word, _score, _box in words])
        for (word, confidence, quad), space in zip(words, spaces, strict=True):
            text_out = f"{word} " if space else word
            yield OcrWord(_bounds(quad, scale), text_out, _confidence(confidence), line)


def _word_items(items) -> list[tuple[str, object, object]]:
    """RapidOCR's (text, score, box) words of one line, or [] when they look different."""
    words = []
    for item in items or ():
        if not (isinstance(item, tuple | list) and len(item) == 3):
            return []
        text, score, box = item
        if box is None or not str(text).strip():
            continue
        words.append((str(text).strip(), score, box))
    return words


def _spaces_after(line: str, words: list[str]) -> list[bool]:
    """For each word of a line, whether whitespace follows it in the line's text (words of
    Chinese or Japanese text follow each other without spaces)."""
    spaces, position = [], 0
    for word in words:
        found = line.find(word, position)
        if found < 0:
            spaces.append(True)
            continue
        position = found + len(word)
        spaces.append(position < len(line) and line[position].isspace())
    if spaces:
        spaces[-1] = False
    return spaces


def _bounds(points, scale: float) -> Rect:
    xs = [float(point[0]) for point in points]
    ys = [float(point[1]) for point in points]
    return (min(xs) / scale, min(ys) / scale, max(xs) / scale, max(ys) / scale)


def _confidence(score) -> float | None:
    if score is None:
        return None
    return min(max(float(score), 0.0), 1.0)


def _parse_word(item) -> OcrWord:
    try:
        rect, text, confidence, line = item
        x0, y0, x1, y1 = (float(v) for v in rect)
        conf = None if confidence is None else float(confidence)
        return OcrWord((x0, y0, x1, y1), str(text), conf, int(line))
    except (TypeError, ValueError):
        raise EngineError("Recognized words must be (rect, text, confidence, line)") from None


# The invisible text layer


class TextLayer:
    """Writes recognized words onto pages of one document as invisible text, in one shared
    font that this creates on first use."""

    def __init__(self, doc: pymupdf.Document) -> None:
        self.doc = doc
        self._font = 0

    def write(self, page: pymupdf.Page, words: Iterable[OcrWord]) -> int:
        """Replace the page's previous layer from this module, if any, with ``words``.

        Each word becomes text the height of its box, stretched to its width. The page's own
        content is wrapped in "q … Q", so whatever graphics state it leaves can't misplace the
        words. Returns how many words were written (0 leaves the page alone)."""
        usable = [word for word in words if _usable(word)]
        if not usable:
            return 0
        doc = self.doc
        contents = page.get_contents()
        kept = [xref for xref in contents if not _is_layer(doc, xref)]
        if len(kept) < len(contents):
            _set_contents(doc, page, kept)
        name = self._font_resource(page)
        page.wrap_contents()  # balances unmatched q/Q of the existing content
        opening = _new_object(doc, "<<>>", b"\n" + LAYER_MARKER + b"\nq\n")
        text = b"\n" + LAYER_MARKER + b"\nQ\n" + _layer_content(page, usable, name)
        closing = _new_object(doc, "<<>>", text)
        _set_contents(doc, page, [opening, *page.get_contents(), closing])
        return len(usable)

    def _font_resource(self, page: pymupdf.Page) -> str:
        """Name the font in the page's resources (its own or the inherited ones)."""
        if not self._font:
            self._font = _font_objects(self.doc)
        doc = self.doc
        owner, path = _resources(doc, page)
        fonts = f"{path}/Font" if path else "Font"
        kind, value = doc.xref_get_key(owner, fonts)
        if kind == "xref":  # xref_set_key can't follow a path through an indirect object
            owner, fonts = int(value.split()[0]), ""
        number = 0
        while True:
            name = f"OCR{number}"
            key = f"{fonts}/{name}" if fonts else name
            kind, value = doc.xref_get_key(owner, key)
            if kind == "null":
                doc.xref_set_key(owner, key, f"{self._font} 0 R")
                return name
            if kind == "xref" and int(value.split()[0]) == self._font:
                return name
            number += 1


def _layer_content(page: pymupdf.Page, words: list[OcrWord], font: str) -> bytes:
    """A text object showing ``words`` invisibly (render mode 3) over their boxes."""
    to_pdf = _display_to_pdf(page)
    operators = ["BT", "3 Tr"]
    for index, word in enumerate(words):
        x0, y0, x1, y1 = word.rect
        size = (y1 - y0) / (ASCENT - DESCENT)
        codes = _codes(word.text.rstrip())
        placement = pymupdf.Matrix(1, 0, 0, -1, x0, y1 + DESCENT * size) * to_pdf
        stretch = 100 * (x1 - x0) / (len(codes) * ADVANCE * size)
        operators.append(
            f"/{font} {_number(size)} Tf {_number(stretch)} Tz "
            f"{' '.join(_number(v) for v in placement)} Tm <{''.join(codes)}> Tj"
        )
        following = words[index + 1] if index + 1 < len(words) else None
        if word.text[-1:].isspace() and following is not None and following.line == word.line:
            gap = max(following.rect[0] - x1, size / 100)
            operators.append(f"{_number(100 * gap / (ADVANCE * size))} Tz <0020> Tj")
    operators.append("ET\n")
    return "\n".join(operators).encode()


def _usable(word: OcrWord) -> bool:
    x0, y0, x1, y1 = word.rect
    if not all(math.isfinite(v) for v in word.rect):
        return False
    return x1 - x0 >= MIN_WORD_SIZE and y1 - y0 >= MIN_WORD_SIZE and bool(_codes(word.text))


def _codes(text: str) -> list[str]:
    """The text as 4-digit hex character codes (the font maps each code to that character);
    characters beyond the Basic Multilingual Plane and control characters are dropped."""
    return [
        f"{ord(c):04x}"
        for c in text.strip()
        if 0x20 <= ord(c) < 0x10000 and not 0xD800 <= ord(c) < 0xE000
    ]


def _number(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _display_to_pdf(page: pymupdf.Page) -> pymupdf.Matrix:
    """Displayed-page points to the PDF user space that content streams draw in."""
    media = page.mediabox
    crop = page.cropbox  # PyMuPDF counts its y down from the top of the media box
    visible = pymupdf.Rect(crop.x0, media.y1 - crop.y1, crop.x1, media.y1 - crop.y0) & media
    if visible.is_empty:
        visible = media
    return page.derotation_matrix * pymupdf.Matrix(1, 0, 0, -1, visible.x0, visible.y1)


def _is_layer(doc: pymupdf.Document, xref: int) -> bool:
    return (doc.xref_stream(xref) or b"").lstrip().startswith(LAYER_MARKER)


def _set_contents(doc: pymupdf.Document, page: pymupdf.Page, xrefs: list[int]) -> None:
    doc.xref_set_key(page.xref, "Contents", f"[{' '.join(f'{x} 0 R' for x in xrefs)}]")


def _resources(doc: pymupdf.Document, page: pymupdf.Page) -> tuple[int, str]:
    """Where the page's resource dictionary lives: (object, path within it). Resources inherited
    from the page tree are copied onto the page first (it renders the same), since some MuPDF
    functions only look at the page's own; a page without any gets an empty dictionary."""
    if doc.xref_get_key(page.xref, "Resources")[0] not in ("xref", "dict"):
        doc.xref_set_key(page.xref, "Resources", _inherited_resources(doc, page.xref) or "<<>>")
    kind, value = doc.xref_get_key(page.xref, "Resources")
    if kind == "xref":
        return int(value.split()[0]), ""
    return page.xref, "Resources"


def _inherited_resources(doc: pymupdf.Document, xref: int) -> str | None:
    """The resources a page inherits from its ancestors in the page tree, as PDF source."""
    seen = {xref}
    while True:
        kind, parent = doc.xref_get_key(xref, "Parent")
        if kind != "xref" or (xref := int(parent.split()[0])) in seen:  # a loop: broken file
            return None
        seen.add(xref)
        kind, value = doc.xref_get_key(xref, "Resources")
        if kind in ("xref", "dict"):
            return value


def _new_object(doc: pymupdf.Document, source: str, stream: bytes | None = None) -> int:
    xref = doc.get_new_xref()
    doc.update_object(xref, source)
    if stream is not None:
        doc.update_stream(xref, stream)
    return xref


def _font_objects(doc: pymupdf.Document) -> int:
    """Add the invisible font: a Type0 font whose character codes are Unicode values, all drawn
    with one empty glyph half an em wide. Returns the font's object number."""
    program = glyphless_font()
    file = _new_object(doc, "<<>>", program)
    doc.xref_set_key(file, "Length1", str(len(program)))
    descriptor = _new_object(
        doc,
        f"<</Type/FontDescriptor/FontName/{FONT_NAME}/Flags 5/FontBBox[0 -200 500 800]"
        f"/ItalicAngle 0/Ascent 800/Descent -200/CapHeight 800/StemV 80"
        f"/FontFile2 {file} 0 R>>",
    )
    glyphs = _new_object(doc, "<<>>", b"\x00\x01" * 65536)  # every code to glyph 1
    cid_font = _new_object(
        doc,
        f"<</Type/Font/Subtype/CIDFontType2/BaseFont/{FONT_NAME}"
        f"/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>"
        f"/FontDescriptor {descriptor} 0 R/DW 500/CIDToGIDMap {glyphs} 0 R>>",
    )
    to_unicode = _new_object(doc, "<<>>", _identity_cmap())
    return _new_object(
        doc,
        f"<</Type/Font/Subtype/Type0/BaseFont/{FONT_NAME}/Encoding/Identity-H"
        f"/DescendantFonts[{cid_font} 0 R]/ToUnicode {to_unicode} 0 R>>",
    )


def _identity_cmap() -> bytes:
    """A ToUnicode CMap mapping each two-byte code to the same Unicode value."""
    ranges = [f"<{h:02X}00> <{h:02X}FF> <{h:02X}00>" for h in range(256) if not 0xD8 <= h < 0xE0]
    blocks = "".join(
        f"{len(chunk)} beginbfrange\n" + "\n".join(chunk) + "\nendbfrange\n"
        for chunk in itertools.batched(ranges, 100)
    )
    return (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo <</Registry (Adobe) /Ordering (UCS) /Supplement 0>> def\n"
        "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        f"{blocks}endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode()


@functools.cache
def glyphless_font() -> bytes:
    """A TrueType font with two empty glyphs: 1,000 units per em, ascent 800, descent -200, and
    every glyph 500 units wide. Text in it shows nothing in any rendering mode."""
    ascent, descent, advance = 800, -200, 500
    name = FONT_NAME.encode("utf-16-be")
    tables = {
        b"OS/2": struct.pack(
            ">HhHHH10hh10s4L4sHHHhhhHH2LhhHHH",
            4, advance, 400, 5, 0, *[0] * 10, 0, bytes(10), 0, 0, 0, 0, b"NONE",
            0x40, 0x20, 0xFFFF, ascent, descent, 0, ascent, -descent, 1, 0, 0, 0, 0, 0x20, 1,
        ),
        # cmap: one format 4 subtable holding only the required final segment
        b"cmap": struct.pack(">4HL12H", 0, 1, 3, 1, 12, 4, 24, 0, 2, 2, 0, 0,
                             0xFFFF, 0, 0xFFFF, 1, 0),
        b"glyf": bytes(4),
        b"head": struct.pack(">4L2H2q4h2H3h", 0x10000, 0x10000, 0, 0x5F0F3CF5, 0x0B, 1000,
                             0, 0, 0, descent, advance, ascent, 0, 8, 2, 0, 0),
        b"hhea": struct.pack(">L3hH6h4hhH", 0x10000, ascent, descent, 0, advance,
                             0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 2),
        b"hmtx": struct.pack(">4h", advance, 0, advance, 0),
        b"loca": bytes(6),
        b"maxp": struct.pack(">L14H", 0x10000, 2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0),
        b"name": struct.pack(">3H", 0, 3, 42)
        + b"".join(struct.pack(">6H", 3, 1, 0x409, nid, len(name), 0) for nid in (1, 4, 6))
        + name,
        b"post": struct.pack(">LLhhLLLLL", 0x30000, 0, -100, 50, 1, 0, 0, 0, 0),
    }  # fmt: skip
    count = len(tables)
    power = 1 << (count.bit_length() - 1)
    header = struct.pack(">LHHHH", 0x10000, count, power * 16, power.bit_length() - 1,
                         (count - power) * 16)  # fmt: skip
    directory, body, head = b"", b"", 0
    offset = len(header) + 16 * count
    for tag, data in sorted(tables.items()):
        if tag == b"head":
            head = offset + len(body)
        directory += struct.pack(">4sLLL", tag, _checksum(data), offset + len(body), len(data))
        body += data + bytes(-len(data) % 4)
    font = bytearray(header + directory + body)
    font[head + 8 : head + 12] = struct.pack(">L", (0xB1B0AFBA - _checksum(font)) & 0xFFFFFFFF)
    return bytes(font)


def _checksum(data: bytes | bytearray) -> int:
    padded = bytes(data) + bytes(-len(data) % 4)
    return sum(struct.unpack(f">{len(padded) // 4}L", padded)) & 0xFFFFFFFF
