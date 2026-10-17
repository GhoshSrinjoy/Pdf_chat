import shutil

import pymupdf
import pytest

from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.engine.types import EditResult
from pdfchat.core.ops.attachments import Attachment

NOTES = b"attached notes"  # what tools/make_corpus.py embeds in embedded-file.pdf


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def copy(source, tmp_path) -> str:
    target = tmp_path / f"work-{source.name}"
    shutil.copy(source, target)
    return str(target)


def run(engine, doc_id, operation, **kwargs):
    return engine.run(doc_id, operation, kwargs)


def names(engine, doc_id) -> list[str]:
    return [a.name for a in run(engine, doc_id, "attachments.list") if a.page is None]


def test_list_document_and_annotation_attachments(engine, corpus):
    info = engine.open(str(corpus["embedded-file"]))
    document, on_page = run(engine, info.doc_id, "attachments.list")
    assert document == Attachment(
        name="notes.txt",
        filename="notes.txt",
        size=len(NOTES),
        description="Test notes",
        modified="D:20240101000000Z",
    )
    assert (on_page.filename, on_page.page, on_page.size) == ("notes.txt", 0, len(NOTES))
    assert on_page.xref > 0
    assert on_page.description == "Test notes"


def test_extract_by_name_or_by_annotation(engine, corpus):
    info = engine.open(str(corpus["embedded-file"]))
    document, on_page = run(engine, info.doc_id, "attachments.list")
    assert run(engine, info.doc_id, "attachments.extract", key=document.name) == NOTES
    extracted = run(
        engine, info.doc_id, "attachments.extract", page=on_page.page, xref=on_page.xref
    )
    assert extracted == NOTES
    with pytest.raises(EngineError, match="No attachment named"):
        run(engine, info.doc_id, "attachments.extract", key="missing.txt")
    with pytest.raises(EngineError, match="No file attachment"):
        run(engine, info.doc_id, "attachments.extract", page=0, xref=on_page.xref + 1000)


def test_documents_without_attachments_list_nothing(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    assert run(engine, info.doc_id, "attachments.list") == []


def test_add_picks_a_free_name_and_undo_removes_it(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    source = tmp_path / "report.csv"
    source.write_bytes(b"a,b\n1,2\n")
    result = run(engine, info.doc_id, "attachments.add", path=str(source), description="Data")
    assert isinstance(result, EditResult)
    assert result.state.undo_label == "Add attachment"
    added = result.value
    assert (added.name, added.filename, added.size, added.description) == (
        "report.csv",
        "report.csv",
        8,
        "Data",
    )
    assert added.modified.startswith("D:")
    second = run(engine, info.doc_id, "attachments.add", path=str(source)).value
    assert second.name == "report (2).csv"
    assert run(engine, info.doc_id, "attachments.extract", key=second.name) == source.read_bytes()
    engine.undo(info.doc_id)
    assert names(engine, info.doc_id) == ["report.csv"]
    engine.undo(info.doc_id)
    assert names(engine, info.doc_id) == []
    engine.redo(info.doc_id)
    assert names(engine, info.doc_id) == ["report.csv"]


def test_non_ascii_names_round_trip(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    source = tmp_path / "résumé 日本.txt"
    source.write_text("bonjour", encoding="utf-8")
    added = run(engine, info.doc_id, "attachments.add", path=str(source)).value
    assert added.name == added.filename == "résumé 日本.txt"
    assert run(engine, info.doc_id, "attachments.extract", key=added.name) == b"bonjour"
    again = run(engine, info.doc_id, "attachments.add", path=str(source)).value
    assert again.name == "résumé 日本 (2).txt"
    run(engine, info.doc_id, "attachments.delete", key=added.name)
    assert names(engine, info.doc_id) == [again.name]


def test_added_attachments_are_saved(engine, sample_pdf, tmp_path):
    path = copy(sample_pdf, tmp_path)
    info = engine.open(path)
    source = tmp_path / "notes.md"
    source.write_bytes(b"# Notes")
    run(engine, info.doc_id, "attachments.add", path=str(source))
    engine.save(info.doc_id)
    with pymupdf.open(path) as saved:
        assert saved.embfile_names() == ["notes.md"]
        assert saved.embfile_get(0) == b"# Notes"


def test_add_reports_unreadable_files(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    with pytest.raises(EngineError, match="Can't read"):
        run(engine, info.doc_id, "attachments.add", path=str(tmp_path / "missing.bin"))
    assert not engine.edit_state(info.doc_id).can_undo


def test_delete_either_kind_and_undo(engine, corpus, tmp_path):
    info = engine.open(copy(corpus["embedded-file"], tmp_path))
    document, on_page = run(engine, info.doc_id, "attachments.list")
    result = run(engine, info.doc_id, "attachments.delete", key=document.name)
    assert result.state.undo_label == "Delete attachment"
    assert run(engine, info.doc_id, "attachments.list") == [on_page]
    run(engine, info.doc_id, "attachments.delete", page=on_page.page, xref=on_page.xref)
    assert run(engine, info.doc_id, "attachments.list") == []
    engine.undo(info.doc_id)
    engine.undo(info.doc_id)
    restored = run(engine, info.doc_id, "attachments.list")
    assert [(a.name, a.page) for a in restored] == [("notes.txt", None), ("notes.txt", 0)]
    with pytest.raises(EngineError, match="No attachment named"):
        run(engine, info.doc_id, "attachments.delete", key="missing.txt")
