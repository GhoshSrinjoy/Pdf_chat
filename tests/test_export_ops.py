import csv
import io
import os
from pathlib import Path

import pymupdf
import pytest
from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook
from pptx import Presentation

from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.ops import get_operation

LOREM = (
    "Revenue grew in every region this quarter, and the team expects the same next year. "
    "Costs stayed flat while the new archive went live ahead of schedule."
)


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def export(engine, source, kind, target, **kwargs):
    info = engine.open(str(source))
    return engine.run(info.doc_id, f"export.{kind}", {"path": str(target), **kwargs})


def create(engine, name, **kwargs):
    return engine.run(None, f"create.{name}", kwargs)


def body_text(document) -> list[str]:
    return [p.text for p in document.paragraphs if p.text.strip()]


def expected_rows(corpus, corpus_manifest, name):
    path = corpus[name].with_name(corpus_manifest[name]["expect"]["csv"])
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle))


@pytest.fixture
def rich_pdf(tmp_path):
    """A heading, emphasis, bullet and numbered lists and a web link, typeset by MuPDF."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_htmlbox(
        pymupdf.Rect(72, 72, 540, 720),
        "<h1>Quarterly Report</h1>"
        f"<p>Revenue was <b>strong</b> and costs were <i>flat</i>. {LOREM}</p>"
        "<ul><li>First point</li><li>Second point</li></ul>"
        "<ol><li>Step one</li><li>Step two</li></ol>"
        "<p>Read more at example.com today.</p>",
    )
    link = page.search_for("example.com")[0]
    page.insert_link({"kind": pymupdf.LINK_URI, "from": link, "uri": "https://example.com/r"})
    path = tmp_path / "rich.pdf"
    doc.save(path)
    return path


@pytest.fixture
def columns_pdf(tmp_path):
    """A running header and centered footer around two columns whose paragraph gaps line up."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 40), "Header line that runs across both columns of the page", fontsize=9)
    for column, x0 in enumerate((72, 316)):
        for row in range(3):
            text = f"Column {column + 1} paragraph {row + 1}. {LOREM}"
            top = 80 + row * 140
            page.insert_textbox(pymupdf.Rect(x0, top, x0 + 224, top + 120), text, fontsize=10)
    page.insert_text((280, 760), "Page 1", fontsize=9)
    path = tmp_path / "columns.pdf"
    doc.save(path)
    return path


def test_operations_are_registered_read_only():
    for name in ("docx", "pptx", "xlsx", "images", "text", "markdown", "html", "rtf"):
        operation = get_operation(f"export.{name}")
        assert not operation.mutates and operation.needs_document
    for name in ("blank", "from_images", "from_text"):
        assert not get_operation(f"create.{name}").needs_document


