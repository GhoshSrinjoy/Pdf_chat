"""Printing with a preview. Pages are rendered by the engine at the printer's resolution."""

import re
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

import shiboken6
from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter, QPrinterInfo
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdfchat.core.engine import DocumentInfo, EngineError, RenderedImage
from pdfchat.core.worker import EngineClient
from pdfchat.ui.futures import on_done
from pdfchat.ui.theme import current_theme

MAX_DPI = 300
PREVIEW = QSize(280, 360)
SAVE_AS_PDF = "Save as PDF"
SCALINGS = (
    ("fit", "Fit to paper"),
    ("actual", "Actual size"),
    ("shrink", "Shrink oversized pages"),
)


@dataclass
class PrintOptions:
    pages: list[int]
    """Zero-based indexes of the pages to print, in order."""
    scaling: str = "fit"
    """``fit`` to the paper, ``actual`` size, or ``shrink`` only pages larger than the paper."""
    rotate: bool = True
    """Turn landscape pages on portrait paper (and the reverse) to use the paper best."""
    annotations: bool = True
    grayscale: bool = False


def parse_pages(text: str, count: int) -> list[int]:
    """Zero-based page indexes for a range such as "1-3, 7, 10-"; raises ValueError."""
    pages: list[int] = []
    for part in filter(None, (piece.strip() for piece in re.split("[,;]", text))):
        match = re.fullmatch(r"(\d*)\s*-\s*(\d*)|(\d+)", part)
        if match is None:
            raise ValueError(f"“{part}” isn't a page number or a range like 2-5")
        if match.group(3):
            first = last = int(match.group(3))
        else:
            first, last = int(match.group(1) or 1), int(match.group(2) or count)
        if not 1 <= first <= last <= count:
            raise ValueError(f"Pages go from 1 to {count}")
        pages.extend(range(first - 1, last))
    if not pages:
        raise ValueError("Type the pages to print, like 1-3, 7")
    return pages


def place(
    page_size: tuple[float, float], area: QRectF, dpi: float, options: PrintOptions
) -> tuple[QRectF, bool]:
    """Where a page of ``page_size`` points lands in the printable ``area`` (device pixels at
    ``dpi``), and whether it is turned a quarter to suit the paper."""
    width, height = page_size
    rotated = options.rotate and (width > height) != (area.width() > area.height())
    if rotated:
        width, height = height, width
    fit = min(area.width() / width, area.height() / height)
    actual = dpi / 72
    scale = {"fit": fit, "actual": actual}.get(options.scaling, min(fit, actual))
    target = QRectF(0, 0, width * scale, height * scale)
    target.moveCenter(area.center())
    return target, rotated


def draw_page(painter: QPainter, image: QImage, target: QRectF, rotated: bool) -> None:
    if not rotated:
        painter.drawImage(target, image)
        return
    painter.save()
    painter.translate(target.center())
    painter.rotate(90)
    size = QRectF(0, 0, target.height(), target.width())
    size.moveCenter(QPointF(0, 0))
    painter.drawImage(size, image)
    painter.restore()


def to_qimage(image: RenderedImage, grayscale: bool = False) -> QImage:
    qimage = QImage(
        image.data, image.width, image.height, image.stride, QImage.Format.Format_RGB888
    ).copy()
    return qimage.convertToFormat(QImage.Format.Format_Grayscale8) if grayscale else qimage


def print_pages(
    printer: QPrinter,
    engine: EngineClient,
    info: DocumentInfo,
    options: PrintOptions,
    parent: QWidget | None = None,
) -> str | None:
    """Print ``options.pages`` on ``printer``. Returns an error message, or None."""
    progress = QProgressDialog("Printing…", "Cancel", 0, len(options.pages), parent)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setMinimumDuration(400)
    painter = QPainter()
    if not painter.begin(printer):
        progress.close()
        return "The printer could not be started."
    dpi = printer.resolution()
    render_dpi = min(dpi, MAX_DPI)
    try:
        for number, index in enumerate(options.pages):
            if progress.wasCanceled():
                break
            if number:
                printer.newPage()
            page = info.pages[index]
            target, rotated = place(
                (page.width, page.height), QRectF(painter.viewport()), dpi, options
            )
            future = engine.render(info.doc_id, index, render_dpi / 72, annots=options.annotations)
            draw_page(
                painter, to_qimage(future.result(timeout=120), options.grayscale), target, rotated
            )
            progress.setValue(number + 1)
            QApplication.processEvents()
    except (EngineError, TimeoutError) as exc:
        return f"Printing stopped: {exc}"
    finally:
        painter.end()
        progress.close()
    return None


