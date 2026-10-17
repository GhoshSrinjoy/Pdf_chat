import os
import shutil
import struct

import pymupdf
import pytest

from pdfchat.core.engine import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def copy(source, tmp_path) -> str:
    target = tmp_path / f"work-{source.name}"
    shutil.copy(source, target)
    return str(target)


def run(engine, doc_id, op, **kwargs):
    return engine.run(doc_id, op, kwargs)


def texts(engine, doc_id) -> list[str]:
    return [engine.page_text(doc_id, i).split("\n")[0] for i in range(len(engine.pages(doc_id)))]


def write_png(path, size=(300, 200), color=(200, 30, 30), dpi=None) -> str:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, *size), False)
    pixmap.set_rect(pixmap.irect, color)
    if dpi:
        pixmap.set_dpi(dpi, dpi)
    pixmap.save(str(path))
    return str(path)


def write_tiff(path, frames) -> str:
    """An uncompressed RGB TIFF with one page per (width, height, color) frame."""
    out = bytearray(b"II*\x00\x00\x00\x00\x00")
    next_ifd = 4
    for width, height, color in frames:
        pixels = bytes(color) * (width * height)
        data = len(out)
        out += pixels + b"\x00" * (len(pixels) % 2)
        bits = len(out)
        out += struct.pack("<3H", 8, 8, 8)
        short, long = 3, 4
        entries = [
            (256, short, 1, width), (257, short, 1, height), (258, short, 3, bits),
            (259, short, 1, 1), (262, short, 1, 2), (273, long, 1, data), (277, short, 1, 3),
            (278, short, 1, height), (279, long, 1, len(pixels)),
        ]  # fmt: skip
        struct.pack_into("<I", out, next_ifd, len(out))
        out += struct.pack("<H", len(entries))
        for tag, kind, count, value in entries:
            layout = "<HHII" if kind == long else "<HHIHH"
            out += struct.pack(layout, tag, kind, count, value, *([] if kind == long else [0]))
        next_ifd = len(out)
        out += b"\x00\x00\x00\x00"
    path.write_bytes(bytes(out))
    return str(path)


def test_reorder_moves_bookmarks_and_links_with_the_pages(engine, corpus, tmp_path):
    info = engine.open(copy(corpus["outline-links"], tmp_path))
    before = texts(engine, info.doc_id)
    result = run(engine, info.doc_id, "pages.reorder", order=[5, 0, 1, 2, 3, 4])
    assert result.state.undo_label == "Reorder pages"
    assert texts(engine, info.doc_id) == [before[5], *before[:5]]
    outline = {item.title: item.page for item in engine.outline(info.doc_id)}
    assert outline["3 Results"] == 0
    assert outline["1 Introduction"] == 1
    internal = [link for link in run(engine, info.doc_id, "text.links", page=1) if link.page]
    assert internal[0].page == 5, "the link to old page 5 follows its target"
    engine.undo(info.doc_id)
    assert texts(engine, info.doc_id) == before
    assert engine.outline(info.doc_id)[0].page == 0
    engine.redo(info.doc_id)
    assert texts(engine, info.doc_id)[0] == before[5]


def test_reorder_keeps_form_fields(engine, corpus, tmp_path):
    info = engine.open(copy(corpus["form-fields"], tmp_path))
    run(engine, info.doc_id, "pages.insert_blank", at=0)
    run(engine, info.doc_id, "pages.reorder", order=[1, 0])
    out = tmp_path / "reordered.pdf"
    engine.save(info.doc_id, out)
    with pymupdf.open(out) as saved:
        assert saved.is_form_pdf, "the AcroForm must survive a reorder"
        assert {w.field_name for w in saved[0].widgets()} >= {"name", "agree", "country"}
        assert not list(saved[1].widgets())


@pytest.mark.parametrize("order", [[0, 0, 1], [0, 1], [0, 1, 3], [2, 1, 0, 3]])
def test_reorder_needs_a_permutation(engine, sample_pdf, order):
    info = engine.open(str(sample_pdf))
    with pytest.raises(EngineError, match="every page exactly once"):
        run(engine, info.doc_id, "pages.reorder", order=order)


