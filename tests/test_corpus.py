"""Verify every file of the synthetic PDF corpus (tools/make_corpus.py) with PyMuPDF directly."""

import csv
import hashlib
import re
import time
from pathlib import Path

import pymupdf
import pytest

import make_corpus

CASE_NAMES = [item.name for item in make_corpus.CASES]
EXPECT_KEYS = {
    "opens",
    "password",
    "page_count",
    "text_contains",
    "has_text_layer",
    "rotations",
    "toc_entries",
    "repaired",
    "jpeg_sha256",
    "page_sizes",
    "csv",
}
TABLE_SHAPE = (8, 5)  # header row + 7 body rows, 5 columns


def read_csv(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle))


def jpeg_digests(doc: pymupdf.Document) -> set[str]:
    digests = set()
    for page in doc:
        for xref, *_ in page.get_images(full=True):
            image = doc.extract_image(xref)
            if image["ext"] in ("jpeg", "jpg"):
                digests.add(hashlib.sha256(image["image"]).hexdigest())
    return digests


def check_csv(doc: pymupdf.Document, csv_path: Path) -> None:
    rows = read_csv(csv_path)
    assert len(rows) == TABLE_SHAPE[0]
    assert all(len(row) == TABLE_SHAPE[1] for row in rows)
    words = {word[4] for word in doc[0].get_text("words")}
    assert {cell for row in rows for cell in row if cell} <= words


# ------------------------------------------------------------------ manifest expectations


def test_manifest_covers_every_case(corpus, corpus_manifest):
    assert list(corpus_manifest) == CASE_NAMES
    assert list(corpus) == CASE_NAMES
    for name, entry in corpus_manifest.items():
        assert entry["file"] == f"{name}.pdf" == corpus[name].name
        assert corpus[name].is_file()
        assert entry["description"].strip() and "\n" not in entry["description"]
        assert "opens" in entry["expect"]
        assert set(entry["expect"]) <= EXPECT_KEYS, f"{name}: unknown expect keys"


@pytest.mark.parametrize("name", CASE_NAMES)
def test_case_matches_expectations(name, corpus, corpus_manifest):
    path, expect = corpus[name], corpus_manifest[name]["expect"]
    if not expect["opens"]:
        with pytest.raises(pymupdf.FileDataError):
            pymupdf.open(path)
        return
    with pymupdf.open(path) as doc:
        if "repaired" in expect:
            assert doc.is_repaired == expect["repaired"]
        if "password" in expect:
            assert doc.needs_pass == bool(expect["password"])
            if expect["password"]:
                assert doc.authenticate(expect["password"])
        if "page_count" in expect:
            assert doc.page_count == expect["page_count"]
        for index, snippet in expect.get("text_contains", []):
            assert snippet in doc[index].get_text(), f"page {index} lacks {snippet!r}"
        if "has_text_layer" in expect:
            assert any(page.get_text().strip() for page in doc) == expect["has_text_layer"]
        if "rotations" in expect:
            assert [page.rotation for page in doc] == expect["rotations"]
        if "page_sizes" in expect:
            sizes = [[page.rect.width, page.rect.height] for page in doc]
            assert sizes == [pytest.approx(size, abs=0.01) for size in expect["page_sizes"]]
        if "toc_entries" in expect:
            assert len(doc.get_toc()) == expect["toc_entries"]
        if "jpeg_sha256" in expect:
            assert expect["jpeg_sha256"] in jpeg_digests(doc)
        if "csv" in expect:
            check_csv(doc, path.with_name(expect["csv"]))


# ------------------------------------------------------------------- case-specific checks


def test_text_basic_metadata(corpus):
    with pymupdf.open(corpus["text-basic"]) as doc:
        assert doc.metadata["title"] == "Corpus Text Sample"
        assert doc.metadata["author"] == "pdfchat tests"
        assert {tuple(page.rect) for page in doc} == {(0.0, 0.0, 612.0, 792.0)}


