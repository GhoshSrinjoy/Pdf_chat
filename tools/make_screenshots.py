"""Capture the README screenshots offscreen, at 2x resolution.

    uv run python tools/make_screenshots.py [output folder]

Writes the PNGs listed in SHOTS into docs/images (or the given folder), using generated sample
documents (a fictional company) so no real document is shown.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
SIZE = (1360, 820)
SHOTS = (
    "document-light.png",
    "document-dark.png",
    "organize-light.png",
    "form-light.png",
    "two-pages-night.png",
)

ACCENT = (0.04, 0.52, 1.0)
INK = (0.11, 0.11, 0.12)
MUTED = (0.43, 0.43, 0.45)


def sample_report(path: Path) -> Path:
    """A three-page annual report with a chart, a table, a highlight and a note."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((60, 78), "ANNUAL REPORT 2026", fontsize=10, fontname="hebo", color=ACCENT)
    page.insert_text((60, 112), "Fernwood Cycles", fontsize=30, fontname="hebo", color=INK)
    intro = (
        "Fernwood had its strongest year yet. Revenue grew 38% as the new commuter line found "
        "riders in twelve cities, and our repair cafes now serve more than 9,000 members. This "
        "report covers results, the people behind them, and where we go next."
    )
    page.insert_textbox(
        pymupdf.Rect(60, 128, 552, 200), intro, fontsize=11.5, color=MUTED, lineheight=1.45
    )
    page.insert_text(
        (60, 238), "Revenue by quarter (USD millions)", fontsize=11, fontname="hebo", color=INK
    )
    base_y, left = 430, 80
    for index, value in enumerate((4.1, 5.3, 6.8, 8.2)):
        x = left + index * 120
        height = value * 20
        shade = 0.55 + 0.15 * index
        page.draw_rect(
            pymupdf.Rect(x, base_y - height, x + 72, base_y),
            color=None,
            fill=(ACCENT[0], ACCENT[1] * shade, ACCENT[2]),
            radius=0.08,
        )
        page.insert_text((x + 22, base_y - height - 8), f"{value:.1f}", fontsize=10, color=INK)
        page.insert_text((x + 22, base_y + 16), f"Q{index + 1}", fontsize=10, color=MUTED)
    page.draw_line((60, base_y), (552, base_y), color=(0.85, 0.85, 0.88), width=1)
    page.insert_text((60, 486), "Highlights", fontsize=11, fontname="hebo", color=INK)
    rows = [
        ("Bikes sold", "21,400", "+41%"),
        ("Repair members", "9,120", "+63%"),
        ("Cities", "12", "+4"),
        ("Carbon per bike", "72 kg", "-18%"),
    ]
    for number, (label, value, change) in enumerate(rows):
        y = 500 + number * 26
        if number % 2 == 0:
            page.draw_rect(pymupdf.Rect(60, y, 552, y + 26), color=None, fill=(0.96, 0.96, 0.97))
        page.insert_text((72, y + 17), label, fontsize=10.5, color=INK)
        page.insert_text((360, y + 17), value, fontsize=10.5, color=INK)
        page.insert_text((470, y + 17), change, fontsize=10.5, color=(0.1, 0.6, 0.3))
    for quad in page.search_for("Revenue grew 38%"):
        highlight = page.add_highlight_annot(quad)
        highlight.set_info(title="Maya Chen", content="Lead with this on the first slide.")
        highlight.update()
    note = page.add_text_annot((540, 250), "Can we add last year's numbers for comparison?")
    note.set_info(title="Jonas Berg")
    note.update()
    for title, text in (
        ("People", "Our team grew to 140 people across design, assembly and repair."),
        ("Outlook", "Next year we open in four more cities and launch a cargo bike."),
    ):
        extra = doc.new_page(width=612, height=792)
        extra.insert_text((60, 112), title, fontsize=24, fontname="hebo", color=INK)
        extra.insert_textbox(
            pymupdf.Rect(60, 130, 552, 220), text, fontsize=11.5, color=MUTED, lineheight=1.45
        )
    doc.set_toc([[1, "Results", 1], [2, "Highlights", 1], [1, "People", 2], [1, "Outlook", 3]])
    doc.save(path)
    doc.close()
    return path


