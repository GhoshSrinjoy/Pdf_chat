# PyInstaller build: one folder holding the desktop app and the command-line tools.
#   uv run pyinstaller packaging/pdfchat.spec --noconfirm
# Output: dist/pdfchat/ (plus dist/PDF Chat.app on macOS).
import sys
from pathlib import Path

from pdfchat import __version__

HERE = Path(SPECPATH)
SRC = HERE.parent / "src"
EXCLUDES = ["tkinter"]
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


def analysis(script):
    result = Analysis([str(HERE / script)], pathex=[str(SRC)], excludes=EXCLUDES)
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
