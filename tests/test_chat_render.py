import time

import pytest
from PySide6.QtCore import QRectF
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QPainter,
    QTextBlockFormat,
    QTextDocument,
    QTextTable,
)

from pdfchat.ui import chat_render
from pdfchat.ui.chat_render import (
    CHECKED,
    DECORATION,
    MATH_OBJECT,
    TEX,
    RenderStyle,
    document_text,
    find_math,
    formula_image,
    render,
    typeset,
)


@pytest.fixture
def style(qapp) -> RenderStyle:
    return RenderStyle.from_theme(qapp.font())


def spans(text: str) -> list[tuple[str, bool]]:
    return [(math.tex, math.display) for _start, _end, math in find_math(text)]


def fragments(document: QTextDocument):
    """Every ``(text, char format, block format)`` in ``document``."""
    block = document.begin()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            iterator += 1
            yield fragment.text(), fragment.charFormat(), block.blockFormat()
        block = block.next()


def blocks(document: QTextDocument):
    block = document.begin()
    while block.isValid():
        yield block
        block = block.next()


def formulas(document: QTextDocument) -> list[str]:
    return [fmt.stringProperty(TEX) for _t, fmt, _b in fragments(document) if is_formula(fmt)]


def is_formula(fmt) -> bool:
    return fmt.objectType() == MATH_OBJECT


def links(document: QTextDocument) -> list[str]:
    return [fmt.anchorHref() for _t, fmt, _b in fragments(document) if fmt.isAnchor()]


def test_every_math_delimiter_is_found():
    text = (
        r"Inline $a+b$ and \(c\), display $$d = e$$ and \[f\] and "
        "\\begin{align} g &= h \\end{align}."
    )
    assert spans(text) == [
        ("a+b", False),
        ("c", False),
        ("d = e", True),
        ("f", True),
        (r"\begin{aligned} g &= h \end{aligned}", True),
    ]
    start, end, math = find_math(text)[0]
    assert text[start:end] == math.source == "$a+b$"


@pytest.mark.parametrize(
    "text",
    [
        "It costs $5 and $10 per hour.",
        "Plans run $5-$10, or $3.50/$4 at most.",
        "Pay US$5 or US$6.",
        "Only $ 5 here, and 5$ there.",
        r"Escaped \$x\$ stays text.",
        "Code `$x$` and `` $$y$$ `` is not math.",
        "```\n$$z$$\n```",
        "~~~python\nprice = '$5' + '$6$'\n~~~",
    ],
)
def test_prices_code_and_escapes_are_not_math(text):
    assert spans(text) == []


def test_a_price_next_to_a_formula():
    assert spans("Costs $5 and $x$ is the rate, or $10.") == [("x", False)]


def test_a_formula_must_close_within_its_paragraph():
    assert spans("Start $$x = 1\n\nnot closed$$ here") == []
    assert spans("Start $x\n\ny$ here") == []
    assert spans("A display formula over\n$$x =\n1$$\nlines") == [("x =\n1", True)]


def test_unfinished_math_stays_text_while_streaming(style):
    assert spans("The update is $$M_t = M_{t-1} - \\theta") == []
    assert spans("The rate $\\theta_t") == []
    document = render("The update is $$M_t = M_{t-1} - \\theta", 9, style)
    assert formulas(document) == []
    assert "$$M_t = M_{t-1} - \\theta" in document.toPlainText()
    document = render("The update is $$M_t = M_{t-1} - \\theta_t$$ done", 9, style)
    assert formulas(document) == [r"M_t = M_{t-1} - \theta_t"]


def test_citations_inside_math_become_links_after_it(style):
    [(_start, _end, math)] = find_math(r"$$\ell = \|x\|_2^2 \text{ [p. 6]}$$")
    assert math.tex == r"\ell = \|x\|_2^2"
    assert math.citations == ("[p. 6]",)
    document = render(r"See $$\ell = \|x\|_2^2 \text{ [p. 6]}$$", 9, style)
    assert formulas(document) == [r"\ell = \|x\|_2^2"]
    assert links(document) == ["page:6"]
    texts = [text for text, _fmt, _block in fragments(document)]
    assert texts.index("\ufffc") < next(i for i, t in enumerate(texts) if "p.\u00a06" in t)


