import shutil
from collections.abc import Callable
from concurrent.futures import Future

import pymupdf
import pytest
from PySide6.QtCore import QDate, QLocale, Qt
from PySide6.QtWidgets import QFileDialog, QInputDialog

from pdfchat.core.engine import DocumentInfo, Rect
from pdfchat.core.worker import EngineClient
from pdfchat.ui.tools import discover
from pdfchat.ui.tools.compress import CompressPanel
from pdfchat.ui.tools.decorate import BatesPanel, HeaderFooterPanel, WatermarkPanel, parse_pages
from pdfchat.ui.tools.properties import PropertiesPanel, describe_size
from pdfchat.ui.tools.protect import ProtectPanel, password_strength
from pdfchat.ui.tools.redact import RedactPanel

TIMEOUT = 60
TIMEOUT_MS = 30_000


class FakeHost:
    """A ToolHost that records what a panel asks of the main window."""

    def __init__(self, engine: EngineClient, info: DocumentInfo) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.edits: list[Future] = []
        self.areas: list[tuple[str, Callable[[int, Rect], None]]] = []
        self.overlays: list[dict[int, list[Rect]]] = []
        self.opened: list[list[str]] = []
        self.visited: list[int] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.view_tools: list[str] = []

    def document(self) -> DocumentInfo | None:
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.visited.append(index)

    def apply_edit(self, future: Future) -> None:
        self.edits.append(future)

    def request_area(self, prompt: str, callback: Callable[[int, Rect], None]) -> None:
        self.areas.append((prompt, callback))

    def request_point(self, prompt: str, callback) -> None:
        pass

    def set_overlays(self, rects_by_page: dict[int, list[Rect]]) -> None:
        self.overlays.append(rects_by_page)

    def open_paths(self, paths: list[str]) -> None:
        self.opened.append(paths)

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))

    def set_view_tool(self, name: str, **options: object) -> None:
        self.view_tools.append(name)


@pytest.fixture(scope="module")
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture
def open_panel(qtbot, engine, tmp_path):
    """Open a copy of a PDF and show a panel for it: open_panel(PanelClass, path[, password])."""
    opened: list[int] = []

    def make(panel_class, source, password=None):
        path = tmp_path / f"work-{source.name}"
        shutil.copy(source, path)
        info = engine.open(path, password).result(TIMEOUT)
        opened.append(info.doc_id)
        host = FakeHost(engine, info)
        panel = panel_class(host)
        qtbot.addWidget(panel)
        panel.resize(340, 900)
        panel.show()
        return panel, host, info

    yield make
    for doc_id in opened:
        engine.close_document(doc_id).result(TIMEOUT)


def finish_edit(qtbot, host: FakeHost, count: int):
    """Wait for the host's ``count``-th edit; returns its EditResult."""
    qtbot.waitUntil(lambda: len(host.edits) >= count, timeout=TIMEOUT_MS)
    result = host.edits[count - 1].result(TIMEOUT)
    qtbot.wait(50)  # let the panel's own callback run
    return result


def save_dialog(monkeypatch, path) -> None:
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *args, **kwargs: (str(path), ""))
    )


def password_prompts(monkeypatch, *answers: str) -> list[str]:
    replies = iter(answers)
    prompts: list[str] = []

    def fake_get_text(parent, title, label, echo):
        prompts.append(label)
        return next(replies), True

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(fake_get_text))
    return prompts


def page_text(engine, info, page=0) -> str:
    return engine.page_text(info.doc_id, page).result(TIMEOUT)


@pytest.fixture
def sensitive_pdf(tmp_path):
    doc = pymupdf.open()
    first = doc.new_page()
    first.insert_text((40, 60), "Contact jane.doe@example.com today.", fontsize=11)
    first.insert_text((40, 120), "Card: 4111 1111 1111 1111", fontsize=11)
    second = doc.new_page()
    second.insert_text((72, 72), "Jane Doe wrote from JANE.DOE@example.com", fontsize=11)
    doc.set_metadata({"title": "Personnel file", "author": "HR"})
    path = tmp_path / "sensitive.pdf"
    doc.save(path)
    doc.close()
    return path


