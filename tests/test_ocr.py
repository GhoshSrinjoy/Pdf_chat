"""Scan & OCR: scanned-page detection, the invisible text layer, recognizers and the panel."""

import json
import shutil
import sys
import time
from concurrent.futures import Future
from pathlib import Path

import pymupdf
import pytest
from PySide6.QtWidgets import QApplication, QLabel

import make_corpus
from pdfchat.core import addons
from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.engine.types import EditResult
from pdfchat.core.ops import ocr
from pdfchat.ui.addons import AddonsDialog
from pdfchat.ui.icons import ICONS
from pdfchat.ui.tools import discover
from pdfchat.ui.tools.ocr import OcrPanel, language_name

TIMEOUT_MS = 10_000
WORDS = [
    ocr.OcrWord((72, 100, 160, 122), "Invisible ", 0.98, 0),
    ocr.OcrWord((168, 100, 230, 122), "words", 0.97, 0),
    ocr.OcrWord((72, 140, 260, 154), "second line", 0.9, 1),
    ocr.OcrWord((72, 170, 130, 188), "Größe ", 0.9, 2),
    ocr.OcrWord((138, 170, 190, 188), "日本語", None, 2),
]


class FakeBackend:
    """A recognizer that "finds" WORDS on every page and records what it was asked."""

    id = "fake"
    name = "Fake"
    summary = "Fake on the CPU"
    detail = "Test double"
    accelerator = "cpu"
    default_language = "eng"

    def __init__(self) -> None:
        self.languages = ["eng", "deu"]
        self.calls: list[tuple[int, str, int]] = []

    def recognize(self, page: pymupdf.Page, language: str, dpi: int) -> list[ocr.OcrWord]:
        self.calls.append((page.number, language, dpi))
        return list(WORDS)


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


@pytest.fixture
def fake(monkeypatch) -> FakeBackend:
    backend = FakeBackend()
    monkeypatch.setattr(ocr, "_detected", None)
    monkeypatch.setattr(ocr, "detect_backends", lambda previous=(): ([backend], []))
    return backend


def run(engine, doc_id, name, **kwargs):
    return engine.run(doc_id, name, kwargs)


def open_copy(engine, source, tmp_path):
    target = tmp_path / f"work-{source.name}"
    shutil.copy(source, target)
    return engine.open(str(target))


def renders(engine, info) -> list[bytes]:
    return [engine.render(info.doc_id, page.index, 0.75).data for page in info.pages]


def changed_share(before: bytes, after: bytes) -> float:
    """Share of bytes that differ between two renders of the same size."""
    if before == after:
        return 0.0
    return sum(a != b for a, b in zip(before, after, strict=True)) / len(before)


def assert_words(engine, doc_id, page, expected, tolerance=0.5):
    """The page's selectable words are the expected ones, each over its box."""
    words = run(engine, doc_id, "text.words", page=page)
    assert [w.text for w in words] == [part for w in expected for part in w.text.split()]
    boxes = {w.text: w.rect for w in words}
    for word in expected:
        if " " not in word.text.strip():  # "second line" is one box holding two words
            assert boxes[word.text.strip()] == pytest.approx(word.rect, abs=tolerance)


# Finding scanned pages


def test_scanned_pages_are_image_pages_without_text(engine, corpus):
    scanned = engine.open(str(corpus["scanned-image-only"]))
    assert run(engine, scanned.doc_id, "ocr.scanned_pages") == [0, 1]
    assert run(engine, scanned.doc_id, "ocr.plan") == [0, 1]
    text = engine.open(str(corpus["text-basic"]))
    assert run(engine, text.doc_id, "ocr.scanned_pages") == []
    assert run(engine, text.doc_id, "ocr.plan", pages=[0, 1, 2]) == []
    assert run(engine, text.doc_id, "ocr.plan", pages=[2, 0, 2], force=True) == [2, 0]
    pictures = engine.open(str(corpus["images-alpha"]))  # an image, but most of the page is text
    assert run(engine, pictures.doc_id, "ocr.scanned_pages") == []


def test_a_scan_with_a_stamped_header_still_counts_as_scanned():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(page.rect, pixmap=pymupdf.Pixmap(pymupdf.csGRAY, (0, 0, 80, 100), False))
    page.insert_text((40, 20), "Case 1:23-cv-00123  Document 45  Filed 01/01/23  Page 1 of 9")
    doc.new_page()
    page, blank = doc[0], doc[1]  # adding a page invalidates earlier page objects
    assert ocr.survey(page) == (False, True)
    assert ocr.survey(blank) == (False, False)
    assert ocr._blank(blank) and not ocr._blank(page)


