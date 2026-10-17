"""Form design: add, change and delete fields, suggest fields for a flat form, and flatten.

Fields are AcroForm widgets. A radio button joins the group named by ``field_name`` (creating the
group when needed); its ``export_value`` is the value the group takes when it is selected.
"""

import gc
import re
from collections.abc import Iterator

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import FormField, Rect

from . import OpContext, get_operation, operation

KINDS = ("text", "multiline", "date", "checkbox", "radio", "dropdown", "listbox", "signature",
         "button")  # fmt: skip
WIDGET_TYPES = {
    "text": pymupdf.PDF_WIDGET_TYPE_TEXT,
    "multiline": pymupdf.PDF_WIDGET_TYPE_TEXT,
    "date": pymupdf.PDF_WIDGET_TYPE_TEXT,
    "checkbox": pymupdf.PDF_WIDGET_TYPE_CHECKBOX,
    "radio": pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON,
    "dropdown": pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
    "listbox": pymupdf.PDF_WIDGET_TYPE_LISTBOX,
    "signature": pymupdf.PDF_WIDGET_TYPE_SIGNATURE,
    "button": pymupdf.PDF_WIDGET_TYPE_BUTTON,
}
BASE_NAMES = {
    "text": "Text", "multiline": "Text", "date": "Date", "checkbox": "Check Box", "radio": "Group",
    "dropdown": "Dropdown", "listbox": "List Box", "signature": "Signature", "button": "Button",
}  # fmt: skip
"""Automatic names, numbered like Acrobat's: Text1, Check Box1…"""
BORDER = (0.55, 0.55, 0.6)
REQUIRED = pymupdf.PDF_FIELD_IS_REQUIRED
READ_ONLY = pymupdf.PDF_FIELD_IS_READ_ONLY
MULTILINE = pymupdf.PDF_TX_FIELD_IS_MULTILINE
RADIO_GROUP = pymupdf.PDF_BTN_FIELD_IS_RADIO | pymupdf.PDF_BTN_FIELD_IS_NO_TOGGLE_TO_OFF
TOGGLES = (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON)
CHOICES = (pymupdf.PDF_WIDGET_TYPE_COMBOBOX, pymupdf.PDF_WIDGET_TYPE_LISTBOX)
SIGNATURES_EXIST = 1
DATE_FORMAT = re.compile(r"[dmyHhMsTt/.\-:, ]{1,40}")
"""Date formats as Acrobat writes them (mm/dd/yyyy, d.m.yy HH:MM…); they go into JavaScript."""
_REF = re.compile(r"(\d+) \d+ R")


@operation("forms.add_field", mutates=True, undo="custom", label="Add form field")
def add_field(
    ctx: OpContext,
    page: int,
    kind: str,
    rect: Rect,
    *,
    field_name: str = "",
    value: str = "",
    choices: list[str] | None = None,
    export_value: str = "",
    required: bool = False,
    read_only: bool = False,
    font_size: float = 0.0,
    date_format: str = "mm/dd/yyyy",
    tooltip: str = "",
) -> FormField:
    """Add one field of ``kind`` (see :data:`KINDS`) covering ``rect``.

    ``field_name`` defaults to a fresh automatic name and is made unique (a radio button joins the
    group of that name instead). ``value`` is the initial and default value: text, the selected
    choice, "Yes" for a ticked checkbox, the export value for a selected radio button, or a push
    button's caption. ``font_size`` 0 means automatic.
    """
    xref, saved = _add(
        ctx, page, kind, rect, field_name=field_name, value=value, choices=choices,
        export_value=export_value, required=required, read_only=read_only,
        font_size=font_size, date_format=date_format, tooltip=tooltip,
    )  # fmt: skip
    ctx.on_undo(lambda c: _remove(c, page, xref, saved))
    return describe(ctx, page, xref)


@operation("forms.add_fields", mutates=True, undo="custom", label="Add form fields")
def add_fields(ctx: OpContext, fields: list[dict]) -> list[FormField]:
    """Add several fields as one step; each dict holds ``forms.add_field``'s arguments."""
    added: list[tuple[int, int, dict[int, str]]] = []
    try:
        for spec in fields:
            options = dict(spec)
            page, kind, rect = options.pop("page"), options.pop("kind"), options.pop("rect")
            added.append((page, *_add(ctx, page, kind, rect, **options)))
    except BaseException:
        _remove_all(ctx, added)
        raise
    ctx.on_undo(lambda c: _remove_all(c, added))
    return [describe(ctx, page, xref) for page, xref, _ in added]


