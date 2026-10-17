import pytest

from helpers import ink
from pdfchat.core.engine import (
    DocumentOpenError,
    EngineError,
    InvalidPassword,
    PasswordRequired,
)
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def test_open_reports_page_sizes_after_rotation(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    assert info.page_count == 3
    assert (info.pages[0].width, info.pages[0].height, info.pages[0].rotation) == (612, 792, 0)
    assert (info.pages[2].width, info.pages[2].height, info.pages[2].rotation) == (792, 612, 90)
    assert not info.password_protected
    assert not info.repaired


def test_render_scales_and_draws_content(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    image = engine.render(info.doc_id, 0, 2.0)
    assert (image.width, image.height) == (1224, 1584)
    assert image.stride == image.width * 3
    assert len(image.data) == image.stride * image.height
    assert ink(image.data) > 0.01


@pytest.mark.parametrize("index", [0, 2], ids=["upright", "rotated"])
def test_clip_matches_the_same_region_of_a_full_render(engine, sample_pdf, index):
    info = engine.open(str(sample_pdf))
    full = engine.render(info.doc_id, index, 1.0)
    part = engine.render(info.doc_id, index, 1.0, clip=(50, 60, 250, 210))
    assert (part.width, part.height) == (200, 150)
    for row in range(0, 150, 10):
        expected = full.data[(60 + row) * full.stride + 150 :][:600]
        assert part.data[row * part.stride :][:600] == expected


def test_page_text_and_outline(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    assert "Sample page 2" in engine.page_text(info.doc_id, 1)
    outline = [(item.level, item.title, item.page) for item in engine.outline(info.doc_id)]
    assert outline == [(1, "Intro", 0), (2, "Details", 1), (1, "End", 2)]


def test_caller_chosen_ids_and_close(engine, sample_pdf):
    assert engine.open(str(sample_pdf), doc_id=42).doc_id == 42
    assert engine.open(str(sample_pdf)).doc_id == 43
    engine.close(42)
    with pytest.raises(EngineError, match="No open document"):
        engine.page_text(42, 0)


def test_rejects_bad_render_requests(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    with pytest.raises(EngineError, match="out of range"):
        engine.render(info.doc_id, 3, 1.0)
    with pytest.raises(EngineError, match="scale"):
        engine.render(info.doc_id, 0, 0)
    with pytest.raises(EngineError, match="outside"):
        engine.render(info.doc_id, 0, 1.0, clip=(700, 900, 800, 1000))
    with pytest.raises(EngineError, match="too large"):
        engine.render(info.doc_id, 0, 60.0)


def test_unopenable_files(engine, tmp_path):
    (tmp_path / "garbage.pdf").write_bytes(b"This is not a PDF file")
    (tmp_path / "empty.pdf").write_bytes(b"")
    for name in ("missing.pdf", "garbage.pdf", "empty.pdf"):
        with pytest.raises(DocumentOpenError):
            engine.open(str(tmp_path / name))


def test_password_protected_documents(engine, encrypted_pdf):
    with pytest.raises(PasswordRequired):
        engine.open(str(encrypted_pdf))
    with pytest.raises(InvalidPassword):
        engine.open(str(encrypted_pdf), "wrong")
    info = engine.open(str(encrypted_pdf), "user-pw")
    assert info.password_protected
    assert "Secret content" in engine.page_text(info.doc_id, 0)


def test_corpus_files_behave_as_described(engine, corpus, corpus_manifest):
    problems = []
    for name, entry in corpus_manifest.items():
        expect = entry["expect"]
        path = str(corpus[name])
        if expect.get("opens") is False:
            try:
                engine.open(path)
                problems.append(f"{name}: opened but should not")
            except DocumentOpenError:
                pass
            continue
        try:
            info = engine.open(path, expect.get("password"))
            check_document(engine, info, expect, name, problems)
        except EngineError as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
    assert not problems, "\n".join(problems)


def check_document(engine, info, expect, name, problems):
    if "page_count" in expect and info.page_count != expect["page_count"]:
        problems.append(f"{name}: {info.page_count} pages, expected {expect['page_count']}")
    if "rotations" in expect and [p.rotation for p in info.pages] != expect["rotations"]:
        problems.append(f"{name}: rotations {[p.rotation for p in info.pages]}")
    if "page_sizes" in expect:
        sizes = [(round(p.width), round(p.height)) for p in info.pages]
        if sizes != [(round(w), round(h)) for w, h in expect["page_sizes"]]:
            problems.append(f"{name}: page sizes {sizes}")
    if "repaired" in expect and info.repaired != expect["repaired"]:
        problems.append(f"{name}: repaired={info.repaired}")
    if "toc_entries" in expect and len(engine.outline(info.doc_id)) != expect["toc_entries"]:
        problems.append(f"{name}: wrong number of outline entries")
    for index, snippet in expect.get("text_contains", []):
        if snippet not in engine.page_text(info.doc_id, index):
            problems.append(f"{name}: page {index} lacks {snippet!r}")
    if info.page_count:
        engine.render(info.doc_id, 0, 0.5)
    engine.close(info.doc_id)


def test_saving_again_after_more_edits_keeps_the_file_sound(engine, sample_pdf, tmp_path):
    import shutil

    import pymupdf

    path = tmp_path / "saved-twice.pdf"
    shutil.copy(sample_pdf, path)
    info = engine.open(str(path))
    for round_ in range(3):
        engine.run(
            info.doc_id,
            "annots.add",
            {"page": 0, "kind": "rect", "rect": (50, 50 + round_ * 60, 150, 90 + round_ * 60)},
        )
        engine.save(info.doc_id)
    with pymupdf.open(path) as saved:
        assert not saved.is_repaired, "the saved file should not need repairs"
        assert len(list(saved[0].annots())) == 3
    state = engine.undo(info.doc_id).state
    assert state.dirty and state.can_undo
    engine.save(info.doc_id)
    with pymupdf.open(path) as saved:
        assert not saved.is_repaired
        assert len(list(saved[0].annots())) == 2
