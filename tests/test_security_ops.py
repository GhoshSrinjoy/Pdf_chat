import os
import re
import shutil

import pymupdf
import pytest

from helpers import ink
from pdfchat.core.engine import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.engine.types import EditResult, RenderedImage

SENSITIVE = [
    "Contact: jane.doe@example.com or +1 (555) 123-4567, office 555-987-6543.",
    "Card: 4111 1111 1111 1111 expires 12/27. Not a card: 1234 5678 9012 3456.",
    "IBAN: DE89 3704 0044 0532 0130 00 and GB82WEST12345698765432 plus GB00XXXX.",
    "SSN 123-45-6789 vs 000-12-3456. Born 1990-04-23, signed March 3, 2024.",
    "Version 1.2.3 and ratio 45/67/89 are not dates; 31/12/2023 is.",
]


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def run(engine, doc_id, name, **kwargs):
    return engine.run(doc_id, name, kwargs)


def copy(source, tmp_path, name: str | None = None) -> str:
    target = tmp_path / (name or f"work-{source.name}")
    shutil.copy(source, target)
    return str(target)


def text_of(path, page=0, password=None) -> str:
    with pymupdf.open(path) as doc:
        if password is not None:
            assert doc.authenticate(password)
        return doc[page].get_text()


@pytest.fixture
def sensitive_pdf(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    for line, text in enumerate(SENSITIVE):
        page.insert_text((40, 60 + 24 * line), text, fontsize=10)
    turned = doc.new_page()
    turned.insert_text(
        (72, 72), "Second page mentions Jane Doe and JANE.DOE@example.com", fontsize=12
    )
    turned.set_rotation(90)
    path = tmp_path / "sensitive.pdf"
    doc.save(path)
    doc.close()
    return path


# Protect


def test_encrypted_copy_needs_the_password_and_enforces_permissions(engine, sample_pdf, tmp_path):
    info = engine.open(str(sample_pdf))
    out = tmp_path / "protected.pdf"
    saved = run(
        engine, info.doc_id, "protect.save_encrypted", path=str(out), user_password="open-me",
        owner_password="owner-pw", permissions=["copy", "fill-forms"],
    )  # fmt: skip
    assert saved == str(out)
    with pymupdf.open(out) as doc:
        assert doc.needs_pass
        assert not doc.authenticate("wrong")
        assert doc.authenticate("open-me")
        assert "256-bit AES" in doc.metadata["encryption"]
        granted = doc.permissions
        assert granted & pymupdf.PDF_PERM_COPY and granted & pymupdf.PDF_PERM_FORM
        assert not granted & (pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_MODIFY)
        assert not granted & (pymupdf.PDF_PERM_ANNOTATE | pymupdf.PDF_PERM_ASSEMBLE)
        assert "Sample page 1" in doc[0].get_text()
    with pymupdf.open(out) as doc:
        assert doc.authenticate("owner-pw") & 4
        assert doc.permissions & pymupdf.PDF_PERM_PRINT
    assert not run(engine, info.doc_id, "doc.properties")["encryption"], "the original is untouched"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({}, "Set a password"),
        ({"permissions": ["print"], "user_password": "a"}, "needs a permissions password"),
        ({"permissions": [], "user_password": "a", "owner_password": "a"}, "must differ"),
        ({"user_password": "a", "permissions": ["teleport"]}, "Unknown permissions"),
    ],
)
def test_protection_settings_are_checked(engine, sample_pdf, tmp_path, options, message):
    info = engine.open(str(sample_pdf))
    with pytest.raises(EngineError, match=message):
        run(engine, info.doc_id, "protect.save_encrypted", path=str(tmp_path / "x.pdf"), **options)
    with pytest.raises(EngineError, match="this document is open"):
        run(engine, info.doc_id, "protect.save_encrypted", path=str(sample_pdf), user_password="a")


