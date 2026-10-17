"""Frozen entry point for the desktop app (windowed executable)."""

import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from pdfchat.app import main

    sys.exit(main())