# The invisible text layer


def test_recognized_words_become_searchable_selectable_invisible_text(
    engine, corpus, tmp_path, fake
):
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    before = renders(engine, info)
    result = run(engine, info.doc_id, "ocr.run")
    assert isinstance(result, EditResult)
    assert result.value == {0: len(WORDS), 1: len(WORDS)}
    assert result.state.undo_label == "Recognize text" and result.state.dirty
    assert [call[0] for call in fake.calls] == [0, 1]
    assert {call[1:] for call in fake.calls} == {("eng", ocr.DEFAULT_DPI)}
    for page in (0, 1):
        assert_words(engine, info.doc_id, page, WORDS)
        assert "Invisible words\nsecond line\nGröße 日本語" in engine.page_text(info.doc_id, page)
    hits = run(engine, info.doc_id, "text.search", query="invisible words")
    assert [hit.page for hit in hits] == [0, 1]
    assert hits[0].rects[0] == pytest.approx((72, 100, 230, 122), abs=0.5)
    after = renders(engine, info)
    assert all(changed_share(b, a) < 0.001 for b, a in zip(before, after, strict=True))
    assert run(engine, info.doc_id, "ocr.scanned_pages") == []

    engine.undo(info.doc_id)
    assert run(engine, info.doc_id, "text.words", page=0) == []
    engine.redo(info.doc_id)
    assert len(run(engine, info.doc_id, "text.words", page=1)) == 6


def test_the_layer_survives_saving_and_reopening(engine, corpus, tmp_path, fake):
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    run(engine, info.doc_id, "ocr.run", pages=[1])
    saved = tmp_path / "saved.pdf"
    engine.save(info.doc_id, saved)
    with pymupdf.open(saved) as doc:
        assert doc[0].get_text().strip() == ""
        assert doc[1].search_for("Größe")
        font = next(f for f in doc.get_page_fonts(1) if f[3] == ocr.FONT_NAME)
        assert font[1] == "ttf" and font[2] == "Type0"


@pytest.mark.parametrize(
    "setup",
    [
        {"rotation": 90},
        {"rotation": 180},
        {"rotation": 270},
        {"mediabox": (-100, -50, 512, 742)},
        {"cropbox": (50, 30, 500, 700), "rotation": 90},
        {"cm": True},
    ],
    ids=["rotated-90", "rotated-180", "rotated-270", "media-offset", "cropped-rotated", "cm"],
)
def test_words_line_up_on_any_page_geometry(engine, tmp_path, setup):
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.draw_rect(pymupdf.Rect(60, 90, 300, 200), color=(0, 0, 1), fill=(0.8, 0.9, 1))
    if setup.get("cm"):  # content that scales everything after it and never restores
        xref = page.get_contents()[0]
        doc.update_stream(xref, doc.xref_stream(xref) + b"\n2 0 0 2 0 0 cm\n")
    if "mediabox" in setup:
        page.set_mediabox(pymupdf.Rect(setup["mediabox"]))
    if "cropbox" in setup:
        page.set_cropbox(pymupdf.Rect(setup["cropbox"]))
    page.set_rotation(setup.get("rotation", 0))
    path = tmp_path / "geometry.pdf"
    doc.save(path)
    info = engine.open(str(path))
    before = renders(engine, info)
    words = {0: [word.plain() for word in WORDS]}
    assert run(engine, info.doc_id, "ocr.add_text_layer", words=words).value == {0: 5}
    assert_words(engine, info.doc_id, 0, WORDS)
    assert changed_share(before[0], renders(engine, info)[0]) < 0.001


