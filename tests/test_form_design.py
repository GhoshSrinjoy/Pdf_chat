import shutil
from dataclasses import replace

import pymupdf
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox

from pdfchat.core.engine import EngineError
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.worker import EngineClient

TIMEOUT = 60


@pytest.fixture
def engine():
    engine = PyMuPDFEngine()
    yield engine
    engine.close_all()


def run(engine, doc_id, op, **kwargs):
    return engine.run(doc_id, op, kwargs)


def add(engine, doc_id, kind, rect, page=0, **options):
    """Add a field and return it."""
    return run(engine, doc_id, "forms.add_field", page=page, kind=kind, rect=rect, **options).value


def add_radios(engine, doc_id, group, values, selected=""):
    for index, value in enumerate(values):
        x = 100 + 40 * index
        add(engine, doc_id, "radio", (x, 100, x + 14, 114), field_name=group,
            export_value=value, value=selected)  # fmt: skip


def fields(engine, doc_id, **kwargs):
    return run(engine, doc_id, "forms.fields", **kwargs)


def pdf_doc(engine, doc_id) -> pymupdf.Document:
    return engine._docs[doc_id].doc


@pytest.fixture
def blank_pdf(tmp_path):
    """Two Letter pages with a heading; the second is rotated 90 degrees."""
    doc = pymupdf.open()
    for number in (1, 2):
        doc.new_page(width=612, height=792).insert_text((72, 60), f"Form page {number}")
    doc[1].set_rotation(90)
    path = tmp_path / "blank.pdf"
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def form_pdf(corpus, tmp_path):
    path = tmp_path / "form.pdf"
    shutil.copy(corpus["form-fields"], path)
    return path


@pytest.fixture
def flat_form(tmp_path):
    """A form printed for filling in by hand: no fields, just lines, boxes and a table."""
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 60), "Application", fontsize=16)
    page.insert_text((72, 100), "Name: ____________________", fontsize=11)
    page.insert_text((72, 130), "Email:", fontsize=11)
    page.draw_line((120, 132), (400, 132), color=(0, 0, 0), width=0.8)
    page.draw_rect(pymupdf.Rect(72, 160, 84, 172), color=(0, 0, 0), width=0.8)
    page.insert_text((90, 170), "I agree to the terms", fontsize=11)
    page.draw_line((72, 760), (540, 760), color=(0, 0, 0), width=0.5)  # a divider, not a field
    for row, label in enumerate(["Company", "Phone", "City"]):
        for column in range(2):
            x, y = 72 + column * 180, 220 + row * 24
            page.draw_rect(pymupdf.Rect(x, y, x + 180, y + 24), color=(0, 0, 0), width=0.6)
        page.insert_text((76, 236 + row * 24), label, fontsize=10)
    path = tmp_path / "flat-form.pdf"
    doc.save(path)
    doc.close()
    return path


KINDS = [
    ("text", {}, "text", "Ada Lovelace"),
    ("multiline", {}, "text", "First line\nSecond line"),
    ("date", {"date_format": "dd.mm.yyyy"}, "text", "17.10.2026"),
    ("checkbox", {}, "checkbox", None),
    ("radio", {"field_name": "size", "export_value": "large"}, "radio", None),
    ("dropdown", {"choices": ["Red", "Green", "Blue"]}, "combobox", "Green"),
    ("listbox", {"choices": ["English", "German"]}, "listbox", "German"),
    ("signature", {}, "signature", None),
    ("button", {"value": "Submit"}, "button", None),
]


