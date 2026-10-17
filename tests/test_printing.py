import pymupdf
import pytest
from PySide6.QtCore import QRectF
from PySide6.QtPrintSupport import QPrinter

from pdfchat.core.worker import EngineClient
from pdfchat.ui.printing import (
    SAVE_AS_PDF,
    PrintDialog,
    PrintOptions,
    parse_pages,
    place,
    print_pages,
)

TIMEOUT = 30_000


@pytest.fixture
def engine():
    with EngineClient() as engine:
        yield engine


def test_page_ranges():
    assert parse_pages("1-3, 7", 10) == [0, 1, 2, 6]
    assert parse_pages("8-", 10) == [7, 8, 9]
    assert parse_pages("-2; 5", 10) == [0, 1, 4]
    for bad in ("", "0", "4-2", "11", "two"):
        with pytest.raises(ValueError):
            parse_pages(bad, 10)


def test_placement_fits_turns_and_keeps_actual_size():
    portrait_paper = QRectF(0, 0, 600, 800)
    fitted, rotated = place((612, 792), portrait_paper, 72, PrintOptions([0]))
    assert not rotated
    assert fitted.width() == pytest.approx(600), "a Letter page fills the paper's width"
    assert portrait_paper.contains(fitted)
    landscape, rotated = place((792, 612), portrait_paper, 72, PrintOptions([0]))
    assert rotated and portrait_paper.contains(landscape)
    actual, _ = place(
        (300, 200), portrait_paper, 144, PrintOptions([0], scaling="actual", rotate=False)
    )
    assert (actual.width(), actual.height()) == pytest.approx((600, 400))
    shrunk, _ = place(
        (300, 200), portrait_paper, 72, PrintOptions([0], scaling="shrink", rotate=False)
    )
    assert (shrunk.width(), shrunk.height()) == pytest.approx((300, 200))


def test_printing_to_a_pdf_file(qtbot, engine, sample_pdf, tmp_path):
    info = engine.open(sample_pdf).result(TIMEOUT)
    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
    output = tmp_path / "printed.pdf"
    printer.setOutputFileName(str(output))
    options = PrintOptions([0, 2], annotations=False, grayscale=True)
    assert print_pages(printer, engine, info, options) is None
    with pymupdf.open(output) as printed:
        assert printed.page_count == 2


def test_print_dialog_reads_its_choices(qtbot, engine, sample_pdf):
    info = engine.open(sample_pdf).result(TIMEOUT)
    dialog = PrintDialog(engine, info, current_page=1)
    qtbot.addWidget(dialog)
    dialog.printers.setCurrentText(SAVE_AS_PDF)
    assert dialog.options().pages == [0, 1, 2]
    dialog.current.setChecked(True)
    assert dialog.options().pages == [1]
    dialog.range_text.setText("3")
    dialog.range.setChecked(True)
    assert dialog.options().pages == [2]
    dialog.range_text.setText("9")
    assert dialog.error.text()
    dialog.range_text.setText("1-2")
    dialog.scaling["actual"].setChecked(True)
    dialog.annotations.setChecked(False)
    options = dialog.options()
    assert (options.pages, options.scaling, options.annotations) == ([0, 1], "actual", False)
    qtbot.waitUntil(
        lambda: dialog.preview.pixmap() is not None and not dialog.preview.pixmap().isNull(),
        timeout=TIMEOUT,
    )