@operation("forms.update_field", mutates=True, undo="custom", label="Edit form field")
def update_field(
    ctx: OpContext,
    page: int,
    xref: int,
    *,
    field_name: str | None = None,
    choices: list[str] | None = None,
    export_value: str | None = None,
    required: bool | None = None,
    read_only: bool | None = None,
    multiline: bool | None = None,
    font_size: float | None = None,
    tooltip: str | None = None,
    rect: Rect | None = None,
) -> FormField:
    """Rename a field, change its choices, export value, flags or font size, or move it.

    Flags and names belong to the whole field, so they change every button of a radio group.
    """
    changes = {
        key: value
        for key, value in {
            "field_name": field_name, "choices": choices, "export_value": export_value,
            "required": required, "read_only": read_only, "multiline": multiline,
            "font_size": font_size, "tooltip": tooltip, "rect": rect,
        }.items()
        if value is not None
    }  # fmt: skip
    if not changes:
        raise EngineError("Nothing to change")
    previous = _update(ctx, page, xref, changes)
    ctx.on_undo(lambda c: _update(c, page, xref, previous))
    return describe(ctx, page, xref)


@operation("forms.delete_field", mutates=True, label="Delete form field")
def delete_field(ctx: OpContext, page: int, xref: int) -> None:
    """Delete one field widget; a radio group or other parent left empty goes too."""
    doc = ctx.doc
    p = ctx.page(page)
    widget = _widget(p, xref)
    parent = _parent(doc, xref)
    p.delete_widget(widget)
    while parent and not _refs(doc, parent, "Kids"):
        above = _parent(doc, parent)
        _unlink(doc, parent, above)
        parent = above


@operation("forms.flatten", mutates=True, label="Flatten form")
def flatten(ctx: OpContext) -> int:
    """Draw every field's current appearance into its page and remove the form.

    Returns how many field widgets were flattened.
    """
    count = sum(len(list(p.widgets())) for p in ctx.pages())
    if not count:
        raise EngineError("This document has no form fields to flatten")
    gc.collect()  # a page object that is still loaded would keep showing its old widgets
    ctx.doc.bake(annots=False, widgets=True)
    return count


@operation("forms.detect")
def detect(ctx: OpContext, page: int | None = None) -> list[dict]:
    """Suggest fields for a form that has none: fill-in lines (``____`` or drawn), empty table
    cells beside or below a label, and small boxes (checkboxes).

    Each suggestion is a dict with ``page``, ``kind`` ("text", "multiline" or "checkbox"),
    ``rect``, ``label`` (the nearby text it was named after, maybe "") and a unique ``field_name``.
    """
    taken = _field_names(ctx.doc)
    suggestions: list[dict] = []
    for p in ctx.pages(page):
        for kind, box, label in _detect_page(p):
            base = _name_from_label(label)
            name = (
                _unique(base, taken, numbered=False) if base else _unique(BASE_NAMES[kind], taken)
            )
            taken.add(name)
            rect = ctx.to_display(p, box)
            suggestions.append(
                {"page": p.number, "kind": kind, "rect": rect, "label": label, "field_name": name}
            )
    return suggestions


@operation("forms.properties")
def properties(ctx: OpContext, page: int, xref: int) -> dict:
    """What a form designer edits on one field widget: ``kind`` (one of :data:`KINDS`),
    ``field_name``, ``export_value``, ``choices``, ``font_size`` (0: automatic), ``required``,
    ``read_only``, ``multiline``, ``tooltip`` and ``date_format`` ("" unless a date field)."""
    p = ctx.page(page)  # a widget only works while its page object is alive
    widget = _widget(p, xref)
    flags = widget.field_flags or 0
    date = re.search(r'AFDate_FormatEx\("([^"]*)"\)', widget.script_format or "")
    kind = next(
        (name for name, value in WIDGET_TYPES.items() if value == widget.field_type), "text"
    )
    if widget.field_type == pymupdf.PDF_WIDGET_TYPE_TEXT:
        kind = "date" if date else "multiline" if flags & MULTILINE else "text"
    return {
        "kind": kind,
        "field_name": widget.field_name or "",
        "export_value": str(widget.on_state()) if widget.field_type in TOGGLES else "",
        "choices": [str(choice) for choice in widget.choice_values or []],
        "font_size": float(widget.text_fontsize or 0),
        "required": bool(flags & REQUIRED),
        "read_only": bool(flags & READ_ONLY),
        "multiline": bool(flags & MULTILINE),
        "tooltip": widget.field_label or "",
        "date_format": date.group(1) if date else "",
    }


def describe(ctx: OpContext, page: int, xref: int) -> FormField:
    """The field widget ``xref`` as ``forms.fields`` lists it."""
    for field in get_operation("forms.fields").func(ctx, page=page):
        if field.xref == xref:
            return field
    raise EngineError(f"No form field {xref} on page {page + 1}")


# Adding and removing


