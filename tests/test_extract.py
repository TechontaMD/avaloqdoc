import pytest
from bs4 import BeautifulSoup
from markdownify import markdownify

from avaloqdoc.extract import (
    _Converter,
    code_lines,
    extract_document,
    fence_language,
    language_of,
    needs_html_table,
    summarize,
    to_markdown,
)

PAGE = """
<html><head><title>Ignored title</title></head><body>
<header>Site header</header>
<nav class="breadcrumbs"><a href="/">Home</a><a href="/core/">Core Banking</a></nav>
<div class="sidebar"><a href="/x">lots of nav links here</a></div>
<main>
  <h1>Order Management</h1>
  <p>Orders are captured in the <b>order book</b> and routed to venues.</p>
  <h2>Lifecycle</h2>
  <ul><li>New</li><li>Filled</li></ul>
  <p>See <a href="../ref/states.html">state table</a>.</p>
  <script>alert(1)</script>
</main>
<footer>© Avaloq</footer>
</body></html>
"""


def test_extract_main_content(cfg):
    doc = extract_document(PAGE, "https://docs.avaloq.com/core/orders.html", cfg.extract)
    assert doc.title == "Order Management"
    assert doc.breadcrumbs == ["Home", "Core Banking"]
    md = doc.markdown
    assert "## Lifecycle" in md
    assert "- New" in md
    assert "https://docs.avaloq.com/ref/states.html" in md  # absolutised
    assert "Site header" not in md and "© Avaloq" not in md and "alert(1)" not in md
    assert "lots of nav links" not in md
    assert not md.startswith("# Order Management")  # duplicate H1 removed
    assert doc.summary.startswith("Orders are captured in the order book")


def test_summarize_skips_headings_and_clips():
    md = "# H\n\n- bullet\n\n" + "word " * 100
    s = summarize(md, limit=50)
    assert s.endswith("…") and len(s) <= 50


def test_fallback_to_body_when_no_container_is_large(cfg):
    doc = extract_document("<html><body><p>tiny</p></body></html>", "https://d/x", cfg.extract)
    assert "tiny" in doc.markdown


FLARE = """
<html><head><title>Example terms: categories</title></head><body>
<nav class="title-bar">top</nav>
<div class="main-section"><div class="sidenav-container"><a href="/a">nav item</a></div>
<div id="mc-main-content" role="main">
  <h1 data-magellan-target="X" id="X">Example terms: categories</h1>
  <p>A clear category for each item is useful.</p>
  <ul><li>First kind (One)</li><li>Second kind (Two)</li></ul>
</div>
<ul id="abc-magellan"><li>in-page toc</li></ul>
<div class="topic-feedback">Rate this page</div><div id="vertex"> </div>
<div class="footer">footer links</div></div>
<div id="onetrust-consent-sdk">cookie banner text</div>
</body></html>
"""


def test_extract_flare_topic(cfg):
    doc = extract_document(FLARE, "https://docs.avaloq.com/abs/T/x.htm", cfg.extract)
    assert doc.title == "Example terms: categories"
    assert doc.breadcrumbs == []
    md = doc.markdown
    assert "A clear category" in md and "- First kind (One)" in md
    for junk in ("nav item", "in-page toc", "Rate this page", "footer links", "cookie banner"):
        assert junk not in md


# --- fence language tags and code inside tables (decision D1, 2026-09-30) ---------------------


def _md(cfg, body):
    html = f"<html><body><div id='mc-main-content'>{body}{'<p>filler text</p>' * 30}</div></body></html>"
    return extract_document(html, "https://d/x.htm", cfg.extract).markdown


def _pre(html):
    return BeautifulSoup(html, "lxml").find("pre")


def test_fence_takes_the_language_from_the_code_child(cfg):
    md = _md(cfg, '<pre><code class="language-plsql">begin\n  null;\nend;</code></pre>')
    assert "```plsql\nbegin\n  null;\nend;\n```" in md


def test_fence_without_a_language_class_stays_untagged(cfg):
    md = _md(cfg, "<pre>plain\ntext</pre>")
    assert "```\nplain\ntext\n```" in md


