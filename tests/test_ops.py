import csv
import hashlib
import os
import shutil

import pymupdf
import pytest

from helpers import ink
from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.engine.types import EditResult


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def copy(source, tmp_path, name: str | None = None) -> str:
    target = tmp_path / (name or f"work-{source.name}")
    shutil.copy(source, target)
    return str(target)


def run(engine, doc_id, name, **kwargs):
    return engine.run(doc_id, name, kwargs)


def test_words_use_displayed_coordinates_on_rotated_pages(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    for page in (0, 2):  # page 3 is rotated 90 degrees
        words = run(engine, info.doc_id, "text.words", page=page)
        word = next(w for w in words if w.text == "Sample")
        x0, y0, x1, y1 = word.rect
        assert 0 <= x0 < x1 <= info.pages[page].width
        assert 0 <= y0 < y1 <= info.pages[page].height
        assert ink(engine.render(info.doc_id, page, 2.0, clip=word.rect).data) > 0.05


def test_links_follow_pages_and_uris_but_block_launch_actions(engine, corpus):
    info = engine.open(str(corpus["outline-links"]))
    kinds = {link.kind for link in run(engine, info.doc_id, "text.links", page=0)}
    assert {"page", "uri"} <= kinds
    risky = engine.open(str(corpus["launch-action"]))
    links = run(engine, risky.doc_id, "text.links", page=0)
    assert links and all(link.kind == "blocked" for link in links)


def test_search_finds_every_page_with_context(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    hits = run(engine, info.doc_id, "text.search", query="sample page")
    assert [hit.page for hit in hits] == [0, 1, 2]
    assert "Sample page 2" in hits[1].context
    assert run(engine, info.doc_id, "text.search", query="  ") == []


def test_highlight_undo_and_redo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    word = run(engine, info.doc_id, "text.words", page=0)[0]
    result = run(engine, info.doc_id, "annots.add", page=0, kind="highlight", rects=[word.rect])
    assert isinstance(result, EditResult)
    assert result.value.kind == "Highlight"
    assert result.state.dirty and result.state.undo_label == "Add annotation"
    assert len(run(engine, info.doc_id, "annots.list", page=0)) == 1
    assert engine.undo(info.doc_id).state.can_redo
    assert run(engine, info.doc_id, "annots.list", page=0) == []
    state = engine.redo(info.doc_id).state
    assert len(run(engine, info.doc_id, "annots.list", page=0)) == 1
    assert state.can_undo and not state.can_redo


@pytest.mark.parametrize(
    ("kind", "args"),
    [
        ("note", {"point": (100, 100), "text": "Check this"}),
        ("freetext", {"rect": (100, 300, 300, 340), "text": "Typed text"}),
        ("ink", {"strokes": [[(100, 400), (150, 420), (200, 400)]], "color": (0, 0, 1)}),
        ("rect", {"rect": (100, 450, 200, 500), "color": (1, 0, 0), "width": 2}),
        ("ellipse", {"rect": (220, 450, 320, 500)}),
        ("arrow", {"point": (100, 520), "end": (250, 580)}),
        ("stamp", {"rect": (300, 100, 500, 160), "stamp": 13}),
    ],
)
def test_annotation_kinds_on_upright_and_rotated_pages(engine, sample_pdf, tmp_path, kind, args):
    info = engine.open(copy(sample_pdf, tmp_path))
    for page in (0, 2):
        annotation = run(engine, info.doc_id, "annots.add", page=page, kind=kind, **args).value
        x0, y0, x1, y1 = annotation.rect
        assert -1 <= x0 <= x1 <= info.pages[page].width + 1
        assert -1 <= y0 <= y1 <= info.pages[page].height + 1


def test_image_stamp_places_a_signature(engine, sample_pdf, tmp_path):
    signature = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 40), True)
    signature.set_rect(signature.irect, (20, 20, 120, 255))
    info = engine.open(copy(sample_pdf, tmp_path))
    stamp = run(
        engine,
        info.doc_id,
        "annots.add",
        page=0,
        kind="stamp",
        rect=(300, 600, 480, 660),
        image=signature.tobytes("png"),
    ).value
    assert stamp.kind == "Stamp"
    assert ink(engine.render(info.doc_id, 0, 1.0, clip=stamp.rect).data) > 0.3