def _add(
    ctx: OpContext,
    page: int,
    kind: str,
    rect: Rect,
    *,
    field_name: str = "",
    value: str = "",
    choices: list[str] | None = None,
    export_value: str = "",
    required: bool = False,
    read_only: bool = False,
    font_size: float = 0.0,
    date_format: str = "mm/dd/yyyy",
    tooltip: str = "",
) -> tuple[int, dict[int, str]]:
    """Create the field; returns its widget xref and the objects to put back to undo it."""
    if kind not in WIDGET_TYPES:
        raise EngineError(f"Unknown form field kind {kind!r}")
    doc = ctx.doc
    p = ctx.page(page)
    area = ctx.to_pdf(p, rect)
    area.normalize()
    if area.width < 4 or area.height < 4:
        raise EngineError("Draw a bigger area for the form field")
    name, value, choices = field_name.strip(), str(value or ""), [str(c) for c in choices or []]
    if "." in name:
        raise EngineError("Field names can't contain periods")
    taken = _field_names(doc)
    group = None
    if kind == "radio":
        name = name or _unique(BASE_NAMES[kind], taken)
        group = _field_named(doc, name)
        if group is not None and not _is_radio(doc, group):
            raise EngineError(f"A field named {name!r} already exists and isn't a radio group")
        export_value = export_value.strip() or f"Choice{_radio_count(doc, group) + 1}"
    else:
        name = _unique(name, taken, numbered=False) if name else _unique(BASE_NAMES[kind], taken)
        export_value = export_value.strip() or "Yes"
    if export_value == "Off":
        raise EngineError("Choose another export value")
    if kind == "date":
        if not DATE_FORMAT.fullmatch(date_format):
            raise EngineError(f"Unsupported date format {date_format!r}")
        tooltip = tooltip or f"Date ({date_format})"
    saved = _remember(doc, group)

    widget = pymupdf.Widget()
    widget.field_type = WIDGET_TYPES[kind]
    widget.field_name = name
    widget.rect = area
    widget.border_width = 1
    widget.border_color = BORDER
    widget.text_fontsize = float(font_size or 0)
    widget.field_label = tooltip or None
    flags = (REQUIRED if required else 0) | (READ_ONLY if read_only else 0)
    if kind == "multiline":
        flags |= MULTILINE
    if kind == "date":
        widget.script_format = f'AFDate_FormatEx("{date_format}");'
        widget.script_stroke = f'AFDate_KeystrokeEx("{date_format}");'
    if kind in ("dropdown", "listbox"):
        widget.choice_values = choices
        value = value if value in choices else ""
    if kind in ("checkbox", "radio"):
        widget.field_value = False  # switched on below, once the on-state has its final name
    elif kind == "button":
        widget.button_caption = value or name
    elif kind != "signature":
        widget.field_value = value
    widget.field_flags = 0 if kind == "radio" else flags
    old_sigflags = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/SigFlags")
    xref = p.add_widget(widget).xref
    try:
        if p.rotation:  # keep the field's text upright on a rotated page
            doc.xref_set_key(xref, "MK/R", str(p.rotation))
            _refresh(_widget(p, xref))
        if kind == "signature":  # PyMuPDF marks the file signed; it only has a signature field
            old = int(old_sigflags[1]) if old_sigflags[0] == "int" else 0
            doc.xref_set_key(doc.pdf_catalog(), "AcroForm/SigFlags", str(old | SIGNATURES_EXIST))
        if kind == "checkbox":
            if export_value != "Yes":
                _rename_on_state(doc, xref, export_value)
            if value.strip().lower() in ("yes", "on", "true", "1", export_value.lower()):
                _switch(doc, xref, xref, export_value, on=True)
        elif kind == "radio":
            _rename_on_state(doc, xref, export_value)
            group = _join_group(doc, xref, name, group, flags)
            if value and value == export_value:
                for kid in _refs(doc, group, "Kids"):
                    doc.xref_set_key(kid, "AS", "/Off")
                _switch(doc, xref, group, export_value, on=True)
        elif value and kind != "button":
            doc.xref_set_key(_holder(doc, xref), "DV", pymupdf.get_pdf_str(value))
    except BaseException:
        _remove(ctx, page, xref, saved)  # an operation that fails leaves nothing behind
        raise
    return xref, saved


def _remove(ctx: OpContext, page: int, xref: int, saved: dict[int, str]) -> None:
    p = ctx.page(page)
    p.delete_widget(_widget(p, xref))
    for number, source in saved.items():
        ctx.doc.update_object(number, source)


def _remove_all(ctx: OpContext, added: list[tuple[int, int, dict[int, str]]]) -> None:
    for page, xref, saved in reversed(added):
        _remove(ctx, page, xref, saved)


def _remember(doc: pymupdf.Document, group: int | None) -> dict[int, str]:
    """Sources of the existing objects adding a field changes, besides the page's /Annots
    (deleting the widget restores those): the form dictionary, its field list and a radio
    group joined."""
    catalog = doc.pdf_catalog()
    kind, value = doc.xref_get_key(catalog, "AcroForm")
    holder = int(value.split()[0]) if kind == "xref" else catalog
    numbers = [holder]
    kind, value = doc.xref_get_key(holder, "Fields")
    if kind == "xref":
        numbers.append(int(value.split()[0]))
    if group is not None:
        numbers.append(group)
        if (above := _parent(doc, group)) is not None:
            numbers.append(above)
    return {number: doc.xref_object(number, compressed=True) for number in numbers}