def test_tools_are_listed_in_their_categories():
    tools = {spec.id: spec for spec in discover()}
    expected = {
        "protect": ("Protect", "lock"),
        "redact": ("Protect", "redact"),
        "compress": ("Protect", "download"),
        "watermark": ("Edit", "stamp"),
        "header-footer": ("Edit", "text"),
        "bates": ("Edit", "document"),
        "properties": ("More", "info"),
    }
    for tool_id, (category, icon) in expected.items():
        assert (tools[tool_id].category, tools[tool_id].icon) == (category, icon)


def test_helpers():
    assert password_strength("password")[0] == 0
    assert password_strength("hunter2")[0] <= 1
    assert password_strength("correct horse battery staple") == (4, "Very strong")
    assert parse_pages("1-3, 6", 10) == [0, 1, 2, 5]
    assert parse_pages("9-", 10) == [8, 9]
    assert parse_pages(f"2{chr(0x2013)}4", 10) == [1, 2, 3]  # en dash
    for bad in ("0", "11", "3-1", "abc", ""):
        assert parse_pages(bad, 10) is None
    assert describe_size(612, 792).startswith("Letter")
    assert describe_size(842, 595).startswith("A4, landscape")


# Protect


def test_protect_panel_saves_a_protected_copy(qtbot, open_panel, sample_pdf, tmp_path, monkeypatch):
    panel, host, _info = open_panel(ProtectPanel, sample_pdf)
    qtbot.waitUntil(lambda: "isn't protected" in panel.status.text(), timeout=TIMEOUT_MS)
    assert not panel.save_button.isEnabled() and panel.problem.text() == ""
    qtbot.keyClicks(panel.open_password, "open-sesame-2024")
    assert panel.strength.text() and panel.problem.text() == "The passwords don't match."
    qtbot.keyClicks(panel.open_confirm, "open-sesame-2024")
    assert panel.save_button.isEnabled()
    qtbot.mouseClick(panel.restrict, Qt.MouseButton.LeftButton)
    assert "permissions password" in panel.problem.text()
    qtbot.keyClicks(panel.owner_password, "owner-secret")
    qtbot.keyClicks(panel.owner_confirm, "owner-secret")
    panel.allowed["print"].setChecked(False)
    panel.allowed["copy"].setChecked(True)
    assert panel.problems() == ""
    out = tmp_path / "protected.pdf"
    save_dialog(monkeypatch, out)
    qtbot.mouseClick(panel.save_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.result.isVisible, timeout=TIMEOUT_MS)
    with pymupdf.open(out) as doc:
        assert doc.needs_pass and doc.authenticate("open-sesame-2024") == 2
        assert doc.permissions & pymupdf.PDF_PERM_COPY
        assert not doc.permissions & (pymupdf.PDF_PERM_PRINT | pymupdf.PDF_PERM_MODIFY)
    panel.result.open_button.click()  # not by position: the card may still be laying out
    assert host.opened == [[str(out)]] and not host.errors


def test_protect_panel_removes_security_after_asking_for_the_password(
    qtbot, open_panel, tmp_path, monkeypatch
):
    locked = tmp_path / "locked.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Locked content")
    doc.save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u-pw", owner_pw="o-pw",
             permissions=pymupdf.PDF_PERM_ACCESSIBILITY)  # fmt: skip
    doc.close()
    panel, host, _info = open_panel(ProtectPanel, locked, "u-pw")
    qtbot.waitUntil(panel.remove_button.isVisible, timeout=TIMEOUT_MS)
    assert "Not allowed: printing" in panel.status.text()
    monkeypatch.setattr(panel, "confirm", lambda *args: True)
    out = tmp_path / "open.pdf"
    save_dialog(monkeypatch, out)
    prompts = password_prompts(monkeypatch, "u-pw", "o-pw")
    qtbot.mouseClick(panel.remove_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.result.isVisible, timeout=TIMEOUT_MS)
    assert prompts == [
        "Enter the document's permissions password:",
        "Wrong permissions password. Try again:",
    ]
    with pymupdf.open(out) as doc:
        assert not doc.needs_pass and "Locked content" in doc[0].get_text()
    assert not host.errors


# Redact


