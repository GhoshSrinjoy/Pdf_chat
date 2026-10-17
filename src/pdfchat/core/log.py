"""Logging to stderr (when the process has one) and to a rotating file in the user log folder."""

import logging
import logging.handlers
import sys
from pathlib import Path

from pdfchat.core.paths import log_dir

FORMAT = "%(asctime)s %(levelname)s [%(processName)s] %(name)s: %(message)s"


def setup_logging(level: int = logging.INFO, *, filename: str = "pdfchat.log") -> Path | None:
    """Configure the root logger. Safe to call more than once; returns the log file path."""
    root = logging.getLogger()
    root.setLevel(level)
    for handler in [h for h in root.handlers if getattr(h, "pdfchat", False)]:
        root.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(FORMAT)
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())

    path: Path | None = None
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        handlers.append(
            logging.handlers.RotatingFileHandler(
                path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        )
    except OSError:
        path = None

    for handler in handlers:
        handler.setFormatter(formatter)
        handler.pdfchat = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    return path