def _join_group(doc: pymupdf.Document, xref: int, name: str, group: int | None, flags: int) -> int:
    """Make the new radio button ``xref`` a kid of the radio group ``name``; returns the
    group's object number."""
    if group is None:  # a new group takes the new button's place in the field list
        group = _new_group(doc, name, flags, "/Off")
        _replace_in_fields(doc, xref, group)
    else:
        _replace_in_fields(doc, xref, None)
        if _is_widget(doc, group):  # a lone radio button with its own name: give it a parent
            lone = group
            state = doc.xref_get_key(lone, "AS")[1]
            partial = _string(doc, lone, "T") or name
            group = _new_group(doc, partial, flags, state if state.startswith("/") else "/Off")
            _replace_ref(doc, lone, group)
            _make_kid(doc, lone, group)
            _set_refs(doc, group, "Kids", [lone])
    _set_refs(doc, group, "Kids", [*_refs(doc, group, "Kids"), xref])
    _make_kid(doc, xref, group)
    return group


def _new_group(doc: pymupdf.Document, partial: str, flags: int, state: str) -> int:
    group = doc.get_new_xref()
    doc.update_object(
        group,
        f"<</FT/Btn/Ff {RADIO_GROUP | flags}/T{pymupdf.get_pdf_str(partial)}/V{state}/Kids[]>>",
    )
    return group


def _replace_ref(doc: pymupdf.Document, old: int, new: int) -> None:
    """Put field ``new`` wherever field ``old`` is listed: its parent's kids or the form."""
    parent = _parent(doc, old)
    if parent is None:
        _replace_in_fields(doc, old, new)
        return
    _set_refs(
        doc, parent, "Kids", [new if kid == old else kid for kid in _refs(doc, parent, "Kids")]
    )
    doc.xref_set_key(new, "Parent", f"{parent} 0 R")


def _make_kid(doc: pymupdf.Document, xref: int, parent: int) -> None:
    doc.xref_set_key(xref, "Parent", f"{parent} 0 R")
    _drop_keys(doc, xref, "T", "FT", "Ff", "V", "DV")


def _rename_on_state(doc: pymupdf.Document, xref: int, state: str) -> None:
    """Rename a checkbox's or radio button's on-state (its export value)."""
    name = _pdf_name(state)
    for mode in ("N", "D"):
        kind, value = doc.xref_get_key(xref, f"AP/{mode}")
        if kind not in ("dict", "xref"):
            continue
        source = value if kind == "dict" else doc.xref_object(int(value.split()[0]))
        entries = dict(re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+ \d+ R)", source))
        off = entries.pop("Off", None)
        if not entries:
            continue
        on = next(iter(entries.values()))
        states = f"{name} {on}" + (f"/Off {off}" if off else "")
        doc.xref_set_key(xref, f"AP/{mode}", f"<<{states}>>")
    current = doc.xref_get_key(xref, "AS")[1]
    doc.xref_set_key(xref, "AS", "/Off" if current in ("/Off", "") else name)


def _switch(doc: pymupdf.Document, widget: int, field: int, state: str, *, on: bool) -> None:
    name = _pdf_name(state) if on else "/Off"
    doc.xref_set_key(widget, "AS", name)
    doc.xref_set_key(field, "V", name)
    doc.xref_set_key(field, "DV", name)


# Changing


def _update(ctx: OpContext, page: int, xref: int, changes: dict) -> dict:
    """Apply ``changes`` and return the previous values of the same keys."""
    doc = ctx.doc
    p = ctx.page(page)
    widget = _widget(p, xref)
    area = _check(ctx, p, widget, changes)  # all or nothing: check before changing anything
    previous: dict = {}
    if "field_name" in changes:
        previous["field_name"] = widget.field_name or ""
        _rename(doc, xref, str(changes["field_name"]))
    if "export_value" in changes:
        old = str(widget.on_state())
        state = str(changes["export_value"]).strip()
        previous["export_value"] = old
        selected = _value(widget.field_value) == old
        _rename_on_state(doc, xref, state)
        if selected:
            _switch(doc, xref, _holder(doc, xref), state, on=True)
    bits = {"required": REQUIRED, "read_only": READ_ONLY, "multiline": MULTILINE}
    if any(key in changes for key in bits):
        flags = widget.field_flags or 0
        for key, bit in bits.items():
            if key in changes:
                previous[key] = bool(flags & bit)
                flags = flags | bit if changes[key] else flags & ~bit
        _set_flags(doc, _holder(doc, xref), flags)
    widget = _widget(p, xref)  # reload: the changes above went straight to the PDF objects
    redraw = False
    if "choices" in changes:
        previous["choices"] = list(widget.choice_values or [])
        choices = [str(choice) for choice in changes["choices"]]
        widget.choice_values = choices
        if widget.field_value not in choices:
            widget.field_value = ""
        redraw = True
    if "font_size" in changes:
        previous["font_size"] = widget.text_fontsize
        widget.text_fontsize = float(changes["font_size"])
        redraw = True
    if "tooltip" in changes:
        previous["tooltip"] = widget.field_label or ""
        widget.field_label = changes["tooltip"] or None
        redraw = True
    if area is not None:
        previous["rect"] = ctx.to_display(p, widget.rect)
        widget.rect = area
        redraw = True
    if redraw or "multiline" in changes:
        _refresh(widget)
    return previous


