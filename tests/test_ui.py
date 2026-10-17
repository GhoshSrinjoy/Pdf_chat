import subprocess
import sys

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QInputDialog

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


def open_document(qtbot, window, path, password=None):
    with qtbot.waitSignal(window.document_opened, timeout=TIMEOUT_MS) as opened:
        window.open_path(str(path), password)
    view = opened.args[0]
    qtbot.waitUntil(lambda: view.current_image() is not None, timeout=TIMEOUT_MS)
    return view


def test_opening_a_document_shows_its_first_page(qtbot, window, sample_pdf):
    view = open_document(qtbot, window, sample_pdf)
    assert window.current_view() is view
    assert window.windowTitle().startswith("sample.pdf")
    assert window._page_label.text() == "Page 1 of 3"
    assert view.current_image().width() > 100
    assert view._scroll.verticalScrollBar().maximum() > 0, "a fitted Letter page should scroll"


def test_page_navigation_with_keys_and_status(qtbot, window, sample_pdf):
    view = open_document(qtbot, window, sample_pdf)
    with qtbot.waitSignal(view.page_rendered, timeout=TIMEOUT_MS):
        qtbot.keyClick(view, Qt.Key.Key_PageDown)
    assert view.current_page == 1
    assert window._page_label.text() == "Page 2 of 3"
    qtbot.keyClick(view, Qt.Key.Key_End)
    assert view.current_page == 2
    qtbot.keyClick(view, Qt.Key.Key_End)
    assert view.current_page == 2
    qtbot.keyClick(view, Qt.Key.Key_Home)
    assert view.current_page == 0


def test_reopening_switches_to_the_existing_tab(qtbot, window, sample_pdf):
    open_document(qtbot, window, sample_pdf)
    window.open_path(str(sample_pdf))
    qtbot.wait(200)
    assert len(window.views()) == 1


def test_recent_files_and_closing_tabs(qtbot, window, sample_pdf, engine):
    open_document(qtbot, window, sample_pdf)
    assert recent_files(window.settings)[0].endswith("sample.pdf")
    window.close_current_tab()
    assert window.views() == []
    assert window.current_view() is None
    assert window._page_label.text() == ""


def test_unopenable_file_reports_failure(qtbot, window, tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    with qtbot.waitSignal(window.open_failed, timeout=TIMEOUT_MS) as failed:
        window.open_path(str(bad))
    assert failed.args[0].endswith("bad.pdf")
    assert window.views() == []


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
