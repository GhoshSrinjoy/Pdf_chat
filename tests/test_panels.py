import shutil
from pathlib import Path

import pymupdf
import pytest
from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtGui import QColor, QDesktopServices, QFont, QImage
from PySide6.QtWidgets import QFileDialog

from helpers import ink
from pdfchat.core.engine.types import EditResult
from pdfchat.core.paths import cache_dir
from pdfchat.core.worker import EngineClient
from pdfchat.ui.panels import (
    ENTRY,
    HEADER,
    friendly_date,
    parse_pdf_date,
    wrap_text,
)
from pdfchat.ui.panels.attachments import AttachmentsPanel, is_risky, safe_filename, size_text
from pdfchat.ui.panels.bookmarks import BookmarksPanel
from pdfchat.ui.panels.comments import CommentsPanel
from pdfchat.ui.panels.search import SearchPanel, match_pattern, snippet, snippet_html
from pdfchat.ui.panels.thumbnails import ThumbnailsPanel
from pdfchat.ui.theme import current_theme

TIMEOUT = 30
WAIT_MS = 20_000


@pytest.fixture(scope="module")
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture
def edits() -> list:
    """A stand-in for the host's apply_edit: it just keeps the futures."""
    return []


def show(qtbot, panel, width: int = 340, height: int = 700):
    qtbot.addWidget(panel)
    panel.resize(width, height)
    panel.show()
    return panel


def open_doc(engine, path):
    return engine.open(str(path)).result(TIMEOUT)


def copy(source: Path, tmp_path: Path) -> Path:
    target = tmp_path / f"work-{source.name}"
    shutil.copy(source, target)
    return target


def finished(qtbot, edits: list, count: int) -> EditResult:
    qtbot.waitUntil(lambda: len(edits) >= count and edits[count - 1].done(), timeout=WAIT_MS)
    return edits[count - 1].result()


def click(qtbot, view, index: QModelIndex) -> None:
    view.scrollTo(index)
    qtbot.mouseClick(
        view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(index).center()
    )


def accent_pixels(image: QImage, rect) -> int:
    accent = QColor(current_theme().colors.accent)
    count = 0
    for y in range(max(0, rect.top()), min(image.height(), rect.bottom() + 1), 2):
        for x in range(max(0, rect.left()), min(image.width(), rect.right() + 1), 2):
            pixel = image.pixelColor(x, y)
            if (
                abs(pixel.red() - accent.red())
                + abs(pixel.green() - accent.green())
                + abs(pixel.blue() - accent.blue())
                < 40
            ):
                count += 1
    return count


# Thumbnails


def test_thumbnails_render_lazily_and_mark_the_current_page(qtbot, engine, corpus, monkeypatch):
    scales = []
    render = engine.render

    def counting(doc_id, index, scale, clip=None):
        scales.append(scale)
        return render(doc_id, index, scale, clip)

    monkeypatch.setattr(engine, "render", counting)
    info = open_doc(engine, corpus["long-1200-pages"])
    panel = show(qtbot, ThumbnailsPanel(engine))
    panel.set_document(info)
    assert len(panel.pages) == 1200
    qtbot.waitUntil(lambda: panel.pixmap(0) is not None and panel.pixmap(1) is not None)
    qtbot.wait(300)
    assert len(scales) < 20, "only visible thumbnails (and a few more) should render"
    assert all(scale < 0.5 for scale in scales)

    with qtbot.assertNotEmitted(panel.page_requested):
        panel.set_current_page(600)
    assert panel.current_page == 600
    index = panel.view.model().index(600)
    assert panel.view.currentIndex() == index
    rect = panel.view.visualRect(index)
    assert panel.view.viewport().rect().contains(rect)
    qtbot.waitUntil(lambda: panel.pixmap(600) is not None, timeout=WAIT_MS)
    qtbot.wait(100)
    image = panel.view.viewport().grab().toImage()
    assert accent_pixels(image, rect) > 40, "the current page is ringed in the accent color"
    assert accent_pixels(image, panel.view.visualRect(panel.view.model().index(599))) == 0
    paper = panel.pixmap(600).toImage().convertToFormat(QImage.Format.Format_RGB888)
    assert ink(bytes(paper.constBits())) > 0.001, "the thumbnail shows the page's text"
    assert len(scales) < 40

    with qtbot.waitSignal(panel.page_requested, timeout=WAIT_MS) as picked:
        click(qtbot, panel.view, panel.view.model().index(601))
    assert picked.args == [601]
    panel.view.setFocus()
    with qtbot.waitSignal(panel.page_requested, timeout=WAIT_MS) as stepped:
        qtbot.keyClick(panel.view, Qt.Key.Key_Down)
    assert stepped.args == [602]


