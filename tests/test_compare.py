from pathlib import Path

import pymupdf
import pytest
from PySide6.QtWidgets import QFileDialog, QInputDialog

from pdfchat.core.engine import EngineError, InvalidPassword, PasswordRequired
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.worker import EngineClient

TIMEOUT = 60

ORIGINAL = [
    ["The quick brown fox jumps over the lazy dog.", "Nothing else happens on this page."],
    ["Second page text stays exactly the same.", "It has two lines of words."],
]
REVISED = [
    ["The quick red fox jumps over the lazy dog.", "A new sentence appears here.",
     "Nothing else happens on this page."],
    ["Second page text stays exactly the same.", "It has two lines of words."],
    ["Appendix added at the end."],
]  # fmt: skip


def make_pdf(path: Path, pages: list[list[str]], *, rotate: int = 0, **save: object) -> Path:
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page(width=612, height=792)
        for index, line in enumerate(lines):
            page.insert_text((72, 100 + 30 * index), line, fontsize=14)
        page.set_rotation(rotate)
    doc.save(path, **save)
    doc.close()
    return path


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


@pytest.fixture
def pair(tmp_path):
    return make_pdf(tmp_path / "v1.pdf", ORIGINAL), make_pdf(tmp_path / "v2.pdf", REVISED)


def compare(engine, path, other, **kwargs) -> dict:
    info = engine.open(str(path))
    return engine.run(info.doc_id, "compare.documents", {"other_path": str(other), **kwargs})


def changes(result: dict) -> list[dict]:
    return [change for pair in result["pages"] for change in pair["changes"]]


def test_compare_finds_changed_inserted_and_added_pages(engine, pair):
    result = compare(engine, *pair)
    assert [(p["page"], p["other_page"]) for p in result["pages"]] == [(0, 0), (1, 1), (None, 2)]
    found = changes(result)
    changed = next(c for c in found if c["kind"] == "changed")
    assert (changed["text"], changed["other_text"]) == ("brown", "red")
    assert (changed["page"], changed["other_page"]) == (0, 0)
    (x0, y0, x1, y1), = changed["rects"]  # fmt: skip
    assert 72 < x0 < x1 < 300 and 80 < y0 < 100 < y1 < 110, "the word 'brown' on line one"
    inserted = [c for c in found if c["kind"] == "inserted"]
    assert [c["other_text"] for c in inserted] == [
        "A new sentence appears here.", "Appendix added at the end."
    ]  # fmt: skip
    assert inserted[0]["rects"] == [] and inserted[0]["page"] == 0, "placed against page 1"
    x0, y0, x1, y1 = inserted[0]["anchor"]
    assert x0 < 72 < x1 and y0 < 130 < y1, "a caret before 'Nothing', where the text went"
    assert (inserted[1]["page"], inserted[1]["other_page"]) == (1, 2), "added after the end"
    assert result["pages"][2]["changes"] == [inserted[1]], "listed with the added page"
    assert changed["anchor"] is None and changed["other_anchor"] is None
    assert len(inserted[0]["other_rects"]) == 1, "one rectangle per line"
    summary = result["summary"]
    assert (summary["changed"], summary["inserted"], summary["deleted"]) == (1, 2, 0)
    assert (summary["page_count"], summary["other_page_count"]) == (2, 3)
    assert summary["pages_changed"] == 2 and not summary["identical"]


def test_compare_the_other_way_reports_deletions(engine, pair):
    original, revised = pair
    result = compare(engine, revised, original)
    deleted = [c for c in changes(result) if c["kind"] == "deleted"]
    assert [c["text"] for c in deleted] == [
        "A new sentence appears here.", "Appendix added at the end."
    ]  # fmt: skip
    assert deleted[1]["other_page"] == 1 and deleted[1]["other_anchor"] is not None
    assert [(p["page"], p["other_page"]) for p in result["pages"]][-1] == (2, None)


def test_identical_documents_have_no_changes(engine, pair, tmp_path):
    original, _ = pair
    copy = make_pdf(tmp_path / "copy.pdf", ORIGINAL)
    result = compare(engine, original, copy)
    assert changes(result) == []
    assert result["summary"]["identical"]


def test_text_moving_to_the_next_page_is_not_a_change(engine, tmp_path):
    words = [f"Paragraph {n} keeps its own words." for n in range(1, 9)]
    original = make_pdf(tmp_path / "a.pdf", [words[:4], words[4:]])
    revised = make_pdf(tmp_path / "b.pdf", [["An inserted first line.", *words[:3]], words[3:]])
    result = compare(engine, original, revised)
    assert [(c["kind"], c["other_text"]) for c in changes(result)] == [
        ("inserted", "An inserted first line.")
    ]  # fmt: skip


def test_comments_stamps_and_field_values_are_left_out(engine, pair, tmp_path):
    original, _ = pair
    marked = tmp_path / "marked.pdf"
    with pymupdf.open(original) as doc:
        page = doc[0]
        page.add_stamp_annot(pymupdf.Rect(300, 400, 500, 460), stamp=0)
        page.add_freetext_annot(pymupdf.Rect(72, 500, 300, 540), "A reviewer's remark")
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = "name"
        widget.rect = pymupdf.Rect(72, 600, 300, 620)
        widget.field_value = "Filled in"
        page.add_widget(widget)
        doc.save(marked)
    with pymupdf.open(marked) as check:
        assert "APPROVED" in check[0].get_text(), "MuPDF's own text extraction includes them"
    assert compare(engine, original, marked)["summary"]["identical"]


