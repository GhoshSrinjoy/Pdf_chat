import os
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QBuffer, QEvent, QIODevice, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QEnterEvent,
    QFont,
    QImage,
    QInputDevice,
    QPainter,
    QPainterPath,
    QPen,
    QPointingDevice,
    QTabletEvent,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QScrollArea

from pdfchat.core.paths import data_dir
from pdfchat.ui.signature_dialog import (
    SignatureDialog,
    SignatureStore,
    _text_path,
    signature_fonts,
)
from pdfchat.ui.theme import current_theme

STROKE = [(40, 150), (70, 110), (100, 160), (130, 100), (170, 150), (210, 120), (260, 140)]


@pytest.fixture(autouse=True)
def user_data(tmp_path, monkeypatch):
    """A fresh data folder for every test, so saved signatures don't leak between tests."""
    monkeypatch.setenv("PDFCHAT_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def dialog(qtbot):
    dialog = SignatureDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    return dialog


def decode(png: bytes) -> QImage:
    image = QImage.fromData(png, "PNG")
    assert not image.isNull()
    assert image.hasAlphaChannel()
    return image.convertToFormat(QImage.Format.Format_RGBA8888)


def alphas(image: QImage) -> bytes:
    return bytes(image.constBits())[3::4]


def opaque_colors(image: QImage) -> list[tuple[int, int, int]]:
    data = bytes(image.constBits())
    return [
        (data[i], data[i + 1], data[i + 2]) for i in range(0, len(data), 4) if data[i + 3] == 255
    ]


def margins(image: QImage) -> tuple[int, int, int, int]:
    """The transparent space left of, above, right of and below the ink."""
    data, width, height = alphas(image), image.width(), image.height()
    rows = [y for y in range(height) if any(data[y * width : (y + 1) * width])]
    columns = [x for x in range(width) if any(data[x::width])]
    return columns[0], rows[0], width - 1 - columns[-1], height - 1 - rows[-1]


def assert_is_a_signature_png(png: bytes | None) -> QImage:
    """Transparent around the ink, opaque ink, cropped with a small margin, wide enough."""
    assert png
    image = decode(png)
    assert image.width() >= 600
    right, bottom = image.width() - 1, image.height() - 1
    for x, y in ((0, 0), (right, 0), (0, bottom), (right, bottom)):
        assert image.pixelColor(x, y).alpha() == 0, f"corner {x},{y} should be transparent"
    assert max(alphas(image)) == 255
    limit = 0.1 * min(image.width(), image.height()) + 2
    assert all(0 < margin <= limit for margin in margins(image)), margins(image)
    return image


def drag(qtbot, widget, points: list[tuple[int, int]]) -> None:
    qtbot.mousePress(widget, Qt.MouseButton.LeftButton, pos=QPoint(*points[0]))
    for point in points[1:]:
        qtbot.mouseMove(widget, QPoint(*point))
    qtbot.mouseRelease(widget, Qt.MouseButton.LeftButton, pos=QPoint(*points[-1]))


def write_scan(path: Path, paper: QColor) -> None:
    """A 400 x 200 "scan": a dark scribble across the middle of a sheet of paper."""
    image = QImage(400, 200, QImage.Format.Format_RGB32)
    image.fill(paper)
    scribble = QPainterPath(QPointF(100, 100))
    scribble.cubicTo(150, 60, 170, 140, 210, 100)
    scribble.cubicTo(250, 60, 270, 140, 300, 100)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#202024"), 6))
    painter.drawPath(scribble)
    painter.end()
    assert image.save(str(path))


def line_png(height: int = 20) -> bytes:
    """A small transparent PNG with one slanted line, like a saved signature."""
    image = QImage(200, 80, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setPen(QPen(QColor("black"), 4))
    painter.drawLine(10, 40 + height, 190, 40 - height)
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data())


def answer_dialog(action: Callable[[SignatureDialog], None]) -> None:
    """Once get_signature() has its dialog up, let ``action`` work it; never leave it open."""

    def work(attempts: int) -> None:
        dialogs = [
            widget
            for widget in QApplication.topLevelWidgets()
            if isinstance(widget, SignatureDialog) and widget.isVisible()
        ]
        if not dialogs:
            if attempts:
                QTimer.singleShot(10, lambda: work(attempts - 1))
            return
        try:
            action(dialogs[0])
        finally:
            if dialogs[0].isVisible():
                dialogs[0].reject()

    QTimer.singleShot(0, lambda: work(200))


def test_accept_waits_until_there_is_something_to_use(dialog, qtbot):
    accept = dialog._accept_button
    assert not accept.isEnabled()
    dialog._draw.pad.add_stroke(STROKE)
    assert accept.isEnabled()
    qtbot.mouseClick(dialog._draw.clear_button, Qt.MouseButton.LeftButton)
    assert dialog._draw.pad.is_empty()
    assert not accept.isEnabled()

    qtbot.mouseClick(dialog._tabs.button(1), Qt.MouseButton.LeftButton)
    assert not accept.isEnabled()
    qtbot.keyClicks(dialog._type.name_edit, "Ada")
    assert accept.isEnabled()
    dialog._type.name_edit.setText("   ")
    assert not accept.isEnabled()

    qtbot.mouseClick(dialog._tabs.button(2), Qt.MouseButton.LeftButton)
    assert not accept.isEnabled()
    accept.click()
    assert dialog.isVisible()
    assert dialog.signature_png() is None


def test_mouse_strokes_become_a_cropped_transparent_png(dialog, qtbot):
    pad = dialog._draw.pad
    drag(qtbot, pad, STROKE)
    qtbot.mouseClick(pad, Qt.MouseButton.LeftButton, pos=QPoint(290, 150))  # a dot
    strokes = pad.strokes()
    assert [len(stroke) for stroke in strokes] == [len(STROKE), 1]
    dialog._save_box.setChecked(False)
    qtbot.mouseClick(dialog._accept_button, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    image = assert_is_a_signature_png(dialog.signature_png())
    assert image.width() / image.height() > 2.5, "cropped to the ink, not the whole pad"
    assert all(color == (0, 0, 0) for color in opaque_colors(image))


def test_pen_pressure_sets_the_stroke_width(dialog):
    pad = dialog._draw.pad
    pen = QPointingDevice(
        "Test pen",
        4242,
        QInputDevice.DeviceType.Stylus,
        QPointingDevice.PointerType.Pen,
        QInputDevice.Capability.Position | QInputDevice.Capability.Pressure,
        1,
        2,
    )

    def stroke(y: int, pressure: float) -> None:
        points = [QPointF(x, y + (x % 30)) for x in range(40, 300, 10)]
        kinds = [QEvent.Type.TabletPress]
        kinds += [QEvent.Type.TabletMove] * (len(points) - 2) + [QEvent.Type.TabletRelease]
        for kind, point in zip(kinds, points, strict=True):
            held = kind != QEvent.Type.TabletRelease
            event = QTabletEvent(
                kind,
                pen,
                point,
                pad.mapToGlobal(point),
                pressure,
                0.0,
                0.0,
                0.0,
                0.0,
                0.0,
                Qt.KeyboardModifier.NoModifier,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton if held else Qt.MouseButton.NoButton,
            )
            event.setAccepted(False)
            QApplication.sendEvent(pad, event)
            assert event.isAccepted(), "accepted, so Qt doesn't repeat it as mouse input"

    stroke(60, 0.1)
    stroke(130, 0.9)
    light, firm = ([width for *_xy, width in points] for points in pad.strokes())
    assert max(light) < 1.6, "a light touch draws a thin line"
    assert min(firm) > 3.6, "pressing harder draws a thicker one"
    dialog._save_box.setChecked(False)
    dialog.accept()
    assert_is_a_signature_png(dialog.signature_png())


def swipe(widget, device: QPointingDevice) -> None:
    QTest.touchEvent(widget, device).press(0, QPoint(40, 120), widget).commit()
    for x in range(60, 280, 20):
        QTest.touchEvent(widget, device).move(0, QPoint(x, 110 + x % 40), widget).commit()
    QTest.touchEvent(widget, device).release(0, QPoint(280, 120), widget).commit()


def test_touchscreen_draws_but_touchpad_contacts_do_not(dialog):
    pad = dialog._draw.pad
    # Like real ones, this touchpad sends its own mouse events.
    touchpad = QTest.createTouchDevice(
        QInputDevice.DeviceType.TouchPad,
        QInputDevice.Capability.Position | QInputDevice.Capability.MouseEmulation,
    )
    swipe(pad, touchpad)
    assert pad.is_empty(), "a finger resting on a touchpad follows the cursor; it mustn't draw"
    swipe(pad, QTest.createTouchDevice())
    [stroke] = pad.strokes()
    assert len(stroke) > 10
    assert dialog._accept_button.isEnabled()


def test_undo_and_ink_color(dialog, qtbot):
    pad = dialog._draw.pad
    pad.add_stroke(STROKE)
    pad.add_stroke([(x, 60) for x in range(40, 300, 10)])
    qtbot.mouseClick(dialog._draw.undo_button, Qt.MouseButton.LeftButton)
    assert len(pad.strokes()) == 1
    qtbot.mouseClick(dialog._draw.ink.swatches()[1], Qt.MouseButton.LeftButton)
    assert dialog._type.ink.swatches()[1].isChecked(), "Draw and Type share the ink color"
    dialog._save_box.setChecked(False)
    dialog.accept()
    image = assert_is_a_signature_png(dialog.signature_png())
    colors = opaque_colors(image)
    assert colors
    assert all(blue > red + 80 for red, _green, blue in colors), "dark blue ink"


def test_typed_name_becomes_a_png(dialog, qtbot):
    qtbot.mouseClick(dialog._tabs.button(1), Qt.MouseButton.LeftButton)
    qtbot.keyClicks(dialog._type.name_edit, "Ada Lovelace")
    card = dialog._type.cards[-1]
    qtbot.mouseClick(card, Qt.MouseButton.LeftButton)
    assert card.isChecked()
    dialog._save_box.setChecked(False)
    qtbot.mouseClick(dialog._accept_button, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    image = assert_is_a_signature_png(dialog.signature_png())
    assert image.width() > image.height()


def test_typed_styles_prefer_installed_handwriting_fonts(qapp):
    installed = {"Zapfino", "Ink Free", "Arial", "Segoe Script", "Brush Script MT", "Z003"}
    families = [font.family() for font in signature_fonts(installed)]
    assert families == ["Segoe Script", "Brush Script MT", "Ink Free", "Zapfino"]
    chancery, serif = signature_fonts({"Z003"})
    assert chancery.family() == "Z003"
    assert serif.italic()
    assert serif.styleHint() == QFont.StyleHint.Serif
    [fallback] = signature_fonts(set())
    assert fallback.italic()


def test_overlapping_script_letters_stay_filled(qapp):
    """Joined letters overlap; with the default odd-even rule the overlaps would turn clear."""
    assert _text_path("Ada", QFont()).fillRule() == Qt.FillRule.WindingFill


@pytest.mark.parametrize("suffix", [".png", ".jpg"])
def test_uploaded_image_loses_its_white_background(dialog, qtbot, tmp_path, monkeypatch, suffix):
    path = tmp_path / f"scan{suffix}"
    write_scan(path, QColor("white"))
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *args, **kwargs: (str(path), ""))
    )
    qtbot.mouseClick(dialog._tabs.button(2), Qt.MouseButton.LeftButton)
    qtbot.mouseClick(dialog._upload.choose_button, Qt.MouseButton.LeftButton)
    assert dialog._accept_button.isEnabled()
    dialog._save_box.setChecked(False)
    qtbot.mouseClick(dialog._accept_button, Qt.MouseButton.LeftButton)
    image = assert_is_a_signature_png(dialog.signature_png())
    assert image.width() / image.height() > 3, "cropped to the scribble, not the 2:1 scan"
    levels = sorted(max(color) for color in opaque_colors(image))
    assert levels[len(levels) // 2] < 60, "the ink keeps its color"
    assert levels[-1] < 200, "no paper is left opaque"


def test_background_threshold_is_adjustable(dialog, tmp_path):
    path = tmp_path / "photo.jpg"
    write_scan(path, QColor(205, 205, 205))  # gray paper, as in a phone photo
    upload = dialog._upload
    assert upload.load(str(path))
    assert upload.threshold() < 205, "the suggested threshold sits below the paper"
    assert upload.signature_image().pixelColor(0, 0).alpha() == 0
    upload.slider.setValue(upload.slider.minimum())  # remove as little as possible
    assert upload.threshold() == 250
    assert upload.signature_image().pixelColor(0, 0).alpha() > 200, "the paper stays"


def test_unreadable_upload_is_reported(dialog, tmp_path):
    path = tmp_path / "broken.png"
    path.write_bytes(b"not an image")
    dialog._tabs.button(2).click()
    assert not dialog._upload.load(str(path))
    assert not dialog._accept_button.isEnabled()


def test_store_saves_lists_and_deletes(tmp_path):
    store = SignatureStore()
    assert store.directory == data_dir() / "signatures"
    assert store.list() == []
    first, second = store.save(b"first"), store.save(b"second")
    assert first.parent == store.directory
    assert first.read_bytes() == b"first"
    os.utime(first, ns=(1_000_000_000, 1_000_000_000))
    os.utime(second, ns=(2_000_000_000, 2_000_000_000))
    assert store.list() == [second, first]
    assert store.save(b"first") == first, "the same image isn't stored twice"
    assert store.list() == [first, second], "saving it again makes it the most recent"
    store.delete(second)
    assert store.list() == [first]
    with pytest.raises(ValueError):
        store.delete(tmp_path / "elsewhere.png")


def test_saved_signature_is_reused_with_one_click(qtbot):
    first = SignatureDialog()
    qtbot.addWidget(first)
    assert first._saved.isHidden()
    first._draw.pad.add_stroke(STROKE)
    assert first._save_box.isChecked()
    first.accept()
    png = first.signature_png()
    [saved] = SignatureStore().list()
    assert saved.read_bytes() == png

    second = SignatureDialog()
    qtbot.addWidget(second)
    second.show()
    qtbot.waitExposed(second)
    [button] = second._saved.buttons()
    assert second._saved.isVisible()
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
    assert second.result() == QDialog.DialogCode.Accepted
    assert second.signature_png() == png
    assert SignatureStore().list() == [saved]


def test_saved_signature_can_be_deleted(qtbot):
    SignatureStore().save(line_png())
    dialog = SignatureDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    [button] = dialog._saved.buttons()
    assert not button.delete_button.isVisible()
    corner = QPointF(5, 5)
    QApplication.sendEvent(button, QEnterEvent(corner, corner, button.mapToGlobal(corner)))
    assert button.delete_button.isVisible(), "hovering reveals the delete button"
    qtbot.mouseClick(button.delete_button, Qt.MouseButton.LeftButton)
    assert SignatureStore().list() == []
    assert dialog._saved.buttons() == []
    assert dialog._saved.isHidden()
    assert dialog.isVisible(), "deleting doesn't close the dialog"


def test_many_saved_signatures_scroll_sideways_newest_first(qtbot):
    store = SignatureStore()
    for index in range(8):
        path = store.save(line_png(4 * index))
        os.utime(path, ns=(index * 10**9, index * 10**9))
    dialog = SignatureDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)
    buttons = dialog._saved.buttons()
    assert [button.path for button in buttons] == store.list()
    assert buttons[0].path.read_bytes() == line_png(28), "the newest comes first"
    scroller = dialog._saved.findChild(QScrollArea)
    bar = scroller.horizontalScrollBar()
    assert bar.maximum() > 0
    wheel = QWheelEvent(
        QPointF(20, 20),
        scroller.mapToGlobal(QPointF(20, 20)),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(scroller.viewport(), wheel)
    assert bar.value() == min(120, bar.maximum()), "a plain mouse wheel scrolls the row"


def test_unchecked_save_for_later_keeps_nothing(dialog):
    dialog._draw.pad.add_stroke(STROKE)
    dialog._save_box.setChecked(False)
    dialog.accept()
    assert dialog.signature_png()
    assert SignatureStore().list() == []


def test_get_signature_returns_the_png(qtbot):
    def sign(dialog: SignatureDialog) -> None:
        dialog._draw.pad.add_stroke(STROKE)
        dialog._save_box.setChecked(False)
        dialog._accept_button.click()

    answer_dialog(sign)
    assert_is_a_signature_png(SignatureDialog.get_signature())


def test_get_signature_returns_none_when_cancelled(qtbot):
    answer_dialog(lambda dialog: dialog.reject())
    assert SignatureDialog.get_signature() is None


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_page_paints_in_both_themes(dialog, qtbot, monkeypatch, tmp_path, theme):
    monkeypatch.setenv("PDFCHAT_THEME", theme)
    current_theme().apply()
    try:
        SignatureStore().save(line_png())
        dialog._saved.set_paths(SignatureStore().list())
        write_scan(tmp_path / "scan.png", QColor("white"))
        dialog._upload.load(str(tmp_path / "scan.png"))
        dialog._draw.pad.add_stroke(STROKE)
        qtbot.keyClicks(dialog._type.name_edit, "Ada")
        for index in range(3):
            dialog._tabs.button(index).click()
            assert not dialog.grab().toImage().isNull()
        dialog._tabs.button(0).click()
        pad = dialog._draw.pad.grab().toImage()
        assert pad.pixelColor(pad.width() // 2, 12).lightness() > 220, "the paper stays light"
    finally:
        monkeypatch.delenv("PDFCHAT_THEME")
        current_theme().apply()
