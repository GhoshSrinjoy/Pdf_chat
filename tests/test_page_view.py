import shutil

import pymupdf
import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from pdfchat.core.engine.types import EditResult
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.page_view import PAPER, PageView

TIMEOUT = 30_000


@pytest.fixture
def engine():
    with EngineClient() as engine:
        yield engine


@pytest.fixture
def open_view(qtbot, engine, tmp_path):
    def open_(source):
        path = tmp_path / f"work-{source.name}"
        shutil.copy(source, path)
        info = engine.open(path).result(TIMEOUT)
        results: list[EditResult] = []

        def apply_edit(future):
            def done(finished):
                result = finished.result()
                results.append(result)
                if result.pages != view.pages:
                    view.set_pages(result.pages)
                else:
                    view.refresh()

            on_done(future, done)

        view = PageView(engine, info, apply_edit)
        qtbot.addWidget(view)
        view.resize(900, 700)
        view.show()
        qtbot.waitUntil(lambda: view.page_image(0) is not None, timeout=TIMEOUT)
        view.results = results
        return view

    return open_


def at(view, page, x, y):
    return view._to_view_point(page, QPointF(x, y)).toPoint()


def wait_for(qtbot, view, page, kind):
    view._load(page, kind)
    qtbot.waitUntil(lambda: getattr(view._page_data(page), kind) is not None, timeout=TIMEOUT)
    return getattr(view._page_data(page), kind)


def drag(qtbot, view, page, start, end, steps=4):
    viewport = view.viewport()
    qtbot.mousePress(viewport, Qt.MouseButton.LeftButton, pos=at(view, page, *start))
    for n in range(1, steps + 1):
        x = start[0] + (end[0] - start[0]) * n / steps
        y = start[1] + (end[1] - start[1]) * n / steps
        qtbot.mouseMove(viewport, pos=at(view, page, x, y))
    qtbot.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=at(view, page, *end))


def click(qtbot, view, page, x, y):
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=at(view, page, x, y))


def annotations(engine, view, page=0):
    return engine.run(view.info.doc_id, "annots.list", page=page).result(TIMEOUT)


def edited(qtbot, view, count=1):
    qtbot.waitUntil(lambda: len(view.results) >= count, timeout=TIMEOUT)
    return view.results[-1]


def center(rect):
    return ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)