def test_word_follows_columns_and_marks_the_heading(engine, corpus, tmp_path):
    export(engine, corpus["multi-column"], "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    texts = body_text(document)
    assert document.paragraphs[0].style.name == "Heading 1"
    assert texts[0] == "A Two-Column Article"
    numbers = [int(t.split(".")[0].split()[1]) for t in texts if t.startswith("Paragraph")]
    assert numbers == list(range(1, 11))
    assert all(t.endswith("meant to catch.") for t in texts[1:]), "paragraphs stay whole"


def test_word_keeps_text_columns(engine, corpus, columns_pdf, tmp_path):
    export(engine, corpus["multi-column"], "docx", tmp_path / "article.docx")
    document = Document(tmp_path / "article.docx")
    assert document.sections[-1]._sectPr.find(qn("w:cols")).get(qn("w:num")) == "2"
    sixth = next(p for p in document.paragraphs if p.text.startswith("Paragraph 6."))
    assert sixth._p.find(".//" + qn("w:br")).get(qn("w:type")) == "column"
    export(engine, columns_pdf, "docx", tmp_path / "columns.docx")
    sections = Document(tmp_path / "columns.docx").sections
    counts = [s._sectPr.find(qn("w:cols")).get(qn("w:num")) for s in sections]
    assert counts == ["1", "2", "1"], "header, two columns, then the page number"


def test_word_joins_hyphenated_lines_and_breaks_pages(engine, corpus, tmp_path):
    export(engine, corpus["headers-footers-hyphenation"], "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    text = "\n".join(body_text(document))
    assert "The document control team finished the implementation of the new archive" in text
    assert "information security group completed its annual assessment ahead" in text
    assert "docu-" not in text
    breaks = [p for p in document.paragraphs if p.paragraph_format.page_break_before]
    assert len(breaks) == 4
    headings = [p.text for p in document.paragraphs if p.style.name == "Heading 1"]
    assert headings == [f"Section {n}" for n in range(1, 6)]
    section = document.sections[0]
    assert (round(section.page_width.pt), round(section.page_height.pt)) == (612, 792)


def test_word_tables_match_the_ruled_table(engine, corpus, corpus_manifest, tmp_path):
    export(engine, corpus["table-ruled"], "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    assert len(document.tables) == 1
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows == expected_rows(corpus, corpus_manifest, "table-ruled")
    assert "R1C1" not in "\n".join(body_text(document)), "cell text isn't repeated as paragraphs"


def test_word_merges_spanning_cells(engine, corpus, tmp_path):
    export(engine, corpus["table-merged-cells"], "docx", tmp_path / "out.docx")
    header = Document(tmp_path / "out.docx").tables[0].rows[0]._tr
    spans = [int(span.get(qn("w:val"))) for span in header.iter(qn("w:gridSpan"))]
    assert spans == [2, 3]


def test_word_formatting_lists_and_links(engine, rich_pdf, tmp_path):
    export(engine, rich_pdf, "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    paragraphs = {p.text: p for p in document.paragraphs if p.text.strip()}
    assert paragraphs["Quarterly Report"].style.name == "Heading 1"
    body = next(p for text, p in paragraphs.items() if text.startswith("Revenue was"))
    assert any(run.bold and run.text.strip() == "strong" for run in body.runs)
    assert any(run.italic and run.text.strip() == "flat" for run in body.runs)
    assert paragraphs["First point"].style.name == "List Bullet"
    assert paragraphs["Second point"].style.name == "List Bullet"
    assert "1.\tStep one" in paragraphs
    links = [r.target_ref for r in document.part.rels.values() if r.reltype.endswith("hyperlink")]
    assert links == ["https://example.com/r"]


def test_word_pictures_keep_transparency(engine, corpus, tmp_path):
    export(engine, corpus["images-cmyk-jpeg"], "docx", tmp_path / "cmyk.docx")
    assert len(Document(tmp_path / "cmyk.docx").inline_shapes) == 2
    export(engine, corpus["images-alpha"], "docx", tmp_path / "alpha.docx")
    document = Document(tmp_path / "alpha.docx")
    (shape,) = document.inline_shapes
    blip = shape._inline.graphic.graphicData.pic.blipFill.blip
    image = document.part.related_parts[blip.embed].blob
    assert pymupdf.Pixmap(image).alpha
    assert abs(shape.width.pt - 300) < 1, "pictures keep their size on the page"
    text = "\n".join(body_text(document))
    assert "Transparent image over a colored background" in text


def test_word_draws_vector_charts_as_pictures(engine, corpus, tmp_path):
    export(engine, corpus["vector-chart"], "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    assert len(document.inline_shapes) == 1
    texts = body_text(document)
    assert "Quarterly Revenue" in texts
    assert "Q1" not in texts, "axis labels belong to the chart picture"


def test_word_uses_form_field_values(engine, corpus, tmp_path):
    export(engine, corpus["form-fields"], "docx", tmp_path / "out.docx")
    text = "\n".join(body_text(Document(tmp_path / "out.docx")))
    assert text.count("Ada Lovelace") == 1
    assert "☒" in text and "India" in text
    assert "English German" not in text, "a list box shows its value, not every choice"


def test_word_section_per_page_size(engine, corpus, tmp_path):
    export(engine, corpus["mixed-page-sizes"], "docx", tmp_path / "out.docx")
    sections = Document(tmp_path / "out.docx").sections
    sizes = [(round(s.page_width.pt), round(s.page_height.pt)) for s in sections]
    assert sizes == [(595, 842), (612, 792), (1191, 842), (144, 144), (1584, 1056)]
    assert sections[2].orientation == 1  # landscape


def test_word_keeps_cjk_text(engine, corpus, tmp_path):
    export(engine, corpus["cjk"], "docx", tmp_path / "out.docx")
    texts = body_text(Document(tmp_path / "out.docx"))
    assert {"你好，世界", "こんにちは世界", "안녕하세요 세계"} <= set(texts)  # noqa: RUF001


def test_powerpoint_one_slide_per_page(engine, sample_pdf, tmp_path):
    export(engine, sample_pdf, "pptx", tmp_path / "out.pptx")
    presentation = Presentation(tmp_path / "out.pptx")
    assert len(presentation.slides) == 3
    ratio = presentation.slide_width / presentation.slide_height
    assert ratio == pytest.approx(612 / 792, abs=0.001)
    for number, slide in enumerate(presentation.slides, 1):
        (picture,) = slide.shapes
        assert picture.image.size in ((1700, 2200), (2200, 1700)), "rendered at 200 dpi"
        assert f"Sample page {number}" in slide.notes_slide.notes_text_frame.text
    first = presentation.slides[0].shapes[0]
    assert (first.width, first.height) == (presentation.slide_width, presentation.slide_height)
    rotated = presentation.slides[2].shapes[0]
    assert rotated.width > rotated.height, "a landscape page is letterboxed, not stretched"


def test_powerpoint_exports_chosen_pages_in_order(engine, sample_pdf, tmp_path):
    export(engine, sample_pdf, "pptx", tmp_path / "out.pptx", pages=[1, 0])
    notes = [
        s.notes_slide.notes_text_frame.text for s in Presentation(tmp_path / "out.pptx").slides
    ]
    assert notes == ["Sample page 2", "Sample page 1"]


def test_excel_sheet_per_table(engine, corpus, corpus_manifest, tmp_path):
    export(engine, corpus["table-ruled"], "xlsx", tmp_path / "out.xlsx")
    workbook = load_workbook(tmp_path / "out.xlsx")
    assert workbook.sheetnames == ["p1 table 1"]
    sheet = workbook["p1 table 1"]
    rows = [list(row) for row in sheet.iter_rows(values_only=True)]
    assert rows == expected_rows(corpus, corpus_manifest, "table-ruled")
    assert all(cell.font.bold for cell in sheet[1])
    assert not sheet["A2"].font.bold
    assert sheet.freeze_panes == "A2"
    assert sheet.column_dimensions["A"].width >= 6


def test_excel_merges_and_numbers(engine, corpus, tmp_path):
    export(engine, corpus["table-merged-cells"], "xlsx", tmp_path / "merged.xlsx")
    sheet = load_workbook(tmp_path / "merged.xlsx").active
    assert sorted(str(r) for r in sheet.merged_cells.ranges) == ["A1:B1", "C1:E1"]
    doc = pymupdf.open()
    page = doc.new_page()
    rows = [["Item", "Count", "Share"], ["Apples", "1,204", "12.5%"], ["Pears", "007", "3.25"]]
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            page.insert_text((80 + 120 * c, 120 + 24 * r), text, fontsize=10)
    for r in range(4):
        page.draw_line((72, 104 + 24 * r), (432, 104 + 24 * r))
    for c in range(4):
        page.draw_line((72 + 120 * c, 104), (72 + 120 * c, 176))
    doc.save(tmp_path / "numbers.pdf")
    export(engine, tmp_path / "numbers.pdf", "xlsx", tmp_path / "numbers.xlsx")
    sheet = load_workbook(tmp_path / "numbers.xlsx").active
    assert sheet["B2"].value == 1204 and sheet["B2"].number_format == "#,##0"
    assert sheet["C2"].value == pytest.approx(0.125) and sheet["C2"].number_format == "0.0%"
    assert sheet["B3"].value == "007", "codes with leading zeros stay text"
    assert sheet["C3"].value == pytest.approx(3.25)


def test_excel_without_tables_is_an_error(engine, corpus, tmp_path):
    with pytest.raises(EngineError, match="No tables"):
        export(engine, corpus["text-basic"], "xlsx", tmp_path / "out.xlsx")
    assert not os.listdir(tmp_path)


def test_images_png_and_jpeg(engine, sample_pdf, tmp_path):
    folder = tmp_path / "pages"
    paths = export(engine, sample_pdf, "images", folder, dpi=72)
    assert [os.path.basename(p) for p in paths] == ["sample-1.png", "sample-2.png", "sample-3.png"]
    sizes = [(pymupdf.Pixmap(p).width, pymupdf.Pixmap(p).height) for p in paths]
    assert sizes == [(612, 792), (612, 792), (792, 612)]
    jpegs = export(engine, sample_pdf, "images", folder, pages=[0], format="jpeg", dpi=150,
                   pattern="scan {page}", stem="ignored")  # fmt: skip
    assert os.path.basename(jpegs[0]) == "scan 1.jpg"
    image = pymupdf.Pixmap(jpegs[0])
    assert (image.width, image.height, image.xres) == (1275, 1650, 150)
    assert Path(jpegs[0]).read_bytes()[:2] == b"\xff\xd8"
    with pytest.raises(EngineError, match="PNG or JPEG"):
        export(engine, sample_pdf, "images", folder, format="gif")


def test_text_follows_reading_order(engine, columns_pdf, tmp_path):
    export(engine, columns_pdf, "text", tmp_path / "out.txt")
    paragraphs = (tmp_path / "out.txt").read_text(encoding="utf-8").strip().split("\n\n")
    starts = [p.split(".")[0] for p in paragraphs]
    assert starts[0].startswith("Header line")
    assert starts[1:7] == [f"Column {c} paragraph {r}" for c in (1, 2) for r in (1, 2, 3)]
    assert paragraphs[-1] == "Page 1"


def test_text_separates_pages_with_form_feeds(engine, corpus, tmp_path):
    export(engine, corpus["headers-footers-hyphenation"], "text", tmp_path / "out.txt")
    pages = (tmp_path / "out.txt").read_text(encoding="utf-8").split("\f")
    assert len(pages) == 5
    assert "Section 3" in pages[2] and "assessment ahead of schedule" in pages[2]


def test_markdown_headings_lists_and_tables(engine, rich_pdf, corpus, tmp_path):
    export(engine, rich_pdf, "markdown", tmp_path / "rich.md")
    text = (tmp_path / "rich.md").read_text(encoding="utf-8")
    assert "# Quarterly Report" in text
    assert "**strong**" in text and "*flat*" in text
    assert "- First point\n\n- Second point" in text
    assert "1. Step one" in text
    assert "[example.com](https://example.com/r)" in text
    export(engine, corpus["table-ruled"], "markdown", tmp_path / "table.md")
    lines = (tmp_path / "table.md").read_text(encoding="utf-8").splitlines()
    assert "| Col1 | Col2 | Col3 | Col4 | Col5 |" in lines
    assert "| R7C1 | R7C2 | R7C3 | R7C4 | R7C5 |" in lines
    assert "| --- | --- | --- | --- | --- |" in lines


def test_html_keeps_layout_and_images(engine, corpus, tmp_path):
    export(engine, corpus["images-cmyk-jpeg"], "html", tmp_path / "out.html")
    page = (tmp_path / "out.html").read_text(encoding="utf-8")
    assert page.startswith("<!DOCTYPE html>") and 'id="page1"' in page
    assert page.count("data:image/") == 2
    assert "CMYK image (left)" in page
    export(engine, corpus["text-basic"], "html", tmp_path / "pages.html", pages=[2, 0])
    page = (tmp_path / "pages.html").read_text(encoding="utf-8")
    assert page.index('id="page3"') < page.index('id="page1"')
    assert "<title>Corpus Text Sample</title>" in page


def test_rtf_paragraphs_pages_and_unicode(engine, corpus, tmp_path):
    export(engine, corpus["headers-footers-hyphenation"], "rtf", tmp_path / "out.rtf")
    rtf = (tmp_path / "out.rtf").read_text(encoding="ascii")
    assert rtf.startswith("{\\rtf1") and rtf.rstrip().endswith("}")
    assert rtf.count("\\page") == 4
    assert "the implementation of the new archive" in rtf
    export(engine, corpus["cjk"], "rtf", tmp_path / "cjk.rtf")
    rtf = (tmp_path / "cjk.rtf").read_text(encoding="ascii")
    assert "\\u20320?\\u22909?" in rtf  # 你好
    export(engine, corpus["table-ruled"], "rtf", tmp_path / "table.rtf")
    rtf = (tmp_path / "table.rtf").read_text(encoding="ascii")
    assert rtf.count("\\row") == 8 and "\\cell" in rtf


def test_page_choices_are_checked(engine, sample_pdf, tmp_path):
    with pytest.raises(EngineError, match="out of range"):
        export(engine, sample_pdf, "text", tmp_path / "out.txt", pages=[7])
    with pytest.raises(EngineError, match="No pages"):
        export(engine, sample_pdf, "docx", tmp_path / "out.docx", pages=[])


def test_documents_that_forbid_copying_are_not_exported(engine, corpus, tmp_path):
    with pytest.raises(EngineError, match="security settings"):
        export(engine, corpus["encrypted-owner-only"], "docx", tmp_path / "out.docx")
    info = engine.open(str(corpus["encrypted-user-password"]), "user-pass")
    engine.run(info.doc_id, "export.text", {"path": str(tmp_path / "out.txt")})
    assert "Secret content" in (tmp_path / "out.txt").read_text(encoding="utf-8")


def test_unwritable_target_leaves_nothing_behind(engine, sample_pdf, tmp_path):
    with pytest.raises(EngineError, match="Couldn't write"):
        export(engine, sample_pdf, "docx", tmp_path / "missing" / "out.docx")
    target = tmp_path / "locked.docx"
    target.mkdir()  # a folder where the file should go can't be replaced
    with pytest.raises(EngineError, match="Couldn't write"):
        export(engine, sample_pdf, "docx", target)
    assert sorted(os.listdir(tmp_path)) == ["locked.docx", "sample.pdf"]


def test_export_sees_unsaved_changes(engine, sample_pdf, tmp_path):
    info = engine.open(str(sample_pdf))
    engine.run(info.doc_id, "pages.delete", {"indexes": [0]})
    engine.run(info.doc_id, "export.text", {"path": str(tmp_path / "out.txt")})
    text = (tmp_path / "out.txt").read_text(encoding="utf-8")
    assert "Sample page 1" not in text and "Sample page 2" in text


def test_create_blank_pages(engine, tmp_path):
    path = create(engine, "blank", path=str(tmp_path / "blank.pdf"), page_size="a4", count=3,
                  landscape=True)  # fmt: skip
    with pymupdf.open(path) as doc:
        assert doc.page_count == 3
        assert (doc[0].rect.width, doc[0].rect.height) == (842, 595)
    with pytest.raises(EngineError, match="page size"):
        create(engine, "blank", path=str(tmp_path / "x.pdf"), page_size="napkin")
    with pytest.raises(EngineError, match="between 1"):
        create(engine, "blank", path=str(tmp_path / "x.pdf"), count=0)


def make_images(folder) -> list[str]:
    """A 300x200 PNG at 150 dpi, a 200x400 JPEG at 72 dpi and a 100x100 transparent PNG."""
    wide = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 200), False)
    wide.set_rect(wide.irect, (220, 40, 40))
    wide.set_dpi(150, 150)
    tall = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 400), False)
    tall.set_rect(tall.irect, (40, 160, 40))
    tall.set_dpi(72, 72)
    clear = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), True)
    clear.set_rect(clear.irect, (0, 0, 255, 128))
    paths = [str(folder / "wide.png"), str(folder / "tall.jpg"), str(folder / "clear.png")]
    wide.save(paths[0])
    (folder / "tall.jpg").write_bytes(tall.tobytes("jpeg"))
    clear.save(paths[2])
    return paths


