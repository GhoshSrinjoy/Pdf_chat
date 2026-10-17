"""Desktop application entry point (``pdfchat``)."""

import argparse
import logging
import multiprocessing
import os
import sys
from pathlib import Path

from pdfchat import APP_NAME, __version__

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    _ensure_std_streams()
    argv = sys.argv[1:] if argv is None else argv
    if "--self-test" in argv:
        args = _parser().parse_args(argv)
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from pdfchat.selftest import run_self_test

        return run_self_test(pdf=args.self_test_pdf, report=args.self_test_report)
    return _run_gui(argv)


def _run_gui(argv: list[str]) -> int:
    from pdfchat.core.log import setup_logging

    setup_logging()
    sys.excepthook = _log_unhandled

    from pdfchat.core.worker import EngineClient
    from pdfchat.ui.application import Application
    from pdfchat.ui.main_window import MainWindow, defer
    from pdfchat.ui.settings import open_settings
    from pdfchat.ui.single_instance import SingleInstance, server_name

    app = Application([sys.argv[0], *argv])
    args = _parser().parse_args(app.arguments()[1:])  # Qt has removed its own options
    paths = [os.path.abspath(path) for path in args.files]

    instance = SingleInstance(server_name())
    if not args.new_instance:
        if instance.forward(paths):
            log.info("Handed %d file(s) to the running window", len(paths))
            return 0
        instance.listen()

    engine = EngineClient()
    window = MainWindow(engine, open_settings())
    instance.files_received.connect(window.open_paths)
    app.file_open_requested.connect(lambda path: window.open_paths([path]))
    window.show()
    # Start the engine process and open files once the window has painted; with no files
    # given, reopen the ones that were open last time.
    defer(
        lambda: (
            engine.start(),
            window.open_paths(paths) if paths else window.restore_session(),
            window.offer_recovery(),
        )
    )
    try:
        return app.exec()
    finally:
        instance.close()
        engine.shutdown()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdfchat", description=f"{APP_NAME}: a PDF reader and editor with built-in AI chat."
    )
    parser.add_argument("files", nargs="*", help="PDF files to open")
    parser.add_argument(
        "--new-instance",
        action="store_true",
        help="open a separate window even if the app is already running",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="check the engine and GUI offscreen, then exit with 0 if everything works",
    )
    parser.add_argument("--self-test-pdf", type=Path, metavar="PDF", help="PDF for --self-test")
    parser.add_argument(
        "--self-test-report", type=Path, metavar="JSON", help="write --self-test results here"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _ensure_std_streams() -> None:
    """Windowed builds have no console; give print() and argparse somewhere to write."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def _log_unhandled(exc_type, exc, traceback) -> None:
    log.critical("Unhandled exception", exc_info=(exc_type, exc, traceback))
    sys.__excepthook__(exc_type, exc, traceback)