def test_language_of_folds_case_aliases_and_prefix():
    assert language_of(_pre('<pre><code class="language-YAML">a</code></pre>')) == "yaml"
    assert language_of(_pre('<pre><code class="language-yml">a</code></pre>')) == "yaml"
    assert language_of(_pre('<pre><code class="hljs language-js">a</code></pre>')) == "javascript"
    assert (
        language_of(_pre('<pre class="NoWrap"><code class="lang-plsql">a</code></pre>')) == "plsql"
    )
    assert language_of(_pre('<pre class="language-sql">a</code></pre>')) == "sql"
    assert language_of(_pre('<pre class="highlight"><code>a</code></pre>')) == ""
    # never let an odd class value reach the fence info string
    assert language_of(_pre('<pre><code class="language-a`b">a</code></pre>')) == ""


def test_code_lines_counts_br_and_ignores_comments():
    assert code_lines(_pre("<pre>one<br/>two</pre>")) == ["one", "two"]
    assert code_lines(_pre("<pre>only<!-- note\nspanning lines --></pre>")) == ["only"]
    assert code_lines(_pre("<pre>\n  \nonly\n</pre>")) == ["only"]


PIPE_TABLE = (
    "<table><tr><th>Param</th><th>Example</th></tr><tr><td>x</td>"
    '<td><pre><code class="language-sql">select 1 from dual;</code></pre></td></tr></table>'
)
CODE_TABLE = (
    "<table><caption>Templates</caption><thead><tr><th>JSON</th><th>HTML</th></tr></thead>"
    '<tbody><tr><td>With a class...<pre><code class="language-json">{\n'
    '    "type": "linebreak"\n}</code></pre></td>'
    '<td rowspan="2" colspan="1" class="c">tag <code>br</code>'
    '<pre><code class="language-xml">&lt;br&gt;</code></pre></td></tr>'
    "<tr><td></td></tr></tbody></table>"
)


def test_single_line_code_in_a_pipe_table_gets_no_tag(cfg):
    """In a pipe-table cell the fence is joined onto one line; a tag would be glued to the code."""
    md = _md(cfg, PIPE_TABLE)
    assert not needs_html_table(BeautifulSoup(PIPE_TABLE, "lxml").table)
    assert "| x | ``` select 1 from dual; ``` |" in md
    assert "```sql" not in md


def test_table_with_multiline_code_becomes_an_html_skeleton(cfg):
    md = _md(cfg, CODE_TABLE)
    assert needs_html_table(BeautifulSoup(CODE_TABLE, "lxml").table)
    # code keeps its line breaks, indentation and language inside the cell
    assert '<td>\n\nWith a class...\n\n```json\n{\n    "type": "linebreak"\n}\n```\n\n</td>' in md
    # a single-line block in the same table is a real fence too, so it is tagged
    assert "```xml\n<br>\n```" in md
    # spans survive (only when > 1), other attributes do not, an empty cell stays on one line
    assert '<td rowspan="2">' in md and "colspan" not in md and 'class="c"' not in md
    assert "<td></td>" in md
    assert "<th>\n\nJSON\n\n</th>" in md and md.index("Templates") < md.index("<table>")
    assert "| JSON |" not in md
    # every structural line starts at column 0, otherwise Markdown would read it as code
    assert all(not ln.startswith(" ") for ln in md.splitlines() if ln.lstrip().startswith("<t"))


def test_outer_table_follows_a_nested_table_with_multiline_code(cfg):
    inner = "<table><tr><td><pre>a = 1\nb = 2</pre></td></tr></table>"
    md = _md(cfg, f"<table><tr><th>H</th></tr><tr><td>see{inner}</td></tr></table>")
    assert md.count("<table>") == 2 and md.count("</table>") == 2
    # the nested table's row and its code are written once, inside the outer cell
    assert md.count("```\na = 1\nb = 2\n```") == 1 and md.count("a = 1") == 1
    assert md.count("<tr>") == 3 and md.count("<td>") == 2
    assert md.index("see") < md.index("a = 1") < md.rindex("</td>")


def test_tables_without_multiline_code_are_unchanged(cfg):
    md = _md(cfg, "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>")
    assert "| a | b |\n| --- | --- |\n| 1 | 2 |" in md and "<table>" not in md


# --- findings of the independent review, 2026-09-30 ------------------------------------------

PLAIN = {"heading_style": "ATX", "bullets": "-", "escape_underscores": False}


def _convert(html):
    return to_markdown(BeautifulSoup(html, "lxml").body)


