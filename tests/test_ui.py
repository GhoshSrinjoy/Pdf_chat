import shutil
import subprocess
import sys

import pymupdf
import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QInputDialog, QMessageBox

from pdfchat.core.worker import EngineClient
from pdfchat.ui.main_window import MainWindow
from pdfchat.ui.settings import recent_files
from pdfchat.ui.single_instance import SingleInstance

TIMEOUT_MS = 30_000


@pytest.fixture
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture
def window(qtbot, engine, tmp_path):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = MainWindow(engine, settings, interactive=False)
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture
def work_pdf(sample_pdf, tmp_path):
    path = tmp_path / "work.pdf"
    shutil.copy(sample_pdf, path)
    return path


def open_document(qtbot, window, path, password=None):
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS) as opened:
        window.open_path(str(path), password)
    area = opened.args[0]
    qtbot.waitUntil(lambda: area.view.page_image(0) is not None, timeout=TIMEOUT_MS)
    return area


def add_rectangle(window, area):
    window.apply_edit(
        window.engine.run(
            area.info.doc_id, "annots.add", page=0, kind="rect", rect=(100, 100, 200, 200)
        )
    )


def test_opening_a_document_shows_its_pages_and_controls(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    assert window.current_area() is area
    assert window.windowTitle().startswith("sample.pdf")
    assert area.view.page_count == 3
    assert area.zoom_bar._count.text() == "/ 3"


def test_reopening_switches_to_the_existing_tab(qtbot, window, sample_pdf):
    open_document(qtbot, window, sample_pdf)
    window.open_path(str(sample_pdf))
    qtbot.wait(200)
    assert len(window.areas()) == 1


def test_recent_files_and_closing_tabs(qtbot, window, sample_pdf):
    open_document(qtbot, window, sample_pdf)
    assert recent_files(window.settings)[0].endswith("sample.pdf")
    window.close_current_tab()
    assert window.areas() == []
    assert window.current_area() is None


def test_unopenable_file_reports_failure(qtbot, window, tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    with qtbot.waitSignal(window.open_failed, timeout=TIMEOUT_MS) as failed:
        window.open_path(str(bad))
    assert failed.args[0].endswith("bad.pdf")
    assert window.areas() == []


def test_password_prompt_retries_until_correct(qtbot, window, encrypted_pdf, monkeypatch):
    answers = iter([("wrong", True), ("user-pw", True)])
    prompts = []

    def fake_get_text(parent, title, label, echo):
        prompts.append(label)
        return next(answers)

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(fake_get_text))
    window.interactive = True
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS):
        window.open_path(str(encrypted_pdf))
    assert len(prompts) == 2
    assert "Wrong password" in prompts[1]


def test_edits_mark_the_document_and_undo_redo_works(qtbot, window, work_pdf):
    area = open_document(qtbot, window, work_pdf)
    add_rectangle(window, area)
    qtbot.waitUntil(lambda: area.state.dirty, timeout=TIMEOUT_MS)
    assert window.windowTitle().startswith("• work.pdf")
    assert window._undo_action.isEnabled()
    assert window._undo_action.text() == "&Undo Add annotation"
    window.undo()
    qtbot.waitUntil(lambda: area.state.can_redo, timeout=TIMEOUT_MS)
    window.redo()
    qtbot.waitUntil(lambda: not area.state.can_redo, timeout=TIMEOUT_MS)


def test_save_writes_the_file_and_clears_the_marker(qtbot, window, work_pdf):
    area = open_document(qtbot, window, work_pdf)
    add_rectangle(window, area)
    qtbot.waitUntil(lambda: area.state.dirty, timeout=TIMEOUT_MS)
    window.save()
    qtbot.waitUntil(lambda: not area.state.dirty, timeout=TIMEOUT_MS)
    assert window.windowTitle().startswith("work.pdf")
    with pymupdf.open(work_pdf) as saved:
        assert [a.type[1] for a in saved[0].annots()] == ["Square"]


def test_tools_hub_opens_panels_and_actions(qtbot, window, sample_pdf):
    open_document(qtbot, window, sample_pdf)
    ids = {spec.id for spec in window._hub.tools()}
    assert {"edit", "fill-sign", "comment", "ai-assistant", "ai-summary"} <= ids
    window.open_tool("edit")
    assert window._tool_pane.spec.id == "edit"
    assert window._tool_pane.panel() is not None
    window.open_tool("fill-sign")
    assert window._tool_pane.spec.id == "fill-sign"
    window.show_tools_hub()
    assert window._tool_pane.panel() is None
    window.open_tool("ai-assistant")
    assert window._right.isVisible()
    window.show_panel("")
    assert not window._right.isVisible()


