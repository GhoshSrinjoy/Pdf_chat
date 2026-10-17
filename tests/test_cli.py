import pymupdf
import pytest

from pdfchat import cli


def test_info_lists_pages_and_bookmarks(sample_pdf, capsys):
    assert cli.main(["info", str(sample_pdf)]) == 0
    out = capsys.readouterr().out
    assert "Pages:     3" in out
    assert "Bookmarks: 3" in out
    assert "Details  (p. 2)" in out


def test_text_extracts_selected_pages(sample_pdf, tmp_path):
    output = tmp_path / "out.txt"
    assert cli.main(["text", str(sample_pdf), "--pages", "2-3", "-o", str(output)]) == 0
    pages = output.read_text(encoding="utf-8").split("\f")
    assert len(pages) == 2
    assert "Sample page 2" in pages[0] and "Sample page 3" in pages[1]


def test_render_writes_a_png(sample_pdf, tmp_path):
    output = tmp_path / "page.png"
    assert (
        cli.main(["render", str(sample_pdf), "--page", "3", "--dpi", "72", "-o", str(output)]) == 0
    )
    pixmap = pymupdf.Pixmap(str(output))
    assert (pixmap.width, pixmap.height) == (792, 612)


def test_encrypted_pdf_needs_password(encrypted_pdf, capsys):
    assert cli.main(["info", str(encrypted_pdf)]) == 2
    assert "--password" in capsys.readouterr().err
    assert cli.main(["info", str(encrypted_pdf), "--password", "user-pw"]) == 0


def test_bad_page_range_is_a_usage_error(sample_pdf, capsys):
    assert cli.main(["text", str(sample_pdf), "--pages", "2-9"]) == 2
    assert "outside 1-3" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("spec", "expected"),
    [(None, [0, 1, 2, 3]), ("2", [1]), ("1-2,4", [0, 1, 3]), ("3-", [2, 3]), ("-2", [0, 1])],
)
def test_parse_pages(spec, expected):
    assert cli.parse_pages(spec, 4) == expected


def test_ask_streams_an_answer_with_sources(tmp_path, capsys, monkeypatch):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Invoices are due within 30 days.")
    doc.save(tmp_path / "terms.pdf")
    doc.close()
    sent = {}

    class FakeOllama:
        def __init__(self, host, model):
            sent["model"] = model

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def chat(self, messages):
            sent["messages"] = messages
            yield "Within 30 days "
            yield "[terms.pdf, p. 1]."

    monkeypatch.setattr("pdfchat.core.ai.ollama.OllamaClient", FakeOllama)
    assert cli.main(["ask", "--folder", str(tmp_path), "When are invoices due?"]) == 0
    out = capsys.readouterr().out
    assert "Within 30 days [terms.pdf, p. 1]." in out
    assert "terms.pdf, p. 1  file:" in out
    assert "Invoices are due" in sent["messages"][1]["content"]
