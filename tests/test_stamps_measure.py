from dataclasses import replace
from datetime import datetime

import pytest
from PySide6.QtCore import QLocale, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QFileDialog, QWidget

from helpers import ink
from pdfchat.core.paths import data_dir
from pdfchat.core.worker import EngineClient
from pdfchat.ui.tools import measure, stamps
from pdfchat.ui.tools.measure import Measurement, Scale

TIMEOUT = 60


class FakeHost:
    """Just enough of the main window for a tool panel; requests wait in lists."""

    def __init__(self, engine: EngineClient, info) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.areas: list = []
        self.points: list = []
        self.overlays: dict = {}
        self.edits: list = []
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.view_tools: list[str] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index

    def apply_edit(self, future) -> None:
        self.edits.append(future)

    def request_area(self, prompt, callback) -> None:
        self.areas.append(callback)

    def request_point(self, prompt, callback) -> None:
        self.points.append(callback)

    def set_overlays(self, rects_by_page) -> None:
        self.overlays = rects_by_page

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))

    def set_view_tool(self, name: str, **options) -> None:
        self.view_tools.append(name)

    def settle(self) -> None:
        """Wait for every edit handed over so far."""
        for future in self.edits:
            self.info = replace(self.info, pages=future.result(TIMEOUT).pages)


@pytest.fixture(scope="module")
def client():
    with EngineClient() as client:
        yield client


@pytest.fixture
def host(client, sample_pdf, tmp_path):
    path = tmp_path / "work.pdf"
    path.write_bytes(sample_pdf.read_bytes())
    return FakeHost(client, client.open(path).result(TIMEOUT))


def annotations(host, page=0):
    return host.engine.run(host.info.doc_id, "annots.list", page=page).result(TIMEOUT)


# Stamps


def test_stamp_list_mirrors_the_engine():
    from pdfchat.core.ops.annotations import STAMPS

    assert stamps.STAMPS == STAMPS
    assert sorted(stamps.GRID_ORDER) == sorted(STAMPS)
    assert stamps.stamp_title("NotForPublicRelease") == "Not For Public Release"


def test_dynamic_stamp_is_a_transparent_png(qapp):
    png = stamps.dynamic_stamp_png("Approved", "Jane Doe", datetime(2026, 10, 17, 9, 30))
    image = QImage.fromData(png, "PNG")
    assert png.startswith(b"\x89PNG") and not image.isNull()
    assert image.hasAlphaChannel()
    assert image.pixelColor(1, 1).alpha() == 0, "rounded corners"
    assert image.pixelColor(image.width() // 2, 30).alpha() == 0, "transparent inside the frame"
    middle = image.copy(0, image.height() // 4, image.width(), image.height() // 2)
    greens = sum(
        1
        for x in range(0, middle.width(), 4)
        for y in range(0, middle.height(), 4)
        if middle.pixelColor(x, y).alpha() > 200 and middle.pixelColor(x, y).green() > 100
    )
    assert greens > 50, "the green APPROVED lettering"
    assert "Jane Doe" in stamps.dynamic_subtitle("Jane Doe", datetime(2026, 10, 17, 9, 30))


def test_standard_and_dynamic_stamps_are_placed(qtbot, host, tmp_path):
    panel = stamps.StampsPanel(host, stamps.StampStore(tmp_path / "stamps"))
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    assert len(panel.standard_buttons) == len(stamps.STAMPS)

    panel.standard_buttons["Approved"].click()
    host.areas.pop()(0, (300, 100, 500, 160))
    panel.status_box.setCurrentText("Reviewed")
    panel.name_edit.setText("Jane Doe")
    panel.dynamic_button.click()
    host.areas.pop()(0, (300, 300, 500, 360))
    host.settle()

    standard, dynamic = annotations(host)
    assert (standard.kind, standard.contents) == ("Stamp", "Approved")
    assert standard.color == pytest.approx(stamps.GREEN, abs=0.01)
    assert dynamic.kind == "Stamp"
    assert dynamic.contents.startswith("Reviewed by Jane Doe")
    assert dynamic.author == "Jane Doe"
    image = host.engine.render(host.info.doc_id, 0, 1.0, clip=dynamic.rect).result(TIMEOUT)
    assert ink(image.data) > 0.05, "the stamp image is drawn"


def test_custom_stamps_are_kept_in_the_data_folder(qtbot, host, tmp_path, monkeypatch):
    picture = QImage(240, 80, QImage.Format.Format_ARGB32)
    picture.fill(QColor(200, 30, 30))
    source = tmp_path / "logo.png"
    picture.save(str(source))
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(source), ""))
    )

    panel = stamps.StampsPanel(host)
    qtbot.addWidget(panel)
    before = len(panel.custom_buttons)
    panel.add_button.click()
    folder = data_dir() / "stamps"
    assert len(panel.custom_buttons) == before + 1
    assert any(path.read_bytes() == source.read_bytes() for path in folder.iterdir())

    again = stamps.StampsPanel(host)  # a later visit still has it
    qtbot.addWidget(again)
    assert len(again.custom_buttons) == before + 1
    again.custom_buttons[0].click()
    host.areas.pop()(0, (100, 400, 340, 480))
    host.settle()
    assert [a.kind for a in annotations(host)] == ["Stamp"]

    (tmp_path / "notes.txt").write_text("not an image")
    junk = str(tmp_path / "notes.txt")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (junk, "")))
    panel.add_button.click()
    assert host.errors and host.errors[-1][0] == "Can't add this image"
    again.remove_image(again.store.list()[0])
    assert len(again.custom_buttons) == before