def test_move_and_edit_a_note_then_undo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    note = run(engine, info.doc_id, "annots.add", page=0, kind="note", point=(100, 100), text="hi")
    original = note.value
    moved = run(
        engine,
        info.doc_id,
        "annots.update",
        page=0,
        xref=original.xref,
        rect=(300, 300, 320, 320),
        contents="changed",
    ).value
    assert moved.rect[0] == pytest.approx(300, abs=1)
    assert moved.contents == "changed"
    engine.undo(info.doc_id)
    back = run(engine, info.doc_id, "annots.list", page=0)[0]
    assert back.rect[0] == pytest.approx(original.rect[0], abs=1)
    assert back.contents == "hi"
    word = run(engine, info.doc_id, "text.words", page=0)[0]
    mark = run(engine, info.doc_id, "annots.add", page=0, kind="underline", rects=[word.rect])
    with pytest.raises(EngineError, match="can't be moved"):
        run(engine, info.doc_id, "annots.update", page=0, xref=mark.value.xref, rect=(0, 0, 9, 9))


def test_delete_annotation_and_undo_restores_it(engine, corpus, tmp_path):
    info = engine.open(copy(corpus["annotations"], tmp_path))
    before = run(engine, info.doc_id, "annots.list")
    assert len(before) >= 5
    run(engine, info.doc_id, "annots.delete", page=before[0].page, xref=before[0].xref)
    assert len(run(engine, info.doc_id, "annots.list")) == len(before) - 1
    engine.undo(info.doc_id)
    assert [a.xref for a in run(engine, info.doc_id, "annots.list")] == [a.xref for a in before]


def test_fill_form_fields_and_undo(engine, corpus, tmp_path):
    info = engine.open(copy(corpus["form-fields"], tmp_path))
    fields = {f.name: f for f in run(engine, info.doc_id, "forms.fields")}
    assert {"name", "agree", "country"} <= set(fields)
    name, agree = fields["name"], fields["agree"]
    run(engine, info.doc_id, "forms.set", page=name.page, xref=name.xref, value="Ada Lovelace")
    toggled = "Off" if agree.value == agree.on_value else agree.on_value
    run(engine, info.doc_id, "forms.set", page=agree.page, xref=agree.xref, value=toggled)
    now = {f.name: f for f in run(engine, info.doc_id, "forms.fields")}
    assert now["name"].value == "Ada Lovelace"
    assert now["agree"].value == toggled
    engine.undo(info.doc_id)
    assert {f.name: f for f in run(engine, info.doc_id, "forms.fields")}[
        "agree"
    ].value == agree.value


def test_page_operations_and_their_undo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    rotated = run(engine, info.doc_id, "pages.rotate", indexes=[0], degrees=90)
    assert (rotated.pages[0].rotation, rotated.pages[0].width) == (90, 792)
    run(engine, info.doc_id, "pages.move", index=0, to=2)
    assert "Sample page 1" in engine.page_text(info.doc_id, 2)
    engine.undo(info.doc_id)
    assert "Sample page 1" in engine.page_text(info.doc_id, 0)
    assert len(run(engine, info.doc_id, "pages.delete", indexes=[1]).pages) == 2
    assert len(engine.undo(info.doc_id).pages) == 3
    inserted = run(engine, info.doc_id, "pages.insert_file", path=str(sample_pdf), at=1)
    assert (inserted.value, len(inserted.pages)) == (3, 6)
    assert "Sample page 1" in engine.page_text(info.doc_id, 1)
    assert len(engine.undo(info.doc_id).pages) == 3
    assert len(run(engine, info.doc_id, "pages.insert_blank", at=0).pages) == 4
    with pytest.raises(EngineError, match="at least one page"):
        run(engine, info.doc_id, "pages.delete", indexes=[0, 1, 2, 3])
    out = tmp_path / "extract.pdf"
    run(engine, info.doc_id, "pages.extract", indexes=[3, 1], path=str(out))
    with pymupdf.open(out) as extracted:
        assert extracted.page_count == 2