def test_tex_is_tidied_for_the_typesetter():
    text = r"$$\begin{align} a &= b \label{eq:1} \\ c &= d \tag{2} \nonumber \end{align}$$"
    [(tex, display)] = spans(text)
    assert display
    assert tex == r"\begin{aligned} a &= b  \\ c &= d   \end{aligned}"
    [(tex, _display)] = spans(r"\[ x \quad \text{[p.~3]} \]")
    assert tex == "x"


def test_bad_latex_shows_its_source_as_code(style):
    assert typeset(r"\badcommand{x}", display=False, size=16) is None
    assert typeset("x^", display=False, size=16) is None
    assert typeset("a & b", display=True, size=16) is None
    document = render("Try $x^$ and\n\n$$a & b$$\n\nthen $y$.", 9, style)
    assert formulas(document) == ["y"]
    code = [text for text, fmt, block in fragments(document) if fmt.fontFixedPitch()]
    assert "$x^$" in code and "$$a & b$$" in code
    bad_block = next(b for b in blocks(document) if b.text() == "$$a & b$$")
    assert bad_block.blockFormat().stringProperty(DECORATION) == "code"
    document = render("Look:$$a & b$$then", 9, style)
    kinds = {b.text(): b.blockFormat().stringProperty(DECORATION) for b in blocks(document)}
    assert kinds == {"Look:": "", "$$a & b$$": "code", "then": ""}


def test_markdown_elements(style):
    text = "\n".join(
        [
            "# Title",
            "",
            "Some **bold**, *italic*, ~~gone~~ and `code` 🎉 with [a link](https://example.com)"
            " and [a trap](javascript:alert(1)) and ![a chart](chart.png).",
            "",
            "- one",
            "  - nested",
            "1. first",
            "",
            "- [x] done",
            "- [ ] todo",
            "",
            "> quoted",
            "",
            "```python",
            "print('a very long line that has to wrap in a narrow chat panel somewhere')",
            "```",
            "",
            "| A | B |",
            "|---|---|",
            "| 1 | 2 |",
            "",
            "---",
            "",
            "End.",
        ]
    )
    document = render(text, 9, style)
    by_text = {t: (fmt, block) for t, fmt, block in fragments(document)}

    heading_format, heading_block = by_text["Title"]
    assert heading_block.headingLevel() == 1
    assert heading_format.fontPointSize() > style.font.pointSizeF()
    assert by_text["bold"][0].fontWeight() >= QFont.Weight.DemiBold
    assert by_text["italic"][0].fontItalic()
    assert by_text["gone"][0].fontStrikeOut()
    code_format = by_text["code"][0]
    assert code_format.fontFixedPitch() and code_format.stringProperty(DECORATION) == "code"
    assert links(document) == ["https://example.com"], "only safe links stay links"
    assert "a trap" in document.toPlainText() and "a chart" in document.toPlainText()
    assert not any(fmt.isImageFormat() for _t, fmt, _b in fragments(document))
    assert any(name in style.font.families() for name in chat_render.EMOJI_FONTS)

    indents = {b.text(): b.textList().format().indent() for b in blocks(document) if b.textList()}
    assert indents["nested"] > indents["one"]
    tasks = {
        b.text(): b.blockFormat().boolProperty(CHECKED)
        for b in blocks(document)
        if b.blockFormat().stringProperty(DECORATION) == "task"
    }
    assert tasks == {"done": True, "todo": False}
    assert all(
        b.blockFormat().marker() == QTextBlockFormat.MarkerType.NoMarker
        for b in blocks(document)
        if b.text() == "End."
    )

    kinds = {b.text(): b.blockFormat().stringProperty(DECORATION) for b in blocks(document)}
    assert kinds["quoted"] == "quote"
    code_line = next(b for b in blocks(document) if b.text().startswith("print("))
    assert kinds[code_line.text()] == "code"
    assert not code_line.blockFormat().nonBreakableLines(), "long code lines wrap"
    assert "rule" in kinds.values()
    tables = [
        frame for frame in document.rootFrame().childFrames() if isinstance(frame, QTextTable)
    ]
    assert len(tables) == 1 and tables[0].format().borderCollapse()

    document.setTextWidth(160)
    assert document.idealWidth() <= 160, "nothing is wider than the panel"
    found = chat_render.decorations(document)
    assert {item.kind for item in found} >= {"code", "code-span", "quote", "rule", "task"}


