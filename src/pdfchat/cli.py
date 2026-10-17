"""Command-line tools (``pdfchat-cli``): inspect, export and query PDFs, run the self-test."""

import argparse
import logging
import multiprocessing
import sys
from collections import Counter
from pathlib import Path

from pdfchat import APP_NAME, __version__
from pdfchat.core.ai import AIError
from pdfchat.core.ai.ollama import DEFAULT_MODEL
from pdfchat.core.engine import EngineError, PasswordRequired


class UsageError(Exception):
    """Bad command-line input discovered after argument parsing."""


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )
    try:
        return args.handler(args)
    except PasswordRequired as exc:
        print(f"error: {exc} (pass --password)", file=sys.stderr)
        return 2
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (EngineError, AIError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdfchat-cli", description=f"{APP_NAME} command-line tools."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logging")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    info = commands.add_parser("info", help="show page count, metadata and bookmarks")
    _add_pdf_arguments(info)
    info.set_defaults(handler=cmd_info)

    text = commands.add_parser("text", help="extract plain text (pages separated by \\f)")
    _add_pdf_arguments(text)
    text.add_argument("--pages", help="pages to extract, e.g. 1-3,7 (default: all)")
    text.add_argument("-o", "--output", type=Path, help="write to this file instead of stdout")
    text.set_defaults(handler=cmd_text)

    render = commands.add_parser("render", help="render one page to a PNG file")
    _add_pdf_arguments(render)
    render.add_argument("--page", type=int, default=1, help="page number, from 1 (default 1)")
    render.add_argument("--dpi", type=float, default=144, help="resolution (default 144)")
    render.add_argument("-o", "--output", type=Path, required=True, help="PNG file to write")
    render.set_defaults(handler=cmd_render)

    ask = commands.add_parser(
        "ask", help="answer a question from a folder of PDFs with a local Ollama model"
    )
    ask.add_argument("question", nargs="+")
    ask.add_argument("--folder", type=Path, required=True, help="folder containing the PDFs")
    ask.add_argument("--model", default=DEFAULT_MODEL, help=f"model (default {DEFAULT_MODEL})")
    ask.add_argument("--host", help="Ollama address (default: $OLLAMA_HOST or localhost:11434)")
    ask.add_argument("--top", type=int, default=5, help="passages to send (default 5)")
    ask.set_defaults(handler=cmd_ask)

    selftest = commands.add_parser(
        "self-test", help="check the engine, its worker process and the GUI (offscreen)"
    )
    selftest.add_argument("--pdf", type=Path, help="PDF to test with (default: a sample)")
    selftest.add_argument("--report", type=Path, help="also write the JSON report here")
    selftest.add_argument("--no-gui", action="store_true", help="skip the GUI check")
    selftest.set_defaults(handler=cmd_self_test)
    return parser


def _add_pdf_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--password", help="password for an encrypted PDF")


def _open(args: argparse.Namespace):
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine

    engine = PyMuPDFEngine()
    return engine, engine.open(str(args.pdf), args.password)


def cmd_info(args: argparse.Namespace) -> int:
    engine, info = _open(args)
    print(f"File:      {info.path}")
    print(f"Pages:     {info.page_count}")
    for key in ("format", "title", "author", "subject", "creator", "producer"):
        if value := info.metadata.get(key):
            print(f"{key.capitalize() + ':':<11}{value}")
    if info.password_protected:
        print("Security:  password protected")
    if info.repaired:
        print("Note:      the file is damaged; it was repaired in memory")
    sizes = Counter((round(page.width), round(page.height)) for page in info.pages)
    if sizes:
        common = ", ".join(f"{w} x {h} pt ({n})" for (w, h), n in sizes.most_common(3))
        print(f"Sizes:     {common}")
    outline = engine.outline(info.doc_id)
    if outline:
        print(f"Bookmarks: {len(outline)}")
        for item in outline[:25]:
            target = f"  (p. {item.page + 1})" if item.page is not None else ""
            print(f"  {'  ' * (item.level - 1)}{item.title}{target}")
    return 0


def cmd_text(args: argparse.Namespace) -> int:
    engine, info = _open(args)
    pages = parse_pages(args.pages, info.page_count)
    text = "\f".join(engine.page_text(info.doc_id, index) for index in pages)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    import pymupdf

    engine, info = _open(args)
    if not 1 <= args.page <= info.page_count:
        raise UsageError(f"--page must be between 1 and {info.page_count}")
    image = engine.render(info.doc_id, args.page - 1, args.dpi / 72)
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, image.width, image.height, image.data, False)
    pixmap.save(str(args.output), output="png")
    print(f"Wrote {args.output} ({image.width} x {image.height} px)")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    from pdfchat.core.ai.ollama import OllamaClient
    from pdfchat.core.ai.prompts import answer_messages
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
    from pdfchat.core.retrieval import search_folder

    question = " ".join(args.question)
    if not args.folder.is_dir():
        raise UsageError(f"Not a folder: {args.folder}")
    passages = search_folder(args.folder, question, PyMuPDFEngine(), top_n=args.top)
    if not passages:
        print(f"No page in {args.folder} mentions any of: {question}")
        return 1
    with OllamaClient(args.host, args.model) as client:
        for chunk in client.chat(answer_messages(question, passages)):
            print(chunk, end="", flush=True)
    print("\n\nSources:")
    for passage in passages:
        link = f"{passage.path.resolve().as_uri()}#page={passage.page}"
        print(f"  {passage.path.name}, p. {passage.page}  {link}")
    return 0


def cmd_self_test(args: argparse.Namespace) -> int:
    from pdfchat.selftest import run_self_test

    return run_self_test(pdf=args.pdf, report=args.report, gui=not args.no_gui)


def parse_pages(spec: str | None, count: int) -> list[int]:
    """Turn a one-based page list like ``1-3,7,10-`` into zero-based indexes."""
    if not spec:
        return list(range(count))
    indexes: list[int] = []
    for part in spec.split(","):
        first, dash, last = part.strip().partition("-")
        try:
            start = int(first) if first else 1
            end = (int(last) if last else count) if dash else start
        except ValueError:
            raise UsageError(f"Invalid page range {part!r}") from None
        if not 1 <= start <= end <= count:
            raise UsageError(f"Page range {part!r} is outside 1-{count}")
        indexes.extend(range(start - 1, end))
    return indexes


if __name__ == "__main__":
    sys.exit(main())