def test_restricted_document_needs_its_permissions_password(engine, sample_pdf, tmp_path):
    info = engine.open(str(sample_pdf))
    locked = tmp_path / "locked.pdf"
    run(
        engine, info.doc_id, "protect.save_encrypted", path=str(locked), user_password="open-me",
        owner_password="owner-pw", permissions=["copy"],
    )  # fmt: skip
    restricted = engine.open(str(locked), "open-me")
    properties = run(engine, restricted.doc_id, "doc.properties")
    assert properties["encryption"] == "256-bit AES"
    assert not properties["full_access"] and not properties["permissions"]["print"]
    out = tmp_path / "unlocked.pdf"
    with pytest.raises(PasswordRequired, match="permissions password"):
        run(engine, restricted.doc_id, "protect.save_decrypted", path=str(out))
    with pytest.raises(InvalidPassword):
        run(engine, restricted.doc_id, "protect.save_decrypted", path=str(out), password="open-me")
    run(engine, restricted.doc_id, "protect.save_decrypted", path=str(out), password="owner-pw")
    with pymupdf.open(out) as doc:
        assert not doc.needs_pass and not doc.metadata["encryption"]
        assert "Sample page 2" in doc[1].get_text()
    again = tmp_path / "again.pdf"
    with pytest.raises(PasswordRequired):
        run(engine, restricted.doc_id, "protect.save_encrypted", path=str(again), user_password="x")
    run(
        engine, restricted.doc_id, "protect.save_encrypted", path=str(again), user_password="x",
        current_password="owner-pw",
    )  # fmt: skip
    assert "Sample page 1" in text_of(again, password="x")
    with pytest.raises(EngineError, match="isn't protected"):
        run(engine, info.doc_id, "protect.save_decrypted", path=str(tmp_path / "plain.pdf"))


def test_encrypted_document_still_saves_after_making_copies(engine, encrypted_pdf, tmp_path):
    """MuPDF corrupts later saves of a document once it is serialized with other security."""
    path = copy(encrypted_pdf, tmp_path)
    info = engine.open(path, "user-pw")
    with pytest.raises(PasswordRequired, match="opens this document"):
        run(engine, info.doc_id, "protect.save_decrypted", path=str(tmp_path / "plain.pdf"))
    run(engine, info.doc_id, "protect.save_decrypted", path=str(tmp_path / "plain.pdf"),
        password="user-pw")  # fmt: skip
    run(engine, info.doc_id, "protect.save_encrypted", path=str(tmp_path / "other.pdf"),
        user_password="other", current_password="user-pw")  # fmt: skip
    run(engine, info.doc_id, "compress.save_as", path=str(tmp_path / "small.pdf"),
        password="user-pw")  # fmt: skip
    run(engine, info.doc_id, "pages.insert_blank")
    engine.save(info.doc_id)
    with pymupdf.open(path) as saved:
        assert saved.needs_pass and saved.authenticate("user-pw")
        assert saved.page_count == 2
        assert "Secret content" in saved[0].get_text()
    assert "Secret content" in text_of(tmp_path / "plain.pdf")
    assert "Secret content" in text_of(tmp_path / "other.pdf", password="other")


# Redact