def test_document_tools_wait_for_a_document(qtbot, window):
    window.open_tool("edit")
    assert window._tool_pane.panel() is None


def test_quick_search_marks_every_hit(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    window._quick_search("sample page")
    qtbot.waitUntil(lambda: len(area.view._hits) == 3, timeout=TIMEOUT_MS)


SECOND_INSTANCE = (
    "import sys; from PySide6.QtCore import QCoreApplication; "
    "from pdfchat.ui.single_instance import SingleInstance; app = QCoreApplication([]); "
    "sys.exit(0 if SingleInstance(sys.argv[1]).forward(['a.pdf', 'b.pdf']) else 3)"
)


def test_single_instance_hands_files_to_the_first_instance(qtbot, tmp_path):
    name = f"pdfchat-test-{tmp_path.name}"
    first = SingleInstance(name)
    assert first.listen()
    try:
        with qtbot.waitSignal(first.files_received, timeout=TIMEOUT_MS) as received:
            second = subprocess.Popen([sys.executable, "-c", SECOND_INSTANCE, name])
        qtbot.waitUntil(lambda: second.poll() is not None, timeout=TIMEOUT_MS)
        assert received.args[0] == ["a.pdf", "b.pdf"]
        assert second.returncode == 0, "the second instance should see the acknowledgement"
    finally:
        first.close()
    assert not SingleInstance(name).forward([], timeout_ms=300)


def test_self_test_passes_in_process(sample_pdf, tmp_path):
    from pdfchat.selftest import run_self_test

    report = tmp_path / "report.json"
    assert run_self_test(pdf=sample_pdf, report=report) == 0
    assert report.with_suffix(".png").exists()


def test_app_icon_renders_at_every_size(qapp):
    from pdfchat.ui.application import app_icon

    icon = app_icon()
    assert not icon.isNull()
    assert {size.width() for size in icon.availableSizes()} >= {16, 32, 256}


def test_read_mode_and_full_screen_hide_the_chrome_until_escape(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    window.toggle_read_mode()
    assert not window._toolbar.isVisible()
    qtbot.keyClick(area.view, Qt.Key.Key_Escape)
    assert window._toolbar.isVisible()
    window.toggle_full_screen()
    assert not window._toolbar.isVisible()
    assert (area.view.layout(), area.view.continuous()) == ("single", False)
    assert not area.zoom_bar.isVisible()
    qtbot.keyClick(area.view, Qt.Key.Key_Escape)
    assert window._toolbar.isVisible()
    assert area.view.continuous()
    assert area.zoom_bar.isVisible()


def test_page_colors_apply_to_every_tab_and_are_remembered(qtbot, window, sample_pdf, work_pdf):
    first = open_document(qtbot, window, sample_pdf)
    second = open_document(qtbot, window, work_pdf)
    second.view.set_page_colors("night")
    assert first.view.page_colors() == "night"
    assert window.settings.value("view/pageColors") == "night"


def test_documents_reopen_where_they_were_left(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    area.view.set_layout("two")
    area.view.go_to_page(2)
    window.close_current_tab()
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS) as opened:
        window.open_path(str(sample_pdf))
    reopened = opened.args[0]
    qtbot.waitUntil(lambda: reopened.view.current_page() == 2, timeout=TIMEOUT_MS)
    assert reopened.view.layout() == "two"


def test_links_from_panels_can_be_retraced_with_back(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    assert not window._back_action.isEnabled()
    window.go_to_page(2)
    assert area.view.current_page() == 2
    assert window._back_action.isEnabled()
    window._back_action.trigger()
    assert area.view.current_page() == 0


def test_open_documents_come_back_after_a_restart(qtbot, engine, tmp_path, sample_pdf, work_pdf):
    settings = QSettings(str(tmp_path / "session.ini"), QSettings.Format.IniFormat)
    first = MainWindow(engine, settings, interactive=False)
    qtbot.addWidget(first)
    first.show()
    open_document(qtbot, first, sample_pdf)
    open_document(qtbot, first, work_pdf)
    first._tabs.setCurrentIndex(0)
    first.close()
    second = MainWindow(engine, settings, interactive=False)
    qtbot.addWidget(second)
    second.show()
    second.restore_session()
    qtbot.waitUntil(lambda: len(second.areas()) == 2, timeout=TIMEOUT_MS)
    assert [area.info.path for area in second.areas()] == [str(sample_pdf), str(work_pdf)]
    assert second.current_area().info.path == str(sample_pdf)


def test_preferences_set_the_author_colors_and_new_document_view(qtbot, window, engine, sample_pdf):
    from pdfchat.ui.preferences import PreferencesDialog

    area = open_document(qtbot, window, sample_pdf)
    dialog = PreferencesDialog(window.settings, window)
    qtbot.addWidget(dialog)
    dialog.author.setText("Ada Lovelace")
    dialog.colors.setCurrentIndex(dialog.colors.findData("sepia"))
    dialog.layout_choice.setCurrentIndex(dialog.layout_choice.findData("two"))
    dialog.theme.setCurrentIndex(dialog.theme.findData("dark"))
    dialog.accept()
    try:
        window._apply_preferences()
        assert window._theme.dark
        assert area.view.page_colors() == "sepia"
        area.view._edit("annots.add", page=0, kind="rect", rect=(100, 100, 200, 200))
        qtbot.waitUntil(lambda: area.state.dirty, timeout=TIMEOUT_MS)
        annots = engine.run(area.info.doc_id, "annots.list", page=0).result(30)
        assert annots[-1].author == "Ada Lovelace"
        assert window._new_document_view()["layout"] == "two"
    finally:
        window._theme.set_mode("system")


def test_split_view_shows_two_panes_that_follow_edits(qtbot, window, work_pdf):
    area = open_document(qtbot, window, work_pdf)
    window.toggle_split()
    assert area.is_split() and window._split_action.isChecked()
    second = area.second
    second.go_to_page(2)
    assert area.view.current_page() == 0, "each pane scrolls on its own"
    version = second._version
    add_rectangle(window, area)
    qtbot.waitUntil(lambda: second._version > version, timeout=TIMEOUT_MS)
    window.toggle_split()
    assert not area.is_split()


def test_tab_menu_closes_other_tabs_and_lists_shortcuts(
    qtbot, window, sample_pdf, work_pdf, monkeypatch
):
    first = open_document(qtbot, window, sample_pdf)
    open_document(qtbot, window, work_pdf)
    window._close_others(first)
    assert window.areas() == [first]
    shown = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    window.show_shortcuts()
    open_keys = QKeySequence(QKeySequence.StandardKey.Open).toString(
        QKeySequence.SequenceFormat.NativeText
    )
    assert open_keys in shown[0] and "Full Screen" in shown[0]


def test_unsaved_changes_are_kept_aside_until_saved(qtbot, window, work_pdf):
    area = open_document(qtbot, window, work_pdf)
    add_rectangle(window, area)
    qtbot.waitUntil(lambda: area.state.dirty, timeout=TIMEOUT_MS)
    copy = window._recovery.copy_path(area.info.doc_id)
    window.autosave()
    qtbot.waitUntil(lambda: copy.with_suffix(".json").exists(), timeout=TIMEOUT_MS)
    with pymupdf.open(copy) as kept:
        assert [a.type[1] for a in kept[0].annots()] == ["Square"]
    window.save()
    qtbot.waitUntil(lambda: not copy.exists(), timeout=TIMEOUT_MS)


def test_changes_left_by_a_crash_are_offered_back(qtbot, window, sample_pdf, monkeypatch):
    folder = window._recovery.folder
    shutil.copy(sample_pdf, folder / "999999-1.pdf")
    (folder / "999999-1.json").write_text(
        '{"original": "C:/Docs/report.pdf", "saved": 1700000000}', "utf-8"
    )
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Open)
    )
    window.interactive = True
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS) as opened:
        window.offer_recovery()
    assert opened.args[0].info.path.endswith("report (recovered).pdf")
    assert not (folder / "999999-1.json").exists()


def test_find_next_steps_through_search_results(qtbot, window, sample_pdf):
    area = open_document(qtbot, window, sample_pdf)
    search = window._panels["search"]
    window.show_panel("search")
    search.search("Sample page")
    qtbot.waitUntil(lambda: len(search.hits) == 3, timeout=TIMEOUT_MS)
    first = search.current_hit
    window._find_next_action.trigger()
    assert search.current_hit is not first
    window._find_previous_action.trigger()
    assert search.current_hit == first
    assert area.view._current_hit == first


def test_scanned_documents_offer_text_recognition(qtbot, window, corpus):
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS) as opened:
        window.open_path(str(corpus["scanned-image-only"]))
    area = opened.args[0]
    qtbot.waitUntil(lambda: area.notice.isVisible(), timeout=TIMEOUT_MS)
    assert "scanned" in area.notice._text.text()
    area.notice._action.click()
    assert window._tool_pane.spec is not None and window._tool_pane.spec.id == "ocr"
