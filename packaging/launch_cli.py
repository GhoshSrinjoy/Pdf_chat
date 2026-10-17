"""Frozen entry point for the command-line tools (console executable)."""

import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from pdfchat.cli import main

    sys.exit(main())