def test_split_every_n_pages_without_overwriting(engine, sample_pdf, tmp_path):
    info = engine.open(str(sample_pdf))
    out = tmp_path / "parts"
    paths = run(engine, info.doc_id, "pages.split", folder=str(out), every=2, stem="sample")
    assert [os.path.basename(p) for p in paths] == ["sample - Part 1.pdf", "sample - Part 2.pdf"]
    counts = []
    for path in paths:
        with pymupdf.open(path) as part:
            counts.append(part.page_count)
    assert counts == [2, 1]
    planned = run(engine, info.doc_id, "pages.split", folder=str(out), every=2, dry_run=True)
    assert os.path.basename(planned[0]) == "sample - Part 1 (2).pdf"
    assert not os.path.exists(planned[0])
    with pytest.raises(EngineError, match="at least one page"):
        run(engine, info.doc_id, "pages.split", folder=str(out), every=0)


def test_split_by_ranges_uses_the_current_pages(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    run(engine, info.doc_id, "pages.rotate", indexes=[0], degrees=90)
    paths = run(
        engine, info.doc_id, "pages.split", folder=str(tmp_path), mode="ranges",
        ranges="3, 1-2", pattern="{name} p{start}-{end} ({title})", stem="doc",
    )  # fmt: skip
    assert [os.path.basename(p) for p in paths] == ["doc p3-3 (3).pdf", "doc p1-2 (1-2).pdf"]
    with pymupdf.open(paths[0]) as first, pymupdf.open(paths[1]) as second:
        assert "Sample page 3" in first[0].get_text()
        assert second.page_count == 2
        assert second[0].rotation == 90
    for ranges, message in [("4", "no page 4"), ("2-1", "low to high"), ("a-b", "not a page")]:
        with pytest.raises(EngineError, match=message):
            run(
                engine, info.doc_id, "pages.split", folder=str(tmp_path), mode="ranges",
                ranges=ranges,
            )  # fmt: skip


def test_split_at_top_level_bookmarks_keeps_nested_ones(engine, sample_pdf, tmp_path):
    info = engine.open(str(sample_pdf))
    paths = run(
        engine, info.doc_id, "pages.split", folder=str(tmp_path / "out"), mode="bookmarks",
        pattern="{n} {title}",
    )  # fmt: skip
    assert [os.path.basename(p) for p in paths] == ["1 Intro.pdf", "2 End.pdf"]
    with pymupdf.open(paths[0]) as intro, pymupdf.open(paths[1]) as end:
        assert intro.page_count == 2
        assert intro.get_toc() == [[1, "Intro", 1], [2, "Details", 2]]
        assert end.get_toc() == [[1, "End", 1]]
    plain = tmp_path / "plain.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(plain)
    other = engine.open(str(plain))
    with pytest.raises(EngineError, match="no top-level bookmarks"):
        run(engine, other.doc_id, "pages.split", folder=str(tmp_path), mode="bookmarks")
    with pytest.raises(EngineError, match="unknown field"):
        run(engine, info.doc_id, "pages.split", folder=str(tmp_path), pattern="{page}")


def test_combine_pdfs_images_and_encrypted_files(engine, sample_pdf, encrypted_pdf, tmp_path):
    png = write_png(tmp_path / "red.png", dpi=150)
    jpeg = str(tmp_path / "blue.jpg")
    pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 96, 48), False).save(jpeg)
    tiff = write_tiff(tmp_path / "frames.tiff", [(120, 80, (255, 0, 0)), (60, 90, (0, 0, 255))])
    paths = [str(sample_pdf), png, str(encrypted_pdf), jpeg, tiff]
    output = str(tmp_path / "combined.pdf")
    titles = ["sample", "red", "encrypted", "blue", "frames"]
    result = run(
        engine, None, "files.combine", paths=paths, output=output,
        passwords={str(encrypted_pdf): "user-pw"}, bookmarks=titles,
    )  # fmt: skip
    assert result == (output, 8)
    with pymupdf.open(output) as combined:
        assert combined.page_count == 8
        assert "Sample page 1" in combined[0].get_text()
        assert combined[3].rect == pymupdf.Rect(0, 0, 144, 96), "300x200 px at 150 dpi"
        assert "Secret content" in combined[4].get_text()
        assert (combined[6].rect.width, combined[7].rect.height) == (90, 67.5)
        assert combined.get_toc() == [
            [1, "sample", 1], [2, "Intro", 1], [3, "Details", 2], [2, "End", 3],
            [1, "red", 4], [1, "encrypted", 5], [1, "blue", 6], [1, "frames", 7],
        ]  # fmt: skip
    plain = str(tmp_path / "plain.pdf")
    run(engine, None, "files.combine", paths=[str(sample_pdf), png], output=plain)
    with pymupdf.open(plain) as combined:
        assert combined.get_toc() == [[1, "Intro", 1], [2, "Details", 2], [1, "End", 3]]


