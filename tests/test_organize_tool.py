import dataclasses
import shutil
from pathlib import Path

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QAction, QDropEvent, QKeySequence, QMouseEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QLabel, QWidget

from pdfchat.core.engine import EngineError
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.settings import open_settings
from pdfchat.ui.theme import DARK, LIGHT, current_theme
from pdfchat.ui.tools import discover
from pdfchat.ui.tools.combine import CombinePanel, move_order
from pdfchat.ui.tools.organize import (
    SETTINGS_KEY,
    OrganizePanel,
    SplitDialog,
    page_list,
    runs,
)

TIMEOUT_MS = 30_000
TIMEOUT = 60


@pytest.fixture(scope="module")
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture(autouse=True)
def default_thumbnail_size():
    """The panel remembers its thumbnail size; start every test from the default."""
    open_settings().remove(SETTINGS_KEY)
    yield
    open_settings().remove(SETTINGS_KEY)


class FakeHost:
    """The parts of the main window a tool uses. Like the real one, it reports a change to the
    panel only when the page list differs afterwards."""

    def __init__(self, engine: EngineClient | None = None, info=None) -> None:
        self.engine = engine
        self.info = info
        self.panel = None
        self.page = 0
        self.edits: list = []
        self.opened: list[list[str]] = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index

    def apply_edit(self, future) -> None:
        self.edits.append(future)
        on_done(future, self._edited)

    def _edited(self, future) -> None:
        try:
            result = future.result()
        except EngineError as exc:
            self.errors.append(("Couldn't make that change", str(exc)))
            return
        changed = result.pages != self.info.pages
        self.info = dataclasses.replace(self.info, pages=result.pages)
        if changed and self.panel is not None:
            self.panel.document_changed(self.info)

    def request_area(self, prompt, callback) -> None: ...

    def request_point(self, prompt, callback) -> None: ...

    def set_overlays(self, rects_by_page) -> None: ...

    def open_paths(self, paths: list[str]) -> None:
        self.opened.append(list(paths))

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


class WindowHost(QWidget, FakeHost):
    """A host that is a window with an Undo action, as the main window is."""

    def __init__(self, engine: EngineClient, info) -> None:
        super().__init__()  # PySide runs FakeHost.__init__ too, without arguments
        self.engine, self.info = engine, info
        self.undo_action = QAction("Undo", self)
        self.undo_action.setShortcut(QKeySequence.StandardKey.Undo)
        self.undo_action.triggered.connect(
            lambda: self.apply_edit(self.engine.undo(self.info.doc_id))
        )


def open_copy(engine, source, tmp_path):
    path = tmp_path / "doc.pdf"
    shutil.copy(source, path)
    return engine.open(path).result(TIMEOUT)


def show_organizer(qtbot, host) -> OrganizePanel:
    panel = OrganizePanel(host)
    host.panel = panel
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    panel.resize(1000, 700)
    panel.show()
    qtbot.waitExposed(panel)
    return panel


@pytest.fixture
def organize(qtbot, engine, sample_pdf, tmp_path):
    host = FakeHost(engine, open_copy(engine, sample_pdf, tmp_path))
    panel = show_organizer(qtbot, host)
    yield host, panel
    engine.close_document(host.info.doc_id)


def settle(qtbot, host, panel) -> None:
    """Wait until every edit has come back and the panel and host have caught up."""
    qtbot.waitUntil(
        lambda: all(future.done() for future in host.edits) and not panel.busy, timeout=TIMEOUT_MS
    )
    qtbot.wait(30)


def texts(engine, info) -> list[str]:
    return [
        engine.page_text(info.doc_id, index).result(TIMEOUT).strip().split("\n")[0]
        for index in range(info.page_count)
    ]


def visible_rows(panel: OrganizePanel) -> list[int]:
    grid, model = panel.grid, panel.grid.model()
    view = grid.viewport().rect()
    return [
        r for r in range(model.rowCount()) if grid.visualRect(model.index(r, 0)).intersects(view)
    ]


def all_current(panel: OrganizePanel) -> bool:
    """Whether every page on screen shows an up-to-date thumbnail."""
    model = panel.grid.model()
    return all(model.is_current(row) for row in visible_rows(panel))