def sample_form(path: Path) -> Path:
    """A one-page membership form with text fields, check boxes and a signature line."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((60, 90), "Repair Cafe Membership", fontsize=24, fontname="hebo", color=INK)
    page.insert_text((60, 116), "Fernwood Cycles", fontsize=11, color=MUTED)
    fields = (
        ("Full name", "name", "Robin Ortega"),
        ("Email", "email", "robin@example.com"),
        ("City", "city", "Lisbon"),
    )
    for number, (label, name, value) in enumerate(fields):
        y = 160 + number * 54
        page.insert_text((60, y + 14), label, fontsize=11, color=INK)
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.field_name = name
        widget.field_value = value
        widget.rect = pymupdf.Rect(170, y, 520, y + 24)
        widget.text_fontsize = 11
        page.add_widget(widget)
    for number, label in enumerate(("Send me the monthly newsletter", "I own an e-bike")):
        y = 336 + number * 30
        widget = pymupdf.Widget()
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_CHECKBOX
        widget.field_name = f"option{number}"
        widget.rect = pymupdf.Rect(60, y, 76, y + 16)
        widget.field_value = number == 0
        page.add_widget(widget)
        page.insert_text((86, y + 12), label, fontsize=11, color=INK)
    page.insert_text((60, 450), "Signature", fontsize=11, color=INK)
    page.draw_line((170, 452), (520, 452), color=MUTED, width=0.8)
    doc.save(path)
    doc.close()
    return path


def main() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_SCALE_FACTOR"] = "2"
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))
    temp = Path(tempfile.mkdtemp(prefix="pdfchat-shots-"))
    for name in ("CONFIG", "DATA", "CACHE", "LOG"):
        os.environ[f"PDFCHAT_{name}_DIR"] = str(temp / name.lower())

    from PySide6.QtCore import QEventLoop, QSettings, QTimer

    from pdfchat.core.worker import EngineClient
    from pdfchat.ui.application import Application
    from pdfchat.ui.main_window import MainWindow
    from pdfchat.ui.theme import current_theme

    out = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT
    app = Application(sys.argv[:1])
    out.mkdir(parents=True, exist_ok=True)

    def settle(milliseconds: int = 500) -> None:
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    with EngineClient() as engine:
        report = sample_report(temp / "Fernwood Annual Report 2026.pdf")
        form = sample_form(temp / "Repair Cafe Membership.pdf")
        settings = QSettings(str(temp / "settings.ini"), QSettings.Format.IniFormat)
        settings.setValue(
            "recentFiles",
            [str(report), str(form), r"C:\Documents\Lease agreement.pdf"],
        )
        window = MainWindow(engine, settings, interactive=False)
        window.resize(*SIZE)
        window.show()
        settle()

        def open_document(path: Path):
            opened = []
            loop = QEventLoop()
            window.document_opened.connect(lambda area: (opened.append(area), loop.quit()))
            QTimer.singleShot(30_000, loop.quit)
            window.open_path(str(path))
            loop.exec()
            settle(1200)
            return opened[0]

        area = open_document(report)
        window.show_panel("chat")
        settle(800)
        window.grab().save(str(out / "document-light.png"))

        os.environ["PDFCHAT_THEME"] = "dark"
        current_theme().apply()
        window.show_panel("comments")
        settle(1200)
        window.grab().save(str(out / "document-dark.png"))
        os.environ["PDFCHAT_THEME"] = "light"
        current_theme().apply()

        window.show_panel("")
        window.open_tool("organize")
        settle(1500)
        window.grab().save(str(out / "organize-light.png"))
        window._close_workspace()

        open_document(form)
        window.open_tool("prepare-form")
        settle(1200)
        window.grab().save(str(out / "form-light.png"))
        window.show_tools_hub()

        window._tabs.setCurrentWidget(area)
        area.view.set_layout("two")
        area.view.set_fit("page")
        area.view.set_page_colors("night")
        settle(1500)
        window.grab().save(str(out / "two-pages-night.png"))
        area.view.set_page_colors("normal")
        window.close()
    del app
    for name in SHOTS:
        print(out / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