def test_nested_table_caption_stays_with_the_nested_table(cfg):
    inner = "<table><caption>INNER</caption><tr><td><pre>a\nb</pre></td></tr></table>"
    md = _md(cfg, f"<table><caption>OUTER</caption><tr><td>cell{inner}</td></tr></table>")
    assert md.count("INNER") == 1 and md.count("OUTER") == 1
    assert md.index("OUTER") < md.index("<table>") < md.index("cell") < md.index("INNER")


@pytest.mark.parametrize(
    ("html", "must_keep"),
    [
        ("<table><td><pre>a\nb</pre></td><td>keep me</td></table>", ["keep me", "a\nb"]),
        ("<table><tr><p>PARA</p><td><pre>a\nb</pre></td></tr></table>", ["PARA"]),
        ("<table><tr>STRAY<td><pre>a\nb</pre></td></tr></table>", ["STRAY"]),
        ("<table><tbody>BODYTEXT<tr><td><pre>a\nb</pre></td></tr></tbody></table>", ["BODYTEXT"]),
        ("<table>TABLETEXT<tr><td><pre>a\nb</pre></td></tr></table>", ["TABLETEXT"]),
        (
            "<table><caption>C1</caption><caption>C2</caption>"
            "<tr><td><pre>a\nb</pre></td></tr></table>",
            ["C1", "C2"],
        ),
        ("<table><tr><form><td><pre>a\nb</pre></td></form></tr></table>", ["a\nb"]),
    ],
    ids=[
        "cells-without-row",
        "p-in-row",
        "text-in-row",
        "text-in-tbody",
        "text-in-table",
        "two-captions",
        "form-around-cell",
    ],
)
def test_html_skeleton_drops_nothing_that_sits_in_the_wrong_place(html, must_keep):
    """Parsed as the converter parses it (html.parser keeps these shapes)."""
    md = _Converter().convert(html)
    assert "<table>" in md
    for text in must_keep:
        assert md.count(text) == 1, (text, md)


def test_span_attributes_that_are_not_plain_digits_are_dropped_without_a_crash():
    md = _Converter().convert(
        '<table><tr><td rowspan="\u00b2" colspan="x"><pre>a\nb</pre></td>'
        '<td rowspan="03">c</td></tr></table>'
    )
    assert "<td>\n\n```\na\nb\n```" in md and '<td rowspan="3">' in md
    assert "\u00b2" not in md and "colspan" not in md


def test_block_tags_inside_pre_are_lines_of_code():
    pre = BeautifulSoup("<pre><p>line1</p><p>line2</p></pre>", "html.parser").pre
    assert code_lines(pre) == ["line1", "line2"]
    assert code_lines(BeautifulSoup("<pre>x<div>y</div>z</pre>", "html.parser").pre) == [
        "x",
        "y",
        "z",
    ]
    md = _Converter().convert(
        "<table><tr><td><pre><p>line1</p><p>line2</p></pre></td></tr></table>"
    )
    assert "<table>" in md
    lines = [ln.strip() for ln in md.splitlines()]
    assert "line1" in lines and "line2" in lines  # each on a line of its own


@pytest.mark.parametrize("parent", ["h1", "h3", "h6", "dt"])
def test_no_language_tag_where_the_fence_is_joined_onto_one_line(parent):
    html = f'<{parent}>T<pre><code class="language-js">x = 1</code></pre></{parent}>'
    md = _Converter().convert(f"<dl>{html}</dl>" if parent == "dt" else html)
    assert "javascript" not in md and "x = 1" in md
    assert (
        md.strip() == markdownify(f"<dl>{html}</dl>" if parent == "dt" else html, **PLAIN).strip()
    )


def test_code_in_the_caption_of_a_pipe_table_is_a_real_fence_and_is_tagged():
    md = _Converter().convert(
        '<table><caption><pre><code class="language-sql">select 1</code></pre></caption>'
        "<tr><th>h</th></tr><tr><td>x</td></tr></table>"
    )
    assert "```sql\nselect 1\n```" in md and "| h |" in md


def test_fence_language_inside_a_skeleton_cell_heading_is_still_suppressed():
    html = (
        "<table><tr><td><pre>a\nb</pre>"
        '<h4>H<pre><code class="language-sql">select 1</code></pre></h4></td></tr></table>'
    )
    soup = BeautifulSoup(html, "html.parser")
    in_heading = soup.find("h4").find("pre")
    assert fence_language(in_heading) == "" and "```sql" not in _Converter().convert(html)


