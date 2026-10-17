import os
from pathlib import Path

import pymupdf
import pytest
from docx import Document
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

from pdfchat.core.worker import EngineClient
from pdfchat.ui.icons import ICONS
from pdfchat.ui.tools import discover
from pdfchat.ui.tools.convert import TOOL as EXPORT_TOOL
from pdfchat.ui.tools.convert import ExportPanel, parse_pages
from pdfchat.ui.tools.create import TOOL as CREATE_TOOL
from pdfchat.ui.tools.create import CreatePanel

TIMEOUT_MS = 60_000
DASH = chr(0x2013)


class FakeHost:
    """The parts of the main window the tools use, recording what they ask for."""

    def __init__(self, engine: EngineClient, info=None) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.opened: list[str] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index

    def apply_edit(self, future) -> None: ...

    def request_area(self, prompt, callback) -> None: ...

    def request_point(self, prompt, callback) -> None: ...

    def set_overlays(self, rects_by_page) -> None: ...

    def open_paths(self, paths: list[str]) -> None:
        self.opened.extend(paths)

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


@pytest.fixture(scope="module")
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture
def opened(monkeypatch):
    """URLs passed to QDesktopServices.openUrl, as local paths."""
    urls: list[str] = []
    monkeypatch.setattr(
        QDesktopServices, "openUrl", staticmethod(lambda url: urls.append(url.toLocalFile()))
    )
    return urls


def host_for(engine, path) -> FakeHost:
    return FakeHost(engine, engine.open(str(path)).result(TIMEOUT_MS / 1000))


def export_panel(qtbot, host) -> ExportPanel:
    panel = ExportPanel(host)
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    panel.show()
    return panel


def save_as(monkeypatch, path, calls=None):
    def fake(parent, caption, directory, file_filter):
        if calls is not None:
            calls.append((caption, directory, file_filter))
        return str(path), file_filter

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(fake))


def wait_idle(qtbot, panel) -> None:
    qtbot.waitUntil(lambda: not panel.running, timeout=TIMEOUT_MS)


def test_tools_are_discovered():
    tools = {tool.id: tool for tool in discover()}
    assert tools["export"] == EXPORT_TOOL and tools["create"] == CREATE_TOOL
    for tool in (EXPORT_TOOL, CREATE_TOOL):
        assert tool.category == "Create & convert" and tool.icon in ICONS
    assert EXPORT_TOOL.needs_document and not CREATE_TOOL.needs_document


def test_page_ranges():
    assert parse_pages("1-3, 7", 10) == [0, 1, 2, 6]
    assert parse_pages("8-", 10) == [7, 8, 9]
    assert parse_pages("-2", 10) == [0, 1]
    assert parse_pages("3-1 2 3", 5) == [2, 1, 0]
    assert parse_pages(f"4 {DASH} 5; 5", 5) == [3, 4]
    with pytest.raises(ValueError, match="no page 11"):
        parse_pages("2, 11", 10)
    with pytest.raises(ValueError, match="isn't a page"):
        parse_pages("two", 10)
    with pytest.raises(ValueError, match="Enter the pages"):
        parse_pages(" , ", 10)


def test_export_to_word_then_open_and_show(
    qtbot, engine, sample_pdf, tmp_path, monkeypatch, opened
):
    host = host_for(engine, sample_pdf)
    panel = export_panel(qtbot, host)
    qtbot.mouseClick(panel.format_buttons["docx"], Qt.MouseButton.LeftButton)
    assert panel.selected_format().key == "docx" and panel.image_options.isHidden()
    calls = []
    save_as(monkeypatch, tmp_path / "report", calls)  # no extension: the panel adds it
    qtbot.mouseClick(panel.export_button, Qt.MouseButton.LeftButton)
    assert calls[0][1].endswith("sample.docx") and "*.docx" in calls[0][2]
    assert panel.running and not panel.busy.isHidden() and not panel.export_button.isEnabled()
    wait_idle(qtbot, panel)
    assert not host.errors
    target = tmp_path / "report.docx"
    texts = [p.text for p in Document(target).paragraphs]
    assert "Sample page 1" in texts and "Sample page 3" in texts
    assert not panel.result_card.isHidden() and panel.result_label.text() == "Saved report.docx"
    assert panel.busy.isHidden() and panel.export_button.isEnabled()
    assert host.messages == ["Exported to Microsoft Word"]
    qtbot.mouseClick(panel.open_button, Qt.MouseButton.LeftButton)
    qtbot.mouseClick(panel.folder_button, Qt.MouseButton.LeftButton)
    assert [Path(path) for path in opened] == [target, tmp_path]