def click(qtbot, panel, row, modifier=Qt.KeyboardModifier.NoModifier) -> None:
    rect = panel.grid.visualRect(panel.grid.model().index(row, 0))
    qtbot.mouseClick(panel.grid.viewport(), Qt.MouseButton.LeftButton, modifier, rect.center())


def write_png(path: Path) -> str:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 100), False)
    pixmap.set_rect(pixmap.irect, (40, 160, 90))
    pixmap.save(str(path))
    return str(path)


def test_tools_are_discovered():
    tools = {spec.id: spec for spec in discover()}
    assert tools["organize"].workspace and tools["organize"].category == "Organize"
    assert tools["combine"].workspace and not tools["combine"].needs_document


def test_helpers():
    assert move_order(5, [3, 4], 1) == [0, 3, 4, 1, 2]
    assert move_order(4, [0], 4) == [1, 2, 3, 0]
    assert move_order(3, [1], 1) == [0, 1, 2]
    assert runs([5, 1, 2, 3, 7]) == [(1, 3), (5, 5), (7, 7)]
    assert page_list([0, 1, 2, 6]) == "1-3, 7"


def test_grid_shows_thumbnails_and_selects_like_a_file_browser(qtbot, organize):
    _host, panel = organize
    status = panel.findChild(QLabel, "organizeStatus")
    assert panel.grid.model().rowCount() == 3
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)
    assert panel.selected_pages() == [0], "the host's current page starts selected"
    click(qtbot, panel, 1)
    assert panel.selected_pages() == [1]
    assert status.text() == "1 of 3 pages selected"
    click(qtbot, panel, 2, Qt.KeyboardModifier.ControlModifier)
    assert panel.selected_pages() == [1, 2]
    click(qtbot, panel, 1, Qt.KeyboardModifier.ControlModifier)
    assert panel.selected_pages() == [2]
    click(qtbot, panel, 0, Qt.KeyboardModifier.ShiftModifier)
    assert panel.selected_pages() == [0, 1, 2]
    click(qtbot, panel, 1)
    qtbot.keyClick(panel.grid, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert panel.selected_pages() == [0, 1, 2]

    # Rubber band: press on empty canvas below the pages and drag up across two of them.
    viewport = panel.grid.viewport()
    second = panel.grid.visualRect(panel.grid.model().index(1, 0))
    start, end = QPoint(5, second.bottom() + 60), second.center()
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    for kind, pos, button, buttons in (
        (QEvent.Type.MouseButtonPress, start, left, left),
        (QEvent.Type.MouseMove, end, none, left),
        (QEvent.Type.MouseButtonRelease, end, left, none),
    ):
        event = QMouseEvent(
            kind, QPointF(pos), QPointF(viewport.mapToGlobal(pos)), button, buttons,
            Qt.KeyboardModifier.NoModifier,
        )  # fmt: skip
        QApplication.sendEvent(viewport, event)
    assert panel.selected_pages() == [0, 1]
    panel.set_thumbnail_size(300)
    assert panel.thumbnail_size == 300
    model = panel.grid.model()

    def sharp() -> bool:
        picture = model.cached(0)
        return model.is_current(0) and max(picture.width(), picture.height()) >= 290

    qtbot.waitUntil(sharp, timeout=TIMEOUT_MS)


def test_reorder_moves_pages_and_their_thumbnails(qtbot, organize, engine):
    host, panel = organize
    model = panel.grid.model()
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)
    pictures = [model.cached(row) for row in range(3)]
    panel.select_pages([2])
    panel.move_pages([2], 0)
    settle(qtbot, host, panel)
    assert texts(engine, host.info) == ["Sample page 3", "Sample page 1", "Sample page 2"]
    assert panel.selected_pages() == [0], "the selection follows the moved page"
    assert model.cached(0) is pictures[2], "the thumbnail moves along instead of re-rendering"
    assert model.pages == host.info.pages
    assert host.edits[-1].result().state.undo_label == "Reorder pages"

    # Dropping page 1 on the right half of the last page moves it to the end.
    grid = panel.grid
    last = grid.visualRect(model.index(2, 0))
    drop_at = QPoint(last.right() - 10, last.center().y())
    assert grid.drop_index(drop_at) == 3
    assert grid.marker_rect(3, drop_at).left() > last.center().x()
    assert grid.drop_index(QPoint(last.left() + 10, last.center().y())) == 2
    mime = grid.mime_for([0])  # the event doesn't own it, so keep it alive
    event = QDropEvent(
        QPointF(drop_at), Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )  # fmt: skip
    grid.dropEvent(event)
    assert event.isAccepted()
    settle(qtbot, host, panel)
    assert texts(engine, host.info) == ["Sample page 1", "Sample page 2", "Sample page 3"]
    assert panel.selected_pages() == [2]

    # Undo through the host: the panel hears about it and re-renders.
    generation = model.generation
    host.apply_edit(engine.undo(host.info.doc_id))
    qtbot.waitUntil(lambda: model.generation > generation, timeout=TIMEOUT_MS)
    assert model.pages == host.info.pages
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)


