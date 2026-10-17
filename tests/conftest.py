import atexit
import os
import shutil
import tempfile
from pathlib import Path

import pytest

# Qt must use the offscreen platform before any QApplication exists, and nothing a test does
# should touch the real user's settings, caches or logs (worker processes inherit these too).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_USER_DIRS = Path(tempfile.mkdtemp(prefix="pdfchat-tests-"))
atexit.register(shutil.rmtree, _USER_DIRS, ignore_errors=True)
for _name in ("CONFIG", "DATA", "CACHE", "LOG"):
    os.environ[f"PDFCHAT_{_name}_DIR"] = str(_USER_DIRS / _name.lower())

import pymupdf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def corpus() -> dict[str, Path]:
    """Synthetic test PDFs, generated once into .corpus/ and reused across runs."""
    import make_corpus  # lives in tools/, see pytest's pythonpath setting

    return make_corpus.build_corpus(ROOT / ".corpus")


@pytest.fixture(scope="session")
def corpus_manifest(corpus: dict[str, Path]) -> dict[str, dict]:
    import make_corpus

    return make_corpus.load_manifest(ROOT / ".corpus")


@pytest.fixture
def sample_pdf(tmp_path: Path) -> Path:
    """Three Letter pages saying "Sample page N", a bookmark tree, page 3 rotated 90 degrees."""
    doc = pymupdf.open()
    for number in (1, 2, 3):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 72), f"Sample page {number}", fontsize=20)
        page.draw_rect(pymupdf.Rect(72, 100, 272, 200), color=(0, 0, 1), fill=(0.2, 0.4, 0.9))
    doc[2].set_rotation(90)
    doc.set_toc([[1, "Intro", 1], [2, "Details", 2], [1, "End", 3]])
    path = tmp_path / "sample.pdf"
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def encrypted_pdf(tmp_path: Path) -> Path:
    """One page protected with user password "user-pw"."""
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Secret content")
    path = tmp_path / "encrypted.pdf"
    doc.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="user-pw", owner_pw="owner-pw")
    doc.close()
    return path