def test_continuous_pages_navigation_and_zoom(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    assert view.page_count == 3
    with qtbot.waitSignal(view.current_page_changed, timeout=TIMEOUT):
        view.go_to_page(2)
    assert view.current_page() == 2
    width_zoom = view.zoom()
    view.zoom_in()
    assert view.zoom() > width_zoom
    view.set_zoom(2.0)
    assert view.zoom() == pytest.approx(2.0, rel=0.01)
    view.set_fit("width")
    assert view.zoom() == pytest.approx(width_zoom, rel=0.01)


def test_select_text_and_copy(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    words = wait_for(qtbot, view, 0, "words")
    first, last = words[0], words[2]
    drag(qtbot, view, 0, center(first.rect), center(last.rect))
    assert view.selected_text() == "Sample page 1"
    view.copy_selection()
    assert QGuiApplication.clipboard().text() == "Sample page 1"


def test_highlight_tool_marks_the_dragged_text(qtbot, open_view, engine, sample_pdf):
    view = open_view(sample_pdf)
    words = wait_for(qtbot, view, 0, "words")
    view.set_tool("highlight")
    drag(qtbot, view, 0, center(words[0].rect), center(words[1].rect))
    result = edited(qtbot, view)
    assert result.value.kind == "Highlight"
    assert result.state.can_undo


def test_note_ink_rectangle_and_eraser(qtbot, open_view, engine, sample_pdf, monkeypatch):
    monkeypatch.setattr(
        QInputDialog, "getMultiLineText", staticmethod(lambda *args, **kwargs: ("Check this", True))
    )
    view = open_view(sample_pdf)
    view.set_tool("note")
    click(qtbot, view, 0, 400, 300)
    assert edited(qtbot, view, 1).value.contents == "Check this"
    view.set_tool("ink")
    drag(qtbot, view, 0, (100, 400), (250, 450), steps=8)
    assert edited(qtbot, view, 2).value.kind == "Ink"
    view.set_tool("rect")
    drag(qtbot, view, 0, (100, 500), (220, 580))
    square = edited(qtbot, view, 3).value
    assert square.kind == "Square"
    wait_for(qtbot, view, 0, "annots")
    view.set_tool("eraser")
    click(qtbot, view, 0, square.rect[0] + 1, square.rect[1] + 1)
    edited(qtbot, view, 4)
    assert "Square" not in {a.kind for a in annotations(engine, view)}


def test_fill_text_field_and_toggle_checkbox(qtbot, open_view, engine, corpus):
    view = open_view(corpus["form-fields"])
    fields = {f.name: f for f in wait_for(qtbot, view, 0, "fields")}
    name, agree = fields["name"], fields["agree"]
    click(qtbot, view, 0, *center(name.rect))
    editor = view.viewport().findChild(QLineEdit)
    assert editor is not None
    editor.setText("Grace Hopper")
    qtbot.keyClick(editor, Qt.Key.Key_Return)
    edited(qtbot, view, 1)
    wait_for(qtbot, view, 0, "fields")
    click(qtbot, view, 0, *center(agree.rect))
    edited(qtbot, view, 2)
    now = {f.name: f for f in engine.run(view.info.doc_id, "forms.fields").result(TIMEOUT)}
    assert now["name"].value == "Grace Hopper"
    assert now["agree"].value != agree.value


def test_internal_links_jump_and_web_links_ask_first(qtbot, open_view, corpus, monkeypatch):
    asked = []

    def no(*args, **kwargs):
        asked.append(args)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", staticmethod(no))
    view = open_view(corpus["outline-links"])
    links = wait_for(qtbot, view, 0, "links")
    internal = next(link for link in links if link.kind == "page")
    web = next(link for link in links if link.kind == "uri")
    click(qtbot, view, 0, *center(internal.rect))
    qtbot.waitUntil(lambda: view.current_page() == internal.page, timeout=TIMEOUT)
    view.go_to_page(0)
    click(qtbot, view, 0, *center(web.rect))
    assert asked


def test_picking_an_area_and_a_point_for_other_tools(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    picked = []
    view.request_area("Drag an area", lambda page, rect: picked.append((page, rect)))
    drag(qtbot, view, 0, (100, 100), (300, 200))
    assert picked and picked[0][0] == 0
    x0, _, x1, _ = picked[0][1]
    assert x0 == pytest.approx(100, abs=2) and x1 == pytest.approx(300, abs=2)
    assert view.tool() == "select"
    points = []
    view.request_point("Click a spot", lambda page, point: points.append((page, point)))
    click(qtbot, view, 0, 150, 250)
    assert points and points[0][1][0] == pytest.approx(150, abs=2)


def test_snapshot_copies_an_image(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    QGuiApplication.clipboard().clear()
    view.set_tool("area")
    with qtbot.waitSignal(view.message, timeout=TIMEOUT):
        drag(qtbot, view, 0, (60, 50), (300, 210))
    assert not QGuiApplication.clipboard().image().isNull()


def test_place_a_signature_and_rotate_a_page(qtbot, open_view, sample_pdf):
    signature = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 40), True)
    signature.set_rect(signature.irect, (20, 20, 120, 255))
    view = open_view(sample_pdf)
    view.place_image(signature.tobytes("png"), "signature")
    click(qtbot, view, 0, 300, 600)
    assert edited(qtbot, view, 1).value.kind == "Stamp"
    assert view.tool() == "select"
    view.rotate_current_page(90)
    result = edited(qtbot, view, 2)
    assert result.pages[0].rotation == 90
    qtbot.waitUntil(lambda: view.pages[0].rotation == 90, timeout=TIMEOUT)


def test_delete_key_removes_the_selected_annotation(qtbot, open_view, engine, sample_pdf):
    view = open_view(sample_pdf)
    view.set_tool("rect")
    drag(qtbot, view, 0, (100, 300), (200, 360))
    square = edited(qtbot, view, 1).value
    view.set_tool("select")
    wait_for(qtbot, view, 0, "annots")
    click(qtbot, view, 0, square.rect[0] + 2, square.rect[1] + 2)
    qtbot.keyClick(view, Qt.Key.Key_Delete)
    edited(qtbot, view, 2)
    assert annotations(engine, view) == []


def test_two_page_layouts_put_pages_side_by_side(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    single_zoom = view.zoom()
    view.set_layout("two")
    first, second = view._page_rect(0), view._page_rect(1)
    assert first.right() < second.left()
    assert first.top() == pytest.approx(second.top())
    assert view._page_rect(2).top() > first.bottom()
    assert view.zoom() < single_zoom, "two pages share the width"
    view.next_page()
    assert view.current_page() == 2
    view.set_layout("cover")
    assert view._rows == [(0,), (1, 2)]
    assert view._page_rect(0).left() > view._page_rect(1).left(), "the cover sits on the right"


def test_one_page_at_a_time_turns_pages(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    view.set_layout("single", continuous=False)
    view.set_fit("page")
    assert list(view._visible_range()) == [0]
    bar = view.verticalScrollBar()
    assert bar.minimum() == bar.maximum(), "a fitted page has nothing to scroll"
    qtbot.keyClick(view, Qt.Key.Key_PageDown)
    assert view.current_page() == 1
    assert list(view._visible_range()) == [1]
    qtbot.keyClick(view, Qt.Key.Key_PageUp)
    assert view.current_page() == 0
    assert view._wheel_turns_page(-120)
    assert view.current_page() == 1
    view._wheel_turns_page(-120)
    assert view.current_page() == 1, "momentum right after a turn doesn't turn again"


def test_night_and_sepia_page_colors(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    assert view.page_image(0).pixelColor(5, 5).lightness() > 240

    def corner():
        image = view.page_image(0)
        return image.pixelColor(5, 5) if image is not None else None

    view.set_page_colors("night")
    qtbot.waitUntil(lambda: corner().lightness() < 60, timeout=TIMEOUT)
    view.set_page_colors("sepia")
    qtbot.waitUntil(lambda: corner().red() - corner().blue() > 15, timeout=TIMEOUT)
    with pytest.raises(ValueError):
        view.set_page_colors("purple")


def test_night_pages_keep_pictures_in_their_own_colors(qtbot, open_view, tmp_path):
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    page.insert_text((20, 40), "Night text", fontsize=24)
    picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 16, 16), False)
    picture.set_rect(picture.irect, (220, 30, 30))
    page.insert_image(pymupdf.Rect(100, 100, 200, 200), pixmap=picture)
    source = tmp_path / "picture.pdf"
    doc.save(source)
    view = open_view(source)
    view.set_page_colors("night")

    def pixel(x, y):
        image = view.page_image(0)
        scale = image.width() / 300
        return image.pixelColor(int(x * scale), int(y * scale))

    qtbot.waitUntil(lambda: pixel(5, 5) == PAPER["night"], timeout=TIMEOUT)
    red = pixel(150, 150)
    assert (red.red(), red.green(), red.blue()) == (220, 30, 30)


def test_back_and_forward_retrace_jumps(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    assert not view.can_go_back()
    view.jump_to(2)
    assert view.current_page() == 2 and view.can_go_back()
    view.back()
    assert view.current_page() == 0 and view.can_go_forward()
    view.forward()
    assert view.current_page() == 2
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.BackButton)
    assert view.current_page() == 0


def test_zoom_tool_fills_the_view_with_the_dragged_area(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    before = view.zoom()
    view.set_tool("zoom")
    drag(qtbot, view, 0, (72, 100), (272, 200))
    assert view.zoom() > before * 2
    middle = view._to_view(0, (72, 100, 272, 200)).center()
    assert middle.x() == pytest.approx(view.viewport().width() / 2, abs=30)
    assert middle.y() == pytest.approx(view.viewport().height() / 2, abs=30)


def test_auto_scroll_moves_down_until_escape(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    start = view.verticalScrollBar().value()
    view.set_auto_scroll(True)
    qtbot.waitUntil(lambda: view.verticalScrollBar().value() > start + 5, timeout=TIMEOUT)
    qtbot.keyClick(view, Qt.Key.Key_Escape)
    assert not view.auto_scrolling()


def test_fitted_pages_stay_fitted_when_the_view_resizes(qtbot, open_view, sample_pdf):
    view = open_view(sample_pdf)
    view.set_fit("page")
    assert view.fit_mode() == "page"
    view.resize(700, 500)
    qtbot.waitUntil(
        lambda: view._page_rect(0).height() <= view.viewport().height(), timeout=TIMEOUT
    )
    assert view.fit_mode() == "page"
    view.set_fit("width")
    view.resize(1000, 700)
    expected = view.viewport().width() - 2 * 28
    widest = 2  # the landscape page
    qtbot.waitUntil(lambda: abs(view._page_rect(widest).width() - expected) < 3, timeout=TIMEOUT)


def test_copied_text_rejoins_words_broken_across_lines(qtbot, open_view, tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "An extra-", fontsize=12)
    page.insert_text((72, 90), "ordinary self-", fontsize=12)
    page.insert_text((72, 108), "Contained line", fontsize=12)
    source = tmp_path / "hyphens.pdf"
    doc.save(source)
    view = open_view(source)
    words = wait_for(qtbot, view, 0, "words")
    view._set_selection((0, 0), (0, len(words) - 1))
    assert view.selected_text() == "An extraordinary self-\nContained line"


def test_alt_drag_selects_a_column_of_text(qtbot, open_view, tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    for row, (left, right) in enumerate((("Alpha", "Gamma"), ("Beta", "Delta"))):
        page.insert_text((72, 100 + 20 * row), left, fontsize=12)
        page.insert_text((320, 100 + 20 * row), right, fontsize=12)
    source = tmp_path / "columns.pdf"
    doc.save(source)
    view = open_view(source)
    wait_for(qtbot, view, 0, "words")
    viewport = view.viewport()
    alt = Qt.KeyboardModifier.AltModifier
    qtbot.mousePress(viewport, Qt.MouseButton.LeftButton, alt, at(view, 0, 60, 80))
    qtbot.mouseMove(viewport, at(view, 0, 200, 110))
    qtbot.mouseMove(viewport, at(view, 0, 200, 130))
    qtbot.mouseRelease(viewport, Qt.MouseButton.LeftButton, alt, at(view, 0, 200, 130))
    assert view.has_selection()
    assert view.selected_text() == "Alpha\nBeta"
    view.clear_selection()
    assert not view.has_selection()
