"""Hand files opened while the app is already running to the existing window."""

import getpass
import hashlib
import json
import logging

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from pdfchat import APP_ID

log = logging.getLogger(__name__)

ACK = b"ok\n"


def server_name(app_id: str = APP_ID) -> str:
    """A per-user name, so different accounts on one machine don't share a window."""
    user = hashlib.sha256(getpass.getuser().encode()).hexdigest()[:12]
    return f"{app_id}-{user}"


class SingleInstance(QObject):
    """The first instance listens on a local socket; later ones send it their file list."""

    files_received = Signal(list)

    def __init__(self, name: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._name = name
        self._server: QLocalServer | None = None

    def forward(self, paths: list[str], timeout_ms: int = 2000) -> bool:
        """Send ``paths`` to a running instance and wait for it to confirm.

        Returns ``False`` when no instance answered, so the caller should start its own window.
        Blocks, so it must not run on the thread of the instance being contacted.
        """
        socket = QLocalSocket()
        socket.connectToServer(self._name)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(json.dumps(paths).encode() + b"\n")
        socket.waitForBytesWritten(timeout_ms)
        acknowledged = socket.waitForReadyRead(timeout_ms) and socket.readAll().data() == ACK
        socket.disconnectFromServer()
        return acknowledged

    def listen(self) -> bool:
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(self._name):
            if self.forward([], timeout_ms=300):
                return False  # another instance started at the same moment and owns the name
            QLocalServer.removeServer(self._name)  # stale socket left by a crashed instance
            if not server.listen(self._name):
                log.warning("Single-instance server unavailable: %s", server.errorString())
                return False
        server.newConnection.connect(self._accept)
        self._server = server
        return True

    def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None

    def _accept(self) -> None:
        assert self._server is not None
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            buffer = bytearray()

            def read(socket: QLocalSocket = socket, buffer: bytearray = buffer) -> None:
                buffer.extend(socket.readAll().data())
                if buffer.endswith(b"\n"):
                    socket.write(ACK)
                    socket.flush()
                    self._deliver(bytes(buffer))

            socket.readyRead.connect(read)
            socket.disconnected.connect(socket.deleteLater)
            if socket.bytesAvailable():
                read()

    def _deliver(self, message: bytes) -> None:
        try:
            paths = json.loads(message)
        except ValueError:
            log.warning("Ignoring malformed single-instance message")
            return
        if isinstance(paths, list):
            self.files_received.emit([p for p in paths if isinstance(p, str)])