def _check(ctx: OpContext, page: pymupdf.Page, widget: pymupdf.Widget, changes: dict):
    """Raise for any change that can't be made; returns the new rect in page space, if any."""
    kind = widget.field_type
    if "field_name" in changes:
        _partial_name(ctx.doc, widget.xref, str(changes["field_name"]))
    if "export_value" in changes:
        if kind not in TOGGLES:
            raise EngineError("Only checkboxes and radio buttons have an export value")
        if str(changes["export_value"]).strip() in ("", "Off"):
            raise EngineError("Choose another export value")
    if "multiline" in changes and kind != pymupdf.PDF_WIDGET_TYPE_TEXT:
        raise EngineError("Only text fields can be multiline")
    if "choices" in changes and kind not in CHOICES:
        raise EngineError("Only dropdowns and list boxes have choices")
    if "rect" not in changes:
        return None
    area = ctx.to_pdf(page, changes["rect"])
    area.normalize()
    if area.width < 4 or area.height < 4:
        raise EngineError("Draw a bigger area for the form field")
    return area


def _rename(doc: pymupdf.Document, xref: int, name: str) -> None:
    partial = _partial_name(doc, xref, name)
    if partial is not None:
        doc.xref_set_key(_holder(doc, xref), "T", pymupdf.get_pdf_str(partial))


def _partial_name(doc: pymupdf.Document, xref: int, name: str) -> str | None:
    """The partial name (/T) that gives the field the full ``name``; None if it already has
    it. Raises if the name is empty, holds a period or belongs to another field."""
    holder = _holder(doc, xref)
    prefix = _full_name(doc, _parent(doc, holder) or 0)
    name = name.strip()
    if prefix and name.startswith(prefix + "."):
        name = name[len(prefix) + 1 :]
    if not name:
        raise EngineError("A form field needs a name")
    if "." in name:
        raise EngineError("Field names can't contain periods")
    full = f"{prefix}.{name}" if prefix else name
    if full == _full_name(doc, holder):
        return None
    if full in _field_names(doc):
        raise EngineError(f"Another field is already named {full!r}")
    return name


def _set_flags(doc: pymupdf.Document, holder: int, flags: int) -> None:
    """Set a field's flags, including on any widget below it that carries its own copy."""
    doc.xref_set_key(holder, "Ff", str(flags))
    stack = list(_refs(doc, holder, "Kids"))
    while stack:
        kid = stack.pop()
        if doc.xref_get_key(kid, "Ff")[0] != "null":
            doc.xref_set_key(kid, "Ff", str(flags))
        stack.extend(_refs(doc, kid, "Kids"))


def _refresh(widget: pymupdf.Widget) -> None:
    """Write the widget back and regenerate its appearance."""
    if widget.field_type == pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON:
        # PyMuPDF reads an unselected button as "Off" but would switch it on when writing that.
        widget.field_value = _value(widget.field_value) == str(widget.on_state())
    widget.update()


# The field tree


def _fields(doc: pymupdf.Document) -> Iterator[tuple[int, str]]:
    """Every object in the form's field tree with its fully qualified name."""
    stack = [(xref, "") for xref in reversed(_refs(doc, doc.pdf_catalog(), "AcroForm/Fields"))]
    seen: set[int] = set()
    while stack:
        xref, prefix = stack.pop()
        if xref in seen:
            continue
        seen.add(xref)
        partial = _string(doc, xref, "T")
        name = prefix if partial is None else f"{prefix}.{partial}" if prefix else partial
        yield xref, name
        stack.extend((kid, name) for kid in reversed(_refs(doc, xref, "Kids")))


def _field_names(doc: pymupdf.Document) -> set[str]:
    return {name for _, name in _fields(doc) if name}


def _field_named(doc: pymupdf.Document, name: str) -> int | None:
    """The object holding the field called ``name``, if there is one."""
    for xref, full in _fields(doc):
        if full == name and _string(doc, xref, "T") is not None:
            return xref
    return None