def test_create_from_images(engine, tmp_path):
    images = make_images(tmp_path)
    fit = create(engine, "from_images", paths=images, path=str(tmp_path / "fit.pdf"))
    with pymupdf.open(fit) as doc:
        assert [(round(p.rect.width), round(p.rect.height)) for p in doc][:2] == [
            (144, 96),  # 300 px at 150 dpi
            (200, 400),
        ]
        filters = {doc.xref_get_key(i[0], "Filter")[1] for p in doc for i in p.get_images(True)}
        assert "/DCTDecode" in filters, "JPEG data is embedded as is"
    paper = create(engine, "from_images", paths=images[::-1], path=str(tmp_path / "a4.pdf"),
                   page_size="a4", margin=36)  # fmt: skip
    with pymupdf.open(paper) as doc:
        assert doc.page_count == 3
        sizes = [(round(p.rect.width), round(p.rect.height)) for p in doc]
        assert sizes == [(595, 842), (595, 842), (842, 595)], "wide images get landscape pages"
        (box,) = [info["bbox"] for info in doc[1].get_image_info()]
        assert box[0] >= 36 and box[3] <= 842 - 36
        assert abs((box[0] + box[2]) / 2 - 595 / 2) < 1, "centered"
    with pytest.raises(EngineError, match="Can't find"):
        create(engine, "from_images", paths=[str(tmp_path / "gone.png")], path=paper)
    (tmp_path / "fake.png").write_bytes(b"not an image")
    with pytest.raises(EngineError, match="isn't an image"):
        create(engine, "from_images", paths=[str(tmp_path / "fake.png")], path=paper)