def test_shared_and_inherited_resources_keep_working():
    shared = pymupdf.open()  # two pages using one resource dictionary
    for _ in range(2):
        page = shared.new_page()
        page.insert_image(page.rect, pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 40, 40), False))
    resources = shared.xref_get_key(shared[0].xref, "Resources")[1]
    for page in shared:
        shared.xref_set_key(page.xref, "Resources", resources)
    inherited = pymupdf.open()  # one page whose resources sit on the page tree
    inherited.insert_pdf(shared, to_page=0)
    tree = int(inherited.xref_get_key(inherited.pdf_catalog(), "Pages")[1].split()[0])
    page = inherited[0]
    inherited.xref_set_key(tree, "Resources", inherited.xref_get_key(page.xref, "Resources")[1])
    inherited.xref_set_key(page.xref, "Resources", "null")
    for document in (shared, inherited):
        before = [p.get_pixmap(dpi=36).samples for p in document]
        assert ocr.TextLayer(document).write(document[0], WORDS) == len(WORDS)
        saved = pymupdf.open(stream=document.tobytes(garbage=3), filetype="pdf")
        assert [p.get_pixmap(dpi=36).samples for p in saved] == before
        assert "Invisible words" in saved[0].get_text()
        assert all(not p.get_text() for p in list(saved)[1:])


def test_redoing_a_page_replaces_its_earlier_layer(engine, corpus, tmp_path, fake):
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    run(engine, info.doc_id, "ocr.run")
    assert run(engine, info.doc_id, "ocr.plan", pages=[0]) == []
    with pytest.raises(EngineError, match="already have text"):
        run(engine, info.doc_id, "ocr.run", pages=[0])
    assert run(engine, info.doc_id, "ocr.run", pages=[0], force=True).value == {0: 5}
    assert engine.page_text(info.doc_id, 0).count("Invisible") == 1
    assert_words(engine, info.doc_id, 0, WORDS)


def test_specks_and_bad_input_are_rejected(engine, corpus, tmp_path, fake):
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    specks = {0: [((10, 10, 10.4, 10.4), "|", None, 0), ((20, 20, 20.3, 40), ":", None, 1)]}
    with pytest.raises(EngineError, match="no recognized words"):
        run(engine, info.doc_id, "ocr.add_text_layer", words=specks)
    with pytest.raises(EngineError, match="rect, text"):
        run(engine, info.doc_id, "ocr.add_text_layer", words={0: [("not a word",)]})
    with pytest.raises(EngineError, match="dpi"):
        run(engine, info.doc_id, "ocr.recognize", page=0, dpi=10)
    with pytest.raises(EngineError, match="language"):
        run(engine, info.doc_id, "ocr.recognize", page=0, language="fra")
    assert engine.edit_state(info.doc_id).undo_label is None


def test_recognize_returns_plain_words_without_changing_the_document(engine, corpus, fake):
    info = engine.open(str(corpus["scanned-image-only"]))
    words = run(engine, info.doc_id, "ocr.recognize", page=1, language="deu", dpi=150)
    assert words == [word.plain() for word in WORDS]
    assert all(type(word) is tuple and type(word[0]) is tuple for word in words)
    assert fake.calls == [(1, "deu", 150)]
    assert not engine.edit_state(info.doc_id).dirty


def test_glyphless_font_is_a_valid_font_without_visible_glyphs():
    font = pymupdf.Font(fontbuffer=ocr.glyphless_font())
    assert font.name == ocr.FONT_NAME
    assert font.glyph_count == 2
    assert font.ascender == pytest.approx(0.8) and font.descender == pytest.approx(-0.2)


# Recognizers


def test_status_lists_recognizers_with_their_languages(fake):
    status = ocr.status()
    assert status == {
        "backends": [
            {
                "id": "fake",
                "name": "Fake",
                "summary": "Fake on the CPU",
                "detail": "Test double",
                "accelerator": "cpu",
                "addon": False,
                "languages": ["eng", "deu"],
                "default_language": "eng",
            }
        ],
        "problems": [],
    }
    assert ocr.check_language(fake, None) == "eng"
    with pytest.raises(EngineError):
        ocr.check_language(fake, "eng+deu")  # only Tesseract combines languages


def test_status_without_any_recognizer(engine, corpus, monkeypatch):
    problem = "RapidOCR is installed but couldn't start: no runtime"
    monkeypatch.setattr(ocr, "_detected", None)
    monkeypatch.setattr(ocr, "detect_backends", lambda previous=(): ([], [problem]))
    assert ocr.status(refresh=True) == {"backends": [], "problems": [problem]}
    info = engine.open(str(corpus["scanned-image-only"]))
    with pytest.raises(EngineError, match="Tesseract"):
        run(engine, info.doc_id, "ocr.run")


