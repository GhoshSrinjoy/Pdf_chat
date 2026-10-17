"""Capture the README screenshots offscreen, at 2x resolution.

    uv run python tools/make_screenshots.py

Writes docs/images/start-light.png, document-light.png and document-dark.png, using a generated
sample report (a fictional company) so no real document is shown.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
SIZE = (1280, 800)

ACCENT = (0.04, 0.52, 1.0)
INK = (0.11, 0.11, 0.12)
MUTED = (0.43, 0.43, 0.45)


def sample_report(path: Path) -> Path:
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
    values = [4.1, 5.3, 6.8, 8.2]
    base_y, left = 430, 80
    for index, value in enumerate(values):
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
    for title in ("People", "Outlook"):
        extra = doc.new_page(width=612, height=792)
        extra.insert_text((60, 112), title, fontsize=24, fontname="hebo", color=INK)
    doc.save(path)
    doc.close()
    return path


def main() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_SCALE_FACTOR"] = "2"
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))

    from PySide6.QtCore import QEventLoop, QSettings, QTimer

    from pdfchat.core.worker import EngineClient
    from pdfchat.ui.application import Application
    from pdfchat.ui.main_window import MainWindow
    from pdfchat.ui.theme import current_theme

    app = Application(sys.argv[:1])
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp, EngineClient() as engine:
        pdf = sample_report(Path(tmp) / "Fernwood Annual Report 2026.pdf")
        settings = QSettings(str(Path(tmp) / "settings.ini"), QSettings.Format.IniFormat)
        settings.setValue(
            "recentFiles",
            [str(pdf), r"C:\Documents\Lease agreement.pdf", r"C:\Documents\Thesis draft v3.pdf"],
        )
        window = MainWindow(engine, settings, interactive=False)
        window.resize(*SIZE)
        window._sidebar.hide()
        window.show()

        def settle(milliseconds: int = 300) -> None:
            loop = QEventLoop()
            QTimer.singleShot(milliseconds, loop.quit)
            loop.exec()

        settle()
        window.grab().save(str(OUT / "start-light.png"))
        loop = QEventLoop()
        window.document_opened.connect(lambda view: view.page_rendered.connect(loop.quit))
        QTimer.singleShot(30_000, loop.quit)
        window.open_path(str(pdf))
        loop.exec()
        window._inspector.show()  # the chat panel narrows the page so more of it shows
        settle(600)
        window.grab().save(str(OUT / "document-light.png"))
        os.environ["PDFCHAT_THEME"] = "dark"
        current_theme().apply()
        settle()
        window.grab().save(str(OUT / "document-dark.png"))
        window.close()
    del app
    for name in ("start-light.png", "document-light.png", "document-dark.png"):
        print(OUT / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