def test_redact_panel_finds_marks_and_applies(qtbot, open_panel, sensitive_pdf, monkeypatch):
    panel, host, info = open_panel(RedactPanel, sensitive_pdf)
    qtbot.waitUntil(lambda: panel.marks_label.text() == "Nothing marked yet.", timeout=TIMEOUT_MS)
    panel.terms.setText("Jane Doe")
    panel.patterns["email"].setChecked(True)
    qtbot.mouseClick(panel.find_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.results.count() == 3, timeout=TIMEOUT_MS)
    assert panel.found_label.text() == "3 matches"
    assert set(host.overlays[-1]) == {0, 1}
    name = next(row for row in range(3) if "Text" in panel.results.item(row).text())
    panel.results.item(name).setCheckState(Qt.CheckState.Unchecked)
    assert len(host.overlays[-1][1]) == 1, "only checked matches are previewed"
    qtbot.mouseClick(panel.mark_found, Qt.MouseButton.LeftButton)
    finish_edit(qtbot, host, 1)
    qtbot.waitUntil(lambda: panel.marks.count() == 2, timeout=TIMEOUT_MS)
    assert not panel.found_box.isVisible()

    panel.mark_button.setChecked(True)
    _prompt, chosen = host.areas[-1]
    chosen(0, (36, 105, 300, 130))
    finish_edit(qtbot, host, 2)
    qtbot.waitUntil(lambda: panel.marks.count() == 3, timeout=TIMEOUT_MS)
    assert len(host.areas) == 2, "marking continues until switched off"
    panel.mark_button.setChecked(False)
    assert host.view_tools == ["select"], "the page view stops waiting for a drag"
    host.areas[-1][1](0, (36, 300, 300, 330))
    qtbot.wait(100)
    assert len(host.edits) == 2

    panel.marks.setCurrentRow(1)  # the area marked by hand
    assert host.overlays[-1][0][-1] == pytest.approx((36, 105, 300, 130), abs=1)
    qtbot.mouseClick(panel.unmark_button, Qt.MouseButton.LeftButton)
    finish_edit(qtbot, host, 3)
    qtbot.waitUntil(lambda: panel.marks.count() == 2, timeout=TIMEOUT_MS)

    monkeypatch.setattr(panel, "confirm", lambda *args: True)
    qtbot.mouseClick(panel.apply_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 4).value == 2
    qtbot.waitUntil(lambda: panel.marks.count() == 0, timeout=TIMEOUT_MS)
    assert "jane.doe" not in page_text(panel.host.engine, info, 0)
    assert "4111 1111" in page_text(panel.host.engine, info, 0)
    assert "JANE.DOE" not in page_text(panel.host.engine, info, 1)
    assert host.messages[-1].startswith("Redacted 2 areas")

    qtbot.mouseClick(panel.sanitize_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 5).value["metadata"] >= 2
    qtbot.waitUntil(lambda: "the metadata" in host.messages[-1], timeout=TIMEOUT_MS)
    panel.deactivated()
    assert host.overlays[-1] == {} and not host.errors


# Compress


def test_compress_panel_shows_the_sizes_and_opens_the_copy(
    qtbot, open_panel, corpus, tmp_path, monkeypatch
):
    panel, host, _info = open_panel(CompressPanel, corpus["images-alpha"])
    assert panel.size_label.text().startswith("The file is")
    panel.presets["smallest"].setChecked(True)
    out = tmp_path / "small.pdf"
    save_dialog(monkeypatch, out)
    qtbot.mouseClick(panel.save_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.result.isVisible, timeout=TIMEOUT_MS)
    assert "→" in panel.result.title.text() and "% smaller" in panel.result.detail.text()
    assert not panel.delete_button.isVisible()
    panel.result.open_button.click()  # not by position: the card may still be laying out
    assert host.opened == [[str(out)]]
    with pymupdf.open(out) as doc:
        assert doc.page_count == 1


def test_compress_panel_asks_for_the_password_of_a_protected_file(
    qtbot, open_panel, encrypted_pdf, tmp_path, monkeypatch
):
    panel, host, _info = open_panel(CompressPanel, encrypted_pdf, "user-pw")
    out = tmp_path / "small.pdf"
    save_dialog(monkeypatch, out)
    prompts = password_prompts(monkeypatch, "nope", "user-pw")
    qtbot.mouseClick(panel.save_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.result.isVisible, timeout=TIMEOUT_MS)
    assert len(prompts) == 2
    with pymupdf.open(out) as doc:
        assert doc.needs_pass and doc.authenticate("user-pw")
    assert not host.errors


# Decorate