def test_tesseract_data_is_found_through_tessdata_prefix(monkeypatch, tmp_path):
    for name in ("eng", "deu", "osd"):
        (tmp_path / f"{name}.traineddata").write_bytes(b"")
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    monkeypatch.setitem(sys.modules, "rapidocr", None)  # as if the ocr extra weren't installed
    assert ocr.find_tessdata() == str(tmp_path)
    found, problems = ocr.detect_backends()
    assert [backend.id for backend in found] == ["tesseract"] and problems == []
    tesseract = found[0]
    assert tesseract.languages == ["deu", "eng"] and tesseract.default_language == "eng"
    assert ocr.check_language(tesseract, "deu+eng") == "deu+eng"
    with pytest.raises(EngineError, match="'fra'"):
        ocr.check_language(tesseract, "eng+fra")


def test_rapidocr_words_keep_spaces_only_where_the_line_has_them():
    class Result:
        txts = ("Scanned page 1", "中文abc")
        boxes = (((0, 0), (300, 0), (300, 40), (0, 40)), ((0, 60), (90, 60), (90, 90), (0, 90)))
        scores = (0.99, 0.8)
        word_results = (
            (
                ("Scanned", 0.99, [[0, 0], [150, 0], [150, 40], [0, 40]]),
                ("page", 0.98, [[160, 0], [240, 0], [240, 40], [160, 40]]),
                ("1", 0.97, [[260, 0], [300, 0], [300, 40], [260, 40]]),
            ),
            (
                ("中", 0.8, [[0, 60], [30, 60], [30, 90], [0, 90]]),
                ("文", 0.8, [[30, 60], [60, 60], [60, 90], [30, 90]]),
                ("abc", 0.8, [[60, 60], [90, 60], [90, 90], [60, 90]]),
            ),
        )

    words = list(ocr._rapidocr_words(Result(), scale=2.0))
    assert [w.text for w in words] == ["Scanned ", "page ", "1", "中", "文", "abc"]
    assert words[0].rect == (0, 0, 75, 20) and words[0].line == 0 and words[3].line == 1
    Result.word_results = ()  # no word boxes: one word per line
    assert [w.text for w in ocr._rapidocr_words(Result(), scale=1.0)] == [
        "Scanned page 1",
        "中文abc",
    ]


def source_words(number: int) -> dict[str, pymupdf.Rect]:
    """Where the words of the corpus's "Scanned page N" were before it was rasterized."""
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 90), f"Scanned page {number}", fontsize=20)
    page.insert_textbox(pymupdf.Rect(72, 120, 540, 700), make_corpus.LOREM, fontsize=13)
    return {w[4]: pymupdf.Rect(w[:4]) for w in page.get_text("words")}


def check_real_recognition(engine, corpus, tmp_path, backend: str) -> float:
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    started = time.perf_counter()
    counts = run(engine, info.doc_id, "ocr.run", backend=backend).value
    seconds = time.perf_counter() - started
    assert set(counts) == {0, 1} and min(counts.values()) >= 60
    for number in (1, 2):
        text = " ".join(engine.page_text(info.doc_id, number - 1).split())
        assert f"Scanned page {number}" in text
        assert "Lorem ipsum dolor sit amet" in text and "laborum" in text
        words = {w.text: w.rect for w in run(engine, info.doc_id, "text.words", page=number - 1)}
        for word, truth in source_words(number).items():
            if word in ("Scanned", "consectetur", "laborum."):  # selections match the glyphs
                x0, y0, x1, y1 = words[word]
                assert abs(x0 - truth.x0) < 5 and abs(x1 - truth.x1) < 8
                assert abs((y0 + y1) / 2 - (truth.y0 + truth.y1) / 2) < 4
    assert [hit.page for hit in run(engine, info.doc_id, "text.search", query="laborum")] == [0, 1]
    return seconds / 2


def test_rapidocr_reads_the_scanned_corpus(engine, corpus, tmp_path, monkeypatch):
    pytest.importorskip("rapidocr")
    monkeypatch.setattr(ocr, "_detected", None)
    status = ocr.status()
    if "rapidocr" not in [b["id"] for b in status["backends"]]:
        pytest.skip(f"RapidOCR can't run here: {status['problems']}")
    assert check_real_recognition(engine, corpus, tmp_path, "rapidocr") < 30
    rapidocr = ocr.get_backend("rapidocr")
    assert rapidocr._engine is not None
    engine.run(None, "ocr.release", {})  # the panel does this when it closes
    assert rapidocr._engine is None