def test_host_undo_of_same_size_pages_still_refreshes(qtbot, engine, tmp_path):
    doc = pymupdf.open()
    for number in (1, 2, 3):
        page = doc.new_page(width=300, height=400)
        page.insert_text((40, 60 + 90 * number), f"Page {number}", fontsize=40)
    doc.save(tmp_path / "same.pdf")
    host = WindowHost(engine, engine.open(tmp_path / "same.pdf").result(TIMEOUT))
    qtbot.addWidget(host)
    panel = show_organizer(qtbot, host)
    model = panel.grid.model()
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)
    before = [model.cached(row).toImage() for row in range(3)]
    panel.reorder([2, 0, 1])
    settle(qtbot, host, panel)
    assert model.cached(0).toImage() == before[2]
    assert host.info.pages == tuple(model.pages)
    host.undo_action.trigger()
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)
    qtbot.waitUntil(
        lambda: [model.cached(row).toImage() for row in range(3)] == before, timeout=TIMEOUT_MS
    )
    panel.deactivated()


def test_thumbnails_render_lazily_even_across_edits(qtbot, engine, tmp_path):
    doc = pymupdf.open()
    for number in range(1, 41):
        doc.new_page(width=300, height=400).insert_text((40, 80), f"Page {number}", fontsize=30)
    doc.save(tmp_path / "forty.pdf")
    host = FakeHost(engine, engine.open(tmp_path / "forty.pdf").result(TIMEOUT))
    panel = show_organizer(qtbot, host)
    model = panel.grid.model()
    panel.rotate_pages([0], 90)  # renders asked for from now on are answered after the edit
    settle(qtbot, host, panel)
    qtbot.waitUntil(lambda: all_current(panel), timeout=TIMEOUT_MS)
    assert model.cached(0).width() > model.cached(0).height()
    assert 39 not in visible_rows(panel)
    assert model.cached(39) is None, "pages far off screen aren't rendered"
    panel.grid.scrollToBottom()
    qtbot.waitUntil(lambda: 39 in visible_rows(panel) and all_current(panel), timeout=TIMEOUT_MS)


def test_rotate_and_delete_go_through_apply_edit(qtbot, organize):
    host, panel = organize
    panel.select_pages([1])
    panel.rotate_right_action.trigger()
    settle(qtbot, host, panel)
    assert len(host.edits) == 1
    assert host.edits[0].result().pages[1].rotation == 90
    assert panel.grid.model().pages[1].rotation == 90
    assert panel.selected_pages() == [1]
    panel.rotate_left_action.trigger()
    settle(qtbot, host, panel)
    assert host.info.pages[1].rotation == 0

    qtbot.keyClick(panel.grid, Qt.Key.Key_Delete)
    settle(qtbot, host, panel)
    assert len(host.edits) == 3
    assert host.info.page_count == 2 == panel.grid.model().rowCount()
    assert panel.selected_pages() == [1]
    panel.grid.selectAll()
    assert not panel.delete_action.isEnabled()
    qtbot.keyClick(panel.grid, Qt.Key.Key_Delete)
    assert len(host.edits) == 3, "deleting every page never reaches the engine"
    assert host.errors[-1][0] == "Can't delete every page"