def _full_name(doc: pymupdf.Document, xref: int) -> str:
    parts = []
    seen: set[int] = set()
    while xref and xref not in seen:
        seen.add(xref)
        partial = _string(doc, xref, "T")
        if partial is not None:
            parts.append(partial)
        xref = _parent(doc, xref) or 0
    return ".".join(reversed(parts))


def _holder(doc: pymupdf.Document, xref: int) -> int:
    """The object that holds a widget's name: the widget itself or the field above it."""
    current: int | None = xref
    seen: set[int] = set()
    while current and current not in seen:
        seen.add(current)
        if _string(doc, current, "T") is not None:
            return current
        current = _parent(doc, current)
    return xref


def _parent(doc: pymupdf.Document, xref: int) -> int | None:
    kind, value = doc.xref_get_key(xref, "Parent")
    return int(value.split()[0]) if kind == "xref" else None


def _is_widget(doc: pymupdf.Document, xref: int) -> bool:
    return doc.xref_get_key(xref, "Subtype")[1] == "/Widget"


def _is_radio(doc: pymupdf.Document, xref: int) -> bool:
    kind, flags = doc.xref_get_key(xref, "Ff")
    return (
        doc.xref_get_key(xref, "FT")[1] == "/Btn"
        and kind == "int"
        and bool(int(flags) & pymupdf.PDF_BTN_FIELD_IS_RADIO)
    )


def _radio_count(doc: pymupdf.Document, group: int | None) -> int:
    if group is None:
        return 0
    return 1 if _is_widget(doc, group) else len(_refs(doc, group, "Kids"))


def _unique(name: str, taken: set[str], *, numbered: bool = True) -> str:
    """``name`` if it's free; otherwise (or always, when ``numbered``) the first free
    ``name1``, ``name2``… (``name 2``… for names that aren't automatic)."""
    if not numbered and name not in taken:
        return name
    number = 1 if numbered else 2
    while True:
        candidate = f"{name}{number}" if numbered else f"{name} {number}"
        if candidate not in taken:
            return candidate
        number += 1


def _replace_in_fields(doc: pymupdf.Document, old: int, new: int | None) -> None:
    """In the form's top-level field list, put ``new`` where ``old`` was (or just remove it)."""
    catalog = doc.pdf_catalog()
    fields = _refs(doc, catalog, "AcroForm/Fields")
    if old in fields:
        index = fields.index(old)
        fields[index : index + 1] = [] if new is None else [new]
    elif new is not None:
        fields.append(new)
    _set_refs(doc, catalog, "AcroForm/Fields", fields)


def _unlink(doc: pymupdf.Document, xref: int, parent: int | None) -> None:
    if parent is None:
        _replace_in_fields(doc, xref, None)
    else:
        _set_refs(doc, parent, "Kids", [k for k in _refs(doc, parent, "Kids") if k != xref])


# Low-level PDF object helpers


def _refs(doc: pymupdf.Document, xref: int, key: str) -> list[int]:
    """The object numbers in the array at ``key`` (which may be stored indirectly)."""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
        kind = "array" if value.lstrip().startswith("[") else kind
    return [int(number) for number in _REF.findall(value)] if kind == "array" else []


def _set_refs(doc: pymupdf.Document, xref: int, key: str, numbers: list[int]) -> None:
    array = "[" + " ".join(f"{number} 0 R" for number in numbers) + "]"
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        doc.update_object(int(value.split()[0]), array)
    else:
        doc.xref_set_key(xref, key, array)


def _string(doc: pymupdf.Document, xref: int, key: str) -> str | None:
    kind, value = doc.xref_get_key(xref, key)
    return value if kind == "string" else None


def _drop_keys(doc: pymupdf.Document, xref: int, *keys: str) -> None:
    """Delete dictionary entries (``xref_set_key`` can only set them to null)."""
    present = [key for key in keys if doc.xref_get_key(xref, key)[0] != "null"]
    if not present:
        return
    for key in present:
        doc.xref_set_key(xref, key, "null")
    source = doc.xref_object(xref, compressed=True)
    doc.update_object(xref, re.sub(rf"/(?:{'|'.join(present)}) null", "", source))


def _pdf_name(text: str) -> str:
    """``text`` as a PDF name object, escaping what names can't hold."""
    escaped = "".join(
        chr(byte) if 0x21 <= byte <= 0x7E and chr(byte) not in "()<>[]{}/%#" else f"#{byte:02X}"
        for byte in text.encode("utf-8")
    )
    return "/" + escaped


def _widget(page: pymupdf.Page, xref: int) -> pymupdf.Widget:
    for widget in page.widgets():
        if widget.xref == xref:
            return widget
    raise EngineError(f"No form field {xref} on page {page.number + 1}")


def _value(value: object) -> str:
    if value is True:
        return "Yes"
    return "Off" if value in (False, None) else str(value)


# Detection