def test_export_chosen_pages_as_jpeg_images(
    qtbot, engine, sample_pdf, tmp_path, monkeypatch, opened
):
    host = host_for(engine, sample_pdf)
    panel = export_panel(qtbot, host)
    panel.select_format("images")
    assert not panel.image_options.isHidden()
    panel.image_type.setCurrentIndex(panel.image_type.findData("jpeg"))
    panel.dpi.setCurrentIndex(panel.dpi.findData(72))
    qtbot.keyClicks(panel.range_edit, "2-3")
    assert panel.some_pages.isChecked(), "typing a range chooses it"
    folder = tmp_path / "pages"
    folder.mkdir()
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", staticmethod(lambda *args: str(folder))
    )
    panel.export()
    wait_idle(qtbot, panel)
    assert sorted(os.listdir(folder)) == ["sample-2.jpg", "sample-3.jpg"]
    image = pymupdf.Pixmap(str(folder / "sample-3.jpg"))
    assert (image.width, image.height) == (792, 612), "72 dpi, page 3 is turned"
    assert panel.result_label.text() == "Saved 2 images" and panel.open_button.isHidden()
    panel.folder_button.click()
    assert [Path(path) for path in opened] == [folder]


def test_export_current_page_as_markdown_is_remembered(
    qtbot, engine, sample_pdf, tmp_path, monkeypatch
):
    host = host_for(engine, sample_pdf)
    host.page = 1
    panel = export_panel(qtbot, host)
    panel.select_format("markdown")
    panel.current_page.click()
    save_as(monkeypatch, tmp_path / "page.md")
    panel.export()
    wait_idle(qtbot, panel)
    assert (tmp_path / "page.md").read_text(encoding="utf-8").strip() == "Sample page 2"
    assert export_panel(qtbot, host).selected_format().key == "markdown"


def test_export_errors_are_reported(qtbot, engine, corpus, tmp_path, monkeypatch):
    host = host_for(engine, corpus["text-basic"])
    panel = export_panel(qtbot, host)
    panel.select_format("xlsx")
    save_as(monkeypatch, tmp_path / "tables.xlsx")
    panel.export()
    wait_idle(qtbot, panel)
    assert host.errors and "No tables" in host.errors[0][1]
    assert panel.result_card.isHidden() and panel.export_button.isEnabled()
    assert not (tmp_path / "tables.xlsx").exists()


def test_invalid_page_range_is_shown_before_asking_for_a_file(
    qtbot, engine, sample_pdf, monkeypatch
):
    host = host_for(engine, sample_pdf)
    panel = export_panel(qtbot, host)
    calls = []
    save_as(monkeypatch, "unused.docx", calls)
    panel.some_pages.click()
    panel.range_edit.setText("2, 9")
    panel.export()
    assert not calls and not panel.running
    assert not panel.range_error.isHidden() and "no page 9" in panel.range_error.text()
    panel.all_pages.click()
    assert panel.range_error.isHidden()


def test_export_needs_a_document(qtbot, engine):
    panel = export_panel(qtbot, FakeHost(engine))
    panel.document_changed(None)
    assert not panel.export_button.isEnabled()


def make_images(folder: Path) -> list[str]:
    """A wide PNG and a tall JPEG, in two colors."""
    paths = []
    for name, size, color in (("wide.png", (300, 200), (220, 40, 40)),
                              ("tall.jpg", (200, 300), (40, 160, 40))):  # fmt: skip
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, *size), False)
        pixmap.set_rect(pixmap.irect, color)
        path = folder / name
        path.write_bytes(pixmap.tobytes("jpeg" if name.endswith("jpg") else "png"))
        paths.append(str(path))
    return paths


def create_panel(qtbot, host) -> CreatePanel:
    panel = CreatePanel(host)
    qtbot.addWidget(panel)
    panel.show()
    return panel