def test_thumbnail_menu_edits_pages_through_apply_edit(qtbot, engine, sample_pdf, tmp_path, edits):
    info = open_doc(engine, copy(sample_pdf, tmp_path))
    panel = show(qtbot, ThumbnailsPanel(engine, apply_edit=edits.append))
    panel.set_document(info)
    menu = panel.page_menu([0], 0)
    texts = [action.text() for action in menu.actions()]
    assert texts == [
        "Rotate Left",
        "Rotate Right",
        "",
        "Insert Blank Page After",
        "Extract Page…",
        "",
        "Delete Page",
    ]
    next(a for a in menu.actions() if a.text() == "Rotate Right").trigger()
    assert finished(qtbot, edits, 1).pages[0].rotation == 90
    qtbot.waitUntil(lambda: panel.pages[0].rotation == 90)

    panel.insert_blank_page(1)
    assert len(finished(qtbot, edits, 2).pages) == 4
    qtbot.waitUntil(lambda: len(panel.pages) == 4)

    panel.view.setFocus()
    panel.view.selectionModel().select(
        panel.view.model().index(1), panel.view.selectionModel().SelectionFlag.ClearAndSelect
    )
    qtbot.keyClick(panel.view, Qt.Key.Key_Delete)
    assert len(finished(qtbot, edits, 3).pages) == 3
    qtbot.waitUntil(lambda: len(panel.pages) == 3)
    assert not panel.page_menu([0, 1, 2], 0).actions()[-1].isEnabled(), "keep one page"

    out = tmp_path / "extracted.pdf"
    with qtbot.waitSignal(panel.message, timeout=WAIT_MS) as saved:
        panel.extract_pages([0, 2], path=str(out))
    assert saved.args == ["Saved 2 pages to extracted.pdf"]
    with pymupdf.open(out) as extracted:
        assert extracted.page_count == 2
    assert len(edits) == 3, "extracting doesn't change the document"
    assert not ThumbnailsPanel(engine).can_edit


def test_thumbnail_menu_extracts_where_the_user_says(
    qtbot, engine, sample_pdf, tmp_path, monkeypatch, edits
):
    chosen = tmp_path / "chosen"  # no extension: the panel adds .pdf
    suggested = []

    def save_dialog(parent, title, start, filters):
        suggested.append(Path(start).name)
        return str(chosen), filters

    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(save_dialog))
    panel = show(qtbot, ThumbnailsPanel(engine, apply_edit=edits.append))
    panel.set_document(open_doc(engine, sample_pdf))
    extract = next(a for a in panel.page_menu([1], 1).actions() if a.text() == "Extract Page…")
    with qtbot.waitSignal(panel.message, timeout=WAIT_MS):
        extract.trigger()
    assert suggested == ["sample - page 2.pdf"]
    with pymupdf.open(chosen.with_suffix(".pdf")) as extracted:
        assert extracted.page_count == 1


def test_thumbnails_empty_state(qtbot, engine):
    panel = show(qtbot, ThumbnailsPanel(engine))
    assert panel.stack.currentWidget() is panel.empty
    assert panel.empty.title.text() == "No document"


# Bookmarks


def test_bookmarks_tree_follows_the_outline(qtbot, engine, corpus):
    panel = show(qtbot, BookmarksPanel(engine))
    panel.set_document(open_doc(engine, corpus["outline-links"]))
    qtbot.waitUntil(lambda: panel.tree.topLevelItemCount() == 3, timeout=WAIT_MS)
    tree = panel.tree
    top = [tree.topLevelItem(i) for i in range(3)]
    assert [item.text(0) for item in top] == ["1 Introduction", "2 Methods", "3 Results"]
    assert all(item.isExpanded() for item in top if item.childCount())
    background = top[0].child(0)
    assert background.text(0) == "1.1 Background" and not background.isExpanded()
    assert background.child(0).text(0) == "1.1.1 History"

    setup = top[1].child(0)
    with qtbot.waitSignal(panel.page_requested, timeout=WAIT_MS) as picked:
        click(qtbot, tree, tree.indexFromItem(setup))
    assert picked.args == [3]
    tree.setFocus()
    with qtbot.waitSignal(panel.page_requested, timeout=WAIT_MS) as stepped:
        qtbot.keyClick(tree, Qt.Key.Key_Down)
    assert stepped.args == [5]  # "3 Results"; "2.1 Setup" is folded

    with qtbot.assertNotEmitted(panel.page_requested):
        panel.set_current_page(4)  # in "2.1.1 Hardware", folded under "2.1 Setup"
    assert tree.currentItem() is setup


