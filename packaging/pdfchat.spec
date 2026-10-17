# PyInstaller build: one folder holding the desktop app and the command-line tools.
#   uv run pyinstaller packaging/pdfchat.spec --noconfirm
# Output: dist/pdfchat/ (plus dist/PDF Chat.app on macOS).
import importlib
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

from pdfchat import __version__

HERE = Path(SPECPATH)
SRC = HERE.parent / "src"
# The optional OCR engine (the "ocr" extra: RapidOCR, ONNX Runtime, OpenCV, NumPy) would add
# about 180 MB, so the standard download leaves it out; Scan & OCR then uses Tesseract if the
# user has it installed, and explains how to get it otherwise.
EXCLUDES = ["tkinter", "rapidocr", "onnxruntime", "cv2", "numpy", "shapely"]
# Operations and tools are discovered at run time, so name them for the analysis.
PLUGINS = collect_submodules("pdfchat.core.ops") + collect_submodules("pdfchat.ui.tools")
# The .ico serves Windows; on macOS PyInstaller converts the PNG to .icns (needs Pillow).
ICON = str(HERE / "icons" / ("pdfchat.ico" if sys.platform == "win32" else "pdfchat.png"))


def unwanted(dest):
    name = Path(dest).name.lower()
    # Qt's software OpenGL fallback; this app draws with the CPU raster engine and never uses it.
    if name == "opengl32sw.dll":
        return True
    # Qt on Windows uses the ICU that ships with the OS. A top-level icu*.dll can only come from
    # another toolchain on PATH (conda, for example) and makes Qt fail to load.
    return sys.platform == "win32" and Path(dest).parent == Path(".") and name.startswith("icu")


# The OCR add-on runs this module in its own environment, so it ships as a readable file too.
DATAS = [(str(SRC / "pdfchat" / "core" / "ocr_helper.py"), "pdfchat/core")]
# python-docx and python-pptx open their templates through paths like "pptx/oxml/../templates";
# macOS and Linux resolve these only when the folder before ".." exists, so ship one file in it.
# Equations in the chat are typeset with these; they read fonts and symbol tables at run time.
for package in ("ziamath", "ziafont", "latex2mathml"):
    DATAS += collect_data_files(package)
for package, folder in (("pptx", "oxml"), ("pptx", "shapes"), ("docx", "parts")):
    module = importlib.import_module(package)
    marker = Path(module.__file__).parent / folder / "__init__.py"
    DATAS.append((str(marker), f"{package}/{folder}"))


def analysis(script):
    result = Analysis(
        [str(HERE / script)],
        pathex=[str(SRC)],
        excludes=EXCLUDES,
        hiddenimports=PLUGINS,
        datas=DATAS,
    )
    result.binaries = [entry for entry in result.binaries if not unwanted(entry[0])]
    return result


gui = analysis("launch_gui.py")
cli = analysis("launch_cli.py")

gui_exe = EXE(
    PYZ(gui.pure), gui.scripts, [],
    exclude_binaries=True, name="pdfchat", console=False, upx=False, icon=ICON,
)
cli_exe = EXE(
    PYZ(cli.pure), cli.scripts, [],
    exclude_binaries=True, name="pdfchat-cli", console=True, upx=False, icon=ICON,
)
app = COLLECT(
    gui_exe, gui.binaries, gui.datas,
    cli_exe, cli.binaries, cli.datas,
    name="pdfchat", upx=False,
)

if sys.platform == "darwin":
    BUNDLE(
        app,
        name="PDF Chat.app",
        icon=ICON,
        bundle_identifier="io.github.ghoshsrinjoy.pdfchat",
        version=__version__,
        info_plist={
            "CFBundleDisplayName": "PDF Chat",
            "LSMinimumSystemVersion": "14.0",
            "NSHighResolutionCapable": True,
            "CFBundleDocumentTypes": [{
                "CFBundleTypeName": "PDF Document",
                "CFBundleTypeRole": "Editor",
                "LSItemContentTypes": ["com.adobe.pdf"],
                "LSHandlerRank": "Alternate",
            }],
        },
    )