def test_citations_become_page_links(style):
    document = render("See [p. 2-3], [pp. 4], [p. 4, 6] and [p. 7].", 5, style)
    assert links(document) == ["page:2", "page:4", "page:4"], "[p. 7] isn't in the document"
    assert "[p. 7]" in document.toPlainText()
    pills = [t for t, fmt, _b in fragments(document) if fmt.stringProperty(DECORATION) == "cite"]
    assert pills[0] == "\u00a0pp.\u00a02\u20133\u00a0"
    document = render("Both [p. 4, 6].", 9, style)
    assert links(document) == ["page:4", "page:6"]


def test_copying_gives_the_tex_and_citations_as_written(style):
    document = render("Energy $E = mc^2$ and `x` [p. 2].", 9, style)
    assert document_text(document) == "Energy $E = mc^2$ and x [p. 2]."
    assert document_text(render("$$\\frac{a}{b} \\text{ [p. 3]}$$", 9, style)) == (
        "$$\\frac{a}{b} \\text{ [p. 3]}$$"
    )


def test_wide_display_math_shrinks_and_inline_math_sits_on_the_baseline(style):
    wide = r"$$" + " + ".join(f"x_{{{i}}}^2" for i in range(30)) + r"$$"
    document = render(f"Sum: {wide} and an inline $y_t$ here.", 9, style)
    for width in (120, 300):
        document.setTextWidth(width)
        assert document.idealWidth() <= width
    layout = document.documentLayout()
    block = next(b for b in blocks(document) if "\ufffc" in b.text() and "inline" in b.text())
    position = block.position() + block.text().index("\ufffc")
    line = block.layout().lineForTextPosition(position - block.position())
    baseline = layout.blockBoundingRect(block).top() + line.y() + line.ascent()
    fmt = next(
        f for t, f, b in fragments(document) if is_formula(f) and f.stringProperty(TEX) == "y_t"
    )
    assert chat_render._baseline(document, position, layout.blockBoundingRect(block)) == baseline
    plain = render("Plain line here.", 9, style)
    plain.setTextWidth(300)
    plain_line = plain.begin().layout().lineAt(0)
    assert line.height() <= plain_line.height() + 3, "inline math barely changes line spacing"
    assert fmt.doubleProperty(chat_render.MATH_SIZE) > 0


def test_typesetting_and_drawing_are_cached(qapp):
    first = typeset(r"\sqrt{\alpha + 1}", display=False, size=15)
    assert first is not None and first.width > 0 and 0 < first.baseline < first.height
    assert typeset(r"\sqrt{\alpha + 1}", display=False, size=15) is first
    image = formula_image(first, QColor("#112233"), 1.0, 2.0)
    assert image.devicePixelRatio() == 2.0
    assert formula_image(first, QColor("#112233"), 1.0, 2.0) is image
    assert formula_image(first, QColor("#ffffff"), 1.0, 2.0) is not image


def test_a_long_answer_with_equations_renders_quickly(style):
    chat_render.warm_up()
    seed = time.perf_counter_ns()
    sentence = "The memory module learns at test time from how surprising each token is. "
    parts = []
    for index in range(20):
        parts.append(sentence * 10)
        parts.append(
            f"\n\n$$S_{{{index}}} = \\eta_t S_{{t-1}} - \\theta_t \\nabla \\ell_{{{seed}}}$$\n\n"
        )
        parts.append(f"- point {index} with $x_{{{index}}}^2$ inline [p. 2]\n\n")
    text = "".join(parts)
    assert len(text.split()) > 2_500
    started = time.perf_counter()
    document = render(text, 9, style)
    document.setTextWidth(320)
    document.size()
    elapsed = time.perf_counter() - started
    assert len(formulas(document)) == 40
    assert elapsed < 1.0, f"took {elapsed:.3f} s"


def test_decorations_are_drawn(style):
    document = render("Text with `code` and [p. 1].\n\n- [x] done\n\n> quote\n\n---", 3, style)
    document.setTextWidth(240)
    image = QImage(240, 200, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    items = chat_render.decorations(document)
    chat_render.paint_decorations(painter, items, style, QRectF(image.rect()))
    painter.end()
    for item in items:
        center = item.rect.center()
        y = int(item.rect.top()) if item.kind == "rule" else int(center.y())
        assert image.pixelColor(int(center.x()), y).alpha() > 0, f"{item.kind} is drawn"