def test_bookmarks_empty_states_and_stale_replies(qtbot, engine, corpus):
    panel = show(qtbot, BookmarksPanel(engine))
    panel.set_document(open_doc(engine, corpus["outline-links"]))
    panel.set_document(open_doc(engine, corpus["text-basic"]))  # before the first reply
    qtbot.waitUntil(lambda: panel.empty.title.text() == "No bookmarks", timeout=WAIT_MS)
    qtbot.wait(200)
    assert panel.tree.topLevelItemCount() == 0
    panel.set_document(None)
    assert panel.empty.title.text() == "No document"


# Search


def test_search_groups_results_and_steps_through_them(qtbot, engine, sample_pdf):
    panel = show(qtbot, SearchPanel(engine))
    panel.set_document(open_doc(engine, sample_pdf))
    with (
        qtbot.waitSignal(panel.hits_changed, timeout=WAIT_MS) as changed,
        qtbot.waitSignal(panel.hit_activated, timeout=WAIT_MS) as activated,
    ):
        panel.focus_search("sample  page")
    assert [hit.page for hit in changed.args[0]] == [0, 1, 2]
    assert activated.args[0].page == 0
    assert [kind for kind, _ in panel.model.rows] == [HEADER, ENTRY] * 3
    assert panel.model.rows[2][1] == (1, 1)  # the header for page 2 with one result

    pages = []
    panel.hit_activated.connect(lambda hit: pages.append(hit.page))
    with qtbot.waitSignal(panel.page_requested) as requested:
        panel.next_hit()
    assert requested.args == [1]
    panel.next_hit()
    panel.next_hit()
    panel.previous_hit()
    assert pages == [1, 2, 0, 2]
    qtbot.keyClick(panel.field, Qt.Key.Key_Return)  # Return again: the next result
    assert pages[-1] == 0

    with qtbot.waitSignal(panel.hit_activated) as clicked:
        click(qtbot, panel.list, panel.model.index(3))
    assert clicked.args[0].page == 1

    with qtbot.waitSignal(panel.hits_changed) as cleared:
        qtbot.keyClick(panel.field, Qt.Key.Key_Escape)
    assert cleared.args == [[]]
    assert panel.field.text() == "" and panel.hits == []


def test_search_reports_no_results(qtbot, engine, sample_pdf):
    panel = show(qtbot, SearchPanel(engine))
    panel.set_document(open_doc(engine, sample_pdf))
    panel.focus_search("nothing like this")
    qtbot.waitUntil(lambda: panel.empty.title.text() == "No results", timeout=WAIT_MS)
    assert panel.hits == []


def test_snippets_start_near_the_match_in_bold():
    pattern = match_pattern("brown  fox")
    context = "The quick brown fox jumps over the lazy dog"
    assert "<b>brown fox</b>" in snippet_html(context, pattern, "#000000")
    assert "<b>" not in snippet_html("no match here", pattern, "#000000")
    long = "word " * 30 + "the brown fox ends it"
    trimmed = snippet(long, pattern, 200)
    assert trimmed.startswith("…") and trimmed.index("brown fox") <= 34
    assert snippet("a b c " * 50, None, 40).endswith("…")
    assert match_pattern("   ") is None


# Comments