def test_insert_blank_page_then_extract_and_delete(qtbot, organize, engine, tmp_path):
    host, panel = organize
    panel.select_pages([0])
    panel.insert_blank()
    settle(qtbot, host, panel)
    assert host.info.page_count == 4 == panel.grid.model().rowCount()
    assert panel.selected_pages() == [1]
    out = tmp_path / "extracted.pdf"
    panel.extract_pages([0, 2], str(out), delete_after=True)
    qtbot.waitUntil(lambda: len(host.edits) == 2, timeout=TIMEOUT_MS)
    settle(qtbot, host, panel)
    with pymupdf.open(out) as extracted:
        assert [page.get_text().strip() for page in extracted] == ["Sample page 1", "Sample page 2"]
    assert host.messages[-1] == "Saved 2 pages as extracted.pdf"
    assert texts(engine, host.info) == ["", "Sample page 3"]


def test_insert_files_asks_for_passwords(qtbot, organize, engine, encrypted_pdf, monkeypatch):
    host, panel = organize
    prompts = []

    def answer(parent, title, label, echo):
        prompts.append(label)
        return ("wrong", True) if len(prompts) == 1 else ("user-pw", True)

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(answer))
    png = write_png(Path(encrypted_pdf).with_name("picture.png"))
    panel.insert_files([str(encrypted_pdf), png], at=0)
    qtbot.waitUntil(lambda: len(host.edits) == 1, timeout=TIMEOUT_MS)
    settle(qtbot, host, panel)
    assert "Wrong password" in prompts[1]
    assert host.info.page_count == 5
    assert texts(engine, host.info)[0] == "Secret content"
    assert panel.selected_pages() == [0, 1]


def test_replace_pages_from_another_file(qtbot, organize, engine, tmp_path, monkeypatch):
    host, panel = organize
    source = tmp_path / "replacement.pdf"
    doc = pymupdf.open()
    for letter in "ABC":
        doc.new_page().insert_text((72, 72), f"Replacement {letter}")
    doc.save(source)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a: (str(source), "")))
    monkeypatch.setattr(QInputDialog, "getInt", staticmethod(lambda *a: (2, True)))
    panel.select_pages([1])
    panel.replace_selected()
    qtbot.waitUntil(lambda: len(host.edits) == 1, timeout=TIMEOUT_MS)
    settle(qtbot, host, panel)
    assert texts(engine, host.info) == ["Sample page 1", "Replacement B", "Sample page 3"]


def test_split_dialog_previews_and_splits(qtbot, organize, tmp_path):
    host, panel = organize
    dialog = SplitDialog(host, host.info, panel)
    qtbot.addWidget(dialog)
    dialog.folder_edit.setText(str(tmp_path / "parts"))
    dialog.every_spin.setValue(1)
    qtbot.waitUntil(lambda: dialog.split_button.isEnabled(), timeout=TIMEOUT_MS)
    assert dialog.preview.text().startswith("Creates 3 files: doc - Part 1.pdf")
    dialog.ranges_button.setChecked(True)
    dialog.ranges_edit.setText("1-2, 9")
    qtbot.waitUntil(lambda: "no page 9" in dialog.preview.text(), timeout=TIMEOUT_MS)
    assert not dialog.split_button.isEnabled()
    qtbot.waitUntil(lambda: dialog.bookmarks_button.isEnabled(), timeout=TIMEOUT_MS)
    dialog.bookmarks_button.setChecked(True)
    assert dialog.pattern_edit.text() == "{name} - {title}"
    qtbot.waitUntil(lambda: dialog.split_button.isEnabled(), timeout=TIMEOUT_MS)
    future = panel.split_document(**dialog.options())
    qtbot.waitUntil(lambda: bool(host.messages), timeout=TIMEOUT_MS)
    assert len(future.result()) == 2
    assert sorted(p.name for p in (tmp_path / "parts").iterdir()) == [
        "doc - End.pdf",
        "doc - Intro.pdf",
    ]
    assert host.messages[-1] == "Split into 2 files in parts"


