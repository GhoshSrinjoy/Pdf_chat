"""The Extract tool: table, image, figure and text extraction, and its panel."""

import csv
import hashlib
import io
import pickle
from pathlib import Path

import pymupdf
import pytest
from openpyxl import load_workbook
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QFileDialog

from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.ops.extract import figure_areas
from pdfchat.core.worker import EngineClient
from pdfchat.ui.icons import ICONS
from pdfchat.ui.tools import discover
from pdfchat.ui.tools.extract import (
    FIGURES,
    IMAGES,
    TABLES,
    TEXT,
    TOOL,
    ExtractPanel,
    human_size,
    table_html,
)

TIMEOUT_MS = 60_000
REGIONS = [
    ["Region", "Units", "Share", "Code"],
    ["Nord", "1,200", "12.5%", "007"],
    ["Süd", "980", "-6.1%", "042"],
    ["East", "2,450", "3.1%", "100"],
]
VISITS = [["Site", "Visits", "Hours"], ["Alder", "14", "3.5"], ["Birch", "9", "2.0"],
          ["Cedar", "21", "6.25"]]  # fmt: skip
PROSE = (
    "Revenue grew in every region this quarter, and the team expects the same next year. "
    "Costs stayed flat while the new archive went live ahead of schedule."
)


# Sample documents


def _ruled_table(page: pymupdf.Page, rows: list[list[str]], x: float, y: float) -> pymupdf.Rect:
    width, height = 100, 22
    shape = page.new_shape()
    for r in range(len(rows) + 1):
        shape.draw_line((x, y + height * r), (x + width * len(rows[0]), y + height * r))
    for c in range(len(rows[0]) + 1):
        shape.draw_line((x + width * c, y), (x + width * c, y + height * len(rows)))
    shape.finish(color=(0, 0, 0), width=0.8)
    shape.commit()
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            page.insert_text((x + width * c + 6, y + height * r + 15), text, fontsize=10)
    return pymupdf.Rect(x, y, x + width * len(rows[0]), y + height * len(rows))


def _bar_chart(page: pymupdf.Page, left: float, base: float) -> pymupdf.Rect:
    shape = page.new_shape()
    for i, value in enumerate((40, 70, 55, 90)):
        x = left + 20 + i * 60
        shape.draw_rect(pymupdf.Rect(x, base - value * 1.5, x + 36, base))
        shape.finish(color=None, fill=(0.2 + 0.15 * i, 0.45, 0.8))
    shape.draw_polyline([(left, base - 150), (left, base), (left + 260, base)])
    shape.finish(color=(0, 0, 0), width=1, closePath=False)
    shape.commit()
    for i, label in enumerate(("Q1", "Q2", "Q3", "Q4")):
        page.insert_text((left + 30 + i * 60, base + 16), label, fontsize=10)
    for tick in (0, 50, 100):
        page.insert_text((left - 20, base - tick * 1.5 + 3), str(tick), fontsize=8)
    return pymupdf.Rect(left, base - 150, left + 260, base)


def _gradient_jpeg() -> bytes:
    samples = bytes(
        channel
        for y in range(120)
        for x in range(160)
        for channel in (x * 255 // 159, y * 255 // 119, 150)
    )
    return pymupdf.Pixmap(pymupdf.csRGB, 160, 120, samples, False).tobytes("jpeg")


def _alpha_png(size: int = 64) -> pymupdf.Pixmap:
    base = pymupdf.Pixmap(pymupdf.csRGB, size, size, b"\x20\x80\xe0" * size * size, False)
    pixmap = pymupdf.Pixmap(base, 1)
    pixmap.set_alpha(bytes((x * 255 // (size - 1)) for _ in range(size) for x in range(size)))
    return pixmap


@pytest.fixture(scope="module")
def report_pdf(tmp_path_factory) -> dict:
    """Page 1: a ruled table above a vector bar chart. Page 2: a borderless table between
    paragraphs, a JPEG shown twice, a picture with transparency and a tiny one. Page 3: a
    ruled table on a page turned 90 degrees."""
    folder = tmp_path_factory.mktemp("extract")
    jpeg = _gradient_jpeg()
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Quarterly report", fontsize=20)
    page.insert_textbox(pymupdf.Rect(72, 90, 540, 140), PROSE, fontsize=10)
    table = _ruled_table(page, REGIONS, 72, 150)
    chart = _bar_chart(page, 120, 470)
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(72, 60, 540, 130), PROSE + " " + PROSE, fontsize=10)
    for r, row in enumerate(VISITS):
        for c, text in enumerate(row):
            page.insert_text((90 + 110 * c, 160 + 18 * r), text, fontsize=10)
    page.insert_textbox(pymupdf.Rect(72, 250, 540, 330), PROSE + " " + PROSE, fontsize=10)
    xref = page.insert_image(pymupdf.Rect(72, 400, 232, 520), stream=jpeg)
    page.insert_image(pymupdf.Rect(300, 400, 460, 520), xref=xref)
    page.insert_image(pymupdf.Rect(72, 560, 136, 624), pixmap=_alpha_png())
    tiny = pymupdf.Pixmap(pymupdf.csRGB, 16, 16, b"\xff\x00\x00" * 256, False)
    page.insert_image(pymupdf.Rect(200, 560, 216, 576), pixmap=tiny)
    page = doc.new_page()
    turned = _ruled_table(page, REGIONS, 72, 150)
    page.insert_text((72, 300), "After the table", fontsize=11)
    page.set_rotation(90)
    shown = turned * page.rotation_matrix
    path = folder / "report.pdf"
    doc.save(path)
    doc.close()
    return {"path": path, "table": table, "chart": chart, "turned": shown,
            "jpeg": hashlib.sha256(jpeg).hexdigest()}  # fmt: skip


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def run(engine, source, name, **kwargs):
    info = engine.open(str(source))
    return engine.run(info.doc_id, name, kwargs)


def expected_rows(corpus, corpus_manifest, name):
    path = corpus[name].with_name(corpus_manifest[name]["expect"]["csv"])
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle))


def close(a, b, tolerance=3.0) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b, strict=True))