def test_comments_list_filter_and_delete(qtbot, engine, corpus, tmp_path, edits):
    info = open_doc(engine, copy(corpus["annotations"], tmp_path))
    panel = show(qtbot, CommentsPanel(engine, apply_edit=edits.append))
    panel.set_document(info)
    qtbot.waitUntil(lambda: len(panel.annotations) >= 8, timeout=WAIT_MS)
    kinds = {a.kind for a in panel.annotations}
    assert {"Highlight", "Underline", "StrikeOut", "Squiggly", "Text", "Ink", "FreeText"} <= kinds
    assert panel.model.rows[0] == (HEADER, (0, len(panel.annotations)))

    panel.set_filter("Highlights")
    assert [a.kind for a in panel.shown] == ["Highlight"]
    panel.set_filter(None)
    assert len(panel.shown) == len(panel.annotations)

    note = next(a for a in panel.annotations if a.kind == "Text")
    row = next(r for r, (kind, a) in enumerate(panel.model.rows) if kind == ENTRY and a == note)
    with (
        qtbot.waitSignal(panel.annotation_activated) as activated,
        qtbot.waitSignal(panel.page_requested) as requested,
    ):
        click(qtbot, panel.list, panel.model.index(row))
    assert activated.args == [0, note.xref]
    assert requested.args == [0]

    texts = [action.text() for action in panel.annotation_menu(note).actions()]
    assert {"Copy Comment", "Edit Comment…", "Change Color", "Delete"} <= set(texts)
    free_text = next(a for a in panel.annotations if a.kind == "FreeText")
    assert "Change Color" not in [a.text() for a in panel.annotation_menu(free_text).actions()]

    panel.set_comment(note, "Updated comment")
    assert finished(qtbot, edits, 1).value.contents == "Updated comment"
    qtbot.waitUntil(
        lambda: any(a.contents == "Updated comment" for a in panel.annotations), timeout=WAIT_MS
    )

    before = len(panel.annotations)
    target = panel.shown[0]
    panel.delete_annotation(target)
    assert isinstance(finished(qtbot, edits, 2), EditResult)
    qtbot.waitUntil(lambda: len(panel.annotations) == before - 1, timeout=WAIT_MS)
    assert target.xref not in [a.xref for a in panel.annotations]

    read_only = show(qtbot, CommentsPanel(engine))
    read_only.set_document(info)
    qtbot.waitUntil(lambda: bool(read_only.annotations), timeout=WAIT_MS)
    assert [a.text() for a in read_only.annotation_menu(read_only.annotations[0]).actions()] in (
        [],
        ["Copy Comment"],
    )


def test_hidden_panels_load_when_shown(qtbot, engine, corpus):
    panel = CommentsPanel(engine)
    qtbot.addWidget(panel)
    panel.set_document(open_doc(engine, corpus["annotations"]))
    qtbot.wait(300)
    assert panel.annotations == [], "nothing is asked of the engine while hidden"
    panel.show()
    qtbot.waitUntil(lambda: len(panel.annotations) >= 8, timeout=WAIT_MS)


def test_comments_empty_state(qtbot, engine, sample_pdf):
    panel = show(qtbot, CommentsPanel(engine))
    panel.set_document(open_doc(engine, sample_pdf))
    qtbot.waitUntil(lambda: panel.empty.title.text() == "No comments", timeout=WAIT_MS)


# Attachments