def test_a_converter_can_be_reused_for_different_documents():
    converter = _Converter()
    code_table = "<table><tr><td><pre>a\nb</pre></td></tr></table>"
    plain_table = "<table><tr><th>h</th></tr><tr><td>plain</td></tr></table>"
    for _ in range(50):
        assert "<table>" in converter.convert(code_table)
        assert "<table>" not in converter.convert(plain_table)


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>",
        "<table><tr><td>no</td><td>header</td></tr><tr><td>1</td><td>2</td></tr></table>",
        '<table><tr><th colspan="2">wide</th></tr><tr><td rowspan="2">1</td><td>2</td></tr>'
        "<tr><td>3</td></tr></table>",
        "<table><caption>Cap</caption><thead><tr><th>h</th></tr></thead>"
        "<tbody><tr><td><ul><li>x</li><li>y</li></ul></td></tr></tbody></table>",
        "<table><tr><td><pre>one line</pre></td><td><code>inline</code> a|b</td></tr></table>",
        "<table><tr><td>outer<table><tr><td>inner</td></tr></table></td></tr></table>",
        "<ul><li>item<table><tr><th>h</th></tr><tr><td>v</td></tr></table></li></ul>",
        "<h2>T</h2><p>a <b>b</b></p><pre>no language\nsecond line</pre><dl><dt>t</dt><dd>d</dd></dl>",
    ],
    ids=[
        "simple",
        "no-th",
        "spans",
        "caption-list",
        "one-line-code",
        "nested-plain",
        "in-list",
        "no-table",
    ],
)
def test_content_without_a_language_or_multiline_code_in_a_table_is_plain_markdownify(html):
    body = BeautifulSoup(html, "lxml").body
    assert to_markdown(body) == markdownify(str(body), **PLAIN)


def test_skeleton_table_inside_a_list_item_keeps_its_lines_and_code(cfg):
    md = _md(cfg, "<ol><li>step<table><tr><td><pre>a\nb</pre></td></tr></table></li></ol>")
    lines = [ln.strip() for ln in md.splitlines()]
    assert "<table>" in lines and "</table>" in lines and "a" in lines and "b" in lines


# --- second review round, 2026-09-30 ----------------------------------------------------------


@pytest.mark.parametrize(
    "html",
    [
        # a cell inside a cell, a row inside a cell: markdownify flattens the inner one
        '<table><tr><td>x<td><pre><code class="language-sql">a\nb</code></pre></td></td></tr></table>',
        '<table><tr><td><tr><td><pre><code class="language-sql">a\nb</code></pre></td></tr></td></tr></table>',
        # the whole skeleton table sits in a heading, which flattens it
        '<h2><table><tr><td><pre><code class="language-sql">a\nb</code></pre></td></tr></table></h2>',
    ],
    ids=["cell-in-cell", "row-in-cell", "table-in-heading"],
)
def test_no_tag_is_ever_glued_onto_code(html):
    md = _Converter().convert(html)
    assert "sql" not in md, md  # no tag at all: every fence here ends up on one line
    assert "a" in md and "b" in md


def test_standalone_fence_language_agrees_with_the_converter_on_odd_nesting():
    soup = BeautifulSoup(
        '<table><tr><td>x<td><pre><code class="language-sql">a\nb</code></pre></td></td></tr></table>',
        "html.parser",
    )
    assert fence_language(soup.pre) == ""  # a cell inside a cell of the same table
    good = BeautifulSoup(
        '<table><tr><td><pre><code class="language-sql">a\nb</code></pre></td></tr></table>',
        "html.parser",
    )
    assert fence_language(good.pre) == "sql"
    heading = BeautifulSoup(
        '<h2><table><tr><td><pre><code class="language-sql">a\nb</code></pre></td></tr></table></h2>',
        "html.parser",
    )
    assert fence_language(heading.pre) == ""


def test_colgroup_text_and_a_caption_in_the_wrong_place_are_kept_once():
    md = _Converter().convert(
        "<table><colgroup><col>w5z</colgroup><thead><caption>CAP</caption></thead>"
        "<tr><td><pre>a\nb</pre></td></tr></table>"
    )
    assert md.count("w5z") == 1 and md.count("CAP") == 1
    assert md.index("CAP") < md.index("<table>")  # a caption is written before its table