def test_redaction_removes_the_text_under_marked_areas(engine, sample_pdf, tmp_path):
    path = copy(sample_pdf, tmp_path)
    info = engine.open(path)
    marks = {}
    for page in (0, 2):  # page 3 is rotated
        words = run(engine, info.doc_id, "text.words", page=page)
        marks[page] = [w.rect for w in words if w.text in ("Sample", "page")]
    result = run(engine, info.doc_id, "redact.mark", page=0, rects=marks[0])
    assert isinstance(result, EditResult) and len(result.value) == 2
    assert result.value[0].kind == "Redact"
    run(engine, info.doc_id, "redact.mark", areas={2: marks[2]})
    assert len(run(engine, info.doc_id, "redact.list")) == 4
    engine.undo(info.doc_id)
    assert len(run(engine, info.doc_id, "redact.list")) == 2
    engine.redo(info.doc_id)
    assert "Sample page 1" in engine.page_text(info.doc_id, 0), "marking alone removes nothing"
    applied = run(engine, info.doc_id, "redact.apply", fill="black")
    assert applied.value == 4 and applied.state.undo_label == "Apply redactions"
    assert run(engine, info.doc_id, "redact.list") == []
    for page in (0, 2):
        remaining = engine.page_text(info.doc_id, page)
        assert "Sample" not in remaining and "page" not in remaining
    assert "Sample page 2" in engine.page_text(info.doc_id, 1)
    box = marks[0][0]
    assert ink(engine.render(info.doc_id, 0, 1.0, clip=box).data) > 0.9, "a black box is drawn"
    engine.save(info.doc_id)
    with open(path, "rb") as handle:
        assert handle.read().count(b"%%EOF") == 1, "redacted files are rewritten, never appended"
    assert "Sample" not in text_of(path)
    with pytest.raises(EngineError, match="no redaction marks"):
        run(engine, info.doc_id, "redact.apply")


