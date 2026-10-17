"""Render the app icon (pdfchat.ui.icons.APP_ICON) into the files installers need.

    uv run python tools/make_icons.py

Writes, in packaging/icons/:
- pdfchat.png: 1024 px; PyInstaller turns it into .icns for macOS.
- pdfchat-512.png: for the Linux AppImage and desktop entry.
- pdfchat.ico: multi-size, for the Windows executables and installer.
"""

import os
import sys
from pathlib import Path

from PIL import Image
from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

from pdfchat.ui.icons import APP_ICON

OUT = Path(__file__).resolve().parent.parent / "packaging" / "icons"
ICO_SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def render(size: int) -> QImage:
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(APP_ICON.encode())).render(painter)
    painter.end()
    return image


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication(sys.argv[:1])  # noqa: F841  (QPainter needs an application)
    OUT.mkdir(parents=True, exist_ok=True)
    outputs = [OUT / "pdfchat.png", OUT / "pdfchat-512.png", OUT / "pdfchat.ico"]
    render(1024).save(str(outputs[0]))
    render(512).save(str(outputs[1]))
    Image.open(outputs[0]).save(outputs[2], sizes=[(s, s) for s in ICO_SIZES])
    for path in outputs:
        print(f"{path} ({path.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