def test_rotated_marker_follows_page_rotation(corpus):
    """The red marker sits at the unrotated top-left, so viewers see it turn clockwise."""
    corner = {0: (0.1, 0.1), 90: (0.9, 0.1), 180: (0.9, 0.9), 270: (0.1, 0.9)}
    with pymupdf.open(corpus["rotated"]) as doc:
        for page in doc:
            pix = page.get_pixmap(dpi=18)
            fx, fy = corner[page.rotation]
            assert pix.pixel(int(fx * pix.width), int(fy * pix.height)) == (255, 0, 0)
            opposite = (int((1 - fx) * pix.width), int((1 - fy) * pix.height))
            assert pix.pixel(*opposite) == (255, 255, 255)


def test_outline_levels_and_links(corpus):
    with pymupdf.open(corpus["outline-links"]) as doc:
        toc = doc.get_toc()
        assert {level for level, _, _ in toc} == {1, 2, 3}
        assert all(1 <= target <= doc.page_count for _, _, target in toc)
        links = doc[0].get_links()
        assert any(link["kind"] == pymupdf.LINK_GOTO and link["page"] == 4 for link in links)
        assert any(
            link["kind"] == pymupdf.LINK_URI and link["uri"] == "https://example.com"
            for link in links
        )


def test_user_password_is_required(corpus):
    with pymupdf.open(corpus["encrypted-user-password"]) as doc:
        assert doc.is_encrypted
        assert not doc.authenticate("wrong-pass")
        assert doc.authenticate("owner-pass")
        assert "AES" in doc.metadata["encryption"]


def test_owner_only_encryption_restricts_print_and_copy(corpus):
    with pymupdf.open(corpus["encrypted-owner-only"]) as doc:
        assert not doc.needs_pass
        assert "AES" in doc.metadata["encryption"]
        assert not doc.permissions & (pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_COPY)
        assert doc.permissions & pymupdf.PDF_PERM_ACCESSIBILITY


def test_form_fields(corpus):
    with pymupdf.open(corpus["form-fields"]) as doc:
        page = doc[0]  # widgets only live as long as their page object
        widgets = list(page.widgets())
        kinds: dict[str, set[str]] = {}
        for widget in widgets:
            kinds.setdefault(widget.field_name, set()).add(widget.field_type_string)
            assert doc.xref_get_key(widget.xref, "AP/N")[0] != "null", widget.field_name
        assert kinds == {
            "name": {"Text"},
            "comments": {"Text"},
            "agree": {"CheckBox"},
            "color": {"RadioButton"},
            "country": {"ComboBox"},
            "languages": {"ListBox"},
            "signature": {"Signature"},
        }
        by_name = {widget.field_name: widget for widget in widgets}
        assert by_name["comments"].field_flags & pymupdf.PDF_TX_FIELD_IS_MULTILINE
        radios = [widget for widget in widgets if widget.field_name == "color"]
        assert sorted(radio.on_state() for radio in radios) == ["blue", "green", "red"]
        parents = {doc.xref_get_key(radio.xref, "Parent") for radio in radios}
        assert len(parents) == 1  # one radio field with three kid widgets
        [(kind, parent)] = parents
        assert kind == "xref"
        assert doc.xref_get_key(int(parent.split()[0]), "V") == ("name", "/green")


def test_annotations(corpus):
    markup = {
        "Highlight": "highlighted phrase",
        "Underline": "underlined phrase",
        "StrikeOut": "struck-out phrase",
        "Squiggly": "squiggly phrase",
    }
    with pymupdf.open(corpus["annotations"]) as doc:
        page = doc[0]
        annots = {annot.type[1]: annot for annot in page.annots()}
        assert {*markup, "Text", "Ink", "FreeText", "Square"} <= set(annots)
        for kind, phrase in markup.items():
            assert phrase in page.get_textbox(annots[kind].rect)
        assert annots["Text"].info["content"] == "Sticky note text"
        assert annots["FreeText"].info["content"] == "Free text annotation"
        assert all(doc.xref_get_key(annot.xref, "AP/N")[0] == "xref" for annot in annots.values())


def test_scanned_pages_are_grayscale_images(corpus):
    with pymupdf.open(corpus["scanned-image-only"]) as doc:
        for page in doc:
            images = page.get_images(full=True)
            assert len(images) == 1
            image = doc.extract_image(images[0][0])
            assert image["colorspace"] == 1
            assert image["width"] / (page.rect.width / 72) == pytest.approx(150, abs=5)


