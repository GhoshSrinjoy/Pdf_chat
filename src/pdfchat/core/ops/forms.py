"""Interactive form fields (AcroForm): list them and fill them in."""

import pymupdf

from pdfchat.core.engine.errors import EngineError
from pdfchat.core.engine.types import FormField

from . import OpContext, operation

KINDS = {
    pymupdf.PDF_WIDGET_TYPE_TEXT: "text",
    pymupdf.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
    pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON: "radio",
    pymupdf.PDF_WIDGET_TYPE_COMBOBOX: "combobox",
    pymupdf.PDF_WIDGET_TYPE_LISTBOX: "listbox",
    pymupdf.PDF_WIDGET_TYPE_SIGNATURE: "signature",
    pymupdf.PDF_WIDGET_TYPE_BUTTON: "button",
}


@operation("forms.fields")
def fields(ctx: OpContext, page: int | None = None) -> list[FormField]:
    return [_describe(ctx, p, widget) for p in ctx.pages(page) for widget in p.widgets()]


@operation("forms.set", mutates=True, undo="custom", label="Fill in form")
def set_field(ctx: OpContext, page: int, xref: int, value: str) -> FormField:
    """Set a field's value. Checkboxes and radio buttons take their on-value or "Off"."""
    p = ctx.page(page)
    widget = _widget(p, xref)
    if widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY:
        raise EngineError(f"The field {widget.field_name!r} is read-only")
    previous = _value(widget.field_value)
    _assign(widget, value)
    ctx.on_undo(lambda c: _restore(c, page, xref, previous))
    return _describe(ctx, p, _widget(p, xref))


def _restore(ctx: OpContext, page: int, xref: int, value: str) -> None:
    p = ctx.page(page)  # PyMuPDF unbinds a widget once its page object is garbage-collected
    _assign(_widget(p, xref), value)


def _assign(widget: pymupdf.Widget, value: str) -> None:
    if widget.field_type in (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON):
        widget.field_value = value not in ("", "Off", None)  # PyMuPDF wants True/False here
    else:
        widget.field_value = value
    widget.update()


def _describe(ctx: OpContext, page: pymupdf.Page, widget: pymupdf.Widget) -> FormField:
    toggles = widget.field_type in (
        pymupdf.PDF_WIDGET_TYPE_CHECKBOX,
        pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON,
    )
    return FormField(
        page=page.number,
        xref=widget.xref,
        name=widget.field_name or "",
        kind=KINDS.get(widget.field_type, "unknown"),
        rect=ctx.to_display(page, widget.rect),
        value=_value(widget.field_value),
        choices=tuple(str(choice) for choice in widget.choice_values or ()),
        on_value=str(widget.on_state()) if toggles else "",
        read_only=bool(widget.field_flags & pymupdf.PDF_FIELD_IS_READ_ONLY),
        multiline=bool(widget.field_flags & pymupdf.PDF_TX_FIELD_IS_MULTILINE),
    )


def _value(value: object) -> str:
    if value is True:
        return "Yes"
    if value in (False, None):
        return "Off" if value is False else ""
    return str(value)


def _widget(page: pymupdf.Page, xref: int) -> pymupdf.Widget:
    for widget in page.widgets():
        if widget.xref == xref:
            return widget
    raise EngineError(f"No form field {xref} on page {page.number + 1}")