BOX_GLYPHS = set("☐□❑❒◻▢⬜⬚")
MIN_LINE = 36.0
"""Shortest drawn or typed fill-in line taken for a field, in points."""
FIELD_HEIGHT = 16.0
"""Height of a field suggested on a drawn line."""

LABEL_TRIM = " :*-()[]#" + chr(0x2013) + chr(0x2014)
"""What a label loses at either end to become a field name (dashes included)."""

Found = tuple[str, pymupdf.Rect, str]
"""A suggestion while detecting: (kind, rect in unrotated page space, label)."""


def _detect_page(page: pymupdf.Page) -> list[Found]:
    words = [(pymupdf.Rect(w[:4]), w[4]) for w in page.get_text("words", sort=True)]
    lines = [
        [char for span in line["spans"] for char in span["chars"]]
        for block in page.get_text("rawdict")["blocks"]
        for line in block.get("lines", ())
    ]
    rules, boxes, grid = _shapes(page)
    tables = []
    if grid:
        pymupdf.no_recommend_layout()  # the engine has no console to print the hint to
        tables = page.find_tables().tables
    found: list[Found] = []
    for table in tables:
        found.extend(_table_cells(table))
    for chars in lines:
        found.extend(_typed_lines(chars, words))
        found.extend(_glyph_boxes(chars, words))
    found.extend(("checkbox", box, _label_right(box, words)) for box in boxes)
    areas = [_grow(pymupdf.Rect(table.bbox), 2) for table in tables]
    for x0, x1, y in rules:
        if not any(area.contains(pymupdf.Point((x0 + x1) / 2, y)) for area in areas):
            found.extend(_drawn_line(x0, x1, y, words, page.rect.width))
    taken = [widget.rect for widget in page.widgets()]
    kept: list[Found] = []
    for kind, box, label in found:
        if not any(_overlap(box, other) > 0.5 for other in taken):
            kept.append((kind, box, label))
            taken.append(box)
    return sorted(kept, key=lambda item: (round(item[1].y0), item[1].x0))


def _shapes(page: pymupdf.Page) -> tuple[list[tuple[float, float, float]], list, bool]:
    """Drawn horizontal rules (x0, x1, y), checkbox-sized squares, and whether the drawings
    look like a ruled table."""
    rules: list[tuple[float, float, float]] = []
    boxes: list[pymupdf.Rect] = []
    horizontal = vertical = 0
    for path in page.get_drawings():
        fill = path.get("fill")
        light = fill is None or sum(fill[:3]) / max(len(fill[:3]), 1) > 0.8
        stroked = path.get("color") is not None
        items = path["items"]
        if len(items) >= 4 and all(item[0] == "l" for item in items):
            outline = pymupdf.Rect(path["rect"])
            if _is_box(outline) and light and stroked:
                boxes.append(outline)
                continue
        for item in items:
            if item[0] == "l":
                p1, p2 = item[1], item[2]
                if abs(p1.y - p2.y) < 0.8 and abs(p1.x - p2.x) >= MIN_LINE:
                    rules.append((min(p1.x, p2.x), max(p1.x, p2.x), (p1.y + p2.y) / 2))
                    horizontal += 1
                elif abs(p1.x - p2.x) < 0.8 and abs(p1.y - p2.y) >= 8:
                    vertical += 1
            elif item[0] in ("re", "qu"):
                rect = pymupdf.Rect(item[1].rect if item[0] == "qu" else item[1])
                if _is_box(rect) and light and stroked:
                    boxes.append(rect)
                elif rect.height <= 1.5 and rect.width >= MIN_LINE:
                    rules.append((rect.x0, rect.x1, (rect.y0 + rect.y1) / 2))
                    horizontal += 1
                elif rect.width <= 1.5 and rect.height >= 8:
                    vertical += 1
                elif rect.width > 20 and rect.height > 8 and stroked:  # a cell drawn as a box
                    horizontal += 2
                    vertical += 2
    return rules, boxes, horizontal >= 2 and vertical >= 2


def _is_box(rect: pymupdf.Rect) -> bool:
    return (
        5 <= rect.width <= 20 and 5 <= rect.height <= 20 and 0.7 <= rect.width / rect.height <= 1.4
    )


def _table_cells(table) -> list[Found]:
    """Empty cells with a label to their left, or a column header above them."""
    found = []
    texts = table.extract()
    for r, row in enumerate(table.rows):
        for c, cell in enumerate(row.cells):
            text = texts[r][c] if r < len(texts) and c < len(texts[r]) else None
            if cell is None or text is None or text.strip():
                continue
            box = pymupdf.Rect(cell)
            if box.width < 24 or box.height < 10:
                continue
            left = (texts[r][c - 1] or "").strip() if c > 0 else ""
            header = (texts[0][c] or "").strip() if r > 0 else ""
            label = " ".join((left or header).split())
            if label:
                kind = "multiline" if box.height >= 36 else "text"
                found.append((kind, _grow(box, -2), label))
    return found