def test_watermark_panel_previews_applies_and_removes(qtbot, open_panel, sample_pdf):
    panel, host, info = open_panel(WatermarkPanel, sample_pdf)
    qtbot.waitUntil(lambda: not panel.preview.pixmap().isNull(), timeout=TIMEOUT_MS)
    panel.text.setText("")
    assert not panel.apply_button.isEnabled() and panel.problem.text()
    panel.text.setText("TOP SECRET")
    panel.tiled.setChecked(True)
    qtbot.mouseClick(panel.apply_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 1).value == 3
    for page in range(3):
        assert "TOP SECRET" in page_text(host.engine, info, page)
    qtbot.waitUntil(panel.remove_button.isEnabled, timeout=TIMEOUT_MS)
    qtbot.mouseClick(panel.remove_button, Qt.MouseButton.LeftButton)
    finish_edit(qtbot, host, 2)
    assert "TOP SECRET" not in page_text(host.engine, info, 0)
    panel.some_pages.setChecked(True)
    panel.page_list.setText("2")
    qtbot.mouseClick(panel.apply_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 3).value == 1
    assert "TOP SECRET" in page_text(host.engine, info, 1)
    assert "TOP SECRET" not in page_text(host.engine, info, 0)
    panel.page_list.setText("7")
    assert not panel.apply_button.isEnabled() and "page numbers" in panel.problem.text()
    assert not host.errors


def test_header_footer_panel_inserts_tokens_and_applies(qtbot, open_panel, sample_pdf):
    panel, host, info = open_panel(HeaderFooterPanel, sample_pdf)
    field = panel.fields["header-left"]
    field.setFocus()
    qtbot.waitUntil(field.hasFocus, timeout=TIMEOUT_MS)
    panel.insert("{date}")
    assert field.text() == "{date}"
    qtbot.mouseClick(panel.apply_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 1).value == 3
    today = QLocale().toString(QDate.currentDate(), QLocale.FormatType.ShortFormat)
    text = page_text(host.engine, info, 1)
    assert "Page 2 of 3" in text and today in text
    assert host.messages[-1] == "Added a header and footer to 3 pages."


def test_bates_panel_numbers_pages(qtbot, open_panel, sample_pdf):
    panel, host, info = open_panel(BatesPanel, sample_pdf)
    panel.prefix.setText("CASE-")
    panel.start.setValue(41)
    panel.digits.setValue(4)
    assert panel.example.text() == "CASE-0041 to CASE-0043"
    qtbot.mouseClick(panel.apply_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 1).value == ("CASE-0041", "CASE-0043")
    assert "CASE-0043" in page_text(host.engine, info, 2)
    assert host.messages[-1] == "Numbered pages CASE-0041 to CASE-0043."


# Properties


def test_properties_panel_shows_and_edits_the_description(qtbot, open_panel, corpus):
    panel, host, info = open_panel(PropertiesPanel, corpus["text-basic"])
    qtbot.waitUntil(lambda: panel.fields["title"].text() == "Corpus Text Sample",
                    timeout=TIMEOUT_MS)  # fmt: skip
    assert panel.values["pages"].text() == "3"
    assert panel.values["pdf_version"].text() == "1.7"
    assert panel.values["page_size"].text().startswith("Letter")
    assert panel.security.text().startswith("No security")
    assert panel.fonts.count() == 1 and "Not embedded" in panel.fonts.item(0).text()
    assert not panel.save_button.isEnabled()
    title = panel.fields["title"]
    title.selectAll()
    qtbot.keyClicks(title, "Quarterly report")
    assert panel.save_button.isEnabled() and panel.revert_button.isEnabled()
    qtbot.mouseClick(panel.save_button, Qt.MouseButton.LeftButton)
    assert finish_edit(qtbot, host, 1).value["title"] == "Quarterly report"
    qtbot.waitUntil(lambda: not panel.save_button.isEnabled(), timeout=TIMEOUT_MS)
    properties = host.engine.run(info.doc_id, "doc.properties").result(TIMEOUT)
    assert properties["title"] == "Quarterly report"
    assert properties["author"] == "pdfchat tests"
    qtbot.keyClicks(panel.fields["subject"], "Draft")
    qtbot.mouseClick(panel.revert_button, Qt.MouseButton.LeftButton)
    assert panel.fields["subject"].text() == "" and not host.errors