@pytest.mark.parametrize(("kind", "options", "reported", "fill"), KINDS)
@pytest.mark.parametrize("page", [0, 1], ids=["upright", "rotated"])
def test_add_each_field_kind_and_fill_it(engine, blank_pdf, kind, options, reported, fill, page):
    info = engine.open(str(blank_pdf))
    rect = (100, 120, 114, 134) if kind in ("checkbox", "radio") else (100, 120, 300, 150)
    result = run(engine, info.doc_id, "forms.add_field", page=page, kind=kind, rect=rect, **options)
    field = result.value
    assert result.state.undo_label == "Add form field"
    assert field.kind == reported
    assert field.rect == pytest.approx(rect, abs=0.5), "rects use displayed coordinates"
    assert field.multiline == (kind == "multiline")
    if kind == "radio":
        assert (field.name, field.on_value) == ("size", "large")
    if fill is None and kind in ("checkbox", "radio"):
        fill = field.on_value
    if fill is not None:
        run(engine, info.doc_id, "forms.set", page=page, xref=field.xref, value=fill)
        assert fields(engine, info.doc_id, page=page)[0].value == fill
    if kind == "signature":
        doc = pdf_doc(engine, info.doc_id)
        assert doc.xref_get_key(doc.pdf_catalog(), "AcroForm/SigFlags") == ("int", "1")
    if page == 1 and kind == "text":
        assert pdf_doc(engine, info.doc_id).xref_get_key(field.xref, "MK/R") == ("int", "90")