def test_leaving_the_stamps_tool_cancels_the_pending_placement(qtbot, host, tmp_path):
    panel = stamps.StampsPanel(host, stamps.StampStore(tmp_path / "stamps"))
    qtbot.addWidget(panel)
    panel.standard_buttons["Draft"].click()
    panel.deactivated()
    assert host.view_tools == ["select"]
    host.areas.pop()(0, (300, 100, 500, 160))  # too late: ignored
    assert host.edits == []


# Measuring


@pytest.fixture
def us_numbers():
    """Measurements are written the user's way; these tests expect 1,234.50."""
    previous = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))
    yield
    QLocale.setDefault(previous)


def test_scale_and_geometry(us_numbers):
    scale = Scale(1, "in", 10, "ft")
    assert scale.length(72) == pytest.approx(10)
    assert scale.area(72 * 72) == pytest.approx(100)
    assert str(scale) == "1 in = 10 ft"
    assert Scale.decode(scale.encode()) == scale
    assert str(Scale(0.125, "in", 1250, "ft")) == "0.125 in = 1250 ft"
    assert Scale.decode("nonsense") == Scale() == Scale.decode("1|in|0|ft")
    square = ((0, 0), (10, 0), (10, 10), (0, 10))
    assert measure.polygon_area(square) == 100
    assert measure.path_length(square) == 30
    assert Measurement("area", 0, square).describe(Scale(1, "pt", 1, "pt")) == "Area: 100.00 sq pt"
    distance = Measurement("distance", 2, ((0, 0), (36, 0)))
    assert distance.describe(Scale(1, "in", 2, "cm")) == "Distance: 1.00 cm"
    marks = measure.preview_marks([(0, 0), (100, 0)], closed=False)
    assert len(marks) > 10, "corners plus a dotted side"


def test_measure_a_distance_and_add_it_to_the_page(qtbot, host, us_numbers):
    panel = measure.MeasurePanel(host)
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    panel.set_scale(Scale(1, "in", 10, "ft"))
    panel.mode_buttons["distance"].click()
    host.points.pop()(0, (72, 72))
    host.points.pop()(0, (216, 72))
    assert panel.result_list.count() == 1
    assert panel.result_list.item(0).text() == "Distance: 20.00 ft · page 1"
    assert len(host.points) == 1, "ready to measure again"
    assert host.overlays and host.overlays[0]

    panel.add_button.click()
    host.settle()
    line = annotations(host)[0]
    assert (line.kind, line.contents) == ("Line", "Distance: 20.00 ft")

    panel.set_scale(Scale(1, "in", 1, "in"))
    assert panel.result_list.item(0).text() == "Distance: 2.00 in · page 1"
    panel.result_list.clearSelection()
    panel.copy_button.click()
    assert QGuiApplication.clipboard().text() == "Distance: 2.00 in · page 1"


def test_measure_areas_and_perimeters(qtbot, host, us_numbers):
    panel = measure.MeasurePanel(host)
    qtbot.addWidget(panel)
    panel.document_changed(host.info)
    panel.set_scale(Scale())
    panel.annotate_box.setChecked(True)
    elsewhere = QWidget()  # stands in for the page view
    qtbot.addWidget(elsewhere)
    elsewhere.show()

    panel.mode_buttons["area"].click()
    for point in ((72, 72), (144, 72), (144, 144), (72, 144)):
        host.points.pop()(0, point)
    assert panel.finish_button.isVisibleTo(panel)
    assert "4 corners" in panel.hint.text()
    qtbot.keyClick(elsewhere, Qt.Key.Key_Return)  # Enter finishes the shape
    assert panel.result_list.item(0).text() == "Area: 1.00 sq in · page 1"

    panel.mode_buttons["perimeter"].click()
    for point in ((72, 300), (144, 300)):
        host.points.pop()(0, point)
    host.points.pop()(1, (144, 372))  # another page: starts over there
    assert panel.page == 1 and len(panel.points) == 1
    for point in ((216, 372), (216, 444)):
        host.points.pop()(1, point)
    qtbot.mouseDClick(elsewhere, Qt.MouseButton.LeftButton)  # so does a double-click
    qtbot.waitUntil(lambda: panel.result_list.count() == 2)
    assert panel.result_list.item(1).text() == "Perimeter: 2.00 in · page 2"

    host.settle()
    assert [a.contents for a in annotations(host, 0)] == ["Area: 1.00 sq in"]
    assert [(a.kind, a.contents) for a in annotations(host, 1)] == [("Ink", "Perimeter: 2.00 in")]


def test_leaving_the_measure_tool_stops_waiting_for_clicks(qtbot, host):
    panel = measure.MeasurePanel(host)
    qtbot.addWidget(panel)
    panel.mode_buttons["area"].click()
    host.points.pop()(0, (72, 72))
    assert host.overlays
    panel.deactivated()
    assert host.overlays == {}
    assert host.view_tools == ["select"]
    assert not any(button.isChecked() for button in panel.mode_buttons.values())
    host.points.pop()(0, (100, 100))  # a click that arrives late is ignored
    assert panel.points == [] and panel.result_list.count() == 0