def test_create_from_text_and_markdown(engine, tmp_path):
    source = tmp_path / "notes.txt"
    source.write_text("First line\n    indented line\n\fSecond page\n", encoding="utf-8")
    path = create(engine, "from_text", source=str(source), path=str(tmp_path / "notes.pdf"),
                  font="mono", font_size=10)  # fmt: skip
    with pymupdf.open(path) as doc:
        assert doc.page_count == 2
        assert "indented line" in doc[0].get_text() and "Second page" in doc[1].get_text()
        assert doc.metadata["title"] == "notes"
    markdown = tmp_path / "readme.md"
    markdown.write_text(
        "# Big Title\n\nSome **bold** text.\n\n- one\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |\n",
        encoding="utf-8",
    )
    path = create(engine, "from_text", source=str(markdown), path=str(tmp_path / "readme.pdf"))
    with pymupdf.open(path) as doc:
        spans = [s for b in doc[0].get_text("dict")["blocks"] for line in b.get("lines", [])
                 for s in line["spans"]]  # fmt: skip
        title = next(s for s in spans if s["text"] == "Big Title")
        assert title["size"] > 16
        assert any("Bold" in s["font"] and s["text"] == "bold" for s in spans)
        assert "**" not in doc[0].get_text() and "one" in doc[0].get_text()
    with pytest.raises(EngineError, match="Can't read"):
        create(engine, "from_text", source=str(tmp_path / "gone.txt"), path=path)
    with pytest.raises(EngineError, match="font"):
        create(engine, "from_text", source=str(markdown), path=path, font="comic")