def ink(image: QImage) -> float:
    """Share of sampled pixels that aren't white."""
    image = image.convertToFormat(QImage.Format.Format_RGB32)
    points = [(x, y) for y in range(0, image.height(), 3) for x in range(0, image.width(), 3)]
    return sum(image.pixelColor(x, y) != QColor("white") for x, y in points) / len(points)


def plain(value) -> bool:
    """Whether a result is only builtins, so the UI process unpickles it without PyMuPDF."""
    if isinstance(value, dict):
        return all(isinstance(k, str) and plain(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return all(plain(v) for v in value)
    return value is None or isinstance(value, str | bytes | int | float | bool)


# Tables


def test_ruled_and_borderless_tables_match_the_corpus(engine, corpus, corpus_manifest):
    for name, kind in (("table-ruled", "lines"), ("table-borderless", "text")):
        found = run(engine, corpus[name], "extract.tables")
        assert len(found) == 1, name
        table = found[0]
        assert table["strategy"] == kind and table["page"] == 0 and table["number"] == 1
        assert table["rows"] == expected_rows(corpus, corpus_manifest, name)
        assert table["preview"].startswith(b"\x89PNG")
    assert run(engine, corpus["table-borderless"], "extract.tables", strategy="lines") == []
    ruled = run(engine, corpus["table-ruled"], "extract.tables", strategy="lines")
    assert close(ruled[0]["rect"], (72, 100, 522, 292))


def test_merged_header_cells_are_kept(engine, corpus, corpus_manifest, tmp_path):
    table = run(engine, corpus["table-merged-cells"], "extract.tables")[0]
    assert table["rows"] == expected_rows(corpus, corpus_manifest, "table-merged-cells")
    assert sorted(table["merges"]) == [(0, 0, 0, 1), (0, 2, 0, 4)]
    target = tmp_path / "merged.xlsx"
    engine.run(None, "extract.save_tables", {"path": str(target), "tables": [table]})
    sheet = load_workbook(target).active
    assert sorted(str(r) for r in sheet.merged_cells.ranges) == ["A1:B1", "C1:E1"]
    assert sheet["A1"].value == "Name" and sheet["C1"].value == "Values"


def test_borderless_table_among_paragraphs(engine, report_pdf):
    found = run(engine, report_pdf["path"], "extract.tables", pages=[1])
    assert [t["strategy"] for t in found] == ["text"]
    assert found[0]["rows"] == VISITS, "the paragraphs around it stay out"


def test_running_text_is_not_a_table(engine, corpus):
    for name in ("multi-column", "text-basic", "headers-footers-hyphenation", "vector-chart"):
        assert run(engine, corpus[name], "extract.tables") == [], name


def test_tables_on_a_turned_page_are_where_they_show(engine, report_pdf):
    table = run(engine, report_pdf["path"], "extract.tables", pages=[2])[0]
    assert close(table["rect"], tuple(report_pdf["turned"]))
    assert len(table["rows"]) == 4  # a column of the table as authored, read as displayed
    text = run(engine, report_pdf["path"], "extract.text", pages=[2])
    assert text.count("1,200") == 1, "the table's text isn't repeated as paragraphs"


def test_table_from_a_drawn_box(engine, corpus, corpus_manifest, report_pdf):
    rows = expected_rows(corpus, corpus_manifest, "table-borderless")
    whole = run(engine, corpus["table-borderless"], "extract.tables", pages=[0],
                area=(70, 95, 470, 300))  # fmt: skip
    assert len(whole) == 1 and whole[0]["strategy"] == "area"
    assert whole[0]["rows"] == rows and whole[0]["rect"] == (70, 95, 470, 300)
    two_rows = run(engine, corpus["table-borderless"], "extract.tables", pages=[0],
                   area=(70, 95, 470, 140))  # fmt: skip
    assert two_rows[0]["rows"] == rows[:2]
    ruled = run(engine, report_pdf["path"], "extract.tables", pages=[0], area=(60, 140, 500, 260))
    assert ruled[0]["strategy"] == "lines" and ruled[0]["rows"] == REGIONS
    empty = run(engine, corpus["table-borderless"], "extract.tables", pages=[0],
                area=(300, 600, 500, 700))  # fmt: skip
    assert empty == []
    with pytest.raises(EngineError, match="one page"):
        run(engine, report_pdf["path"], "extract.tables", pages=[0, 1], area=(0, 0, 9, 9))


def test_copy_formats_of_a_table(engine, report_pdf):
    table = run(engine, report_pdf["path"], "extract.tables", pages=[0])[0]
    assert table["rows"] == REGIONS
    assert table["tsv"].split("\r\n")[1] == "Nord\t1,200\t12.5%\t007"
    lines = table["markdown"].splitlines()
    assert (
        lines[0] == "| Region | Units | Share | Code |" and lines[1] == "| --- | --- | --- | --- |"
    )
    html = table_html([["a<b", "x\ny"]])
    assert "<td>a&lt;b</td><td>x<br>y</td>" in html and html.startswith("<table")


def test_save_tables_as_excel_csv_and_markdown(engine, tmp_path):
    tables = [{"title": "Page 1 table 1", "rows": REGIONS},
              {"title": "Page 1 table 1", "rows": VISITS}]  # fmt: skip
    workbook = tmp_path / "tables.xlsx"
    assert engine.run(None, "extract.save_tables", {"path": str(workbook), "tables": tables}) == (
        str(workbook)
    )
    book = load_workbook(workbook)
    assert book.sheetnames == ["Page 1 table 1", "Page 1 table 1 (2)"]
    sheet = book["Page 1 table 1"]
    assert sheet["B2"].value == 1200 and sheet["B2"].number_format == "#,##0"
    assert sheet["C2"].value == pytest.approx(0.125) and sheet["C3"].value == pytest.approx(-0.061)
    assert sheet["D2"].value == "007", "leading zeros stay text"
    assert sheet["A3"].value == "Süd" and sheet["A1"].font.bold
    assert book["Page 1 table 1 (2)"]["C4"].value == pytest.approx(6.25)

    comma = tmp_path / "regions.csv"
    engine.run(None, "extract.save_tables", {"path": str(comma), "tables": tables[:1]})
    data = comma.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf"), "Excel needs the byte order mark for UTF-8"
    assert list(csv.reader(io.StringIO(data.decode("utf-8-sig")))) == REGIONS

    markdown = tmp_path / "tables.md"
    engine.run(None, "extract.save_tables", {"path": str(markdown), "tables": tables})
    text = markdown.read_text(encoding="utf-8")
    assert text.startswith("## Page 1 table 1\n\n| Region |") and "| Cedar | 21 | 6.25 |" in text

    with pytest.raises(EngineError, match="Can't save tables"):
        engine.run(None, "extract.save_tables", {"path": str(tmp_path / "t.doc"), "tables": tables})
    with pytest.raises(EngineError, match="no tables"):
        engine.run(None, "extract.save_tables", {"path": str(workbook), "tables": []})


# Images


def test_images_are_listed_with_their_format(engine, report_pdf):
    everything = run(engine, report_pdf["path"], "extract.images", pages=[1])
    assert [(i["format"], i["width"]) for i in everything] == [
        ("jpeg", 160), ("jpeg", 160), ("png", 64), ("png", 16)
    ]  # fmt: skip
    assert everything[0]["xref"] == everything[1]["xref"]
    assert everything[0]["digest"] == everything[1]["digest"] != everything[2]["digest"]
    assert close(everything[0]["rect"], (72, 400, 232, 520))
    assert all(image["preview"] for image in everything)
    chosen = run(engine, report_pdf["path"], "extract.images", pages=[1], min_size=32,
                 unique=True)  # fmt: skip
    assert [(i["format"], i["number"]) for i in chosen] == [("jpeg", 1), ("png", 3)]
    assert run(engine, report_pdf["path"], "extract.images", pages=[0]) == []


def test_images_are_saved_in_their_original_format(engine, report_pdf, tmp_path):
    found = run(engine, report_pdf["path"], "extract.images", pages=[1], min_size=32)
    folder = tmp_path / "pictures"
    written = run(engine, report_pdf["path"], "extract.save_images", folder=str(folder),
                  images=found, stem="report")  # fmt: skip
    assert [Path(p).name for p in written] == ["report-p2-1.jpg", "report-p2-3.png"]
    assert hashlib.sha256(Path(written[0]).read_bytes()).hexdigest() == report_pdf["jpeg"]
    picture = pymupdf.Pixmap(written[1])
    assert picture.alpha and (picture.width, picture.height) == (64, 64)
    again = run(engine, report_pdf["path"], "extract.save_images", folder=str(folder),
                images=found[:1], stem="report")  # fmt: skip
    assert Path(again[0]).name == "report-p2-1-2.jpg", "existing files are kept"


def test_corpus_images_keep_their_bytes_and_transparency(engine, corpus, corpus_manifest, tmp_path):
    found = run(engine, corpus["images-cmyk-jpeg"], "extract.images")
    assert [i["format"] for i in found] == ["png", "jpeg"]
    written = run(engine, corpus["images-cmyk-jpeg"], "extract.save_images",
                  folder=str(tmp_path), images=found)  # fmt: skip
    assert [Path(p).suffix for p in written] == [".png", ".jpg"]
    expected = corpus_manifest["images-cmyk-jpeg"]["expect"]["jpeg_sha256"]
    assert hashlib.sha256(Path(written[1]).read_bytes()).hexdigest() == expected
    assert pymupdf.Pixmap(written[0]).colorspace.n == 3, "CMYK becomes RGB in a PNG"
    alpha = run(engine, corpus["images-alpha"], "extract.images")
    data, ext = run(engine, corpus["images-alpha"], "extract.image", page=0,
                    xref=alpha[0]["xref"])  # fmt: skip
    assert ext == "png" and pymupdf.Pixmap(data).alpha


def test_one_image_as_a_file_or_for_the_clipboard(engine, report_pdf, tmp_path):
    image = run(engine, report_pdf["path"], "extract.images", pages=[1])[0]
    options = {key: image[key] for key in ("page", "xref", "rect", "width")}
    jpeg = run(engine, report_pdf["path"], "extract.save_image", path=str(tmp_path / "a.jpg"),
               **options)  # fmt: skip
    assert hashlib.sha256(Path(jpeg).read_bytes()).hexdigest() == report_pdf["jpeg"]
    png = run(engine, report_pdf["path"], "extract.save_image", path=str(tmp_path / "b.png"),
              **options)  # fmt: skip
    assert Path(png).read_bytes().startswith(b"\x89PNG")
    other = run(engine, report_pdf["path"], "extract.save_image", path=str(tmp_path / "c.gif"),
                **options)  # fmt: skip
    assert Path(other).name == "c.jpg", "the extension follows the format written"
    data, ext = run(engine, report_pdf["path"], "extract.image", png=True, **options)
    assert ext == "png" and data.startswith(b"\x89PNG")


# Figures


def test_vector_chart_is_found_with_its_labels(engine, corpus):
    figures = run(engine, corpus["vector-chart"], "extract.figures")
    assert len(figures) == 1
    rect = pymupdf.Rect(figures[0]["rect"])
    doc = pymupdf.open(corpus["vector-chart"])
    page = doc[0]
    for label in ("Q1", "Q4", "Quarter", "100", "USD"):
        hit = max(page.search_for(label), key=lambda found: found.y0)  # "Quarter" is in the title
        assert rect.contains(hit), label
    assert not rect.intersects(page.search_for("Quarterly Revenue")[0]), "a title isn't a label"
    assert figures[0]["preview"].startswith(b"\x89PNG")


def test_backgrounds_rules_and_table_grids_are_not_figures(engine, corpus, report_pdf):
    for name in ("images-alpha", "headers-footers-hyphenation", "table-ruled", "text-basic"):
        assert run(engine, corpus[name], "extract.figures") == [], name
    figures = run(engine, report_pdf["path"], "extract.figures", pages=[0])
    assert len(figures) == 1
    rect = pymupdf.Rect(figures[0]["rect"])
    assert rect.contains(report_pdf["chart"])
    assert not rect.intersects(report_pdf["table"]), "the table's cells aren't chart labels"


def test_figure_as_png_and_svg(engine, report_pdf, tmp_path, qapp):
    rect = run(engine, report_pdf["path"], "extract.figures", pages=[0])[0]["rect"]
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    data = run(engine, report_pdf["path"], "extract.figure_png", page=0, rect=rect, dpi=144)
    picture = QImage.fromData(data)
    assert abs(picture.width() - 2 * width) <= 2 and abs(picture.height() - 2 * height) <= 2
    assert ink(picture) > 0.1

    svg = run(engine, report_pdf["path"], "extract.figure_svg", page=0, rect=rect)
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    assert renderer.isValid()
    size = renderer.defaultSize()
    assert abs(size.width() - width) <= 1 and abs(size.height() - height) <= 1
    drawn = QImage(size, QImage.Format.Format_RGB32)
    drawn.fill(QColor("white"))
    painter = QPainter(drawn)
    renderer.render(painter)
    painter.end()
    assert ink(drawn) > 0.1
    page_svg = pymupdf.open(report_pdf["path"])[0].get_svg_image()
    assert len(svg) < len(page_svg), "text outside the figure is left out"

    for name in ("chart.png", "chart.svg"):
        target = tmp_path / name
        written = run(engine, report_pdf["path"], "extract.save_figure", path=str(target),
                      page=0, rect=rect, dpi=96)  # fmt: skip
        assert written == str(target) and target.stat().st_size > 500
    assert pymupdf.Pixmap(str(tmp_path / "chart.png")).xres == 96
    with pytest.raises(EngineError, match=r"\.png or \.svg"):
        run(engine, report_pdf["path"], "extract.save_figure", path=str(tmp_path / "c.gif"),
            page=0, rect=rect)  # fmt: skip
    with pytest.raises(EngineError, match="resolution"):
        run(engine, report_pdf["path"], "extract.figure_png", page=0, rect=rect, dpi=10)


def test_figures_on_a_turned_page():
    doc = pymupdf.open()
    page = doc.new_page()
    chart = _bar_chart(page, 150, 400)
    page.set_rotation(90)
    areas = figure_areas(page)
    assert len(areas) == 1 and areas[0].contains(chart * page.rotation_matrix)


# Text


def test_text_in_reading_order(engine, corpus):
    text = run(engine, corpus["multi-column"], "extract.text")
    positions = [text.index(f"Paragraph {n}.") for n in range(1, 11)]
    assert positions == sorted(positions), "the left column is read before the right one"
    assert text.startswith("A Two-Column Article\n\nParagraph 1.")
    markdown = run(engine, corpus["multi-column"], "extract.text", format="markdown")
    assert markdown.startswith("# A Two-Column Article\n\n")
    table = run(engine, corpus["table-ruled"], "extract.text")
    assert "Col1\tCol2\tCol3\tCol4\tCol5" in table
    assert "| Col1 | Col2 |" in run(
        engine, corpus["table-ruled"], "extract.text", format="markdown"
    )
    with pytest.raises(EngineError, match="Unknown text format"):
        run(engine, corpus["table-ruled"], "extract.text", format="html")


def test_save_text(engine, tmp_path):
    target = tmp_path / "notes.md"
    assert engine.run(None, "extract.save_text", {"path": str(target), "text": "# Hi"}) == str(
        target
    )
    assert target.read_text(encoding="utf-8") == "# Hi\n"


# Contract


def test_results_are_plain_data(engine, report_pdf, corpus):
    path = report_pdf["path"]
    for name, kwargs in (("extract.tables", {}), ("extract.images", {}),
                         ("extract.figures", {}), ("extract.text", {})):  # fmt: skip
        result = run(engine, path, name, **kwargs)
        assert plain(result), name
        assert b"pymupdf" not in pickle.dumps(result), name


def test_documents_that_forbid_copying_are_refused(engine, corpus):
    for name in ("extract.tables", "extract.images", "extract.figures", "extract.text"):
        with pytest.raises(EngineError, match="don't allow copying"):
            run(engine, corpus["encrypted-owner-only"], name)
    with pytest.raises(EngineError, match="Unknown table detection"):
        run(engine, corpus["table-ruled"], "extract.tables", strategy="magic")


# The panel


class FakeHost:
    """The parts of the main window the Extract panel uses, recording what it asks for."""

    def __init__(self, engine: EngineClient, info=None) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.overlays: list[dict] = []
        self.areas: list[tuple] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.chats: list[str] = []
        self.view_tools: list[str] = []
        self.visited: list[int] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index
        self.visited.append(index)

    def apply_edit(self, future) -> None: ...

    def request_area(self, prompt, callback) -> None:
        self.areas.append((prompt, callback))

    def request_point(self, prompt, callback) -> None: ...

    def set_overlays(self, rects_by_page) -> None:
        self.overlays.append(rects_by_page)

    def open_paths(self, paths) -> None: ...

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))

    def open_chat(self, prompt=None) -> None:
        self.chats.append(prompt)

    def set_view_tool(self, name: str, **options) -> None:
        self.view_tools.append(name)