def test_properties_report_the_design(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    date = add(engine, info.doc_id, "date", (100, 100, 300, 120), date_format="dd.mm.yyyy")
    box = add(engine, info.doc_id, "checkbox", (100, 140, 114, 154), export_value="Agree")
    notes = add(engine, info.doc_id, "multiline", (100, 170, 300, 230), required=True, font_size=9)

    def properties(field):
        return run(engine, info.doc_id, "forms.properties", page=0, xref=field.xref)

    assert properties(date)["kind"] == "date"
    assert properties(date)["date_format"] == "dd.mm.yyyy"
    assert (properties(box)["kind"], properties(box)["export_value"]) == ("checkbox", "Agree")
    expected = {"kind": "multiline", "field_name": "Text1", "required": True, "font_size": 9.0}
    assert expected.items() <= properties(notes).items()


def test_new_fields_get_unique_names(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    added = [
        add(engine, info.doc_id, "text", (100, 100, 300, 120)),
        add(engine, info.doc_id, "text", (100, 130, 300, 150)),
        add(engine, info.doc_id, "checkbox", (100, 160, 114, 174)),
        add(engine, info.doc_id, "text", (100, 190, 300, 210), field_name="Email"),
        add(engine, info.doc_id, "text", (100, 220, 300, 240), field_name="Email"),
    ]
    assert [f.name for f in added] == ["Text1", "Text2", "Check Box1", "Email", "Email 2"]
    with pytest.raises(EngineError, match="periods"):
        add(engine, info.doc_id, "text", (100, 300, 300, 320), field_name="a.b")
    with pytest.raises(EngineError, match="bigger"):
        add(engine, info.doc_id, "text", (1, 1, 2, 2))


def test_undo_removes_the_new_field_and_redo_adds_it_again(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    doc = pdf_doc(engine, info.doc_id)
    catalog_before = doc.xref_object(doc.pdf_catalog())
    add(engine, info.doc_id, "text", (100, 100, 300, 120), value="hello")
    assert len(fields(engine, info.doc_id)) == 1
    engine.undo(info.doc_id)
    assert fields(engine, info.doc_id) == []
    doc = pdf_doc(engine, info.doc_id)
    assert doc.xref_object(doc.pdf_catalog()) == catalog_before, "the form dictionary is restored"
    engine.redo(info.doc_id)
    assert [f.value for f in fields(engine, info.doc_id)] == ["hello"]


def test_radio_buttons_form_one_group(engine, blank_pdf, tmp_path):
    info = engine.open(str(blank_pdf))
    add_radios(engine, info.doc_id, "color", ["red", "green", "blue"], selected="green")
    buttons = fields(engine, info.doc_id)
    assert [(b.name, b.on_value) for b in buttons] == [
        ("color", "red"),
        ("color", "green"),
        ("color", "blue"),
    ]
    assert [b.value for b in buttons] == ["Off", "green", "Off"]
    run(engine, info.doc_id, "forms.set", page=0, xref=buttons[2].xref, value="blue")
    assert [b.value for b in fields(engine, info.doc_id)] == ["Off", "Off", "blue"]
    engine.undo(info.doc_id)  # the fill
    engine.undo(info.doc_id)  # the third button
    assert [b.on_value for b in fields(engine, info.doc_id)] == ["red", "green"]
    out = tmp_path / "radio.pdf"
    engine.save(info.doc_id, out)
    with pymupdf.open(out) as saved:
        top = saved.xref_get_key(saved.pdf_catalog(), "AcroForm/Fields")[1]
        assert top.count(" R") == 1, "one group field at the top of the form"
        group = int(top.strip("[]").split()[0])
        assert saved.xref_get_key(group, "T") == ("string", "color")
        assert saved.xref_get_key(group, "Kids")[1].count(" R") == 2


def test_radio_button_joins_an_existing_group(engine, form_pdf):
    info = engine.open(str(form_pdf))
    added = add(engine, info.doc_id, "radio", (420, 260, 434, 274), field_name="color",
                export_value="yellow")  # fmt: skip
    group = [f for f in fields(engine, info.doc_id) if f.name == "color"]
    assert [f.on_value for f in group] == ["red", "green", "blue", "yellow"]
    assert [f.value for f in group] == ["Off", "green", "Off", "Off"], "the selection stays"
    assert added.on_value == "yellow"
    with pytest.raises(EngineError, match="isn't a radio group"):
        add(engine, info.doc_id, "radio", (420, 300, 434, 314), field_name="name")
    engine.undo(info.doc_id)
    group = [f for f in fields(engine, info.doc_id) if f.name == "color"]
    assert [f.on_value for f in group] == ["red", "green", "blue"]


def test_update_field_and_undo(engine, form_pdf):
    info = engine.open(str(form_pdf))
    by_name = {f.name: f for f in fields(engine, info.doc_id)}
    name, country = by_name["name"], by_name["country"]

    def update(field, **changes):
        return run(engine, info.doc_id, "forms.update_field", page=0, xref=field.xref, **changes)

    renamed = update(name, field_name="full name", read_only=True, rect=(180, 90, 460, 120)).value
    assert (renamed.name, renamed.read_only, renamed.value) == ("full name", True, "Ada Lovelace")
    assert renamed.rect == pytest.approx((180, 90, 460, 120), abs=0.5)
    with pytest.raises(EngineError, match="read-only"):
        run(engine, info.doc_id, "forms.set", page=0, xref=name.xref, value="x")
    with pytest.raises(EngineError, match="already named"):
        update(country, field_name="agree")
    assert update(country, choices=["India", "Nepal"]).value.choices == ("India", "Nepal")
    engine.undo(info.doc_id)
    engine.undo(info.doc_id)
    restored = {f.name: f for f in fields(engine, info.doc_id)}
    assert "full name" not in restored
    assert not restored["name"].read_only
    assert restored["name"].rect == pytest.approx(name.rect, abs=0.5)
    assert restored["country"].choices == country.choices


def test_invalid_changes_change_nothing(engine, form_pdf):
    info = engine.open(str(form_pdf))
    name = next(f for f in fields(engine, info.doc_id) if f.name == "name")
    with pytest.raises(EngineError, match="choices"):
        run(engine, info.doc_id, "forms.update_field", page=0, xref=name.xref,
            field_name="other", choices=["a"])  # fmt: skip
    assert "other" not in {f.name for f in fields(engine, info.doc_id)}, "not half done"
    with pytest.raises(EngineError, match="date format"):
        add(engine, info.doc_id, "date", (100, 500, 300, 520), date_format='");app.alert(1);("')
    assert not engine.edit_state(info.doc_id).can_undo


def test_update_radio_export_value_and_group_name(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    add_radios(engine, info.doc_id, "pick", ["a", "b"], selected="b")
    first, second = fields(engine, info.doc_id)
    run(engine, info.doc_id, "forms.update_field", page=0, xref=second.xref,
        export_value="beta", field_name="choice", required=True)  # fmt: skip
    first, second = fields(engine, info.doc_id)
    assert (first.name, second.name) == ("choice", "choice"), "the group was renamed"
    assert (second.on_value, second.value) == ("beta", "beta")
    props = run(engine, info.doc_id, "forms.properties", page=0, xref=first.xref)
    assert props["required"], "flags belong to the whole group"
    engine.undo(info.doc_id)
    assert [(f.name, f.on_value, f.value) for f in fields(engine, info.doc_id)] == [
        ("pick", "a", "Off"),
        ("pick", "b", "b"),
    ]


def test_delete_field_and_undo(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    add(engine, info.doc_id, "radio", (100, 100, 114, 114), field_name="solo")
    text = add(engine, info.doc_id, "text", (100, 140, 300, 160))
    radio = fields(engine, info.doc_id)[0]
    run(engine, info.doc_id, "forms.delete_field", page=0, xref=radio.xref)
    doc = pdf_doc(engine, info.doc_id)
    assert doc.xref_get_key(doc.pdf_catalog(), "AcroForm/Fields")[1] == f"[{text.xref} 0 R]"
    assert [f.name for f in fields(engine, info.doc_id)] == ["Text1"]
    engine.undo(info.doc_id)
    assert {f.name for f in fields(engine, info.doc_id)} == {"solo", "Text1"}


def test_add_fields_is_one_step(engine, blank_pdf):
    info = engine.open(str(blank_pdf))
    specs = [
        {"page": 0, "kind": "text", "rect": (100, 100, 300, 120), "field_name": "First"},
        {"page": 1, "kind": "checkbox", "rect": (100, 140, 114, 154)},
    ]
    result = run(engine, info.doc_id, "forms.add_fields", fields=specs)
    assert [f.name for f in result.value] == ["First", "Check Box1"]
    assert result.state.undo_label == "Add form fields"
    engine.undo(info.doc_id)
    assert fields(engine, info.doc_id) == []
    with pytest.raises(EngineError):
        run(engine, info.doc_id, "forms.add_fields", fields=[*specs, {**specs[0], "kind": "x"}])
    assert fields(engine, info.doc_id) == [], "a failed batch leaves nothing behind"


def test_detect_suggests_fields_on_a_flat_form(engine, flat_form):
    info = engine.open(str(flat_form))
    found = {s["field_name"]: s for s in run(engine, info.doc_id, "forms.detect")}
    assert set(found) == {"Name", "Email", "I agree to the terms", "Company", "Phone", "City"}
    assert found["I agree to the terms"]["kind"] == "checkbox"
    assert found["I agree to the terms"]["rect"] == pytest.approx((72, 160, 84, 172), abs=1)
    name = found["Name"]["rect"]
    assert name[0] > 100 and name[2] > 200 and 85 < name[1] < name[3] < 106
    email = found["Email"]["rect"]
    assert email[0] == pytest.approx(120, abs=1) and email[2] == pytest.approx(400, abs=1)
    assert email[3] <= 132
    company = found["Company"]["rect"]
    assert company[0] >= 252 and company[2] <= 432 and 220 <= company[1] < company[3] <= 244
    # Accepting the suggestions makes them fields; detecting again finds nothing new.
    keys = ("page", "kind", "rect", "field_name")
    specs = [{key: s[key] for key in keys} for s in found.values()]
    run(engine, info.doc_id, "forms.add_fields", fields=specs)
    assert {f.name for f in fields(engine, info.doc_id)} == set(found)
    assert run(engine, info.doc_id, "forms.detect") == []


def test_flatten_bakes_fields_into_the_page(engine, form_pdf):
    info = engine.open(str(form_pdf))
    count = len(fields(engine, info.doc_id))
    result = run(engine, info.doc_id, "forms.flatten")
    assert result.value == count
    assert fields(engine, info.doc_id) == []
    text = engine.page_text(info.doc_id, 0)
    assert text.count("Ada Lovelace") == 1, "the value is drawn once, as page content"
    doc = pdf_doc(engine, info.doc_id)
    assert doc.xref_get_key(doc.pdf_catalog(), "AcroForm")[0] == "null"
    with pytest.raises(EngineError, match="no form fields"):
        run(engine, info.doc_id, "forms.flatten")
    engine.undo(info.doc_id)
    assert len(fields(engine, info.doc_id)) == count


# The panel


class FakeHost:
    """Just enough of the main window for a tool panel; requested areas wait in a list."""

    def __init__(self, engine: EngineClient, info) -> None:
        self.engine = engine
        self.info = info
        self.page = 0
        self.areas: list = []
        self.overlays: dict = {}
        self.messages: list[str] = []
        self.errors: list[tuple[str, str]] = []

    def document(self):
        return self.info

    def current_page(self) -> int:
        return self.page

    def go_to_page(self, index: int) -> None:
        self.page = index

    def apply_edit(self, future) -> None:
        def done(finished) -> None:
            if finished.exception() is None:
                self.info = replace(self.info, pages=finished.result().pages)

        future.add_done_callback(done)

    def request_area(self, prompt, callback) -> None:
        self.areas.append(callback)

    def set_overlays(self, rects_by_page) -> None:
        self.overlays = rects_by_page

    def show_message(self, text: str) -> None:
        self.messages.append(text)

    def show_error(self, title: str, text: str) -> None:
        self.errors.append((title, text))


@pytest.fixture(scope="module")
def client():
    with EngineClient() as client:
        yield client


def test_prepare_form_panel(qtbot, client, flat_form, tmp_path, monkeypatch):
    from pdfchat.ui.tools import prepare_form

    path = tmp_path / "panel.pdf"
    shutil.copy(flat_form, path)
    info = client.open(path).result(TIMEOUT)
    host = FakeHost(client, info)
    panel = prepare_form.PreparePanel(host)
    qtbot.addWidget(panel)
    panel.show()
    panel.document_changed(info)

    def listed() -> list[str]:
        items = [panel.field_list.item(row) for row in range(panel.field_list.count())]
        return [item.data(prepare_form.FIELD).name for item in items]

    def wait(condition) -> None:
        qtbot.waitUntil(condition, timeout=TIMEOUT * 1000)

    # Draw a text field from the palette.
    panel.palette_buttons["text"].click()
    assert len(host.areas) == 1
    host.areas.pop()(0, (300, 400, 500, 420))
    wait(lambda: listed() == ["Text1"])
    assert panel.field_list.currentItem() is not None, "the new field is selected"
    assert host.overlays == {0: [pytest.approx((300, 400, 500, 420), abs=0.5)]}
    wait(panel.properties.isVisible)

    # Rename it and make it required from the properties.
    panel.name_edit.setText("Reference")
    panel.required_box.setChecked(True)
    panel.apply_button.click()
    wait(lambda: listed() == ["Reference"])
    field = panel.current_field()
    props = client.run(info.doc_id, "forms.properties", page=0, xref=field.xref).result(TIMEOUT)
    assert props["required"]

    # Detect fields on the flat form and accept all but one of them.
    panel.detect_button.click()
    wait(lambda: panel.suggestion_list.count() == 6)
    assert sum(len(rects) for rects in host.overlays.values()) == 6
    panel.suggestion_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    panel.accept_button.click()
    wait(lambda: len(listed()) == 6)
    assert panel.suggestion_box.isHidden()

    # Delete the field we drew.
    panel.select_field(listed().index("Reference"))
    panel.delete_button.click()
    wait(lambda: "Reference" not in listed() and len(listed()) == 5)

    # Flatten, after confirming.
    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *args, **kwargs: yes))
    panel.flatten_button.click()
    wait(lambda: panel.field_list.count() == 0)
    assert client.run(info.doc_id, "forms.fields").result(TIMEOUT) == []
    panel.deactivated()
    assert host.overlays == {}
    assert host.errors == []