def test_panel_follows_the_theme(qtbot, organize, monkeypatch):
    _host, panel = organize
    theme = current_theme()
    try:
        monkeypatch.setenv("PDFCHAT_THEME", "dark")
        theme.apply()
        assert DARK.canvas in panel.styleSheet()
    finally:
        monkeypatch.setenv("PDFCHAT_THEME", "light")
        theme.apply()
    assert LIGHT.canvas in panel.styleSheet()


def test_combine_files_in_order_and_open_the_result(
    qtbot, engine, sample_pdf, encrypted_pdf, tmp_path, monkeypatch
):
    host = FakeHost(engine)
    panel = CombinePanel(host)
    qtbot.addWidget(panel)
    panel.resize(900, 600)
    panel.show()
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a: ("user-pw", True)))
    png = write_png(tmp_path / "picture.png")
    panel.add_files([str(sample_pdf), png, str(encrypted_pdf), str(tmp_path / "notes.txt")])
    assert host.messages == ["Skipped 1 file that isn't a PDF or image"]
    qtbot.waitUntil(
        lambda: all(f.pages is not None for f in panel.files()) and len(panel.files()) == 3,
        timeout=TIMEOUT_MS,
    )
    files = panel.files()
    assert [f.pages for f in files] == [3, 1, 1]
    assert [f.kind for f in files] == ["pdf", "image", "pdf"]
    assert all(f.thumbnail is not None for f in files)
    assert files[2].encrypted and files[2].password == "user-pw"

    panel.move_files([2], 0)
    panel.file_list.select_rows([2])
    panel.up_button.click()
    assert [Path(f.path).name for f in panel.files()] == [
        "encrypted.pdf",
        "picture.png",
        "sample.pdf",
    ]
    assert panel.file_list.selected_rows() == [1]
    panel.remove_files([1])
    extra = QMimeData()
    extra.setUrls([QUrl.fromLocalFile(png)])
    first = panel.file_list.visualRect(panel.file_list.model().index(0, 0))
    drop = QDropEvent(
        QPointF(first.center().x(), first.top() + 3), Qt.DropAction.CopyAction, extra,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )  # fmt: skip
    panel.file_list.dropEvent(drop)
    qtbot.waitUntil(lambda: all(f.pages is not None for f in panel.files()), timeout=TIMEOUT_MS)
    assert [Path(f.path).name for f in panel.files()] == [
        "picture.png",
        "encrypted.pdf",
        "sample.pdf",
    ]

    out = tmp_path / "combined.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a: (str(out), "")))
    with qtbot.waitSignal(panel.close_requested, timeout=TIMEOUT_MS):
        panel.combine_button.click()
    assert host.opened == [[str(out)]]
    assert host.messages[-1] == "Combined 3 files into combined.pdf"
    with pymupdf.open(out) as combined:
        assert combined.page_count == 5
        assert "Secret content" in combined[1].get_text()
        top = [title for level, title, _page in combined.get_toc() if level == 1]
        assert top == ["picture", "encrypted", "sample"]


def test_combine_reports_failures_and_stays_open(qtbot, engine, sample_pdf, tmp_path):
    host = FakeHost(engine)
    panel = CombinePanel(host)
    qtbot.addWidget(panel)
    panel.add_files([str(sample_pdf)])
    qtbot.waitUntil(lambda: panel.combine_button.isEnabled(), timeout=TIMEOUT_MS)
    panel.bookmarks_box.setChecked(False)
    panel.combine_to(str(tmp_path / "missing-folder" / "out.pdf"))
    assert panel.busy and not panel.combine_button.isEnabled()
    qtbot.waitUntil(lambda: bool(host.errors), timeout=TIMEOUT_MS)
    assert host.errors[-1][0] == "Couldn't combine the files"
    assert not panel.busy and panel.combine_button.isEnabled()
    assert host.opened == []
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"not a pdf at all")
    panel.add_files([str(bad)])
    qtbot.waitUntil(lambda: len(host.errors) == 2, timeout=TIMEOUT_MS)
    assert len(panel.files()) == 1, "an unreadable file is not added"