def test_attachments_list_save_and_open(qtbot, engine, corpus, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    panel = show(qtbot, AttachmentsPanel(engine))
    panel.set_document(open_doc(engine, corpus["embedded-file"]))
    qtbot.waitUntil(lambda: len(panel.attachments) == 2, timeout=WAIT_MS)
    document, on_page = panel.attachments
    assert (document.filename, document.page, document.description) == (
        "notes.txt",
        None,
        "Test notes",
    )
    assert on_page.page == 0

    out = tmp_path / "saved.txt"
    with qtbot.waitSignal(panel.message, timeout=WAIT_MS) as saved:
        panel.save_attachment(document, path=str(out))
    assert out.read_bytes() == b"attached notes"
    assert saved.args == ["Saved saved.txt"]

    panel.open_attachment(on_page)
    qtbot.waitUntil(lambda: bool(opened), timeout=WAIT_MS)
    path = Path(opened[0].toLocalFile())
    assert path.name == "notes.txt" and path.read_bytes() == b"attached notes"
    assert cache_dir() in path.parents

    with qtbot.waitSignal(panel.page_requested) as requested:
        click(qtbot, panel.list, panel.model.index(1))
    assert requested.args == [0]
    assert not panel._add.isVisibleTo(panel) and not panel._delete.isVisibleTo(panel)


def test_attachments_add_delete_and_warn_before_running_programs(
    qtbot, engine, corpus, tmp_path, monkeypatch, edits
):
    opened, asked = [], []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    info = open_doc(engine, copy(corpus["embedded-file"], tmp_path))
    panel = show(qtbot, AttachmentsPanel(engine, apply_edit=edits.append))
    monkeypatch.setattr(panel, "confirm_open", lambda name: asked.append(name) or False)
    panel.set_document(info)
    qtbot.waitUntil(lambda: len(panel.attachments) == 2, timeout=WAIT_MS)

    program = tmp_path / "setup.exe"
    program.write_bytes(b"MZ" + bytes(64))
    panel.add_attachment(str(program))
    assert finished(qtbot, edits, 1).value.filename == "setup.exe"
    qtbot.waitUntil(lambda: len(panel.attachments) == 3, timeout=WAIT_MS)
    added = next(a for a in panel.attachments if a.filename == "setup.exe")
    assert panel.selected() == added, "the new file is selected"

    panel.open_attachment(added)
    qtbot.waitUntil(lambda: bool(asked), timeout=WAIT_MS)
    qtbot.wait(100)
    assert asked == ["setup.exe"] and opened == [], "declined, so nothing ran"

    panel.delete_attachment(added)
    finished(qtbot, edits, 2)
    qtbot.waitUntil(lambda: len(panel.attachments) == 2, timeout=WAIT_MS)


def test_attachment_header_buttons(qtbot, engine, corpus, tmp_path, monkeypatch, edits):
    source = tmp_path / "data.csv"
    source.write_bytes(b"a,b;1,2")
    target = tmp_path / "saved-from-button.txt"
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *args: (str(source), ""))
    )
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", staticmethod(lambda *args: (str(target), ""))
    )
    panel = show(qtbot, AttachmentsPanel(engine, apply_edit=edits.append))
    panel.set_document(open_doc(engine, copy(corpus["embedded-file"], tmp_path)))
    qtbot.waitUntil(lambda: len(panel.attachments) == 2, timeout=WAIT_MS)
    assert not panel._save.isEnabled(), "nothing is selected yet"

    qtbot.mouseClick(panel._add, Qt.MouseButton.LeftButton)
    assert finished(qtbot, edits, 1).value.filename == "data.csv"
    qtbot.waitUntil(lambda: len(panel.attachments) == 3, timeout=WAIT_MS)
    assert panel.selected().filename == "data.csv" and panel._save.isEnabled()

    with qtbot.waitSignal(panel.message, timeout=WAIT_MS):
        qtbot.mouseClick(panel._save, Qt.MouseButton.LeftButton)
    assert target.read_bytes() == b"a,b;1,2"

    qtbot.mouseClick(panel._delete, Qt.MouseButton.LeftButton)
    finished(qtbot, edits, 2)
    qtbot.waitUntil(lambda: len(panel.attachments) == 2, timeout=WAIT_MS)


def test_attachments_empty_state_offers_to_add(qtbot, engine, sample_pdf, edits):
    panel = show(qtbot, AttachmentsPanel(engine, apply_edit=edits.append))
    panel.set_document(open_doc(engine, sample_pdf))
    qtbot.waitUntil(lambda: panel.empty.title.text() == "No attachments", timeout=WAIT_MS)
    assert panel.empty.button.isVisibleTo(panel)
    assert panel.empty.button.text() == "Add File…"


def test_untrusted_attachment_names_are_made_safe():
    assert safe_filename("../../evil.txt") == "evil.txt"
    assert safe_filename("C:\\Windows\\system32\\x.dll") == "x.dll"
    assert safe_filename("CON.txt") == "_CON.txt"
    assert safe_filename("report.pdf. . ") == "report.pdf"
    assert safe_filename('a<b>:"c|?*.txt') == "a_b___c___.txt"
    assert safe_filename("..") == safe_filename("") == "attachment"
    assert len(safe_filename("x" * 400 + ".txt")) <= 150
    assert is_risky("invoice.pdf.exe") and is_risky("run.PS1") and is_risky("notes.txt", b"MZ\x90")
    assert not is_risky("notes.txt", b"plain text") and not is_risky("photo.jpeg")
    assert size_text(1) == "1 byte" and size_text(14) == "14 bytes" and size_text(None) == ""


# Shared helpers


def test_pdf_dates_and_wrapping():
    stamp = parse_pdf_date("D:20240131093000+01'00'")
    assert (stamp.year, stamp.month, stamp.day, stamp.hour) == (2024, 1, 31, 9)
    assert stamp.utcoffset().total_seconds() == 3600
    assert parse_pdf_date("D:2024") is not None
    assert parse_pdf_date("D:20241345") is None and parse_pdf_date("") is None
    assert friendly_date("garbage") == "" and friendly_date("D:20240131093000Z")
    font = QFont()
    lines = wrap_text("word " * 200, font, 120, 2)
    assert len(lines) == 2 and lines[-1].endswith("…")
    assert wrap_text("short", font, 400, 2) == ["short"]
