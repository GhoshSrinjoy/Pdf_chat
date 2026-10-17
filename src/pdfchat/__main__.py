"""``python -m pdfchat`` starts the desktop app."""

import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from pdfchat.app import main

    sys.exit(main())
