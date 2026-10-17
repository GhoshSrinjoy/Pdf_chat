"""The QApplication subclass."""

from PySide6.QtCore import QByteArray, QEvent, Qt, Signal
from PySide6.QtGui import QFileOpenEvent, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from pdfchat import APP_ID, APP_NAME, __version__
from pdfchat.ui.icons import APP_ICON
from pdfchat.ui.theme import current_theme


def app_icon() -> QIcon:
    renderer = QSvgRenderer(QByteArray(APP_ICON.encode()))
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256, 512):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)
        painter.end()
        icon.addPixmap(pixmap)
    return icon


class Application(QApplication):
    """Installs the theme and adds macOS "Open With" support (Finder sends FileOpen events)."""

    file_open_requested = Signal(str)

    def __init__(self, argv: list[str]) -> None:
        super().__init__(argv)
        self.setApplicationName(APP_NAME)
        self.setApplicationVersion(__version__)
        self.setOrganizationName(APP_ID)
        self.setDesktopFileName(APP_ID)
        self.setWindowIcon(app_icon())
        self.theme = current_theme()

    def event(self, event: QEvent) -> bool:
        if isinstance(event, QFileOpenEvent) and (path := event.file()):
            self.file_open_requested.emit(path)
            return True
        return super().event(event)