class PrintDialog(QDialog):
    """Choose the printer, pages, size and options, with a preview of each printed page."""

    def __init__(
        self,
        engine: EngineClient,
        info: DocumentInfo,
        current_page: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, windowTitle="Print")
        self.engine = engine
        self.info = info
        self.current_page = current_page
        self.printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        self.printer.setDocName(Path(info.path).name)
        self._preview_index = 0
        self._preview_version = 0

        self.printers = QComboBox()
        names = QPrinterInfo.availablePrinterNames()
        self.printers.addItems(names)
        self.printers.addItem(SAVE_AS_PDF)
        default = QPrinterInfo.defaultPrinterName()
        self.printers.setCurrentText(default if default in names else self.printers.itemText(0))
        self.printers.currentTextChanged.connect(self._printer_changed)
        settings = QPushButton("Printer Settings…")
        settings.clicked.connect(self._printer_settings)
        self.copies = QSpinBox(minimum=1, maximum=999)

        self.all_pages = QRadioButton(f"All {info.page_count} pages", checked=True)
        self.current = QRadioButton(f"Current page ({current_page + 1})")
        self.range = QRadioButton("Pages")
        self.range_text = QLineEdit(placeholderText="e.g. 1-3, 7")
        self.range_text.textEdited.connect(lambda _text: self.range.setChecked(True))
        self.range_text.textChanged.connect(self._refresh)
        page_choice = QButtonGroup(self)
        for button in (self.all_pages, self.current, self.range):
            page_choice.addButton(button)
            button.toggled.connect(self._refresh)
        range_row = QHBoxLayout()
        range_row.addWidget(self.range)
        range_row.addWidget(self.range_text, 1)

        self.scaling: dict[str, QRadioButton] = {}
        scaling_choice = QButtonGroup(self)
        scaling_box = QVBoxLayout()
        for key, title in SCALINGS:
            button = QRadioButton(title, checked=key == "fit")
            button.toggled.connect(self._refresh)
            scaling_choice.addButton(button)
            scaling_box.addWidget(button)
            self.scaling[key] = button

        self.rotate = QCheckBox("Turn pages to fit the paper", checked=True)
        self.annotations = QCheckBox("Comments and form fields", checked=True)
        self.grayscale = QCheckBox("Black and white")
        for box in (self.rotate, self.annotations, self.grayscale):
            box.toggled.connect(self._refresh)

        self.error = QLabel()
        self.error.setStyleSheet("color: #d70015;")
        self.error.setWordWrap(True)
        self.preview = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedSize(PREVIEW)
        self.preview_label = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        back = QToolButton(autoRaise=True, toolTip="Previous page")
        back.setIcon(current_theme().icon("chevron-left"))
        back.clicked.connect(lambda: self._step(-1))
        forward = QToolButton(autoRaise=True, toolTip="Next page")
        forward.setIcon(current_theme().icon("chevron-right"))
        forward.clicked.connect(lambda: self._step(1))
        nav = QHBoxLayout()
        nav.addWidget(back)
        nav.addWidget(self.preview_label, 1)
        nav.addWidget(forward)
        preview_box = QVBoxLayout()
        preview_box.addWidget(self.preview)
        preview_box.addLayout(nav)
        preview_box.addStretch(1)

        printer_row = QHBoxLayout()
        printer_row.addWidget(self.printers, 1)
        printer_row.addWidget(settings)
        form = QFormLayout()
        form.addRow("Printer", printer_row)
        form.addRow("Copies", self.copies)
        pages_box = QVBoxLayout()
        pages_box.addWidget(self.all_pages)
        pages_box.addWidget(self.current)
        pages_box.addLayout(range_row)
        form.addRow("Pages", pages_box)
        form.addRow("Size", scaling_box)
        options_box = QVBoxLayout()
        for box in (self.rotate, self.annotations, self.grayscale):
            options_box.addWidget(box)
        form.addRow("Print", options_box)
        form.addRow(self.error)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Print")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        columns = QHBoxLayout()
        columns.addLayout(preview_box)
        columns.addSpacing(16)
        columns.addLayout(form, 1)
        layout = QVBoxLayout(self)
        layout.addLayout(columns)
        layout.addWidget(self.buttons)
        self._printer_changed(self.printers.currentText())

    def options(self) -> PrintOptions:
        """The chosen options; raises ValueError when the page range can't be read."""
        if self.current.isChecked():
            pages = [self.current_page]
        elif self.range.isChecked():
            pages = parse_pages(self.range_text.text(), self.info.page_count)
        else:
            pages = list(range(self.info.page_count))
        scaling = next(key for key, button in self.scaling.items() if button.isChecked())
        return PrintOptions(
            pages,
            scaling,
            self.rotate.isChecked(),
            self.annotations.isChecked(),
            self.grayscale.isChecked(),
        )

    def accept(self) -> None:
        try:
            self.options()
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        if self.printers.currentText() == SAVE_AS_PDF:
            start = str(Path(self.info.path).with_name(f"{Path(self.info.path).stem} (print).pdf"))
            path, _ = QFileDialog.getSaveFileName(self, "Save as PDF", start, "PDF (*.pdf)")
            if not path:
                return
            self.printer.setOutputFileName(path)
        self.printer.setCopyCount(self.copies.value())
        super().accept()

    def _printer_changed(self, name: str) -> None:
        if name == SAVE_AS_PDF:
            self.printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        else:
            self.printer.setOutputFormat(QPrinter.OutputFormat.NativeFormat)
            self.printer.setPrinterName(name)
        self._refresh()

    def _printer_settings(self) -> None:
        dialog = QPrintDialog(self.printer, self)
        dialog.setOptions(
            QAbstractPrintDialog.PrintDialogOption.PrintShowPageSize
            | QAbstractPrintDialog.PrintDialogOption.PrintCollateCopies
        )
        dialog.setWindowTitle("Printer Settings")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.printers.setCurrentText(self.printer.printerName() or self.printers.currentText())
            self.copies.setValue(self.printer.copyCount())
            self._refresh()

    def _step(self, delta: int) -> None:
        self._preview_index += delta
        self._refresh()

    def _refresh(self, *_args: object) -> None:
        try:
            options = self.options()
        except ValueError as exc:
            self.error.setText(str(exc))
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
            return
        self.error.clear()
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
        self._preview_index = max(0, min(self._preview_index, len(options.pages) - 1))
        sheets = len(options.pages)
        page = options.pages[self._preview_index] + 1
        if options.pages == list(range(self.info.page_count)):
            self.preview_label.setText(f"Page {page} of {sheets}")
        else:
            self.preview_label.setText(f"Page {page} ({self._preview_index + 1} of {sheets})")
        self._draw_preview(options)

    def _draw_preview(self, options: PrintOptions) -> None:
        layout = self.printer.pageLayout()
        paper = layout.fullRectPoints()
        printable = layout.paintRectPoints()
        if paper.isEmpty():
            return
        # The sheet in preview pixels, then the page placed on it like print_pages would.
        k = min((PREVIEW.width() - 16) / paper.width(), (PREVIEW.height() - 16) / paper.height())
        sheet = QRectF(0, 0, paper.width() * k, paper.height() * k)
        sheet.moveCenter(QPointF(PREVIEW.width() / 2, PREVIEW.height() / 2))
        area = QRectF(
            sheet.x() + printable.x() * k,
            sheet.y() + printable.y() * k,
            printable.width() * k,
            printable.height() * k,
        )
        index = options.pages[self._preview_index]
        page = self.info.pages[index]
        target, rotated = place((page.width, page.height), area, 72 * k, options)
        scale = (target.height() if rotated else target.width()) / page.width
        dpr = self.devicePixelRatioF()
        self._preview_version += 1
        version = self._preview_version

        def rendered(done: Future) -> None:
            if not shiboken6.isValid(self) or version != self._preview_version:
                return
            pixmap = QPixmap(PREVIEW * dpr)
            pixmap.setDevicePixelRatio(dpr)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.fillRect(sheet.translated(2, 3), QColor(0, 0, 0, 40))
            painter.fillRect(sheet, Qt.GlobalColor.white)
            painter.setClipRect(area)
            if done.exception() is None:
                image = to_qimage(done.result(), options.grayscale)
                draw_page(painter, image, target, rotated)
            painter.end()
            self.preview.setPixmap(pixmap)

        future = self.engine.render(
            self.info.doc_id, index, min(scale * dpr, 4.0), annots=options.annotations
        )
        on_done(future, rendered)


def print_document(
    parent: QWidget, engine: EngineClient, info: DocumentInfo, current_page: int
) -> str | None:
    """Show the print dialog and print. Returns an error message, or None."""
    dialog = PrintDialog(engine, info, current_page, parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return print_pages(dialog.printer, engine, info, dialog.options(), parent)