def test_combine_reports_locked_and_unsupported_files(engine, encrypted_pdf, tmp_path):
    output = tmp_path / "never.pdf"
    with pytest.raises(PasswordRequired, match=r"encrypted\.pdf"):
        run(engine, None, "files.combine", paths=[str(encrypted_pdf)], output=str(output))
    with pytest.raises(InvalidPassword):
        run(
            engine, None, "files.combine", paths=[str(encrypted_pdf)], output=str(output),
            passwords={str(encrypted_pdf): "nope"},
        )  # fmt: skip
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    with pytest.raises(EngineError, match="not a PDF or an image"):
        run(engine, None, "files.combine", paths=[str(text)], output=str(output))
    with pytest.raises(EngineError, match="at least one file"):
        run(engine, None, "files.combine", paths=[], output=str(output))
    assert not output.exists()
    assert not list(tmp_path.glob("*.pdfchat-saving"))


def test_inspect_gives_page_counts_and_thumbnails(engine, sample_pdf, encrypted_pdf, tmp_path):
    info = run(engine, None, "files.inspect", path=str(sample_pdf), thumbnail=120)
    assert (info["kind"], info["pages"], info["encrypted"]) == ("pdf", 3, False)
    assert info["size"] == sample_pdf.stat().st_size
    assert (info["thumbnail"].width, info["thumbnail"].height) == (93, 120)
    image = run(engine, None, "files.inspect", path=write_png(tmp_path / "a.png"))
    assert (image["kind"], image["pages"], image["thumbnail"]) == ("image", 1, None)
    with pytest.raises(PasswordRequired):
        run(engine, None, "files.inspect", path=str(encrypted_pdf))
    unlocked = run(engine, None, "files.inspect", path=str(encrypted_pdf), password="user-pw")
    assert unlocked["encrypted"] and unlocked["pages"] == 1


def test_insert_files_and_replace_pages_then_undo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    png = write_png(tmp_path / "red.png", size=(144, 72), dpi=72)
    inserted = run(engine, info.doc_id, "pages.insert_files", paths=[png, str(sample_pdf)], at=1)
    assert (inserted.value, len(inserted.pages)) == (4, 7)
    assert (inserted.pages[1].width, inserted.pages[1].height) == (144, 72)
    assert "Sample page 1" in engine.page_text(info.doc_id, 2)
    assert len(engine.undo(info.doc_id).pages) == 3
    with pytest.raises(EngineError, match="not a PDF or an image"):
        run(engine, info.doc_id, "pages.insert_files", paths=[str(sample_pdf), __file__])
    assert len(engine.pages(info.doc_id)) == 3

    source = tmp_path / "replacement.pdf"
    doc = pymupdf.open()
    for letter in "ABC":
        doc.new_page().insert_text((72, 72), f"Replacement {letter}")
    doc.save(source)
    replaced = run(engine, info.doc_id, "pages.replace", indexes=[2, 0], path=str(source), start=1)
    assert replaced.value == 2 and replaced.state.undo_label == "Replace pages"
    assert texts(engine, info.doc_id) == ["Replacement B", "Sample page 2", "Replacement C"]
    assert [item.page for item in engine.outline(info.doc_id)] == [0, 1, 2]
    engine.undo(info.doc_id)
    assert texts(engine, info.doc_id)[0] == "Sample page 1"
    with pytest.raises(EngineError, match="too few"):
        run(engine, info.doc_id, "pages.replace", indexes=[0, 1], path=str(source), start=2)
