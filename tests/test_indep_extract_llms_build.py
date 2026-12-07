"""Independent tests for extract.py, llms.py, auth.py helpers and the `build` command.

Written against the code's contract (docstrings + config/avaloq.yaml), offline only:
no Playwright, no network, everything below tmp_path.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from avaloqdoc import cli
from avaloqdoc.auth import is_auth_redirect, on_site
from avaloqdoc.extract import Document, extract_document, summarize, tidy_markdown
from avaloqdoc.llms import render_index, render_page, section_for, slug_for, write_outputs

FILLER = "Filler prose that is comfortably longer than min_content_chars. " * 2


def page(body: str, head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


def main_topic(inner: str) -> str:
    return page(f'<div id="mc-main-content">{inner}</div>')


# --------------------------------------------------------------------------- #
# extract.py — container selection
# --------------------------------------------------------------------------- #


def test_content_selector_order_beats_size(cfg):
    """The *first* selector that clears the threshold wins, even if a later one is bigger."""
    html = page(
        f'<div id="mc-main-content"><p>MC {FILLER}</p></div><main><p>MAIN {FILLER * 5}</p></main>'
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "MC " in md
    assert "MAIN " not in md


def test_largest_match_wins_inside_one_selector(cfg):
    html = page(
        '<div role="main"><p>SMALL one</p></div>'
        f'<div role="main"><p>BIG {FILLER}</p></div>'
        '<div role="main"><p>MEDIUM but still short</p></div>'
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "BIG " in md
    assert "SMALL" not in md and "MEDIUM" not in md


def test_selector_below_min_content_chars_is_skipped(cfg):
    """A matching but too-small container falls through to the next selector."""
    assert cfg.extract.min_content_chars == 50
    html = page(f'<div id="mc-main-content">tiny</div><main><p>MAIN {FILLER}</p></main>')
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "MAIN " in md
    assert "tiny" not in md


def test_min_content_chars_boundary_is_inclusive(cfg):
    n = cfg.extract.min_content_chars
    exact = main_topic(f"<p>{'a' * n}</p>").replace("</div>", "</div><main>ignored main</main>")
    md = extract_document(exact, "https://d/x.htm", cfg.extract).markdown
    assert "a" * n in md and "ignored main" not in md

    short = main_topic(f"<p>{'a' * (n - 1)}</p>").replace(
        "</div>", f"</div><main><p>MAIN {FILLER}</p></main>"
    )
    md = extract_document(short, "https://d/x.htm", cfg.extract).markdown
    assert "MAIN " in md


def test_html_without_body_falls_back_to_the_whole_soup(cfg):
    """lxml produces no <body> for a head-only document; extraction must not crash."""
    doc = extract_document(
        "<html><head><title>OnlyHead</title></head></html>", "https://d/x", cfg.extract
    )
    assert doc.title == "OnlyHead"
    assert not doc.is_empty  # the <title> text is what is left to convert


def test_empty_html_yields_empty_document(cfg):
    doc = extract_document("", "https://d/x.htm", cfg.extract)
    assert doc.is_empty and doc.title == "https://d/x.htm" and doc.markdown.strip() == ""


def test_is_empty_only_looks_at_whitespace():
    assert Document(url="u", title="t", markdown="   \n\n\t").is_empty
    assert not Document(url="u", title="t", markdown="\n x \n").is_empty


# --------------------------------------------------------------------------- #
# extract.py — strip selectors
# --------------------------------------------------------------------------- #

# One snippet per strip selector in config/avaloq.yaml; all of them carry STRIPME.
STRIP_HTML = {
    "script": "<script>var STRIPME = 1;</script>",
    "style": "<style>.STRIPME { color: red }</style>",
    "noscript": "<noscript>STRIPME</noscript>",
    "svg": "<svg><text>STRIPME</text></svg>",
    "iframe": '<iframe src="/x">STRIPME</iframe>',
    "header": "<header>STRIPME</header>",
    "footer": "<footer>STRIPME</footer>",
    "nav": "<nav>STRIPME</nav>",
    "[role=navigation]": '<div role="navigation">STRIPME</div>',
    ".breadcrumb": '<div class="breadcrumb">STRIPME</div>',
    ".breadcrumbs": '<div class="breadcrumbs">STRIPME</div>',
    ".toc": '<div class="toc">STRIPME</div>',
    "#toc": '<div id="toc">STRIPME</div>',
    ".sidebar": '<div class="sidebar">STRIPME</div>',
    ".search": '<div class="search">STRIPME</div>',
    ".feedback": '<div class="feedback">STRIPME</div>',
    ".cookie-banner": '<div class="cookie-banner">STRIPME</div>',
    "#onetrust-consent-sdk": '<div id="onetrust-consent-sdk">STRIPME</div>',
    ".topic-feedback": '<div class="topic-feedback">STRIPME</div>',
    "#vertex": '<div id="vertex">STRIPME</div>',
    "ul[id$=-magellan]": '<ul id="topic-magellan"><li>STRIPME</li></ul>',
    "img.MCDropDown_Image_Icon": '<img class="MCDropDown_Image_Icon" src="t.gif" alt="STRIPME" />',
    "img.MCHelpControl_Image_Icon": (
        '<img class="MCHelpControl_Image_Icon" src="t.gif" alt="STRIPME" />'
    ),
}


def test_strip_selector_fixtures_cover_the_config(cfg):
    assert set(STRIP_HTML) == set(cfg.extract.strip_selectors)


@pytest.mark.parametrize("selector", sorted(STRIP_HTML))
def test_every_strip_selector_removes_its_content(cfg, selector):
    """Stripping happens on the whole soup, so it must work inside the content container too."""
    html = main_topic(f"<h1>Topic</h1><p>{FILLER}</p>{STRIP_HTML[selector]}")
    doc = extract_document(html, "https://d/x.htm", cfg.extract)
    assert "STRIPME" not in doc.markdown, f"{selector} did not strip"
    assert FILLER.split(".")[0] in doc.markdown


@pytest.mark.parametrize("tag", ["script", "style"])
def test_script_and_style_text_does_not_count_as_content(cfg, tag):
    """BeautifulSoup's `get_text` leaves script and style text out by itself (since 4.10), so
    the sizing is right with or without the stripping; the test pins the outcome."""
    noise = "x" * 4 * cfg.extract.min_content_chars
    html = page(
        f'<div id="mc-main-content"><{tag}>{noise}</{tag}>hi</div><main><p>MAIN {FILLER}</p></main>'
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "MAIN " in md  # the noisy but text-free container lost the size contest
    assert noise not in md


def test_flare_icons_go_and_the_text_next_to_them_stays_whole(cfg):
    """Flare puts a transparent image before a drop-down heading and before "See Also"; its
    alt text ("Closed", "Related Topics Link Icon") is interface, not content, and glued to
    the next word it hid identifiers from the search (`ClosedTASK_IMP_GEN`)."""
    icon = (
        '<img class="MCDropDown_Image_Icon" src="../../Skins/Default/Stylesheets/Images/'
        'transparent.gif" height="16" width="17" alt="Closed" data-mc-alt2="Open" />'
    )
    see_also = (
        '<img class="MCHelpControl_Image_Icon" src="../../Skins/Default/Stylesheets/Images/'
        'transparent.gif" height="16" width="16" alt="Related Topics Link Icon" />'
    )
    html = main_topic(  # two of each: real pages carry many drop-downs
        f"<h1>Topic</h1><p>{FILLER}</p>"
        f'<div class="MCDropDown"><a class="MCDropDownHotSpot" href="#x">{icon}'
        "TASK_IMP_GEN.MDB$BATCH (TASK TEMPL)</a><div>Body of the drop-down.</div></div>"
        f'<div class="MCDropDown"><a class="MCDropDownHotSpot" href="#y">{icon}'
        "Second heading</a><div>More.</div></div>"
        f'<p><a class="MCHelpControl" href="#r">{see_also}See Also</a></p>'
        f'<p><a class="MCHelpControl" href="#s">{see_also}Related</a></p>'
        '<p><img src="../img/auth.png" alt="Authority Synchronisation window" /></p>'
    )
    md = extract_document(html, "https://docs.avaloq.com/abs/t.htm", cfg.extract).markdown
    assert "Closed" not in md and "Related Topics" not in md and "transparent.gif" not in md
    assert "[TASK_IMP_GEN.MDB$BATCH (TASK TEMPL)](https://docs.avaloq.com/abs/t.htm#x)" in md
    assert "[Second heading](https://docs.avaloq.com/abs/t.htm#y)" in md
    assert "[See Also](https://docs.avaloq.com/abs/t.htm#r)" in md
    assert "[Related](https://docs.avaloq.com/abs/t.htm#s)" in md
    assert "![Authority Synchronisation window](https://docs.avaloq.com/img/auth.png)" in md


def test_stripping_happens_before_the_content_container_is_chosen(cfg):
    """A container that is big only because of what gets stripped must not win the size
    contest: the stripping runs on the whole document first."""
    noise = "<nav>" + "navigation words " * 40 + "</nav>"
    html = page(
        f'<div id="mc-main-content">{noise}<p>short</p></div><main><p>MAIN {FILLER}</p></main>'
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "MAIN " in md and "navigation words" not in md


def test_magellan_selector_only_matches_the_id_suffix(cfg):
    """`ul[id$=-magellan]` must not swallow ordinary lists."""
    html = main_topic(f"<p>{FILLER}</p><ul id='magellanic'><li>KEEP</li></ul>")
    assert "KEEP" in extract_document(html, "https://d/x.htm", cfg.extract).markdown


# --------------------------------------------------------------------------- #
# extract.py — title and breadcrumbs
# --------------------------------------------------------------------------- #


def test_title_selector_priority(cfg):
    html = page(
        f'<h1>Outer H1</h1><div id="mc-main-content"><h1>Inner H1</h1><p>{FILLER}</p></div>',
        head="<title>Tab title</title>",
    )
    assert extract_document(html, "https://d/x.htm", cfg.extract).title == "Inner H1"

    html2 = page(f"<h1>Outer H1</h1><main><p>{FILLER}</p></main>", head="<title>Tab title</title>")
    assert extract_document(html2, "https://d/x.htm", cfg.extract).title == "Outer H1"

    html3 = page(f"<main><p>{FILLER}</p></main>", head="<title>Tab title</title>")
    assert extract_document(html3, "https://d/x.htm", cfg.extract).title == "Tab title"


def test_blank_title_element_falls_through_to_the_next_selector(cfg):
    html = page(f"<h1>  </h1><main><p>{FILLER}</p></main>", head="<title>Tab title</title>")
    assert extract_document(html, "https://d/x.htm", cfg.extract).title == "Tab title"


def test_title_falls_back_to_the_url(cfg):
    html = main_topic(f"<p>{FILLER}</p>")
    url = "https://docs.avaloq.com/abs/Content/x.htm"
    assert extract_document(html, url, cfg.extract).title == url


def test_breadcrumbs_survive_the_breadcrumb_strip_selector(cfg):
    """`.breadcrumbs` is both the breadcrumb source and a strip selector: order matters."""
    html = page(
        '<div class="breadcrumbs"><a href="/">Home</a><a href="/p/">Payments</a>'
        '<span class="MCBreadcrumbsSelf">SEPA</span><a href="/e/">  </a></div>'
        f"<main><p>{FILLER}</p></main>"
    )
    doc = extract_document(html, "https://d/x.htm", cfg.extract)
    assert doc.breadcrumbs == ["Home", "Payments", "SEPA"]  # blank crumb dropped
    assert "Payments" not in doc.markdown  # ... and removed from the body


def test_breadcrumbs_empty_when_selector_is_disabled(cfg):
    ex = replace(cfg.extract, breadcrumb_selector=None)
    html = page(f'<div class="breadcrumbs"><a href="/">Home</a></div><main><p>{FILLER}</p></main>')
    assert extract_document(html, "https://d/x.htm", ex).breadcrumbs == []


def test_duplicate_h1_dropped_only_when_it_equals_the_title(cfg):
    same = main_topic(f"<h1>Topic</h1><p>{FILLER}</p>")
    assert "# Topic" not in extract_document(same, "https://d/x.htm", cfg.extract).markdown

    other = page(
        f'<div id="mc-main-content"><h2>Topic</h2><h1>Different</h1><p>{FILLER}</p></div>',
        head="<title>Topic</title>",
    )
    doc = extract_document(other, "https://d/x.htm", cfg.extract)
    assert doc.title == "Different"  # h1 beats <title>
    assert "# Different" not in doc.markdown


# --------------------------------------------------------------------------- #
# extract.py — Markdown conversion
# --------------------------------------------------------------------------- #


def test_table_becomes_a_pipe_table(cfg):
    html = main_topic(
        f"<p>{FILLER}</p><table><thead><tr><th>Field</th><th>Type</th></tr></thead>"
        "<tbody><tr><td>id</td><td>number</td></tr></tbody></table>"
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "| Field | Type |" in md and "| --- | --- |" in md and "| id | number |" in md


def test_pre_code_becomes_a_fenced_block(cfg):
    html = main_topic(f"<p>{FILLER}</p><pre><code>select 1\nfrom dual</code></pre>")
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "```\nselect 1\nfrom dual\n```" in md


def test_inline_code_and_underscores_are_not_escaped(cfg):
    html = main_topic(f"<p>{FILLER}</p><p>Use <code>a_b_c</code> now.</p>")
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "`a_b_c`" in md


def test_lists_ordered_unordered_and_nested(cfg):
    html = main_topic(
        f"<p>{FILLER}</p><ol><li>first</li><li>second</li></ol>"
        "<ul><li>outer<ul><li>inner</li></ul></li></ul>"
    )
    md = extract_document(html, "https://d/x.htm", cfg.extract).markdown
    assert "1. first" in md and "2. second" in md
    assert "- outer" in md and "\n  - inner" in md  # `bullets="-"` + indentation


def test_relative_links_and_images_are_absolutised(cfg):
    html = main_topic(
        f"<p>{FILLER}</p>"
        '<p><a href="../ref/states.htm">rel</a> <a href="#frag">frag</a> '
        '<a href="//cdn.example/z.htm">proto</a> <a href="https://other/y">abs</a></p>'
        '<img src="images/pic.png" alt="pic">'
    )
    md = extract_document(html, "https://docs.avaloq.com/abs/topic/page.htm", cfg.extract).markdown
    assert "[rel](https://docs.avaloq.com/abs/ref/states.htm)" in md
    assert "[frag](https://docs.avaloq.com/abs/topic/page.htm#frag)" in md
    assert "[proto](https://cdn.example/z.htm)" in md
    assert "[abs](https://other/y)" in md
    assert "![pic](https://docs.avaloq.com/abs/topic/images/pic.png)" in md


def test_links_outside_the_container_are_not_rewritten(cfg):
    """`_absolutize` only touches the chosen container, which is all that is converted."""
    html = page(f'<div id="mc-main-content"><p>{FILLER}</p></div><p><a href="/z">gone</a></p>')
    assert "gone" not in extract_document(html, "https://d/a/b.htm", cfg.extract).markdown


def test_tidy_markdown_normalises_whitespace():
    out = tidy_markdown("a\r\nb   \n\n\n\n\xa0c\n\n\n")
    assert out == "a\nb\n\n c\n"


def test_summarize_ignores_headings_tables_fences_bullets_and_images():
    md = "# H\n\n| a | b |\n\n```\ncode\n```\n\n- bullet\n\n![img](x)\n\nReal prose here.\n"
    assert summarize(md) == "Real prose here."


def test_summarize_strips_link_targets_and_emphasis():
    md = "See the *[state table](https://d/states.htm)* and `x` field."
    assert summarize(md) == "See the state table and x field."


def test_summarize_returns_empty_when_there_is_no_prose():
    assert summarize("") == ""
    assert summarize("# only a heading\n\n- and a bullet") == ""


def test_summarize_clips_on_a_word_boundary():
    s = summarize("alpha beta gamma delta epsilon zeta", limit=20)
    assert len(s) <= 20 and s.endswith("…") and " " not in s[-2:]


def test_summarize_skips_ordered_lists():
    md = "1. first step\n2. second step\n\nThis paragraph describes the topic.\n"
    assert summarize(md) == "This paragraph describes the topic."


# --------------------------------------------------------------------------- #
# llms.py — slug_for
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://d", "index"),  # no path at all
        ("https://d/", "index"),
        ("https://d/a/b/", "a/b"),  # trailing slash
        ("https://d/A/B.HTML", "a/b"),  # case folded, extension dropped
        ("https://d/a/b.xhtml", "a/b"),
        ("https://d/a/b.aspx", "a/b"),
        ("https://d/a/b.htm#anchor", "a/b"),  # fragment ignored
        ("https://d/a/index.htm", "a"),  # /index collapses
        ("https://d/index.html", "index"),  # ... but not at the root
        ("https://d/a/index/b.htm", "a/index/b"),  # only a trailing /index
        ("https://d/Zahlungs verkehr/x.htm", "zahlungs-verkehr/x"),
        ("https://d/a%20b/c.htm", "a-20b/c"),  # percent escapes are not decoded
        ("https://d/a...b/c.htm", "a-b/c"),  # runs collapse to one dash
        ("https://d/---.htm", "index"),  # nothing left over
    ],
)
def test_slug_for_paths(url, expected):
    assert slug_for(url) == expected


def test_slug_for_unicode_path_is_transliterated_to_dashes():
    slug = slug_for("https://docs.avaloq.com/de/Überweisung.htm")
    assert slug == "de/-berweisung"
    assert slug == slug.lower() and " " not in slug


def test_slug_for_query_adds_a_stable_sha1_suffix():
    a = slug_for("https://d/p.htm?x=1")
    b = slug_for("https://d/p.htm?x=2")
    assert a.startswith("p-") and len(a) == len("p-") + 8
    assert a != b
    assert a == slug_for("https://d/p.htm?x=1#other")  # fragment does not participate
    assert slug_for("https://d/p.htm?x=1") == slug_for("https://d/p.htm?x=1")


def test_slug_for_cannot_escape_the_pages_directory(cfg):
    for url in ("https://d/../../etc/passwd.htm", "https://d/./a/../b.htm", "https://d//abs.htm"):
        slug = slug_for(url)
        assert not slug.startswith("/")
        target = (cfg.output.output_dir / cfg.output.pages_dir / f"{slug}.md").resolve()
        assert target.is_relative_to((cfg.output.output_dir / cfg.output.pages_dir).resolve())


def test_slug_for_caps_long_segments_uniquely():
    """Over-long segments are shortened below the OS file-name limit but stay unique."""
    long_a = slug_for("https://d/" + "a" * 300 + ".htm")
    long_b = slug_for("https://d/" + "a" * 299 + "b.htm")
    assert len(long_a) <= 120 and long_a != long_b
    assert long_a.startswith("a" * 100) and long_a == slug_for("https://d/" + "a" * 300 + ".htm")
    assert slug_for("https://d/" + "a" * 120 + "/b.htm") == "a" * 120 + "/b"  # exact limit kept


# --------------------------------------------------------------------------- #
# llms.py — section_for
# --------------------------------------------------------------------------- #


def _doc(url="https://d/a/b.htm", title="T", crumbs=None, summary="", markdown="body"):
    return Document(
        url=url, title=title, markdown=markdown, breadcrumbs=crumbs or [], summary=summary
    )


def test_section_for_skip_is_case_insensitive_and_drops_question_marks():
    doc = _doc(crumbs=["HOME", "?", "Payments", "SEPA"])
    assert section_for(doc, ("home",), 1) == "Payments"
    assert section_for(doc, ("Home",), 2) == "Payments / SEPA"


def test_section_for_depth_beyond_the_crumb_count_uses_what_is_there():
    assert section_for(_doc(crumbs=["Home", "Payments"]), ("Home",), 5) == "Payments"


def test_section_for_falls_back_to_the_url_when_every_crumb_is_skipped():
    doc = _doc(url="https://d/core-banking/x.htm", crumbs=["Home", "?"])
    assert section_for(doc, ("Home",), 1) == "Core Banking"


def test_section_for_url_fallback_formats_the_first_segment():
    assert section_for(_doc(url="https://d/api_reference/x.htm")) == "Api Reference"
    assert section_for(_doc(url="https://d/abs.htm")) == "Abs"  # extension dropped
    assert section_for(_doc(url="https://d/")) == "Pages"
    assert section_for(_doc(url="https://d/?q=1")) == "Pages"


# --------------------------------------------------------------------------- #
# llms.py — render_page / render_index
# --------------------------------------------------------------------------- #


def test_render_page_header_block():
    doc = _doc(url="https://d/a/b.htm", title="Topic", crumbs=["Home", "Core"], markdown="Body.\n")
    out = render_page(doc, "2026-09-14")
    assert out.splitlines()[:5] == [
        "# Topic",
        "",
        "Source: https://d/a/b.htm",
        "Fetched: 2026-09-14",
        "Path: Home > Core",
    ]
    assert out.endswith("Body.\n")


def test_render_page_omits_the_path_line_without_breadcrumbs():
    assert "Path:" not in render_page(_doc(), "2026-09-14")


def test_render_index_follows_the_llmstxt_shape(cfg):
    entries = [
        (_doc(url="https://d/b/z.htm", title="Zulu", crumbs=["Home", "beta"]), "b/z"),
        (
            _doc(url="https://d/b/a.htm", title="alpha", crumbs=["Home", "beta"], summary="S1"),
            "b/a",
        ),
        (_doc(url="https://d/a/x.htm", title="Xray", crumbs=["Home", "Alpha"]), "a/x"),
    ]
    text = render_index("Name", "Desc", entries, cfg.output, "2026-09-14")
    lines = text.splitlines()
    assert lines[0] == "# Name"
    assert lines[1] == ""
    assert lines[2] == "> Desc"
    assert "Generated 2026-09-14 from 3 pages." in lines[4]
    # H2 sections sorted case-insensitively, items sorted by lower-cased title.
    assert [n for n in lines if n.startswith("## ")] == ["## Alpha", "## beta"]
    items = [n for n in lines if n.startswith("- ")]
    assert items == [
        "- [Xray](pages/a/x.md)",
        "- [alpha](pages/b/a.md): S1",
        "- [Zulu](pages/b/z.md)",
    ]
    assert text.endswith(")\n") and not text.endswith("\n\n")


def test_render_index_without_a_description_has_no_blockquote(cfg):
    text = render_index("Name", "", [(_doc(), "x")], cfg.output, "2026-09-14")
    assert ">" not in text.splitlines()[2]
    assert text.splitlines()[0] == "# Name"


def test_render_index_link_base_and_page_ext(cfg):
    out = replace(
        cfg.output, link_base="https://intranet/docs", pages_dir="md", page_ext=".markdown"
    )
    text = render_index("N", "", [(_doc(), "a/b")], out, "2026-09-14")
    assert "(https://intranet/docs/md/a/b.markdown)" in text

    out2 = replace(out, link_base="https://intranet/docs///")
    assert "(https://intranet/docs/md/a/b.markdown)" in render_index(
        "N", "", [(_doc(), "a/b")], out2, "2026-09-14"
    )


def test_render_index_with_no_entries_is_still_valid(cfg):
    text = render_index("N", "D", [], cfg.output, "2026-09-14")
    assert text.startswith("# N\n\n> D\n")
    assert "from 0 pages" in text and "## " not in text


def test_index_item_stays_on_one_line_for_a_wrapped_h1(cfg):
    html = main_topic(f"<h1>Example terms:\ncategories</h1><p>{FILLER}</p>")
    doc = extract_document(html, "https://d/x.htm", cfg.extract)
    text = render_index("N", "", [(doc, "x")], cfg.output, "2026-09-14")
    item = next(line for line in text.splitlines() if line.startswith("- ["))
    assert doc.title == "Example terms: categories"
    assert item.startswith("- [Example terms: categories](pages/x.md)"), item


# --------------------------------------------------------------------------- #
# llms.py — write_outputs
# --------------------------------------------------------------------------- #


def _pages_dir(cfg):
    return cfg.output.output_dir / cfg.output.pages_dir


def test_write_outputs_writes_index_and_pages(cfg):
    docs = [_doc(url="https://d/a/one.htm", title="One", summary="Sum", markdown="Body one.\n")]
    index = write_outputs(docs, cfg.output, name="N", description="D", when="2026-09-14")
    assert index == cfg.output.output_dir / "llms.txt"
    body = (_pages_dir(cfg) / "a/one.md").read_text(encoding="utf-8")
    assert body.startswith("# One\n\nSource: https://d/a/one.htm\nFetched: 2026-09-14\n")


def test_write_outputs_suffixes_colliding_slugs(cfg):
    """Two different URLs that slugify the same must not overwrite each other."""
    docs = [
        _doc(url="https://d/Core/Orders.htm", title="Upper"),
        _doc(url="https://d/core/orders.htm", title="Lower"),
    ]
    index = write_outputs(docs, cfg.output, name="N", description="", when="2026-09-14")
    written = sorted(p.name for p in (_pages_dir(cfg) / "core").iterdir())
    assert len(written) == 2
    assert "orders.md" in written
    suffixed = [n for n in written if n != "orders.md"][0]
    assert suffixed.startswith("orders-") and len(suffixed) == len("orders-") + 6 + len(".md")
    assert index.read_text(encoding="utf-8").count("- [") == 2


def test_write_outputs_repeats_a_slug_for_the_very_same_url(cfg):
    """Same URL twice: the collision guard deliberately does not suffix, so the index repeats it."""
    docs = [_doc(url="https://d/a.htm", title="First"), _doc(url="https://d/a.htm", title="Second")]
    index = write_outputs(docs, cfg.output, name="N", description="", when="2026-09-14")
    assert sorted(p.name for p in _pages_dir(cfg).iterdir()) == ["a.md"]
    assert index.read_text(encoding="utf-8").count("](pages/a.md)") == 2
    assert (
        (_pages_dir(cfg) / "a.md").read_text(encoding="utf-8").startswith("# Second")
    )  # last writer wins


def test_write_outputs_removes_stale_markdown_only(cfg):
    pages = _pages_dir(cfg)
    (pages / "nested").mkdir(parents=True)
    stale_root = pages / "gone.md"
    stale_nested = pages / "nested" / "gone.md"
    keeper = pages / "notes.txt"
    for p in (stale_root, stale_nested, keeper):
        p.write_text("old", encoding="utf-8")
    outside = cfg.output.output_dir / "keep-me.md"
    outside.write_text("outside", encoding="utf-8")

    write_outputs(
        [_doc(url="https://d/a.htm", title="A")], cfg.output, name="N", description="", when="w"
    )
    assert not stale_root.exists() and not stale_nested.exists()
    assert keeper.read_text(encoding="utf-8") == "old"
    assert outside.read_text(encoding="utf-8") == "outside"
    assert (pages / "a.md").exists()
    assert (pages / "nested").is_dir()  # emptied directories are left behind


def test_stale_cleanup_never_deletes_through_a_symlink(cfg):
    pages = _pages_dir(cfg)
    pages.mkdir(parents=True)
    outside_dir = cfg.output.output_dir.parent / "elsewhere"
    outside_dir.mkdir(parents=True)
    victim = outside_dir / "precious.md"
    victim.write_text("precious", encoding="utf-8")
    (pages / "linked").symlink_to(outside_dir, target_is_directory=True)
    (pages / "alias.md").symlink_to(victim)

    write_outputs(
        [_doc(url="https://d/a.htm", title="A")], cfg.output, name="N", description="", when="w"
    )
    assert victim.read_text(encoding="utf-8") == "precious"  # neither the target ...
    assert (outside_dir / "precious.md").exists()  # ... nor its directory was touched
    assert not (pages / "alias.md").is_symlink()  # the dangling alias itself is cleaned up


def test_write_full_is_optional_and_ordered_like_the_index(cfg):
    docs = [
        _doc(url="https://d/b/z.htm", title="Zulu", crumbs=["Home", "Beta"], markdown="Zbody\n"),
        _doc(url="https://d/a/x.htm", title="Xray", crumbs=["Home", "Alpha"], markdown="Xbody\n"),
    ]
    out_on = replace(cfg.output, write_full=True)
    write_outputs(docs, out_on, name="N", description="D", when="2026-09-14")
    full = (cfg.output.output_dir / "llms-full.txt").read_text(encoding="utf-8")
    assert full.startswith("# N\n\n> D\n")
    assert full.count("\n---\n") == 2
    assert full.index("# Xray") < full.index("# Zulu")  # Alpha section first
    assert "Source: https://d/a/x.htm" in full

    out_off = replace(cfg.output, output_dir=cfg.output.output_dir / "off", write_full=False)
    write_outputs(docs, out_off, name="N", description="D", when="2026-09-14")
    assert (out_off.output_dir / "llms.txt").exists()
    assert not (out_off.output_dir / "llms-full.txt").exists()


def test_write_outputs_uses_skip_crumbs_and_section_depth_from_config(cfg):
    out = replace(cfg.output, skip_crumbs=["Avaloq Documentation"], section_depth=2)
    doc = _doc(url="https://d/x.htm", title="T", crumbs=["Avaloq Documentation", "Core", "Orders"])
    index = write_outputs([doc], out, name="N", description="", when="w")
    assert "## Core / Orders" in index.read_text(encoding="utf-8")


def test_write_outputs_handles_a_very_long_url_path(cfg):
    doc = _doc(url="https://docs.avaloq.com/abs/" + "a" * 300 + ".htm", title="Long")
    index = write_outputs([doc], cfg.output, name="N", description="", when="w")
    assert index.exists()


# --------------------------------------------------------------------------- #
# auth.py — pure helpers (no Playwright needed)
# --------------------------------------------------------------------------- #


def test_is_auth_redirect_matches_configured_markers(cfg):
    assert cfg.auth.auth_host_markers == [
        "cloudflareaccess.com",
        "auth.service.avaloq.com",
        "/cdn-cgi/access/",
    ]
    assert is_auth_redirect("https://avaloq-common.cloudflareaccess.com/cdn-cgi/access/login", cfg)
    assert is_auth_redirect("https://auth.service.avaloq.com/realms/MDMNoSelfRegRealm/auth", cfg)
    assert not is_auth_redirect("https://docs.avaloq.com/abs/ABS_webhelp.htm", cfg)


def test_is_auth_redirect_with_no_markers_is_always_false(cfg):
    empty = replace(cfg, auth=replace(cfg.auth, auth_host_markers=[]))
    assert not is_auth_redirect("https://avaloq-common.cloudflareaccess.com/x", empty)


def test_is_auth_redirect_matches_anywhere_in_the_url(cfg):
    """Substring test, not a host test — it errs towards 'not logged in', which is safe."""
    assert is_auth_redirect("https://docs.avaloq.com/x?from=cloudflareaccess.com", cfg)


def test_on_site_requires_the_base_url_and_no_auth_marker(cfg):
    assert on_site("https://docs.avaloq.com/abs/Content/Topic.htm", cfg)
    assert on_site("https://docs.avaloq.com", cfg)
    assert not on_site("https://auth.service.avaloq.com/realms/x", cfg)
    assert not on_site("http://docs.avaloq.com/abs/", cfg)  # scheme-sensitive
    assert not on_site("https://DOCS.avaloq.com/abs/", cfg)  # case-sensitive
    assert not on_site("https://docs.avaloq.com/cdn-cgi/access/login?cloudflareaccess.com", cfg)
    # The Access callback lives on the docs host but is still part of the login chain
    # (seen 2026-09-25: trusting it raced the session cookie and failed the re-login).
    assert not on_site("https://docs.avaloq.com/cdn-cgi/access/authorized?nonce=1&state=2", cfg)
    assert is_auth_redirect("https://docs.avaloq.com/cdn-cgi/access/authorized?nonce=1", cfg)


def test_on_site_rejects_a_look_alike_host(cfg):
    assert not on_site("https://docs.avaloq.com.evil.example/abs/", cfg)


# --------------------------------------------------------------------------- #
# cli.py — the `build` subcommand
# --------------------------------------------------------------------------- #


@pytest.fixture
def build(cfg, monkeypatch):
    """`main(["build"])` against a hand-made state.json + data/raw under tmp_path."""
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)

    class Harness:
        config = cfg

        def raw(self, name, html):
            cfg.paths.raw_dir.mkdir(parents=True, exist_ok=True)
            path = cfg.paths.raw_dir / name
            path.write_text(html, encoding="utf-8")
            return path.relative_to(cfg.root).as_posix()

        def state(self, pages, last_run=None):
            cfg.paths.state_file.parent.mkdir(parents=True, exist_ok=True)
            cfg.paths.state_file.write_text(
                json.dumps({"last_run": last_run, "roots": {}, "pages": pages}), encoding="utf-8"
            )

        def run(self):
            return cli.main(["build"])

        @property
        def index(self):
            return cfg.output.output_dir / "llms.txt"

        def page(self, slug):
            return (cfg.output.output_dir / cfg.output.pages_dir / f"{slug}.md").read_text(
                encoding="utf-8"
            )

    return Harness()


TOPIC = main_topic("<h1>Order Management</h1><p>Orders are captured and routed to venues.</p>")


def test_build_without_state_file_fails(build, capsys):
    assert build.run() == cli.EXIT_ERROR
    assert "No crawl state" in capsys.readouterr().err
    assert not build.index.exists()


def test_build_with_an_empty_page_map_fails(build, capsys):
    build.state({})
    assert build.run() == cli.EXIT_ERROR
    assert "run `crawl` first" in capsys.readouterr().err


def test_build_skips_entries_without_a_raw_path(build):
    build.state({"https://d/a.htm": {"final_url": "https://d/a.htm"}})
    assert build.run() == cli.EXIT_OK
    assert "from 0 pages" in build.index.read_text(encoding="utf-8")


def test_build_warns_about_a_missing_raw_file(build, capsys):
    build.state(
        {
            "https://d/gone.htm": {"raw_path": "data/raw/gone.html"},
            "https://d/ok.htm": {"raw_path": build.raw("ok.html", TOPIC)},
        }
    )
    assert build.run() == cli.EXIT_OK
    err = capsys.readouterr().err
    assert "raw file missing for https://d/gone.htm" in err
    assert "from 1 pages" in build.index.read_text(encoding="utf-8")


def test_build_skips_pages_that_extract_to_nothing(build):
    build.state(
        {
            "https://d/blank.htm": {
                "raw_path": build.raw("blank.html", "<html><body></body></html>")
            },
            "https://d/ok.htm": {"raw_path": build.raw("ok.html", TOPIC)},
        }
    )
    assert build.run() == cli.EXIT_OK
    assert "from 1 pages" in build.index.read_text(encoding="utf-8")


def test_build_dedupes_on_final_url(build):
    """Two crawl URLs that redirected to the same page yield one output page."""
    build.state(
        {
            "https://d/a.htm?TocPath=x": {
                "raw_path": build.raw("a.html", main_topic("<h1>Alpha</h1><p>Alpha body.</p>")),
                "final_url": "https://d/a.htm",
            },
            "https://d/b.htm": {
                "raw_path": build.raw("b.html", main_topic("<h1>Bravo</h1><p>Bravo body.</p>")),
                "final_url": "https://d/a.htm",
            },
        }
    )
    assert build.run() == cli.EXIT_OK
    text = build.index.read_text(encoding="utf-8")
    assert text.count("- [") == 1
    assert "- [Alpha]" in text  # sorted() over the state keys picks the first one
    assert "Source: https://d/a.htm\n" in build.page("a")


def test_build_uses_final_url_for_slug_and_source(build):
    build.state(
        {
            "https://d/old/a.htm": {
                "raw_path": build.raw("a.html", TOPIC),
                "final_url": "https://d/new/a.htm",
            }
        }
    )
    assert build.run() == cli.EXIT_OK
    assert "Source: https://d/new/a.htm" in build.page("new/a")


def test_build_falls_back_to_toc_path_for_breadcrumbs(build):
    build.state(
        {
            "https://d/a.htm": {
                "raw_path": build.raw("a.html", TOPIC),
                "toc_path": ["Avaloq Documentation", "Payments", "SEPA"],
            }
        }
    )
    assert build.run() == cli.EXIT_OK
    assert "Path: Avaloq Documentation > Payments > SEPA" in build.page("a")
    assert "## Payments" in build.index.read_text(encoding="utf-8")  # skip_crumbs applied


def test_build_prefers_html_breadcrumbs_over_toc_path(build):
    html = page(
        '<div class="breadcrumbs"><a href="/">Home</a><a href="/c/">Core</a></div>'
        + main_topic(f"<h1>T</h1><p>{FILLER}</p>")
    )
    build.state(
        {"https://d/a.htm": {"raw_path": build.raw("a.html", html), "toc_path": ["X", "Y"]}}
    )
    assert build.run() == cli.EXIT_OK
    assert "Path: Home > Core" in build.page("a")


def test_build_falls_back_to_toc_title_only_when_the_title_is_the_url(build):
    untitled = main_topic(f"<p>{FILLER}</p>")
    build.state(
        {
            "https://d/a.htm": {"raw_path": build.raw("a.html", untitled), "toc_title": "From TOC"},
            "https://d/b.htm": {"raw_path": build.raw("b.html", TOPIC), "toc_title": "Unused"},
        }
    )
    assert build.run() == cli.EXIT_OK
    text = build.index.read_text(encoding="utf-8")
    assert "- [From TOC](pages/a.md)" in text
    assert "- [Order Management](pages/b.md)" in text
    assert "Unused" not in text


def test_build_keeps_the_url_title_when_there_is_no_toc_title(build):
    build.state(
        {"https://d/a.htm": {"raw_path": build.raw("a.html", main_topic(f"<p>{FILLER}</p>"))}}
    )
    assert build.run() == cli.EXIT_OK
    assert "- [https://d/a.htm](pages/a.md)" in build.index.read_text(encoding="utf-8")


def test_build_dates_the_index_from_state_last_run(build):
    build.state(
        {"https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC)}},
        last_run="2026-09-14T23:30:00+00:00",
    )
    assert build.run() == cli.EXIT_OK
    assert "Generated 2026-09-14 from 1 pages" in build.index.read_text(encoding="utf-8")
    assert "Fetched: 2026-09-14" in build.page("a")


def test_build_dates_the_index_from_today_without_last_run(build):
    build.state({"https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC)}})
    assert build.run() == cli.EXIT_OK
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    assert f"Generated {today} from 1 pages" in build.index.read_text(encoding="utf-8")


def test_build_prints_the_index_path_and_writes_no_full_file_by_default(build, capsys):
    build.state(
        {"https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC)}}, last_run="2026-09-14"
    )
    assert build.run() == cli.EXIT_OK
    assert capsys.readouterr().out.strip() == str(build.index)
    # the shipped config has write_full off since 2026-09-30
    assert not (build.config.output.output_dir / "llms-full.txt").exists()


# --- decisions D2/D3 of 2026-09-30: configured scope, folded breadcrumb names -----------------


def test_build_leaves_out_pages_of_a_root_no_longer_configured(build):
    kept_root = build.config.flare.roots[0]
    build.state(
        {
            "https://d/kept.htm": {"raw_path": build.raw("k.html", TOPIC), "root": kept_root},
            "https://d/seed.htm": {"raw_path": build.raw("s.html", TOPIC)},  # no root: in scope
            "https://d/gone.htm": {
                "raw_path": build.raw("g.html", TOPIC),
                "root": "https://docs.avaloq.com/glossary/Glossary.htm",
                "toc_path": ["A"],
            },
        }
    )
    assert build.run() == cli.EXIT_OK
    index = build.index.read_text(encoding="utf-8")
    assert "kept" in index and "seed" in index and "gone" not in index and "## A" not in index
    pages = build.config.output.output_dir / build.config.output.pages_dir
    assert not (pages / "gone.md").exists()
    # nothing is deleted from the manifest or the raw store: re-adding the root needs no crawl
    assert "gone.htm" in build.config.paths.state_file.read_text(encoding="utf-8")
    assert (build.config.paths.raw_dir / "g.html").exists()


def test_build_removes_the_page_file_of_a_root_dropped_later(build):
    root = build.config.flare.roots[0]
    raw = build.raw("g.html", TOPIC)
    kept = {"raw_path": raw, "root": root}  # a page of a root that stays configured
    build.state({"https://d/gone.htm": {"raw_path": raw, "root": root}, "https://d/k.htm": kept})
    assert build.run() == cli.EXIT_OK
    pages = build.config.output.output_dir / build.config.output.pages_dir
    assert (pages / "gone.md").exists()
    gone = {"raw_path": raw, "root": "https://docs.avaloq.com/glossary/Glossary.htm"}
    build.state({"https://d/gone.htm": gone, "https://d/k.htm": kept})
    assert build.run() == cli.EXIT_OK
    assert not (pages / "gone.md").exists() and (pages / "k.md").exists()


def test_build_folds_invisible_characters_in_breadcrumbs_and_toc_title(build):
    build.state(
        {
            "https://d/a.htm": {
                "raw_path": build.raw("a.html", main_topic("<p>Body text of the topic.</p>")),
                "toc_path": ["Lending &\u00a0Credit", "Mortgages\u200b", "\u200b"],
                "toc_title": "Loan\u00a0types",
            }
        }
    )
    assert build.run() == cli.EXIT_OK
    page = build.page("a")
    assert "Path: Lending & Credit > Mortgages\n" in page
    index = build.index.read_text(encoding="utf-8")
    assert "## Lending & Credit\n" in index and "\u00a0" not in index and "\u200b" not in index


def _use(monkeypatch, build, **flare):
    """Run `build` with the flare settings replaced (the harness paths stay the same)."""
    cfg2 = replace(build.config, flare=replace(build.config.flare, **flare))
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg2)
    return cfg2


PDF_PAGES = {
    "https://d/kept.htm": ("k.html", {"toc_path": ["Payments"]}),
    "https://d/stub.htm": ("s.html", {"toc_path": ["PDF Documentation", "PDF\u00a0Archive"]}),
    "https://d/landing.htm": ("l.html", {"toc_path": [], "toc_title": "PDF Documentation"}),
}


def _pdf_state(build):
    build.state(
        {
            url: {"raw_path": build.raw(name, TOPIC), **meta}
            for url, (name, meta) in PDF_PAGES.items()
        }
    )


def test_build_leaves_out_excluded_sections_and_keeps_their_data(build, monkeypatch, capsys):
    _use(monkeypatch, build, exclude_sections=["PDF Documentation"])
    _pdf_state(build)
    assert build.run() == cli.EXIT_OK
    index = build.index.read_text(encoding="utf-8")
    assert "kept" in index and "stub" not in index and "landing" not in index
    assert "PDF Documentation" not in index
    err = capsys.readouterr().err
    assert "Left out 2 pages in excluded sections ['pdf documentation']" in err
    assert (build.config.paths.raw_dir / "s.html").exists()
    assert "stub.htm" in build.config.paths.state_file.read_text(encoding="utf-8")


def test_build_with_an_empty_exclusion_list_leaves_nothing_out(build, monkeypatch, capsys):
    _use(monkeypatch, build, exclude_sections=[])
    _pdf_state(build)
    assert build.run() == cli.EXIT_OK
    index = build.index.read_text(encoding="utf-8")
    assert "kept" in index and "stub" in index and "landing" in index
    assert "Left out" not in capsys.readouterr().err


def test_build_matches_exclusions_like_a_section_filter(build, monkeypatch):
    """Case, spacing, a no-break space in the manifest, and the `A > B` path form."""
    _use(monkeypatch, build, exclude_sections=["  pdf DOCUMENTATION >  pdf archive "])
    _pdf_state(build)
    assert build.run() == cli.EXIT_OK
    index = build.index.read_text(encoding="utf-8")
    # only the page under that two-level path goes; the landing page is not below "PDF Archive"
    assert "stub" not in index and "landing" in index and "kept" in index


def test_build_rejects_an_invalid_exclusion_before_touching_the_output(build, monkeypatch, capsys):
    _use(monkeypatch, build, exclude_sections=["Payments > \u200b"])
    _pdf_state(build)
    assert build.run() == cli.EXIT_ERROR
    assert "invalid section filter" in capsys.readouterr().err
    assert not build.index.exists()


def test_build_refuses_to_empty_the_output_when_the_config_leaves_out_every_page(
    build, monkeypatch, capsys
):
    _pdf_state(build)
    _use(monkeypatch, build, exclude_sections=[])
    assert build.run() == cli.EXIT_OK
    pages = build.config.output.output_dir / build.config.output.pages_dir
    before = sorted(p.name for p in pages.rglob("*.md"))
    index_before = build.index.read_text(encoding="utf-8")
    assert len(before) == 3

    # every page now belongs to a root that is not configured
    other = {"root": "https://docs.avaloq.com/other/Root.htm"}
    build.state(
        {url: {"raw_path": f"data/raw/{name}", **other} for url, (name, _m) in PDF_PAGES.items()}
    )
    assert build.run() == cli.EXIT_ERROR
    assert "Nothing to build" in capsys.readouterr().err
    assert sorted(p.name for p in pages.rglob("*.md")) == before  # nothing was deleted
    assert build.index.read_text(encoding="utf-8") == index_before


def test_build_keeps_pages_whose_root_is_spelled_differently_in_the_config(build):
    root = build.config.flare.roots[0]
    build.state({"https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC), "root": root + "/"}})
    assert build.run() == cli.EXIT_OK
    assert "from 1 pages" in build.index.read_text(encoding="utf-8")


def test_build_reports_an_output_it_must_not_write_into(build, monkeypatch, capsys, tmp_path):
    cfg2 = replace(build.config, output=replace(build.config.output, index_max_entries=1))
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg2)
    build.state(
        {
            "https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC), "toc_path": ["Alpha"]},
            "https://d/b.htm": {"raw_path": build.raw("b.html", TOPIC), "toc_path": ["Beta"]},
        }
    )
    out = cfg2.output.output_dir
    out.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "llms.txt").write_text("PRECIOUS", encoding="utf-8")
    (out / "alpha").symlink_to(outside, target_is_directory=True)
    assert build.run() == cli.EXIT_ERROR
    assert "symbolic link" in capsys.readouterr().err
    assert (outside / "llms.txt").read_text(encoding="utf-8") == "PRECIOUS"
    assert not (out / cfg2.output.pages_dir).exists()  # nothing at all was written


# --- second review round, 2026-09-30 ----------------------------------------------------------


def test_build_refuses_to_empty_the_output_even_when_a_page_without_a_root_remains(
    build, monkeypatch, capsys
):
    """The manifest always holds the site seed page, which belongs to no root."""
    root = build.config.flare.roots[0]
    pages = {
        "https://d/": {"raw_path": build.raw("seed.html", TOPIC)},
        "https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC), "root": root},
        "https://d/b.htm": {"raw_path": build.raw("b.html", TOPIC), "root": root},
    }
    build.state(pages)
    assert build.run() == cli.EXIT_OK
    out_pages = build.config.output.output_dir / build.config.output.pages_dir
    before = sorted(p.name for p in out_pages.rglob("*.md"))
    assert len(before) == 3

    _use(monkeypatch, build, roots=["https://docs.avaloq.com/typo/Root.htm"])
    assert build.run() == cli.EXIT_ERROR
    assert "Nothing to build" in capsys.readouterr().err
    assert sorted(p.name for p in out_pages.rglob("*.md")) == before

    _use(monkeypatch, build, roots=[root], exclude_sections=[])  # a correct config builds again
    assert build.run() == cli.EXIT_OK


def test_build_without_any_rooted_page_in_the_manifest_is_not_an_error(build, monkeypatch):
    """A link-only crawl (no Flare roots) has nothing the guard should protect."""
    _use(monkeypatch, build, roots=[])
    build.state({"https://d/a.htm": {"raw_path": build.raw("a.html", TOPIC)}})
    assert build.run() == cli.EXIT_OK


def test_build_keeps_a_page_that_is_also_listed_outside_the_excluded_section(build, monkeypatch):
    _use(monkeypatch, build, exclude_sections=["Legacy"])
    build.state(
        {
            "https://d/one.htm": {
                "raw_path": build.raw("one.html", TOPIC),
                "toc_path": ["Home", "Legacy"],
                "toc_title": "One",
                "toc_alt": [[["Home", "Guide"], "One"]],
            },
            "https://d/two.htm": {
                "raw_path": build.raw("two.html", TOPIC),
                "toc_path": ["Home", "Legacy"],
                "toc_title": "Two",
                "toc_alt": [[["Home", "Legacy", "Old"], "Two"]],
            },
        }
    )
    assert build.run() == cli.EXIT_OK
    index = build.index.read_text(encoding="utf-8")
    assert "one" in index and "two" not in index
    assert "Path: Home > Guide\n" in build.page("one")  # shown under the position that is wanted


def test_build_survives_a_root_value_that_is_not_a_string(build):
    build.state(
        {
            "https://d/a.htm": {
                "raw_path": build.raw("a.html", TOPIC),
                "root": build.config.flare.roots[0],
            },
            "https://d/b.htm": {"raw_path": build.raw("b.html", TOPIC), "root": 123},
        }
    )
    assert build.run() == cli.EXIT_OK  # no crash; the page with the garbage root is left out
    assert "from 1 pages" in build.index.read_text(encoding="utf-8")