def test_alpha_image_has_smooth_soft_mask(corpus):
    with pymupdf.open(corpus["images-alpha"]) as doc:
        images = doc[0].get_images(full=True)
        assert len(images) == 1
        smask = images[0][1]
        assert smask
        alpha = set(pymupdf.Pixmap(doc, smask).samples)
        assert {0, 255} <= alpha and len(alpha) > 32  # graded transparency, not a binary mask


def test_cmyk_and_jpeg_images(corpus):
    with pymupdf.open(corpus["images-cmyk-jpeg"]) as doc:
        images = {
            doc.xref_get_key(xref, "ColorSpace")[1]: doc.extract_image(xref)
            for xref, *_ in doc[0].get_images(full=True)
        }
        assert set(images) == {"/DeviceCMYK", "/DeviceRGB"}
        assert images["/DeviceCMYK"]["colorspace"] == 4
        assert images["/DeviceRGB"]["ext"] == "jpeg"


@pytest.mark.parametrize("name", ["table-ruled", "table-merged-cells"])
def test_ruled_table_matches_csv(name, corpus, corpus_manifest):
    expected = read_csv(corpus[name].with_name(corpus_manifest[name]["expect"]["csv"]))
    with pymupdf.open(corpus[name]) as doc:
        tables = doc[0].find_tables(strategy="lines").tables
        assert len(tables) == 1
        assert [[cell or "" for cell in row] for row in tables[0].extract()] == expected


def test_borderless_table_is_aligned_text_only(corpus, corpus_manifest):
    name = "table-borderless"
    expected = read_csv(corpus[name].with_name(corpus_manifest[name]["expect"]["csv"]))
    with pymupdf.open(corpus[name]) as doc:
        page = doc[0]
        assert page.get_drawings() == []
        boxes = {word[4]: word[:4] for word in page.get_text("words")}
        for column in zip(*expected, strict=True):
            lefts = [boxes[cell][0] for cell in column]
            assert max(lefts) - min(lefts) < 0.5
        for row in expected:
            bottoms = [boxes[cell][3] for cell in row]
            assert max(bottoms) - min(bottoms) < 0.5


def test_multi_column_reading_order(corpus):
    with pymupdf.open(corpus["multi-column"]) as doc:
        page = doc[0]
        numbers = [int(n) for n in re.findall(r"Paragraph (\d+)\.", page.get_text())]
        assert numbers == list(range(1, 11))
        middle = page.rect.width / 2
        in_left_column = [page.search_for(f"Paragraph {n}.")[0].x1 < middle for n in numbers]
        assert in_left_column == [True] * 5 + [False] * 5


def test_headers_footers_and_hyphenation(corpus):
    with pymupdf.open(corpus["headers-footers-hyphenation"]) as doc:
        for number, page in enumerate(doc, start=1):
            [header] = page.search_for("ACME Quarterly Report")
            [footer] = page.search_for(f"Page {number}")
            assert header.y1 < 60
            assert footer.y0 > page.rect.height - 60
        words = [word[4] for word in doc[0].get_text("words")]
        assert words[words.index("docu-") + 1] == "ment"


def test_vector_chart_has_paths_but_no_images(corpus):
    with pymupdf.open(corpus["vector-chart"]) as doc:
        page = doc[0]
        assert page.get_images() == []
        bars = [path for path in page.get_drawings() if path.get("fill") is not None]
        assert len(bars) >= 4


def test_javascript_open_action(corpus):
    with pymupdf.open(corpus["javascript-openaction"]) as doc:
        kind, value = doc.xref_get_key(doc.pdf_catalog(), "OpenAction")
        assert kind == "xref"
        action = int(value.split()[0])
        assert doc.xref_get_key(action, "S") == ("name", "/JavaScript")
        assert doc.xref_get_key(action, "JS") == ("string", "app.alert('pdfchat test')")


