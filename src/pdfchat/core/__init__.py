"""UI-free core: the PDF engine, its worker process, retrieval and AI clients.

Nothing under ``pdfchat.core`` may import Qt, so the command-line tools and tests can use it
without a display.
"""