def test_create_from_images_in_chosen_order(qtbot, engine, tmp_path, monkeypatch):
    host = FakeHost(engine)
    panel = create_panel(qtbot, host)
    panel.select_mode("images")
    images = make_images(tmp_path)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileNames", staticmethod(lambda *args: (images, "Images"))
    )
    qtbot.mouseClick(panel.add_button, Qt.MouseButton.LeftButton)
    assert panel.image_paths() == images
    qtbot.waitUntil(lambda: not panel._pending, timeout=TIMEOUT_MS)
    panel.image_list.item(1).setSelected(True)
    qtbot.mouseClick(panel.up_button, Qt.MouseButton.LeftButton)
    assert panel.image_paths() == images[::-1]
    panel.image_size.setCurrentIndex(panel.image_size.findData("a4"))
    panel.margins.setCurrentIndex(panel.margins.findData(36.0))
    save_as(monkeypatch, tmp_path / "album")
    qtbot.mouseClick(panel.create_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(host.opened), timeout=TIMEOUT_MS)
    assert host.opened == [str(tmp_path / "album.pdf")]
    assert host.messages == ["Created album.pdf"] and not panel.running
    with pymupdf.open(host.opened[0]) as doc:
        sizes = [(round(page.rect.width), round(page.rect.height)) for page in doc]
        assert sizes == [(595, 842), (842, 595)], "the tall image first, wide ones on landscape"
        assert doc[0].get_pixmap(clip=pymupdf.Rect(290, 410, 300, 420)).pixel(0, 0)[1] > 120


def test_create_list_editing(qtbot, engine, tmp_path):
    host = FakeHost(engine)
    panel = create_panel(qtbot, host)
    images = make_images(tmp_path)
    panel.add_images([*images, str(tmp_path / "notes.txt")])
    assert panel.image_paths() == images
    assert host.messages == ["Skipped notes.txt: not an image"]
    assert not panel.remove_button.isEnabled()
    panel.image_list.item(0).setSelected(True)
    assert panel.remove_button.isEnabled()
    qtbot.keyClick(panel.image_list, Qt.Key.Key_Delete)
    assert panel.image_paths() == images[1:]


def test_create_blank_document(qtbot, engine, tmp_path, monkeypatch):
    host = FakeHost(engine)
    panel = create_panel(qtbot, host)
    panel.select_mode("blank")
    assert panel.mode() == "blank"
    panel.paper_size.setCurrentIndex(panel.paper_size.findData("a4"))
    panel.orientation.setCurrentIndex(1)
    panel.count.setValue(3)
    save_as(monkeypatch, tmp_path / "blank.pdf")
    panel.create()
    qtbot.waitUntil(lambda: bool(host.opened), timeout=TIMEOUT_MS)
    with pymupdf.open(host.opened[0]) as doc:
        assert doc.page_count == 3 and (doc[0].rect.width, doc[0].rect.height) == (842, 595)


def test_create_from_markdown_file(qtbot, engine, tmp_path, monkeypatch):
    source = tmp_path / "notes.md"
    source.write_text("# Meeting Notes\n\n- agree on dates\n- book rooms\n", encoding="utf-8")
    host = FakeHost(engine)
    panel = create_panel(qtbot, host)
    panel.select_mode("text")
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *args: (str(source), "Text"))
    )
    calls = []
    save_as(monkeypatch, tmp_path / "notes.pdf", calls)
    panel.create()  # asks for the source file first, then where to save
    assert calls[0][1].endswith("notes.pdf")
    qtbot.waitUntil(lambda: bool(host.opened), timeout=TIMEOUT_MS)
    with pymupdf.open(host.opened[0]) as doc:
        text = doc[0].get_text()
        assert "Meeting Notes" in text and "book rooms" in text and "#" not in text


def test_create_reports_engine_errors(qtbot, engine, tmp_path, monkeypatch):
    host = FakeHost(engine)
    panel = create_panel(qtbot, host)
    panel.select_mode("images")
    fake = tmp_path / "broken.png"
    fake.write_bytes(b"not really a PNG")
    panel.add_images([str(fake)])
    save_as(monkeypatch, tmp_path / "out.pdf")
    panel.create()
    qtbot.waitUntil(lambda: bool(host.errors), timeout=TIMEOUT_MS)
    assert "broken.png" in host.errors[0][1]
    assert not host.opened and not panel.running and panel.create_button.isEnabled()