def test_tesseract_reads_the_scanned_corpus(engine, corpus, tmp_path, monkeypatch):
    tessdata = ocr.find_tessdata()
    if not tessdata or "eng" not in ocr.tesseract_languages(tessdata):
        pytest.skip("Tesseract with English language data isn't installed")
    monkeypatch.setattr(ocr, "_detected", None)
    assert check_real_recognition(engine, corpus, tmp_path, "tesseract") < 30


# The panel


class FakeEngine:
    """EngineClient's interface over an in-process engine; requests named in ``hold`` wait
    until ``release()``."""

    def __init__(self, engine: PyMuPDFEngine) -> None:
        self.engine = engine
        self.requests: list[tuple[str, dict]] = []
        self.hold: set[str] = set()
        self.held: list[tuple[Future, str, int | None, dict]] = []

    def run(self, doc_id, name, **kwargs) -> Future:
        self.requests.append((name, kwargs))
        future: Future = Future()
        if name in self.hold:
            self.held.append((future, name, doc_id, kwargs))
        else:
            self._answer(future, doc_id, name, kwargs)
        return future

    def release(self) -> None:
        held, self.held = self.held, []
        for future, name, doc_id, kwargs in held:
            self._answer(future, doc_id, name, kwargs)

    def names(self) -> list[str]:
        return [name for name, _kwargs in self.requests]

    def _answer(self, future, doc_id, name, kwargs) -> None:
        try:
            future.set_result(self.engine.run(doc_id, name, kwargs))
        except EngineError as exc:
            future.set_exception(exc)


class FakeHost:
    def __init__(self, engine: PyMuPDFEngine, info) -> None:
        self.engine = FakeEngine(engine)
        self.info = info
        self.edits: list[Future] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return 1

    def go_to_page(self, index: int) -> None:
        pass

    def apply_edit(self, future: Future) -> None:
        self.edits.append(future)

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


@pytest.fixture
def scanned_host(engine, corpus, tmp_path):
    return FakeHost(engine, open_copy(engine, corpus["scanned-image-only"], tmp_path))


def make_panel(qtbot, host) -> OcrPanel:
    panel = OcrPanel(host)
    qtbot.addWidget(panel)
    panel.document_changed(host.document())
    panel.show()
    shown = lambda: panel.controls.isVisible() or panel.setup_card.isVisible()  # noqa: E731
    qtbot.waitUntil(shown, timeout=TIMEOUT_MS)
    return panel


def test_tool_is_listed_under_create_and_convert():
    spec = next(spec for spec in discover() if spec.id == "ocr")
    assert (spec.title, spec.category, spec.icon) == ("Scan & OCR", "Create & convert", "ocr")
    assert spec.icon in ICONS and spec.panel is OcrPanel


def test_panel_recognizes_the_scanned_pages(qtbot, scanned_host, corpus, fake):
    host = scanned_host
    panel = make_panel(qtbot, host)
    qtbot.waitUntil(lambda: panel.mode_hint.text() == "2 of 2 pages look scanned.")
    assert not panel.engine_combo.isVisible()  # only one recognizer
    names = [panel.language_combo.itemText(i) for i in range(panel.language_combo.count())]
    assert names == ["English", "German"]
    assert panel.engine_note.text() == "Text recognition by Fake on the CPU, on this computer."
    assert panel.engine_installer.isVisible()  # RapidOCR is offered next to other engines
    assert panel.controls.isAncestorOf(panel.engine_installer)

    panel.recognize_button.click()
    qtbot.waitUntil(panel.result_card.isVisible, timeout=TIMEOUT_MS)
    summary = "10 words recognized on 2 pages — the document is now searchable"
    assert panel.result_label.text() == summary and host.messages == [summary]
    language = panel.language_combo.currentData()
    assert [call[:2] for call in fake.calls] == [(0, language), (1, language)]
    assert host.engine.names().count("ocr.recognize") == 2
    assert len(host.edits) == 1 and host.edits[0].result().value == {0: 5, 1: 5}
    assert panel.recognize_button.isVisible() and not panel.progress.isVisible()
    hits = host.engine.engine.run(host.info.doc_id, "text.search", {"query": "Größe"})
    assert [hit.page for hit in hits] == [0, 1]
    qtbot.waitUntil(lambda: panel.mode_hint.text() == "No pages look scanned.")
    panel.document_changed(host.engine.engine.open(str(corpus["text-basic"])))
    assert not panel.result_card.isVisible()  # the result was about the other document