def test_redaction_removes_overlapping_comments_and_can_leave_white(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    run(engine, info.doc_id, "annots.add", page=1, kind="note", point=(80, 80), text="secret note")
    area = (60, 40, 320, 95)
    run(engine, info.doc_id, "redact.mark", page=1, rects=[area])
    run(engine, info.doc_id, "redact.apply", fill="white")
    assert run(engine, info.doc_id, "annots.list", page=1) == []
    assert "Sample page 2" not in engine.page_text(info.doc_id, 1)
    assert ink(engine.render(info.doc_id, 1, 1.0, clip=area).data) < 0.01


def test_unmark_by_area_and_undo(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    run(engine, info.doc_id, "redact.mark", page=0, rects=[(72, 50, 200, 80), (72, 300, 200, 340)])
    first = run(engine, info.doc_id, "redact.list")[0]
    assert run(engine, info.doc_id, "redact.unmark", marks=[(0, first.rect)]).value == 1
    assert len(run(engine, info.doc_id, "redact.list")) == 1
    engine.undo(info.doc_id)
    assert len(run(engine, info.doc_id, "redact.list")) == 2
    engine.redo(info.doc_id)
    assert len(run(engine, info.doc_id, "redact.list")) == 1
    with pytest.raises(EngineError, match="empty or off the page"):
        run(engine, info.doc_id, "redact.mark", page=0, rects=[(5000, 5000, 5100, 5100)])


def test_find_sensitive_patterns_and_terms(engine, sensitive_pdf):
    info = engine.open(str(sensitive_pdf))
    patterns = ["email", "phone", "credit_card", "iban", "ssn", "date"]
    hits = run(engine, info.doc_id, "redact.find", terms=["jane doe"], patterns=patterns)
    found = {(hit["kind"], hit["text"]) for hit in hits if hit["page"] == 0}
    assert found == {
        ("email", "jane.doe@example.com"),
        ("phone", "+1 (555) 123-4567"),
        ("phone", "555-987-6543"),
        ("credit_card", "4111 1111 1111 1111"),
        ("iban", "DE89 3704 0044 0532 0130 00"),
        ("iban", "GB82WEST12345698765432"),
        ("ssn", "123-45-6789"),
        ("date", "1990-04-23"),
        ("date", "March 3, 2024"),
        ("date", "31/12/2023"),
    }
    turned = [hit for hit in hits if hit["page"] == 1]
    assert [hit["kind"] for hit in turned] == ["text", "email"]
    for hit in hits:
        width, height = info.pages[hit["page"]].width, info.pages[hit["page"]].height
        for x0, y0, x1, y1 in hit["rects"]:
            assert 0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height
    exact = run(engine, info.doc_id, "redact.find", terms=["jane doe"], case_sensitive=True)
    assert exact == []
    words = run(engine, info.doc_id, "redact.find", terms=["card"], whole_words=True)
    assert [hit["text"] for hit in words] == ["Card", "card"]
    with pytest.raises(EngineError, match="Unknown patterns"):
        run(engine, info.doc_id, "redact.find", patterns=["passport"])


def test_sanitize_removes_hidden_information(engine, corpus, tmp_path):
    expected = {
        "javascript-openaction": "scripts",
        "embedded-file": "attachments",
        "optional-content": "hidden_layers",
        "annotations": "comments",
        "text-basic": "metadata",
    }
    for name, kind in expected.items():
        path = copy(corpus[name], tmp_path)
        info = engine.open(path)
        summary = run(engine, info.doc_id, "redact.sanitize").value
        assert summary[kind] >= 1, name
        engine.save(info.doc_id)
        with open(path, "rb") as handle:
            raw = handle.read()
        with pymupdf.open(path) as doc:
            assert not doc.xref_get_key(doc.pdf_catalog(), "OpenAction")[1].endswith("R")
            assert doc.embfile_count() == 0 and not list(doc[0].annots())
            assert not doc.metadata["title"] and not doc.metadata["author"]
            assert b"app.alert" not in raw and b"attached notes" not in raw
            if name == "optional-content":
                assert [layer["name"] for layer in doc.get_ocgs().values()] == ["Layer A"]
                assert "Text in Layer A" in doc[0].get_text()
                hidden = b"Text in Layer B".hex().encode()
                assert hidden not in b"".join(doc.xref_stream(x) for x in doc[0].get_contents())


# Compress


def _image_heavy_pdf(path) -> None:
    """A page with a 400 dpi RGB image, a CMYK image and an image with transparency."""
    width = height = 1200
    row = bytes(x * 255 // (width - 1) for x in range(width))
    samples = bytearray()
    for y in range(height):
        green = y * 255 // (height - 1)
        for x in range(width):
            samples += bytes((row[x], green, (x ^ y) & 0xFF))
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Images to compress", fontsize=14)
    page.insert_image(
        (72, 72, 288, 288), pixmap=pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, 0)
    )
    cmyk = bytes(v for i in range(600 * 600) for v in (i % 256, (i // 600) % 256, 0, 40))
    page.insert_image((300, 72, 516, 288), pixmap=pymupdf.Pixmap(pymupdf.csCMYK, 600, 600, cmyk, 0))
    alpha = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 800, 800), True)
    alpha.set_rect(alpha.irect, (255, 140, 0, 128))
    page.insert_image((72, 300, 288, 516), pixmap=alpha)
    doc.save(path, garbage=3, deflate=True)
    doc.close()


def test_compression_makes_image_files_smaller_and_keeps_them_valid(engine, corpus, tmp_path):
    for name in ("images-cmyk-jpeg", "images-alpha"):
        info = engine.open(str(corpus[name]))
        out = tmp_path / f"{name}-small.pdf"
        before, after = run(engine, info.doc_id, "compress.save_as", path=str(out))
        assert before == os.path.getsize(corpus[name]) and after == os.path.getsize(out)
        assert after < before, name
        with pymupdf.open(out) as small, pymupdf.open(corpus[name]) as original:
            assert small.page_count == original.page_count
            assert len(small[0].get_images()) == len(original[0].get_images())
            assert small[0].get_text() == original[0].get_text()
    heavy = tmp_path / "heavy.pdf"
    _image_heavy_pdf(heavy)
    info = engine.open(str(heavy))
    sizes = {}
    for preset in ("high-quality", "balanced", "smallest"):
        out = tmp_path / f"heavy-{preset}.pdf"
        before, sizes[preset] = run(engine, info.doc_id, "compress.save_as", path=str(out),
                                    preset=preset)  # fmt: skip
        with pymupdf.open(out) as small:
            assert "Images to compress" in small[0].get_text()
            assert len(small[0].get_image_info()) == 3
            assert any(image[1] for image in small[0].get_images(full=True)), "keeps soft masks"
    assert sizes["smallest"] < sizes["balanced"] < sizes["high-quality"] < before
    with pytest.raises(EngineError, match="Unknown preset"):
        run(engine, info.doc_id, "compress.save_as", path=str(tmp_path / "x.pdf"), preset="tiny")


def test_compressed_copy_of_a_protected_file_stays_protected(engine, encrypted_pdf, tmp_path):
    info = engine.open(str(encrypted_pdf), "user-pw")
    out = tmp_path / "small.pdf"
    with pytest.raises(PasswordRequired):
        run(engine, info.doc_id, "compress.save_as", path=str(out))
    with pytest.raises(InvalidPassword):
        run(engine, info.doc_id, "compress.save_as", path=str(out), password="nope")
    run(engine, info.doc_id, "compress.save_as", path=str(out), password="user-pw")
    with pymupdf.open(out) as doc:
        assert doc.needs_pass
    assert "Secret content" in text_of(out, password="user-pw")


# Decorate


def test_watermark_header_footer_and_bates_appear_and_can_be_removed(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    doc_id = info.doc_id
    assert run(engine, doc_id, "decorate.watermark", text="CONFIDENTIAL").value == 3
    footer = ("", "Page {page} of {pages}", "{file}")
    run(engine, doc_id, "decorate.header_footer", header=("Draft {date}", "", ""), footer=footer,
        date="2024-05-01")  # fmt: skip
    labels = run(engine, doc_id, "decorate.bates", prefix="ABC", start=7, digits=5).value
    assert labels == ("ABC00007", "ABC00009")
    assert run(engine, doc_id, "decorate.list") == ["watermark", "header_footer", "bates"]
    for page in range(3):  # page 3 is rotated
        text = engine.page_text(doc_id, page)
        assert "CONFIDENTIAL" in text and f"Page {page + 1} of 3" in text
        assert "Draft 2024-05-01" in text and "work-sample.pdf" in text
        assert f"ABC0000{page + 7}" in text
    words = run(engine, doc_id, "text.words", page=2)
    draft = next(w for w in words if w.text == "Draft")
    assert draft.rect[0] < 72 and draft.rect[1] < 72, "headers sit at the top of the shown page"
    assert run(engine, doc_id, "decorate.remove", kinds=["header_footer"]).value == 3
    text = engine.page_text(doc_id, 1)
    assert "Page 2 of 3" not in text and "CONFIDENTIAL" in text and "ABC00008" in text
    run(engine, doc_id, "decorate.remove")
    assert run(engine, doc_id, "decorate.list") == []
    assert engine.page_text(doc_id, 1).split() == ["Sample", "page", "2"]
    engine.undo(doc_id)
    assert "ABC00008" in engine.page_text(doc_id, 1)


def test_watermark_options_replace_and_preview(engine, sample_pdf, tmp_path):
    info = engine.open(copy(sample_pdf, tmp_path))
    doc_id = info.doc_id
    logo = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 100), True)
    logo.set_rect(logo.irect, (200, 30, 30, 255))
    blank = engine.render(doc_id, 1, 0.5)
    run(engine, doc_id, "decorate.watermark", image=logo.tobytes("png"), layout="tiled",
        rotation=20, scale=0.2, opacity=0.5, behind=True, pages=[1])  # fmt: skip
    assert ink(engine.render(doc_id, 1, 0.5).data) > ink(blank.data) + 0.05
    assert "Sample page 2" in engine.page_text(doc_id, 1)
    run(engine, doc_id, "decorate.watermark", text="DRAFT", layout="tiled", pages=[0])
    assert engine.page_text(doc_id, 0).count("DRAFT") > 3
    assert ink(engine.render(doc_id, 1, 0.5).data) < ink(blank.data) + 0.01, "replaced"
    state = engine.edit_state(doc_id)
    image = run(engine, doc_id, "decorate.preview", kind="bates", page=1, width=200,
                options={"prefix": "X-", "start": 100, "pages": [1, 2]})  # fmt: skip
    assert isinstance(image, RenderedImage) and image.width == 200
    assert engine.edit_state(doc_id) == state, "previews never change the document"
    with pytest.raises(EngineError, match="needs some text or an image"):
        run(engine, doc_id, "decorate.watermark", text="  ")
    with pytest.raises(EngineError, match="Unknown watermark options"):
        run(engine, doc_id, "decorate.preview", kind="watermark", page=0, options={"size": 3})


def test_decorating_many_pages_keeps_their_shared_resources_small(engine, corpus, tmp_path):
    """The pages of this file share one resource dictionary. Giving each page its own entry in
    it made decorating long documents take quadratic time."""
    path = copy(corpus["long-1200-pages"], tmp_path)
    info = engine.open(path)
    run(engine, info.doc_id, "decorate.watermark", text="DRAFT", behind=True)
    run(engine, info.doc_id, "decorate.bates", prefix="X")
    engine.save(info.doc_id)
    with pymupdf.open(path) as doc:
        owners = {doc.xref_get_key(page.xref, "Resources")[1] for page in doc}
        assert len(owners) == 1
        resources = int(owners.pop().split()[0])
        for category in ("XObject", "Properties"):
            entries = re.findall(r"/\S+?\s*\d+ 0 R", doc.xref_get_key(resources, category)[1])
            assert 1 <= len(entries) <= 2, category
        assert {"DRAFT", "X001200"} <= set(doc[-1].get_text().split())


# Properties


def test_properties_report_metadata_pages_fonts_and_security(engine, corpus):
    basic = run(engine, engine.open(str(corpus["text-basic"])).doc_id, "doc.properties")
    assert (basic["title"], basic["author"]) == ("Corpus Text Sample", "pdfchat tests")
    assert basic["pdf_version"] == "1.7" and basic["page_count"] == 3
    assert basic["page_sizes"] == [(612.0, 792.0, 3)]
    assert basic["file_size"] == os.path.getsize(corpus["text-basic"])
    assert basic["encryption"] is None and basic["full_access"]
    assert basic["fonts"] == [
        {"name": "Helvetica", "type": "Type1", "embedded": False, "subset": False}
    ]
    mixed = run(engine, engine.open(str(corpus["mixed-page-sizes"])).doc_id, "doc.properties")
    assert len(mixed["page_sizes"]) == 5
    cjk = run(engine, engine.open(str(corpus["cjk"])).doc_id, "doc.properties")
    assert {font["type"] for font in cjk["fonts"]} == {"Type1", "Type0"}
    owner_only = engine.open(str(corpus["encrypted-owner-only"])).doc_id
    restricted = run(engine, owner_only, "doc.properties")
    assert restricted["encryption"] == "256-bit AES" and not restricted["full_access"]
    assert not restricted["permissions"]["print"] and not restricted["permissions"]["copy"]
    assert restricted["permissions"]["modify"]


def test_set_metadata_and_undo(engine, sample_pdf, tmp_path):
    path = copy(sample_pdf, tmp_path)
    info = engine.open(path)
    result = run(engine, info.doc_id, "doc.set_metadata", title="Annual report", author="Ada")
    assert result.value["title"] == "Annual report" and result.state.undo_label
    properties = run(engine, info.doc_id, "doc.properties")
    assert properties["author"] == "Ada" and properties["modified"].startswith("20")
    engine.undo(info.doc_id)
    assert run(engine, info.doc_id, "doc.properties")["title"] == ""
    engine.redo(info.doc_id)
    run(engine, info.doc_id, "doc.set_metadata", author="")
    engine.save(info.doc_id)
    with pymupdf.open(path) as saved:
        assert saved.metadata["title"] == "Annual report" and not saved.metadata["author"]
    with pytest.raises(EngineError, match="No document properties"):
        run(engine, info.doc_id, "doc.set_metadata")
