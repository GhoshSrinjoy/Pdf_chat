"""Deliver results of background futures to the Qt GUI thread."""

import contextlib
from collections.abc import Callable
from concurrent.futures import Future

from PySide6.QtCore import QObject, Qt, Signal, Slot


class _Dispatcher(QObject):
    done = Signal(object, object)

    def __init__(self) -> None:
        super().__init__()
        self.done.connect(self._call, Qt.ConnectionType.QueuedConnection)

    @Slot(object, object)
    def _call(self, holder: list[Callable[[Future], None]], future: Future) -> None:
        if holder:
            callback = holder.pop()
            callback(future)
        # The callback, and the widgets it refers to, are released here on the GUI thread;
        # the future may be freed later on another thread, but no longer holds them.


_dispatcher: _Dispatcher | None = None


def on_done(future: Future, callback: Callable[[Future], None]) -> None:
    """Run ``callback(future)`` on the GUI thread once ``future`` has finished.

    The callback always runs from the event loop, never synchronously inside this call.
    The first call must come from the GUI thread.
    """
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = _Dispatcher()
    dispatcher = _dispatcher

    holder = [callback]

    def deliver(done: Future) -> None:
        # RuntimeError: the app is shutting down and there is no GUI left to update.
        with contextlib.suppress(RuntimeError):
            dispatcher.done.emit(holder, done)

    future.add_done_callback(deliver)