def test_panel_cancel_keeps_the_document_unchanged(qtbot, scanned_host, fake):
    host = scanned_host
    panel = make_panel(qtbot, host)
    host.engine.hold = {"ocr.recognize"}
    panel.recognize_button.click()
    qtbot.waitUntil(lambda: len(host.engine.held) == 1, timeout=TIMEOUT_MS)
    assert panel.progress.isVisible() and panel.cancel_button.isEnabled()
    assert panel.progress_label.text() == "Recognizing page 1 (1 of 2)…"
    panel.cancel_button.click()
    host.engine.release()
    qtbot.wait(50)
    assert panel.message.text() == "Cancelled. No changes were made."
    assert panel.recognize_button.isVisible() and not panel.progress.isVisible()
    assert host.engine.names().count("ocr.recognize") == 1
    assert "ocr.add_text_layer" not in host.engine.names() and host.edits == []
    assert not host.engine.engine.edit_state(host.info.doc_id).dirty
    panel.deactivated()  # leaving the tool frees the recognizer's memory
    assert host.engine.names()[-1] == "ocr.release"


def test_panel_stops_when_the_document_changes(qtbot, scanned_host, corpus, fake):
    host = scanned_host
    panel = make_panel(qtbot, host)
    host.engine.hold = {"ocr.recognize"}
    panel.recognize_button.click()
    qtbot.waitUntil(lambda: len(host.engine.held) == 1, timeout=TIMEOUT_MS)
    host.info = host.engine.engine.open(str(corpus["text-basic"]))
    panel.document_changed(host.info)
    host.engine.release()
    qtbot.wait(50)
    assert panel.message.text().startswith("Stopped because the document changed")
    assert host.edits == []


def test_panel_skips_pages_that_already_have_text(qtbot, engine, corpus, fake):
    host = FakeHost(engine, engine.open(str(corpus["text-basic"])))
    panel = make_panel(qtbot, host)
    panel.select_mode(2)  # the current page
    assert panel.force_check.isVisible()
    panel.recognize_button.click()
    qtbot.waitUntil(panel.message.isVisible, timeout=TIMEOUT_MS)
    assert panel.message.text().startswith("This page already has text")
    assert fake.calls == [] and host.edits == []


def test_panel_explains_how_to_install_a_recognizer(qtbot, scanned_host, monkeypatch):
    found: list = []
    monkeypatch.setattr(ocr, "_detected", None)
    monkeypatch.setattr(ocr, "detect_backends", lambda previous=(): (list(found), []))
    panel = make_panel(qtbot, scanned_host)
    assert panel.setup_card.isVisible() and not panel.controls.isVisible()
    text = " ".join(label.text() for label in panel.setup_card.findChildren(QLabel))
    assert "https://github.com/UB-Mannheim/tesseract/wiki" in text
    assert "brew install tesseract" in text and "sudo apt install tesseract-ocr" in text

    found.append(FakeBackend())
    panel.check_again.click()
    qtbot.waitUntil(panel.controls.isVisible, timeout=TIMEOUT_MS)
    assert not panel.setup_card.isVisible()


class FakeAddonBackend(FakeBackend):
    id = "rapidocr"
    name = "RapidOCR"
    summary = "RapidOCR on your graphics card (DirectML)"
    accelerator = "directml"


def test_panel_offers_the_engine_and_uses_it_once_installed(qtbot, scanned_host, monkeypatch):
    monkeypatch.setattr(
        addons, "this_machine", lambda: addons.Machine("Windows", "x86_64", ("GPU",))
    )
    found: list = []
    monkeypatch.setattr(ocr, "_detected", None)
    monkeypatch.setattr(ocr, "detect_backends", lambda previous=(): (list(found), []))

    def install(addon_id, preference="auto", *, progress=None, cancel=None, **_):
        progress(addons.Progress("Downloading the engine…", 0.5))
        found.append(FakeAddonBackend())  # what the engine finds once the add-on is there
        return {"id": addon_id}

    monkeypatch.setattr(addons, "install", install)
    panel = make_panel(qtbot, scanned_host)
    installer = panel.engine_installer
    assert installer.isVisible() and panel.setup_card.isVisible()
    assert installer.title.text() == "Get the text recognition engine (about 170 MB)"
    assert installer.status.text() == "Runs on your graphics card (DirectML)."
    assert "Or use Tesseract" in [label.text() for label in panel.setup_card.findChildren(QLabel)]
    installer.install_button.click()
    qtbot.waitUntil(panel.controls.isVisible, timeout=TIMEOUT_MS)
    assert not installer.isVisible() and not panel.setup_card.isVisible()
    assert panel.engine_note.text() == (
        "Text recognition by RapidOCR on your graphics card (DirectML), on this computer."
    )
    panel.addons_button.click()  # manage it later in the Add-ons dialog
    dialog = next(w for w in QApplication.topLevelWidgets() if isinstance(w, AddonsDialog))
    qtbot.waitExposed(dialog)
    assert list(dialog.installers) == ["ocr"]
    dialog.reject()