def test_images_extract_in_original_format(engine, corpus, corpus_manifest):
    info = engine.open(str(corpus["images-cmyk-jpeg"]))
    images = run(engine, info.doc_id, "images.list")
    digests = {
        hashlib.sha256(run(engine, info.doc_id, "images.extract", xref=i.xref)[0]).hexdigest()
        for i in images
    }
    assert corpus_manifest["images-cmyk-jpeg"]["expect"]["jpeg_sha256"] in digests
    alpha = engine.open(str(corpus["images-alpha"]))
    image = run(engine, alpha.doc_id, "images.list")[0]
    data, extension = run(engine, alpha.doc_id, "images.extract", xref=image.xref)
    assert extension == "png"
    assert pymupdf.Pixmap(data).alpha


def test_find_ruled_table_matches_expected_cells(engine, corpus, corpus_manifest):
    info = engine.open(str(corpus["table-ruled"]))
    tables = run(engine, info.doc_id, "tables.find", page=0)
    expected_csv = corpus["table-ruled"].with_name(corpus_manifest["table-ruled"]["expect"]["csv"])
    with open(expected_csv, newline="", encoding="utf-8") as handle:
        expected = list(csv.reader(handle))
    assert [list(row) for row in tables[0].rows] == expected


def test_save_in_place_is_incremental_and_keeps_history(engine, sample_pdf, tmp_path):
    path = copy(sample_pdf, tmp_path)
    info = engine.open(path)
    run(engine, info.doc_id, "annots.add", page=0, kind="note", point=(50, 50), text="saved")
    size_before = os.path.getsize(path)
    result = engine.save(info.doc_id)
    assert result.value == os.path.abspath(path)
    assert not result.state.dirty and result.state.can_undo
    assert os.path.getsize(path) > size_before
    with pymupdf.open(path) as reopened:
        assert [a.info["content"] for a in reopened[0].annots()] == ["saved"]


def test_save_as_after_a_snapshot_undo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    run(engine, info.doc_id, "pages.delete", indexes=[2])
    engine.undo(info.doc_id)  # restored from a snapshot, so the document now lives in memory
    run(engine, info.doc_id, "pages.delete", indexes=[0])
    out = tmp_path / "copy.pdf"
    assert engine.save(info.doc_id, out).value == str(out)
    run(engine, info.doc_id, "annots.add", page=0, kind="note", point=(50, 50))
    engine.save(info.doc_id)  # saving in place now writes copy.pdf
    with pymupdf.open(out) as saved:
        assert saved.page_count == 2
        assert len(list(saved[0].annots())) == 1


def test_encrypted_document_stays_encrypted_after_a_full_save(engine, encrypted_pdf, tmp_path):
    info = engine.open(copy(encrypted_pdf, tmp_path), "user-pw")
    run(engine, info.doc_id, "pages.insert_blank")
    out = tmp_path / "encrypted-copy.pdf"
    engine.save(info.doc_id, out)
    with pymupdf.open(out) as saved:
        assert saved.needs_pass
        assert saved.authenticate("user-pw")


def test_unknown_operations_and_empty_history_are_errors(engine, sample_pdf):
    info = engine.open(str(sample_pdf))
    with pytest.raises(EngineError, match="Unknown operation"):
        run(engine, info.doc_id, "nope.nothing")
    with pytest.raises(EngineError, match="Nothing to undo"):
        engine.undo(info.doc_id)


def test_edit_text_in_place_keeps_the_rest_and_undoes(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    blocks = run(engine, info.doc_id, "content.text_blocks", page=0)
    block = next(b for b in blocks if "Sample page 1" in b.text)
    assert block.font_size == pytest.approx(20, abs=0.5)
    run(
        engine,
        info.doc_id,
        "content.replace_text",
        page=0,
        rect=block.rect,
        text="Edited heading",
        font_size=block.font_size,
        font=block.font,
    )
    text = engine.page_text(info.doc_id, 0)
    assert "Edited heading" in text and "Sample page 1" not in text
    assert ink(engine.render(info.doc_id, 0, 1.0, clip=(80, 110, 260, 190)).data) > 0.3  # box stays
    engine.undo(info.doc_id)
    assert "Sample page 1" in engine.page_text(info.doc_id, 0)