def test_launch_and_remote_go_to_links(corpus):
    with pymupdf.open(corpus["launch-action"]) as doc:
        actions = {
            doc.xref_get_key(link["xref"], "A/S")[1]: doc.xref_get_key(link["xref"], "A/F/F")[1]
            for link in doc[0].get_links()
        }
        assert actions == {"/Launch": "calc.exe", "/GoToR": "other.pdf"}


def test_embedded_file_and_attachment_annotation(corpus):
    with pymupdf.open(corpus["embedded-file"]) as doc:
        assert doc.embfile_names() == ["notes.txt"]
        assert doc.embfile_get("notes.txt") == b"attached notes"
        page = doc[0]  # annotations only live as long as their page object
        [annot] = page.annots(types=[pymupdf.PDF_ANNOT_FILE_ATTACHMENT])
        assert annot.file_info["filename"] == "notes.txt"
        assert annot.get_file() == b"attached notes"


def test_optional_content_layers(corpus):
    with pymupdf.open(corpus["optional-content"]) as doc:
        layers = {ocg["name"]: ocg["on"] for ocg in doc.get_ocgs().values()}
        assert layers == {"Layer A": True, "Layer B": False}
        text = doc[0].get_text()
        assert "Text in Layer A" in text
        assert "Text in Layer B" not in text  # hidden content is not extracted
        configs = {config["text"]: config["number"] for config in doc.layer_ui_configs()}
        doc.set_layer_ui_config(configs["Layer B"], action=0)  # switch Layer B on
        assert "Text in Layer B" in doc[0].get_text()


def test_incremental_updates_keep_three_revisions(corpus):
    data = corpus["incremental-updates"].read_bytes()
    assert data.count(b"%%EOF") == 3
    assert data.count(b"startxref") == 3


def test_truncated_pages_past_the_cut_are_blank(corpus):
    with pymupdf.open(corpus["truncated"]) as doc:
        assert [bool(page.get_text().strip()) for page in doc] == [True] * 6 + [False] * 4


# ------------------------------------------------------------------------- build caching


@pytest.fixture
def few_cases(monkeypatch):
    """Shrink the registry so build-mechanics tests take milliseconds."""
    keep = {"text-basic", "table-ruled", "empty"}
    monkeypatch.setattr(make_corpus, "CASES", [c for c in make_corpus.CASES if c.name in keep])


def test_second_build_is_skipped(corpus):
    out_dir = corpus["text-basic"].parent
    files = sorted(out_dir.iterdir())
    stamps = [path.stat().st_mtime_ns for path in files]
    start = time.perf_counter()
    assert make_corpus.build_corpus(out_dir) == corpus
    assert time.perf_counter() - start < 1.0
    assert sorted(out_dir.iterdir()) == files
    assert [path.stat().st_mtime_ns for path in files] == stamps


def test_force_regenerates_identical_files(tmp_path, few_cases):
    paths = make_corpus.build_corpus(tmp_path)
    assert sorted(paths) == ["empty", "table-ruled", "text-basic"]
    originals = {path: path.read_bytes() for path in tmp_path.iterdir()}
    target = paths["text-basic"]
    target.write_bytes(b"tampered")
    make_corpus.build_corpus(tmp_path)  # up to date: files are left alone
    assert target.read_bytes() == b"tampered"
    make_corpus.build_corpus(tmp_path, force=True)
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == originals


def test_missing_file_or_new_version_triggers_rebuild(tmp_path, few_cases, monkeypatch):
    paths = make_corpus.build_corpus(tmp_path)
    side_file = tmp_path / "table-ruled.csv"
    side_file.unlink()
    make_corpus.build_corpus(tmp_path)
    assert side_file.is_file()
    target = paths["text-basic"]
    target.write_bytes(b"tampered")
    monkeypatch.setattr(make_corpus, "CORPUS_VERSION", make_corpus.CORPUS_VERSION + 1)
    make_corpus.build_corpus(tmp_path)
    assert target.read_bytes().startswith(b"%PDF")


def test_cli_prints_one_line_per_file(tmp_path, few_cases, capsys):
    assert make_corpus.main([str(tmp_path), "--force"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    for name in ("text-basic.pdf", "table-ruled.pdf", "table-ruled.csv", "empty.pdf"):
        assert sum(line.endswith(name) for line in lines) == 1