FAKE_HELPER = """
import sys
from pdfchat.core.ocr_helper import _protocol_streams, read_message, write_message

BOX = [[10, 10], [110, 10], [110, 30], [10, 30]]
WORDS = [["Hello", 0.9, [[10, 10], [50, 10], [50, 30], [10, 30]]],
         ["world", 0.8, [[60, 10], [110, 10], [110, 30], [60, 30]]]]
requests, replies = _protocol_streams()
while (message := read_message(requests)) is not None:
    header, payload = message
    if header["op"] == "recognize" and header["language"] == "de":
        print("boom: the graphics device was lost", file=sys.stderr, flush=True)
        sys.exit(3)
    reply = {"ok": True}
    if header["op"] == "recognize":
        assert len(payload) == header["width"] * header["height"]
        reply.update(txts=["Hello world"], boxes=[BOX], scores=[0.9], words=[WORDS])
    write_message(replies, reply)
"""


@pytest.fixture
def addon(monkeypatch, tmp_path):
    """The OCR add-on as if installed, with a stand-in helper running in this Python."""
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path / "data"))
    folder = addons.addon_dir("ocr")
    folder.mkdir(parents=True)
    manifest = {
        "id": "ocr",
        "requested": "auto",
        "accelerator": "directml",
        "summary": "RapidOCR on your graphics card (DirectML)",
        "note": "",
        "languages": ["en", "de"],
    }
    (folder / addons.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    helper = folder / "fake_helper.py"
    helper.write_text(FAKE_HELPER, encoding="utf-8")
    monkeypatch.setattr(addons, "env_python", lambda folder: Path(sys.executable))
    monkeypatch.setattr(addons, "write_helper", lambda folder: helper)
    monkeypatch.setattr(ocr, "_detected", None)
    yield manifest
    ocr.release()


def test_the_addon_engine_is_preferred_and_runs_in_its_helper(engine, corpus, tmp_path, addon):
    first = ocr.status(refresh=True)["backends"][0]
    assert (first["id"], first["accelerator"], first["addon"]) == ("rapidocr", "directml", True)
    assert first["summary"] == "RapidOCR on your graphics card (DirectML)"
    info = open_copy(engine, corpus["scanned-image-only"], tmp_path)
    assert run(engine, info.doc_id, "ocr.run", pages=[0]).value == {0: 2}
    words = run(engine, info.doc_id, "text.words", page=0)
    scale = ocr.RAPIDOCR_MAX_SIDE / 792  # pixels per point of the image the helper got
    assert [w.text for w in words] == ["Hello", "world"]
    assert words[0].rect == pytest.approx((10 / scale, 10 / scale, 50 / scale, 30 / scale), abs=0.5)
    backend = ocr.get_backend()
    assert backend._helper is not None and backend._helper.running()
    engine.run(None, "ocr.release", {})  # what the panel does when it closes
    assert backend._helper is None


def test_a_failing_helper_reports_what_went_wrong(engine, corpus, addon):
    info = engine.open(str(corpus["scanned-image-only"]))
    with pytest.raises(EngineError, match="boom: the graphics device was lost"):
        run(engine, info.doc_id, "ocr.recognize", page=0, language="de")
    assert len(run(engine, info.doc_id, "ocr.recognize", page=0, language="en")) == 2


def test_language_names_cover_recognizer_codes():
    assert language_name("deu") == language_name("de") == "German"
    assert language_name("ch") == "Chinese (Simplified)"
    assert language_name("chi_tra") == "Chinese (Traditional)"
    assert language_name("kor_vert") == "Korean (vertical)"
    assert language_name("xx-unknown") == "xx-unknown"
