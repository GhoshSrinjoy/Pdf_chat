"""End-to-end check for CI and installers: engine, worker process and GUI, all offscreen."""

import importlib
import json
import os
import platform
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from pdfchat import APP_NAME, __version__

TIMEOUT_S = 60
MIN_INK = 0.0001
"""Share of non-white samples above which a render counts as "something was drawn".

Deliberately tiny: the check catches a broken pipeline (all-white output), and a real page may
hold a single short line of text.
"""

Check = Callable[[Path, Path], dict]


def run_self_test(pdf: Path | None = None, report: Path | None = None, *, gui: bool = True) -> int:
    """Run every check and print a JSON report. Returns 0 when all of them pass.

    With ``report``, the JSON is also written there and a screenshot of the window next to it.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32":
        # Qt's offscreen platform on Windows only looks for fonts in its own folder.
        windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        os.environ.setdefault("QT_QPA_FONTDIR", str(windows_fonts))
    results: dict = {
        "app": APP_NAME,
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "checks": [],
    }
    checks: list[tuple[str, Check]] = [
        ("engine", _check_engine),
        ("worker", _check_worker),
        ("operations", _check_operations),
    ]
    if gui:
        checks.append(("gui", lambda path, workdir: _check_gui(path, workdir, report)))

    with tempfile.TemporaryDirectory(prefix="pdfchat-selftest-") as tmp:
        workdir = Path(tmp)
        path = pdf or _write_sample(workdir / "sample.pdf")
        results["pdf"] = str(path)
        results["ok"] = all(_run(name, check, path, workdir, results) for name, check in checks)

    text = json.dumps(results, indent=2)
    if report:
        report.write_text(text, encoding="utf-8")
    print(text)
    return 0 if results["ok"] else 1


def _run(name: str, check: Check, path: Path, workdir: Path, results: dict) -> bool:
    start = time.perf_counter()
    try:
        detail, ok = check(path, workdir), True
    except Exception as exc:  # every failure becomes part of the report
        detail, ok = {"error": f"{type(exc).__name__}: {exc}"}, False
    results["checks"].append({"name": name, "ok": ok, "ms": _ms(start), **detail})
    return ok


def _check_engine(path: Path, _workdir: Path) -> dict:
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine

    engine = PyMuPDFEngine()
    start = time.perf_counter()
    info = engine.open(str(path))
    open_ms = _ms(start)
    start = time.perf_counter()
    image = engine.render(info.doc_id, 0, 1.5)
    render_ms = _ms(start)
    engine.close_all()
    _require_ink(_ink(image.data), "engine render")
    return {"pages": info.page_count, "open_ms": open_ms, "render_ms": render_ms}


def _check_operations(path: Path, workdir: Path) -> dict:
    """What features load only when used: every operation module, the Word and PowerPoint
    templates behind exports, and the signing libraries."""
    from pdfchat.core import ops
    from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine

    ops.load_all()
    for package, folder in (("pptx", "oxml"), ("pptx", "shapes"), ("docx", "parts")):
        # These libraries reach their templates through "<folder>/../templates".
        base = os.path.dirname(importlib.import_module(package).__file__)
        if not os.path.isdir(os.path.join(base, folder, "..", "templates")):
            raise RuntimeError(f"{package} can't find its templates from {folder}")
    expected = {"annots.add", "export.docx", "export.pptx", "certify.sign", "ocr.status"}
    if missing := sorted(expected - set(ops.OPERATIONS)):
        raise RuntimeError(f"operations failed to load: {', '.join(missing)}")
    saved = os.environ.get("PDFCHAT_DATA_DIR")
    os.environ["PDFCHAT_DATA_DIR"] = str(workdir / "data")  # the test certificate stays here
    engine = PyMuPDFEngine()
    try:
        info = engine.open(str(path))
        engine.run(info.doc_id, "annots.add", {"page": 0, "kind": "rect", "rect": (40, 40, 90, 90)})
        first = {"pages": [0]}  # enough to load the templates, quick on long documents
        engine.run(info.doc_id, "export.docx", {"path": str(workdir / "export.docx"), **first})
        engine.run(
            info.doc_id, "export.pptx", {"path": str(workdir / "export.pptx"), "dpi": 72, **first}
        )
        identity = engine.run(
            None,
            "certify.create_id",
            {"full_name": "Self Test", "passphrase": "self-test", "key_type": "ecdsa", "years": 1},
        )
        signed = workdir / "signed.pdf"
        engine.run(
            info.doc_id,
            "certify.sign",
            {"output": str(signed), "certificate": identity, "passphrase": "self-test"},
        )
        check = engine.open(str(signed))
        signatures = engine.run(check.doc_id, "certify.list", {})
        if not signatures or not signatures[0].intact:
            raise RuntimeError("the signed test file didn't validate")
        engine.run(None, "ocr.status", {})
    finally:
        engine.close_all()
        if saved is None:
            os.environ.pop("PDFCHAT_DATA_DIR", None)
        else:
            os.environ["PDFCHAT_DATA_DIR"] = saved
    return {"operations": len(ops.OPERATIONS)}


def _check_worker(path: Path, _workdir: Path) -> dict:
    from pdfchat.core.worker import EngineClient

    start = time.perf_counter()
    with EngineClient() as client:
        info = client.open(path).result(TIMEOUT_S)
        start_and_open_ms = _ms(start)
        start = time.perf_counter()
        image = client.render(info.doc_id, 0, 1.5).result(TIMEOUT_S)
        render_ms = _ms(start)
    _require_ink(_ink(image.data), "worker render")
    return {"start_and_open_ms": start_and_open_ms, "render_ms": render_ms}


def _check_gui(path: Path, workdir: Path, report: Path | None) -> dict:
    from PySide6.QtCore import QEventLoop, QSettings, QTimer
    from PySide6.QtWidgets import QApplication

    from pdfchat.core.worker import EngineClient
    from pdfchat.ui.application import Application
    from pdfchat.ui.main_window import MainWindow

    app = QApplication.instance() or Application([sys.argv[0]])
    settings = QSettings(str(workdir / "settings.ini"), QSettings.Format.IniFormat)
    engine = EngineClient()
    window = MainWindow(engine, settings, interactive=False)
    loop = QEventLoop()
    outcome: dict = {}

    def opened(area) -> None:
        area.view.page_rendered.connect(lambda _index: finish("view", area.view))

    def finish(key: str, value: object) -> None:
        outcome.setdefault(key, value)
        loop.quit()

    window.document_opened.connect(opened)
    window.open_failed.connect(lambda _path, message: finish("error", message))
    QTimer.singleShot(TIMEOUT_S * 1000, loop.quit)
    start = time.perf_counter()
    try:
        window.show()
        window.open_path(str(path))
        loop.exec()
        first_page_ms = _ms(start)
        if "error" in outcome:
            raise RuntimeError(f"could not open the PDF: {outcome['error']}")
        if "view" not in outcome:
            raise TimeoutError(f"no page appeared within {TIMEOUT_S} s")
        image = outcome["view"].page_image(0)
        _require_ink(_qimage_ink(image), "page view")
        _check_equations()
        if report:
            window.grab().save(str(report.with_suffix(".png")))
        return {"first_page_ms": first_page_ms, "image": [image.width(), image.height()]}
    finally:
        window.close()
        engine.shutdown()
        app.processEvents()


def _check_equations() -> None:
    """Chat answers typeset LaTeX with fonts and symbol tables that must ship with the app."""
    from PySide6.QtGui import QColor

    from pdfchat.ui.chat_render import formula_image, typeset

    formula = typeset(r"rac{\sqrt{x}}{\sum_{i=1}^{n} 	heta_i}", display=True, size=24)
    if formula is None:
        raise RuntimeError("the equation typesetter didn't load")
    image = formula_image(formula, QColor("black"))
    step_x, step_y = max(1, image.width() // 100), max(1, image.height() // 100)
    opaque = [
        image.pixel(x, y) >> 24 != 0  # drawn on a transparent background
        for y in range(0, image.height(), step_y)
        for x in range(0, image.width(), step_x)
    ]
    _require_ink(sum(opaque) / len(opaque), "typeset equation")


def _write_sample(path: Path) -> Path:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 96), f"{APP_NAME} self-test", fontsize=28)
    page.draw_rect(pymupdf.Rect(72, 130, 540, 330), color=(0.1, 0.3, 0.8), fill=(0.75, 0.85, 1))
    page.insert_text((90, 240), "If you can read this, rendering works.", fontsize=16)
    doc.save(path)
    doc.close()
    return path


def _ink(data: bytes) -> float:
    return 1 - data.count(255) / len(data)


def _qimage_ink(image) -> float:
    step_x, step_y = max(1, image.width() // 100), max(1, image.height() // 100)
    samples = [
        image.pixel(x, y) & 0xFFFFFF != 0xFFFFFF
        for y in range(0, image.height(), step_y)
        for x in range(0, image.width(), step_x)
    ]
    return sum(samples) / len(samples)


def _require_ink(value: float, what: str) -> None:
    if value < MIN_INK:
        raise RuntimeError(f"{what} looks blank (ink {value:.4f})")


def _ms(start: float) -> float:
    return round(1000 * (time.perf_counter() - start), 1)