def test_absurd_span_values_never_raise():
    huge = "9" * 5000
    md = _Converter().convert(
        f'<table><tr><td rowspan="{huge}" colspan="{huge}"><pre>a\nb</pre></td></tr></table>'
    )
    assert "<td>" in md and "9999" not in md
    # in a pipe table markdownify itself reads colspan and would raise on these
    for value in ("\u00b2", huge, "2x", ""):
        md = _Converter().convert(
            f'<table><tr><th colspan="{value}">h</th></tr><tr><td>v</td></tr></table>'
        )
        assert "| h |" in md and "| v |" in md
    md = _Converter().convert(
        '<table><tr><th colspan="2">h</th></tr><tr><td>a</td><td>b</td></tr></table>'
    )
    assert "| h | |" in md  # a valid colspan still works


# --- third review round, 2026-09-30 -----------------------------------------------------------


@pytest.mark.parametrize("wrapper", ["h2", "dt"])
def test_code_in_a_caption_gets_no_tag_when_the_table_itself_is_flattened(wrapper):
    table = (
        '<table><caption><pre><code class="language-python">a = 1\nb = 2</code></pre></caption>'
        "<tr><td>x</td></tr></table>"
    )
    html = {
        "h2": f"<h2>{table}</h2>",
        "dt": f"<dl><dt>{table}</dt></dl>",
    }[wrapper]
    md = _Converter().convert(html)
    assert "python" not in md and "a = 1" in md
    pre = BeautifulSoup(html, "html.parser").pre
    assert fence_language(pre) == ""  # the standalone rule says the same


def test_code_in_a_caption_inside_a_skeleton_cell_is_a_real_tagged_fence():
    inner = (
        '<table><caption><pre><code class="language-python">a = 1\nb = 2</code></pre></caption>'
        "<tr><td>x</td></tr></table>"
    )
    html = f"<table><tr><th>{inner}</th></tr></table>"
    md = _Converter().convert(html)
    assert "```python\na = 1\nb = 2\n```" in md  # on lines of its own, so the tag is right
    assert fence_language(BeautifulSoup(html, "html.parser").pre) == "python"


def test_standalone_rule_treats_a_cell_inside_a_caption_as_flattened():
    html = (
        '<table><caption><td><pre><code class="language-python">a\nb</code></pre></td></caption>'
        "<tr><td>y</td></tr></table>"
    )
    assert fence_language(BeautifulSoup(html, "html.parser").pre) == ""
    assert "python" not in _Converter().convert(html)


def test_invalid_colspan_anywhere_never_raises_and_valid_ones_are_left_to_markdownify():
    # a stray <tr> around a skeleton table makes markdownify read the cell's colspan itself
    md = _Converter().convert('<tr><table><td colspan="\u00b2"><pre>a\nb</pre></td></table></tr>')
    assert "a" in md and "b" in md
    for value in ("\u0663", "12345", "3", "0"):  # everything markdownify can read is untouched
        html = f'<table><tr><th colspan="{value}">x</th></tr><tr><td>y</td></tr></table>'
        assert _Converter().convert(html) == markdownify(html, **PLAIN), value


# --- fourth review round, 2026-09-30 ----------------------------------------------------------


@pytest.mark.parametrize(
    "html",
    [
        "<table><tr><td><pre><code>a\nb</code></pre><caption>capX</caption></td></tr></table>",
        "<table><thead><tr><th><caption>capX</caption>h</th></tr></thead>"
        "<tr><td><pre>a\nb</pre></td></tr></table>",
        "<table><caption>capA <caption>capX</caption></caption><tr><td><pre>a\nb</pre></td></tr></table>",
        "<table><caption>capX</caption><tr><td><pre>a\nb</pre></td></tr></table>",
        "<table><tr><td><table><caption>capX</caption><tr><td><pre>a\nb</pre></td></tr></table>"
        "</td></tr></table>",
    ],
    ids=["in-a-cell", "in-a-header-cell", "in-a-caption", "plain", "of-a-nested-table"],
)
def test_a_caption_is_written_exactly_once_wherever_it_sits(html):
    md = _Converter().convert(html)
    assert md.count("capX") == 1, md
    assert md.count("a\nb") == 1