@pytest.fixture(scope="module")
def client():
    with EngineClient() as engine:
        yield engine


def host_for(client, path) -> FakeHost:
    return FakeHost(client, client.open(str(path)).result(TIMEOUT_MS / 1000))


def extract_panel(qtbot, host, mode=TABLES) -> ExtractPanel:
    panel = ExtractPanel(host)
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    panel.resize(300, 760)
    panel.show()
    panel.select_mode(mode)
    return panel


def wait_idle(qtbot, panel) -> None:
    qtbot.waitUntil(lambda: not panel.running, timeout=TIMEOUT_MS)


def answer_save(monkeypatch, folder: Path, name: str | None = None) -> list[tuple]:
    """Make the save dialog choose ``name`` (by default the name it suggests) in ``folder``;
    returns what the dialogs were asked: (caption, suggested name, filter)."""
    asked = []

    def save_as(_parent, caption, directory, file_filter):
        asked.append((caption, Path(directory).name, file_filter))
        return str(folder / (name or Path(directory).name)), file_filter

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(save_as))
    return asked


def answer_folder(monkeypatch, folder: Path) -> None:
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(lambda *_a: str(folder)))


def test_tool_is_discovered():
    tools = {tool.id: tool for tool in discover()}
    assert tools["extract"] == TOOL
    assert TOOL.category == "Create & convert" and TOOL.icon in ICONS and TOOL.needs_document
    assert human_size(56_115) == "56 KB" and human_size(812) == "812 bytes"