def _typed_lines(chars: list[dict], words) -> list[Found]:
    """Runs of three or more underscores in a line of text, named after the text before them."""
    found = []
    start = index = 0
    while index < len(chars):
        if chars[index]["c"] != "_":
            index += 1
            continue
        end = index
        while end + 1 < len(chars) and chars[end + 1]["c"] == "_":
            end += 1
        run = chars[index : end + 1]
        box = pymupdf.Rect(run[0]["bbox"]) | pymupdf.Rect(run[-1]["bbox"])
        if len(run) >= 3 and box.width >= MIN_LINE / 2:
            before = "".join(char["c"] for char in chars[start:index]).split("  ")[-1].strip()
            found.append(("text", box, before or _label_near(box, words)))
        start = index = end + 1
    return found


def _glyph_boxes(chars: list[dict], words) -> list[Found]:
    """Box characters such as ☐, named after the text that follows them."""
    found = []
    for index, char in enumerate(chars):
        if char["c"] not in BOX_GLYPHS:
            continue
        box = pymupdf.Rect(char["bbox"])
        side = min(box.width, box.height)
        center = (box.tl + box.br) / 2
        square = pymupdf.Rect(center.x - side / 2, center.y - side / 2,
                              center.x + side / 2, center.y + side / 2)  # fmt: skip
        after = []
        for following in chars[index + 1 :]:
            if following["c"] in BOX_GLYPHS:
                break
            after.append(following["c"])
        label = "".join(after).strip().split("  ")[0].strip()
        found.append(("checkbox", square, label or _label_right(square, words)))
    return found


def _drawn_line(x0: float, x1: float, y: float, words, page_width: float) -> list[Found]:
    """A field resting on a drawn rule, unless the rule underlines text or divides the page."""
    for rect, _ in words:
        if y - 6 <= rect.y1 <= y + 1.5 and min(rect.x1, x1) - max(rect.x0, x0) > 0.3 * rect.width:
            return []
    box = pymupdf.Rect(x0, y - FIELD_HEIGHT, x1, y - 0.5)
    label = _label_near(box, words)
    if not label and x1 - x0 > 0.75 * page_width:
        return []
    return [("text", box, label)]


def _label_near(box: pymupdf.Rect, words) -> str:
    """The words just left of ``box`` on its line; failing that, right above or below it."""
    middle = (box.y0 + box.y1) / 2
    line = sorted(
        (
            (rect, text)
            for rect, text in words
            if rect.x1 <= box.x0 + 2 and rect.y0 - 3 <= middle <= rect.y1 + 3
            and box.x0 - rect.x1 < 160
        ),
        key=lambda word: word[0].x0,
    )  # fmt: skip
    if line:
        label = [line[-1]]
        for rect, text in reversed(line[:-1]):  # extend left while the words stay close
            if label[0][0].x0 - rect.x1 > 12:
                break
            label.insert(0, (rect, text))
        return " ".join(text for _, text in label)
    above = [w for w in words if box.y0 - 16 <= w[0].y1 <= box.y0 + 2 and _spans(w[0], box)]
    below = [w for w in words if box.y1 - 2 <= w[0].y0 <= box.y1 + 16 and _spans(w[0], box)]
    near = above or below
    return " ".join(text for _, text in sorted(near, key=lambda word: word[0].x0))


def _spans(rect: pymupdf.Rect, box: pymupdf.Rect) -> bool:
    return rect.x0 < box.x1 and rect.x1 > box.x0


def _label_right(box: pymupdf.Rect, words) -> str:
    """The words right after ``box`` on its line (a checkbox's caption)."""
    middle = (box.y0 + box.y1) / 2
    line = sorted(
        (
            (rect, text)
            for rect, text in words
            if rect.x0 >= box.x1 - 1 and rect.y0 - 3 <= middle <= rect.y1 + 3
        ),
        key=lambda word: word[0].x0,
    )
    label: list[str] = []
    right = box.x1
    for rect, text in line:
        if rect.x0 - right > (16 if label else 40) or text in BOX_GLYPHS:
            break
        label.append(text)
        right = rect.x1
    return " ".join(label)


def _name_from_label(label: str) -> str:
    """A field name made from its label: "Date of birth:" becomes "Date of birth"."""
    name = " ".join(label.replace(".", " ").replace("_", " ").split())
    return name.strip(LABEL_TRIM)[:40].strip()


def _grow(rect: pymupdf.Rect, by: float) -> pymupdf.Rect:
    return pymupdf.Rect(rect.x0 - by, rect.y0 - by, rect.x1 + by, rect.y1 + by)


def _overlap(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
    """How much of the smaller rectangle the two share."""
    shared = pymupdf.Rect(a) & b
    if shared.is_empty:
        return 0.0
    smaller = min(a.width * a.height, b.width * b.height) or 1.0
    return shared.width * shared.height / smaller