def test_markdown_conversion():
    from pdfchat.core.ops.create import markdown_to_html

    page = markdown_to_html(
        "Title\n=====\n\n1. one\n2. two\n   - nested\n\n> quote\n\n```\ncode <b>\n```\n\n"
        "A [link](https://x.org) and `a*b`.\n"
    )
    assert "<h1>Title</h1>" in page
    assert "<ol><li>one</li><li>two<ul><li>nested</li></ul></li></ol>" in page.replace("\n", "")
    assert "<blockquote><p>quote</p></blockquote>" in page
    assert "<pre><code>code &lt;b&gt;</code></pre>" in page
    assert '<a href="https://x.org">link</a>' in page and "<code>a*b</code>" in page


def test_docx_survives_a_round_trip_through_python_docx(engine, corpus, tmp_path):
    export(engine, corpus["outline-links"], "docx", tmp_path / "out.docx")
    document = Document(tmp_path / "out.docx")
    buffer = io.BytesIO()
    document.save(buffer)
    assert Document(io.BytesIO(buffer.getvalue())).paragraphs
    assert document.core_properties.title == "outline-links"
    assert document.core_properties.author == ""


def test_tables_on_rotated_pages_are_placed_once(tmp_path):
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine

    doc = pymupdf.open()
    page = doc.new_page(width=400, height=600)
    for i in range(4):
        page.draw_line((50, 100 + i * 30), (350, 100 + i * 30))
    for x in (50, 200, 350):
        page.draw_line((x, 100), (x, 190))
    for r in range(3):
        page.insert_text((60, 120 + r * 30), f"Alpha{r}")
        page.insert_text((210, 120 + r * 30), f"Beta{r}")
    page.set_rotation(90)
    source = tmp_path / "rotated-table.pdf"
    doc.save(source)
    engine = PyMuPDFEngine()
    info = engine.open(str(source))
    [table] = engine.run(info.doc_id, "tables.find", {"page": 0})
    x0, y0, x1, y1 = table.rect
    assert 400 <= x0 < x1 <= 510 and 40 <= y0 < y1 <= 360, "displayed coordinates"
    markdown = tmp_path / "out.md"
    engine.run(info.doc_id, "export.markdown", {"path": str(markdown)})
    text = markdown.read_text(encoding="utf-8")
    assert text.count("Alpha1") == 1, "the table's text appears once, as a table"
    engine.close_all()
