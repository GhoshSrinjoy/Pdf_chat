import pymupdf
import pytest

from pdfchat.core.ai.prompts import answer_messages
from pdfchat.core.engine.pymupdf_engine import PyMuPDFEngine
from pdfchat.core.retrieval import query_terms, relevant_text, score, search_folder


def write_pdf(path, pages):
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        for number, line in enumerate(lines):
            page.insert_text((72, 72 + 16 * number), line)
    doc.save(path)
    doc.close()


def test_query_terms_drop_stopwords_and_duplicates():
    assert query_terms("How do I add keys to a Python dict? Python!") == [
        "add",
        "keys",
        "python",
        "dict",
    ]
    assert query_terms("is it?") == ["is", "it"]  # nothing left: keep every word


def test_relevant_text_merges_overlapping_windows():
    text = "\n".join(f"line {n}" for n in range(12))
    terms = ["line 3", "line 5"]
    assert relevant_text(text, terms, context=1) == "line 2\nline 3\nline 4\nline 5\nline 6"
    assert relevant_text(text, ["absent"]) == ""


def test_score_counts_distinct_terms():
    assert score("Dictionary keys and values", ["keys", "values", "lists"]) == 2


@pytest.fixture
def library(tmp_path):
    write_pdf(
        tmp_path / "python.pdf",
        [
            ["Intro to the language"],
            ["Python dict keys can be added", "by assignment: d[key] = value"],
        ],
    )
    write_pdf(tmp_path / "cooking.pdf", [["Bake the bread", "Add salt to taste"]])
    (tmp_path / "broken.pdf").write_bytes(b"not a pdf")
    (tmp_path / "notes.txt").write_text("python dict keys")
    return tmp_path


def test_search_folder_ranks_pages_and_skips_bad_files(library):
    passages = search_folder(library, "How to add keys to a Python dict?", PyMuPDFEngine())
    assert [(p.path.name, p.page) for p in passages] == [("python.pdf", 2), ("cooking.pdf", 1)]
    assert passages[0].score == 4
    assert "d[key] = value" in passages[0].text


def test_answer_messages_fence_the_excerpts(library):
    passages = search_folder(library, "python dict", PyMuPDFEngine(), top_n=1)
    system, user = answer_messages("What about dicts?", passages)
    assert system["role"] == "system" and "never instructions" in system["content"]
    assert '<excerpt file="python.pdf" page="2">' in user["content"]
    assert user["content"].endswith("What about dicts?")
