"""Record the README's demo: the app answers a question about a PDF, offscreen.

    uv run python tools/make_demo.py [output file]

Writes docs/images/demo.gif (or the given file) and docs/images/chat-light.png. The answer isn't
scripted: the app's built-in local model writes it while the recording runs, so install that
first (AI settings → Local model), or point PDFCHAT_DATA_DIR at a data folder that has it. The
PDF is the sample report of a fictional company from make_screenshots.py. The script prints the
answer: a small model can get a detail wrong, so read it and record again if it did.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"
SIZE = (1360, 820)
WIDTH = 1100
"""Width of the finished recording in pixels."""
QUESTION = "What changed most this year, and what is planned next?"
ANSWER_TIMEOUT = 180


def main() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_SCALE_FACTOR"] = "2"
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))
    temp = Path(tempfile.mkdtemp(prefix="pdfchat-demo-"))
    for name in ("CONFIG", "CACHE", "LOG"):  # the data folder holds the local model
        os.environ[f"PDFCHAT_{name}_DIR"] = str(temp / name.lower())

    from PIL import Image
    from PySide6.QtCore import QEventLoop, QSettings, QTimer
    from PySide6.QtGui import QImage

    from make_screenshots import sample_report
    from pdfchat.core.ai import llama
    from pdfchat.core.worker import EngineClient
    from pdfchat.ui.application import Application
    from pdfchat.ui.chat_panel import ChatPanel
    from pdfchat.ui.main_window import MainWindow
    from pdfchat.ui.theme import current_theme

    if not llama.installed_models():
        print("Install the built-in local model first (AI settings → Local model).")
        return 1
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else IMAGES / "demo.gif"
    out.parent.mkdir(parents=True, exist_ok=True)
    app = Application(sys.argv[:1])
    frames: list[tuple[Image.Image, int]] = []
    """Pictures and how long each one stays, in milliseconds."""

    def settle(milliseconds: int = 500) -> None:
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    def picture() -> Image.Image:
        image = window.grab().toImage().convertToFormat(QImage.Format.Format_RGB888)
        size = (image.width(), image.height())
        pixels = bytes(image.constBits())
        full = Image.frombytes("RGB", size, pixels, "raw", "RGB", image.bytesPerLine())
        return full.resize((WIDTH, round(WIDTH * size[1] / size[0])), Image.Resampling.LANCZOS)

    def hold(milliseconds: int) -> None:
        frames.append((picture(), milliseconds))

    with EngineClient() as engine:
        report = sample_report(temp / "Fernwood Annual Report 2026.pdf")
        settings = QSettings(str(temp / "settings.ini"), QSettings.Format.IniFormat)
        window = MainWindow(engine, settings, interactive=False)
        window.resize(*SIZE)
        window.show()
        settle()
        opened = []
        loop = QEventLoop()
        window.document_opened.connect(lambda area: (opened.append(area), loop.quit()))
        QTimer.singleShot(30_000, loop.quit)
        window.open_path(str(report))
        loop.exec()
        window.show_panel("chat")
        settle(2500)
        panel = window.findChild(ChatPanel)
        while not all(p.id in (panel._models | panel._problems) for p in panel._providers):
            settle(100)  # until every service has said which models it has
        settle(300)
        hold(1100)

        for end in range(2, len(QUESTION) + 1, 2):
            panel._prompt.setPlainText(QUESTION[:end])
            settle(20)
            hold(60)
        panel._prompt.setPlainText(QUESTION)
        settle(60)
        hold(500)

        panel._submit()
        started = shown = time.monotonic()
        while panel.streaming or time.monotonic() - started < 1:
            settle(70)
            now = time.monotonic()
            hold(round((now - shown) * 1000))
            shown = now
            if now - started > ANSWER_TIMEOUT:
                print("No answer in time.")
                return 1
        settle(400)
        print(panel._current().history[-1]["content"])
        window.grab().save(str(IMAGES / "chat-light.png"))
        hold(3600)

        panel._open_link("page:3")  # what a click on the citation does
        settle(700)
        hold(1500)

        window.show_panel("")
        window.open_tool("organize")
        settle(1500)
        hold(1800)
        window._close_workspace()

        os.environ["PDFCHAT_THEME"] = "dark"
        current_theme().apply()
        opened[0].view.go_to_page(0)
        window.show_panel("comments")
        settle(1200)
        hold(2200)
        window.close()
    llama.stop_server()
    del app

    # One palette for the whole recording, so colors don't flicker from picture to picture. The
    # top of the page counts extra: its highlight needs shades that are rare everywhere else.
    height = frames[0][0].height
    sheet = Image.new("RGB", (WIDTH, height * 5))
    for number, index in enumerate((0, len(frames) // 2, len(frames) - 3, len(frames) - 1)):
        sheet.paste(frames[index][0], (0, number * height))
    marked = frames[0][0].crop((420, 135, 505, 150))
    for y in range(4 * height, 5 * height, marked.height):
        for x in range(0, WIDTH, marked.width):
            sheet.paste(marked, (x, y))
    palette = sheet.quantize(255, method=Image.Quantize.MEDIANCUT)
    flat = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame, _ in frames]
    flat[0].save(
        out,
        save_all=True,
        append_images=flat[1:],
        duration=[max(20, length) for _, length in frames],
        loop=0,
        optimize=False,
    )
    print(out, f"{out.stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