def test_find_a_table_then_copy_it_and_ask_about_it(qtbot, client, corpus, corpus_manifest):
    host = host_for(client, corpus["table-ruled"])
    panel = extract_panel(qtbot, host)
    qtbot.mouseClick(panel.find_buttons[TABLES], Qt.MouseButton.LeftButton)
    assert panel.running and not panel.progress_box.isHidden()
    wait_idle(qtbot, panel)
    assert panel.table_list.count() == 1 and not panel.table_list.isHidden()
    assert panel.status.text() == "1 table on page 1"
    item = panel.table_list.item(0)
    assert item.text() == "Table 1" and item.data(Qt.ItemDataRole.UserRole + 1) == (
        "8 rows \u00d7 5 columns"
    )
    panel.table_list.setCurrentRow(0)
    assert host.overlays[-1] == {0: [pytest.approx((72, 100, 522, 292), abs=3)]}
    panel.table_list.setFocus()
    qtbot.keyClick(panel.table_list, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    clipboard = QGuiApplication.clipboard().mimeData()
    rows = expected_rows(corpus, corpus_manifest, "table-ruled")
    assert clipboard.text().split("\r\n")[0] == "\t".join(rows[0])
    assert "<td>R1C1</td>" in clipboard.html()
    assert host.messages[-1].startswith("Copied the table")
    panel.ask_button.click()
    assert host.chats and "| Col1 | Col2 |" in host.chats[-1] and "page 1" in host.chats[-1]


def test_draw_a_box_around_a_table(qtbot, client, corpus):
    host = host_for(client, corpus["table-borderless"])
    panel = extract_panel(qtbot, host)
    panel.table_box_button.click()
    prompt, chosen = host.areas[-1]
    assert "table" in prompt and "Esc" in panel.status.text()
    chosen(0, (70, 95, 470, 300))
    wait_idle(qtbot, panel)
    assert panel.table_list.count() == 1
    result = panel.current_result()
    assert result["strategy"] == "area" and result["rows"][1][0] == "R1C1"
    assert host.overlays[-1] == {0: [(70, 95, 470, 300)]}
    assert panel.status.text() == "Read the table in your box."

    panel.draw_box()  # leaving the tool stops waiting for the box
    _prompt, late = host.areas[-1]
    panel.deactivated()
    assert host.view_tools == ["select"] and host.overlays[-1] == {}
    late(0, (70, 95, 470, 140))
    qtbot.wait(50)
    assert panel.table_list.count() == 1 and not panel.running


def test_save_tables_from_the_panel(qtbot, client, report_pdf, tmp_path, monkeypatch):
    host = host_for(client, report_pdf["path"])
    panel = extract_panel(qtbot, host)
    panel.pages_combo.setCurrentIndex(2)  # chosen pages
    assert not panel.range_edit.isHidden()
    qtbot.keyClicks(panel.range_edit, "1-2")
    qtbot.keyClick(panel.range_edit, Qt.Key.Key_Return)  # Return finds
    wait_idle(qtbot, panel)
    assert panel.table_list.count() == 2 and panel.status.text() == "2 tables on 2 pages"
    panel.table_list.setCurrentRow(0)
    asked = answer_save(monkeypatch, tmp_path)
    panel.save_table("xlsx")
    wait_idle(qtbot, panel)
    assert asked[-1] == ("Save Table as Excel", "report page 1 table.xlsx",
                         "Excel workbooks (*.xlsx)")  # fmt: skip
    assert load_workbook(tmp_path / "report page 1 table.xlsx").active["B2"].value == 1200
    assert panel.result_label.text() == "Saved report page 1 table.xlsx"
    assert not panel.result_card.isHidden() and not panel.open_button.isHidden()
    panel.save_table("csv")
    wait_idle(qtbot, panel)
    assert (tmp_path / "report page 1 table.csv").exists()
    panel.save_all_tables("xlsx")
    wait_idle(qtbot, panel)
    book = load_workbook(tmp_path / "report tables.xlsx")
    assert book.sheetnames == ["Page 1 table 1", "Page 2 table 2"]
    assert not host.errors


def test_page_range_mistakes_are_shown(qtbot, client, corpus):
    host = host_for(client, corpus["table-ruled"])
    panel = extract_panel(qtbot, host)
    panel.pages_combo.setCurrentIndex(2)
    panel.find()
    assert panel.range_error.text().startswith("Enter page numbers") and not panel.running
    panel.range_edit.setText("3")
    panel.find()
    assert "no page 3" in panel.range_error.text() and not panel.running
    panel.range_edit.setText("1")
    panel.find()
    assert panel.range_error.isHidden()
    wait_idle(qtbot, panel)
    assert panel.table_list.count() == 1


def test_images_are_found_copied_and_saved(qtbot, client, report_pdf, tmp_path, monkeypatch):
    host = host_for(client, report_pdf["path"])
    panel = extract_panel(qtbot, host, IMAGES)
    panel.skip_small.setChecked(True)
    panel.skip_repeats.setChecked(True)
    panel.pages_combo.setCurrentIndex(1)  # all pages
    panel.find()
    wait_idle(qtbot, panel)
    assert panel.image_list.count() == 2
    assert [panel.image_list.item(r).text() for r in range(2)] == ["JPEG image", "PNG image"]
    assert panel.status.text() == "2 images on page 2"
    panel.image_list.setCurrentRow(0)
    assert host.visited[-1] == 1, "choosing an image shows its page"
    panel.copy()
    wait_idle(qtbot, panel)
    copied = QGuiApplication.clipboard().image()
    assert (copied.width(), copied.height()) == (160, 120)
    panel.image_list.selectAll()
    marks = host.overlays[-1]
    assert list(marks) == [1] and len(marks[1]) == 2
    assert sorted(marks[1])[0] == pytest.approx((72, 400, 232, 520), abs=1)
    assert sorted(marks[1])[1] == pytest.approx((72, 560, 136, 624), abs=1)
    folder = tmp_path / "pictures"
    folder.mkdir()
    answer_folder(monkeypatch, folder)
    panel.save_selected_images()
    wait_idle(qtbot, panel)
    assert sorted(p.name for p in folder.iterdir()) == ["report-p2-1.jpg", "report-p2-3.png"]
    assert panel.result_label.text() == "Saved 2 files" and panel.open_button.isHidden()

    panel.image_list.setCurrentRow(0)  # one image: a file name, in its own format
    answer_save(monkeypatch, tmp_path)
    panel.save_selected_images()
    wait_idle(qtbot, panel)
    single = tmp_path / "report-p2-1.jpg"
    assert hashlib.sha256(single.read_bytes()).hexdigest() == report_pdf["jpeg"]
    assert not host.errors


def test_figures_are_found_drawn_and_saved(qtbot, client, corpus, tmp_path, monkeypatch):
    host = host_for(client, corpus["vector-chart"])
    panel = extract_panel(qtbot, host, FIGURES)
    panel.find()
    wait_idle(qtbot, panel)
    assert panel.figure_list.count() == 1
    panel.figure_list.setCurrentRow(0)
    panel.figure_format.setCurrentIndex(panel.figure_format.findData("svg"))
    assert panel.dpi_combo.isHidden(), "SVG has no resolution"
    answer_save(monkeypatch, tmp_path)
    panel.save_figure()
    wait_idle(qtbot, panel)
    svg = tmp_path / "vector-chart page 1 figure.svg"
    assert svg.read_text(encoding="utf-8").startswith("<svg")

    panel.draw_box()
    _prompt, chosen = host.areas[-1]
    chosen(0, (100, 100, 300, 200))
    assert panel.figure_list.count() == 2
    added = panel.figure_list.currentItem()
    assert added.text() == "Figure 2" and added.data(Qt.ItemDataRole.UserRole + 1) == "Your box"
    qtbot.waitUntil(lambda: added.data(Qt.ItemDataRole.DecorationRole) is not None)
    panel.copy()
    wait_idle(qtbot, panel)
    assert not QGuiApplication.clipboard().image().isNull()

    panel.figure_format.setCurrentIndex(panel.figure_format.findData("png"))
    folder = tmp_path / "figures"
    folder.mkdir()
    answer_folder(monkeypatch, folder)
    panel.save_all_figures()
    wait_idle(qtbot, panel)
    assert sorted(p.name for p in folder.iterdir()) == [
        "vector-chart-p1-figure-1.png", "vector-chart-p1-figure-2.png"
    ]  # fmt: skip
    assert not host.errors


def test_text_in_both_formats(qtbot, client, corpus, tmp_path, monkeypatch):
    host = host_for(client, corpus["multi-column"])
    panel = extract_panel(qtbot, host, TEXT)
    panel._text_formats.button(0).click()
    panel.find()
    wait_idle(qtbot, panel)
    text = panel.text_view.toPlainText()
    assert text.startswith("A Two-Column Article") and "words from 1 page" in panel.status.text()
    panel._text_formats.button(1).click()  # Markdown reads the pages again
    wait_idle(qtbot, panel)
    assert panel.text_view.toPlainText().startswith("# A Two-Column Article")
    panel.copy()
    assert QGuiApplication.clipboard().text().startswith("# A Two-Column")
    answer_save(monkeypatch, tmp_path, "out")
    panel.save_text()
    wait_idle(qtbot, panel)
    assert (tmp_path / "out.md").read_text(encoding="utf-8").startswith("# A Two-Column")


def test_cancel_and_document_changes(qtbot, client, corpus):
    host = host_for(client, corpus["long-1200-pages"])
    panel = extract_panel(qtbot, host, TEXT)
    panel.pages_combo.setCurrentIndex(1)  # all 1,200 pages, one request each
    panel.find()
    qtbot.waitUntil(lambda: panel.progress.value() >= 3, timeout=TIMEOUT_MS)
    assert panel.progress.maximum() == 1200 and " of 1200)" in panel.progress_label.text()
    assert not panel._modes.button(TABLES).isEnabled(), "the mode stays while reading"
    qtbot.keyClick(panel, Qt.Key.Key_Escape)
    assert not panel.running and panel.status.text().startswith("Stopped.")
    assert panel.text_view.toPlainText(), "what was read so far stays"
    assert panel._modes.button(TABLES).isEnabled()

    other = client.open(str(corpus["table-ruled"])).result(TIMEOUT_MS / 1000)
    host.info = other
    panel.document_changed(other)
    assert panel.text_view.toPlainText() == "" and panel.text_view.isHidden()
    assert host.overlays[-1] == {} and panel.status.isHidden()


def test_keyboard_moves_between_modes(qtbot, client, corpus):
    host = host_for(client, corpus["table-ruled"])
    panel = extract_panel(qtbot, host, TABLES)
    button = panel._modes.button(TABLES)
    button.setFocus()
    qtbot.keyClick(button, Qt.Key.Key_Right)
    assert panel.mode() == IMAGES and panel.intro.text().startswith("Save the pictures")
    qtbot.keyClick(panel._modes.button(IMAGES), Qt.Key.Key_Left)
    qtbot.keyClick(panel._modes.button(TABLES), Qt.Key.Key_Left)
    assert panel.mode() == TEXT, "the arrows wrap around"
    again = ExtractPanel(host)
    qtbot.addWidget(again)
    assert again.mode() == TEXT, "the mode is remembered"


def test_themes_restyle_the_panel(qtbot, client, corpus, monkeypatch):
    from pdfchat.ui.theme import current_theme

    host = host_for(client, corpus["table-ruled"])
    panel = extract_panel(qtbot, host)
    panel.find()
    wait_idle(qtbot, panel)
    theme = current_theme()
    monkeypatch.setenv("PDFCHAT_THEME", "dark")
    theme.apply()
    try:
        assert theme.dark and theme.colors.surface in panel.styleSheet()
        assert "#ff6961" in panel.styleSheet()
        panel.grab()  # paints the result rows in the dark theme
    finally:
        monkeypatch.setenv("PDFCHAT_THEME", "light")
        theme.apply()
    assert theme.colors.surface in panel.styleSheet() and "#d70015" in panel.styleSheet()