def test_rects_follow_page_rotation(engine, tmp_path):
    original = make_pdf(tmp_path / "a.pdf", ORIGINAL[:1], rotate=90)
    revised = make_pdf(tmp_path / "b.pdf", REVISED[:1], rotate=90)
    result = compare(engine, original, revised)
    changed = next(c for c in changes(result) if c["kind"] == "changed")
    x0, y0, x1, y1 = changed["rects"][0]
    assert 0 <= x0 < x1 <= 792 and 0 <= y0 < y1 <= 612, "landscape, as displayed"
    assert y1 - y0 > x1 - x0, "the rotated word runs down the page"


def test_password_protected_revision(engine, pair, tmp_path):
    original, _ = pair
    locked = make_pdf(
        tmp_path / "locked.pdf", REVISED, encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="pw", owner_pw="owner",
    )  # fmt: skip
    with pytest.raises(PasswordRequired):
        compare(engine, original, locked)
    with pytest.raises(InvalidPassword):
        compare(engine, original, locked, password="nope")
    assert compare(engine, original, locked, password="pw")["summary"]["changed"] == 1
    (tmp_path / "junk.pdf").write_bytes(b"not a pdf")
    with pytest.raises(EngineError):
        compare(engine, original, tmp_path / "junk.pdf")


# The workspace


class FakeHost:
    """Just enough of the main window for a workspace tool."""

    def __init__(self, engine: EngineClient, info) -> None:
        self.engine = engine
        self.info = info
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return 0

    def go_to_page(self, index: int) -> None:
        pass

    def set_overlays(self, rects_by_page) -> None:
        pass

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


@pytest.fixture(scope="module")
def client():
    with EngineClient() as client:
        yield client


@pytest.fixture
def workspace(qtbot, client, pair):
    from pdfchat.ui.tools.compare import ComparePanel

    info = client.open(pair[0]).result(TIMEOUT)
    panel = ComparePanel(FakeHost(client, info))
    qtbot.addWidget(panel)
    panel.resize(1300, 500)  # short enough that both documents scroll a page or more
    panel.show()
    panel.document_changed(info)
    return panel


def wait(qtbot, condition) -> None:
    qtbot.waitUntil(condition, timeout=TIMEOUT * 1000)


def test_compare_workspace_shows_both_versions(qtbot, client, workspace, pair, monkeypatch):
    panel = workspace
    assert panel.stack.currentWidget() is panel.start_page
    revised = str(pair[1])
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (revised, "")))
    panel.start_button.click()
    wait(qtbot, lambda: panel.stack.currentWidget() is panel.results_page)

    texts = [panel.change_list.item(row).text() for row in range(panel.change_list.count())]
    assert texts[0].startswith("Changed “brown” to “red”")
    assert texts[1].startswith("Added “A new sentence appears here.”")
    assert texts[2].endswith("Revised page 3")
    assert "3 differences on 2 pages" in panel.summary_label.text()
    assert panel.position_label.text() == "1 of 3"
    assert [kind for _, kind in panel.left.marks[0]] == ["changed"]
    assert sorted(kind for _, kind in panel.right.marks[0]) == ["changed", "inserted"]
    assert [kind for _, kind in panel.right.marks[2]] == ["inserted"]
    assert panel.left.focus == (0, panel.changes[0]["rects"])
    assert [kind for _, kind in panel.left.anchors[0]] == ["inserted"], "where text was added"
    wait(qtbot, lambda: 0 in panel.left._pixmaps and 0 in panel.right._pixmaps)

    panel.next_button.click()
    panel.next_button.click()
    assert panel.change_list.currentRow() == 2
    assert not panel.next_button.isEnabled()
    added = panel.changes[2]
    box = panel.right.to_view(added["other_page"], added["other_rects"][0]).toRect()
    assert panel.right.viewport().rect().contains(box), "the added page is scrolled into view"
    panel.previous_button.click()
    assert panel.position_label.text() == "2 of 3"
    assert panel.left.focus == (0, [panel.changes[1]["anchor"]]), "the caret is highlighted"

    # Scrolling one side scrolls the other to the matching page.
    panel.left.verticalScrollBar().setValue(round(panel.left._tops[1]))
    assert panel.right.position()[0] == 1
    panel.right.verticalScrollBar().setValue(round(panel.right._tops[2]))
    assert panel.left.position()[0] == 1, "the added page lines up with the last shared page"

    other = panel.other.doc_id
    with qtbot.waitSignal(panel.close_requested):
        panel.close_button.click()
    with pytest.raises(EngineError, match="No open document"):
        client.render(other, 0, 0.1).result(TIMEOUT)


def test_compare_asks_for_a_password(qtbot, workspace, tmp_path, monkeypatch):
    panel = workspace
    locked = make_pdf(
        tmp_path / "locked.pdf", REVISED, encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="pw", owner_pw="owner",
    )  # fmt: skip
    answers = iter([("wrong", True), ("pw", True)])
    prompts = []

    def get_text(parent, title, label, echo):
        prompts.append(label)
        return next(answers)

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(get_text))
    panel.compare_with(str(locked))
    wait(qtbot, lambda: panel.stack.currentWidget() is panel.results_page)
    assert len(prompts) == 2 and prompts[1].startswith("Wrong password")
    assert panel.change_list.count() == 3


def test_switching_documents_resets_the_workspace(qtbot, client, workspace, pair, sample_pdf):
    panel = workspace
    panel.compare_with(str(pair[1]))
    wait(qtbot, lambda: panel.stack.currentWidget() is panel.results_page)
    other = panel.other.doc_id
    panel.document_changed(client.open(sample_pdf).result(TIMEOUT))
    assert panel.stack.currentWidget() is panel.start_page
    assert "sample.pdf" in panel.start_text.text()
    with pytest.raises(EngineError, match="No open document"):
        client.render(other, 0, 0.1).result(TIMEOUT)
