"""Offline tests for the search index and the `search` / `index` commands."""

import contextlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import conftest
import pytest

from avaloqdoc import cli, search
from avaloqdoc.clean import clean_targets
from avaloqdoc.config import ConfigError, load_config
from avaloqdoc.extract import Document
from avaloqdoc.llms import OutputError, render_page, write_outputs
from avaloqdoc.search import (
    SearchError,
    SearchIndex,
    build_index,
    check_index_target,
    eval_report,
    evaluate,
    hit_rates,
    is_search_index,
    load_golden,
    match_expression,
    parse_page,
    plain_text,
    query_words,
    remove_index,
)

ROOT = Path(__file__).resolve().parent.parent

needs_permissions = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason=conftest.NEEDS_PERMISSIONS,
)
# Some tests replace or delete an index that is open, as another process can on macOS and
# Linux; the tool's guards against that are what they test. Windows refuses both for any
# open file, so the situation cannot arise there, and neither under the imitation of that
# rule (`windows_file_rules` in conftest.py).
needs_open_files_to_be_deletable = pytest.mark.skipif(
    sys.platform == "win32" or conftest.switched(conftest.WINDOWS_FILES),
    reason=conftest.OPEN_FILE_RULE,
)


def doc(name, title, body, crumbs=()):
    return Document(
        url=f"https://docs.avaloq.com/abs/{name}.htm",
        title=title,
        markdown=body + "\n",
        breadcrumbs=list(crumbs),
    )


DOCS = [
    doc(
        "aml/base_parameter_avq-aml_prn",
        "Base parameter: avq.aml_prn",
        "This base parameter configures the AML consolidator. Set `avq.aml_prn.form_id`.",
        ("Compliance & Legal Reporting", "Compliance", "Customizing AML"),
    ),
    doc(
        "aml/concepts",
        "AML concepts",
        "The consolidator gathers data. Parts avq and prn and aml are mentioned apart. "
        "The parameter avq.aml_prn is used once.",
        ("Compliance & Legal Reporting", "Compliance", "Customizing AML"),
    ),
    doc(
        "abrs/prevent_endless_loops",
        "Prevent Endless Loops",
        "Every loop needs an exit condition so that it cannot run forever.",
        ("ABR/S", "Customization guidelines"),
    ),
    doc(
        "abrs/pre_processor",
        "Pre-Processor",
        "The pre-processor runs before the script is compiled. It mentions a loop once.",
        ("ABR/S", "Customization guidelines"),
    ),
    doc(
        "payments/orders",
        "Payment orders",
        "A payment order is booked. See the endless list of order types.",
        ("Payments", "Payment Processing"),
    ),
    doc("home", "Documentation home", "Welcome to the documentation."),
]


@pytest.fixture
def built(cfg):
    """An output directory with the pages of DOCS and their search index."""
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    build_index(cfg.output, cfg.search)
    return cfg


def files(result):
    return [hit.file for hit in result.hits]


def find(cfg, query, **kwargs):
    with SearchIndex(cfg.output, cfg.search) as index:
        return index.search(query, **kwargs)


# --------------------------------------------------------------------------- page files


def test_parse_page_reads_what_render_page_writes():
    d = doc("x", "A title", "First line.\n\nSecond paragraph.", ("Payments", "SEPA"))
    assert parse_page(render_page(d, "2026-09-30")) == (
        "A title",
        "https://docs.avaloq.com/abs/x.htm",
        "Payments > SEPA",
        "First line.\n\nSecond paragraph.\n",
    )


def test_parse_page_without_breadcrumbs_keeps_a_body_that_starts_like_a_header():
    d = doc("x", "T", "Path: this is body text, not a breadcrumb")
    title, url, path, body = parse_page(render_page(d, "2026-09-30"))
    assert path == ""
    assert body.startswith("Path: this is body text")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "just text",
        "# Title\n\nno source line\nFetched: x\n\nbody",
        "# Title\nSource: u\nFetched: x\n\nbody",
        "# Title\n\nSource: u\nnot fetched\n\nbody",
        "# Title\n\nSource: u\nFetched: x\nbody without a blank line",
        "Title\n\nSource: u\nFetched: x\n\nbody",
    ],
)
def test_parse_page_rejects_a_file_that_is_not_a_page(text):
    assert parse_page(text) is None


def test_plain_text_drops_link_targets_and_keeps_the_link_text():
    md = (
        "See [Sources for tests](https://docs.avaloq.com/abs/ATF/Test_sources.htm) and "
        '[titled](https://d/x.htm "A title"), mail [us](mailto:a@b.c).'
    )
    assert plain_text(md) == "See Sources for tests and titled A title, mail us."


def test_plain_text_handles_images_nested_links_and_parentheses_in_a_target():
    md = (
        "![diagram](https://d/img/a.png) "
        "[![icon](https://d/i.png)](https://d/page.htm) "
        "[wiki](https://d/Foo_(bar).htm) end"
    )
    assert plain_text(md) == "diagram icon wiki end"


def test_plain_text_leaves_code_that_only_looks_like_a_link():
    md = "```\nvalue := list[i](x);\nurl[1](arg)\nhandlers[i](key: value)\nf[x](a:=b)\n```"
    assert plain_text(md) == md


@pytest.mark.parametrize(
    ("md", "text"),
    [
        # brackets inside the link text (Cloudflare's protected mail addresses, identifiers)
        (
            "mail [[email protected]](https://d/cdn-cgi/l/email-protection#fb88) now",
            "mail [email protected] now",
        ),
        (
            "see [MBA$[META_TYP]_DDIC](https://d/abs/Order_Validation.htm).",
            "see MBA$[META_TYP]_DDIC.",
        ),
        # blanks and parentheses in the target
        ("the [JBOSS API](https://d/APIs/API JBOSS.htm) is", "the JBOSS API is"),
        ("[List](https://d/Task List (Task ID 66).htm) (kept)", "List (kept)"),
        ("[a](https://d/x.htm#(Optiona2). Next (kept)", "a. Next (kept)"),
        ("[Window (Details)](https://d/S.htm#_Window_(Commutat). End", "Window (Details). End"),
        # line breaks in the link text: a link around a heading or a video fallback
        (
            "[Closed\n\n## Create a request](https://d/Examples.htm)\n\nRun",
            "Closed\n\n## Create a request\n\nRun",
        ),
        ("[\nNo video support.\n](https://d/video/SRM.mp4)", "No video support."),
        ('[go](javascript:executeCommand("x.y")) on', "go on"),
        ("[two](http://a/1) and [links](https://b/2 3) here", "two and links here"),
    ],
)
def test_plain_text_drops_the_target_of_every_link_shape_in_the_corpus(md, text):
    assert plain_text(md) == text


def test_plain_text_keeps_the_title_of_a_link_unless_it_repeats_the_text():
    md = (
        '![](https://d/a.png "Authority Synchronisation window") then '
        '[same](https://d/b.htm "same") and [go](https://d/c d.htm "Elsewhere") end'
    )
    assert plain_text(md) == "Authority Synchronisation window then same and go Elsewhere end"


def test_plain_text_leaves_a_fenced_code_block_exactly_as_it_is():
    code = "```md\nSee [x](https://example.com/a b).\n<table>\n![i](https://d/i.png)\n```"
    md = f"Before [a](https://d/a.htm).\n\n{code}\n\nAfter [b](https://d/b.htm)."
    assert plain_text(md) == f"Before a.\n\n{code}\n\nAfter b."
    unclosed = "text [a](https://d/a.htm)\n```\n[kept](https://d/k.htm)"
    assert plain_text(unclosed) == "text a\n```\n[kept](https://d/k.htm)"


def test_backticks_after_a_backtick_fence_make_the_line_no_fence():
    # The converter writes such lines for nested <pre> elements; CommonMark reads them as text.
    md = "```` ```\n[a](https://d/a.htm)\n<table>\n``` ````\nend"
    assert plain_text(md) == "```` ```\na\n``` ````\nend"


def test_a_fence_line_with_an_info_string_does_not_close_a_fence():
    md = "```\n```json\n<tr>\n```\n<td>"
    assert plain_text(md) == "```\n```json\n<tr>\n```"
    assert plain_text("~~~\n~~~ x\n<tr>\n~~~\n<td>") == "~~~\n~~~ x\n<tr>\n~~~"


def test_plain_text_treats_unusual_line_separators_as_text():
    md = "one\u2028<table>\x0ctwo\x85[a](https://d/a.htm)"
    assert plain_text(md) == "one\u2028<table>\x0ctwo\x85a"


def _cpu_seconds(work, argument):
    import time

    started = time.process_time()
    work(argument)
    return time.process_time() - started


def assert_the_time_grows_with_the_size(work, make):
    """`work(make(n))` may take four times as long for four times the `n`, not sixteen times.

    Measured as a ratio, so that the speed of the machine does not matter, and in processor
    time, so that other processes do not: under load the elapsed time of a run of a few
    milliseconds says nothing. The size is raised until a run is long enough for the clock.
    """

    def best(n):
        argument = make(n)
        return min(_cpu_seconds(work, argument) for _ in range(2))

    seen = []
    for _ in range(2):  # a single slow run (a collection of garbage) gets a second chance
        n = 500
        small = best(n)
        while small < 0.01 and n < 2_000_000:
            n *= 4
            small = best(n)
        large = best(4 * n)
        if large < small * 9:
            return
        seen.append((n, small, large))
    raise AssertionError(f"four times the size took more than nine times as long: {seen}")


NEST8 = "[" * 8 + "x" + "](http://u)" * 8  # links nested as deep as they are still links


@pytest.mark.parametrize(
    "shape",
    [
        lambda n: "[a](http://" * n,  # targets that never close
        lambda n: "[\\" * n,  # an open bracket and a backslash
        lambda n: "see \\[opt\\] x\n" * n,  # escaped brackets, line after line
        lambda n: "[" * n,
        lambda n: "[a]" * n,
        lambda n: "[[a](" * n,
        lambda n: "![" * n,
        lambda n: "[a](https://d/x (y" * n,
        lambda n: "](https://d/a)" * n,
        lambda n: "](http://(" * n,  # parentheses in a target that never close
        lambda n: "[x](https://d/a) " * n,  # real links, many of them
        lambda n: "[a](http://x/[y](http://z)) " * n,  # links in the target of a link
        lambda n: ("[x](http://a(" + "b" * 3000 + ")) ") * (n // 100 + 1),  # targets too long
        lambda n: "[" * n + NEST8 * n + "](http://u)" * n,  # pairs around links nested too deep
        lambda n: ("[" + NEST8 + "](http://u)") * n,  # nested too deep, one after the other
    ],
)
def test_plain_text_takes_time_in_proportion_to_the_length_of_the_text(shape):
    assert_the_time_grows_with_the_size(plain_text, shape)


def test_a_target_of_blanks_or_quotes_is_searched_for_its_title_in_one_pass():
    assert_the_time_grows_with_the_size(search._LINK_TITLE.search, lambda n: " " * n)
    assert_the_time_grows_with_the_size(search._LINK_TITLE.search, lambda n: ' "a' * n)


def test_deep_nesting_is_neither_a_crash_nor_a_link():
    deep = "[" * 3000 + "x" + "](https://d/a)" * 3000
    text = plain_text(deep)  # no RecursionError
    assert text.count("](https://d/a)") == 3000 - 8  # the eight innermost are links
    assert plain_text("[a [b [c](https://d/c) d](https://d/b) e](https://d/a)") == "a b c d e"


def test_the_alt_text_of_an_image_does_not_run_into_the_next_word():
    # Flare writes its expand/collapse headings like this; "ClosedTASK_IMP_GEN" finds nothing.
    md = (
        "[![Closed](https://d/transparent.gif)TASK_IMP_GEN.MDB$BATCH (TASK TEMPL)](https://d/t.htm)"
    )
    assert plain_text(md) == "Closed TASK_IMP_GEN.MDB$BATCH (TASK TEMPL)"
    assert plain_text("word![icon](https://d/i.png)word") == "word icon word"
    assert plain_text("See ![icon](https://d/i.png).") == "See icon."
    assert plain_text("a ![one](https://d/1.png) ![two](https://d/2.png) b") == "a one two b"
    assert plain_text("x![](https://d/empty.png)y") == "x y"  # an image stood between them
    assert plain_text("$ID![icon](https://d/i.png)#tag") == "$ID icon #tag"
    # a link that is only an image, then a link that is only text (Flare's drop-down heading)
    md = "[![Closed](https://d/t.gif)](https://d/a.htm)[Checking the portal](https://d/a.htm)"
    assert plain_text(md) == "Closed Checking the portal"
    assert plain_text("[x ![i](https://d/i.png)](https://d/a.htm)y") == "x i y"
    assert plain_text("word[![i](https://d/i.png) x](https://d/a.htm)") == "word i x"
    assert plain_text("[![i](https://d/i.png) x](https://d/a.htm)y") == "i xy"


def test_an_identifier_after_an_image_is_found(cfg):
    md = "[![Closed](https://d/transparent.gif)connector-blueprint-schema.json](https://d/c.htm)"
    write_outputs([doc("c", "Blueprints", md)], cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    assert files(find(cfg, "connector-blueprint-schema.json")) == ["pages/abs/c.md"]
    assert find(cfg, "closedconnector").hits == []


def test_an_escaped_bracket_does_not_start_a_link():
    assert plain_text(r"see \[opt](https://d/a.htm) here") == r"see \[opt](https://d/a.htm) here"
    assert plain_text(r"[a \[b\] c](https://d/a.htm)") == r"a \[b\] c"
    assert plain_text(r"\\[real](https://d/a.htm)") == r"\\real"


def test_a_link_title_may_hold_escaped_quotes():
    md = r'![Price list](https://d/a.png "The \"is final\" box is ticked")'
    assert plain_text(md) == 'Price list The "is final" box is ticked'


def test_brackets_in_the_target_of_a_link_are_not_read_as_links():
    # each of these gave a part of the text twice, or a part of the target as text
    assert plain_text("[a](http://x/[y](http://z)) tail") == "a tail"
    assert plain_text("[p [a](http://x/](http://z)) tail") == "[p a tail"
    assert plain_text('[a](http://x "[t](http://q)") tail') == "a [t](http://q) tail"
    assert plain_text("[a](http://x/[[[) [b](http://y/]]]) end") == "a b end"


def test_a_link_at_the_very_start_is_not_an_image_because_the_text_ends_with_one_mark():
    assert search._strip_links("[x](http://y) wow!") == "x wow!"
    assert search._strip_links("![x](http://y)z") == "x z"


def test_an_escaped_exclamation_mark_does_not_make_an_image():
    assert plain_text(r"\![x](http://y) tail") == r"\!x tail"
    assert plain_text(r"word\![x](http://y)z") == r"word\!xz"  # a link: no blank around it
    assert plain_text(r"\\![x](http://y)z") == r"\\x z"  # an escaped backslash, then an image


def test_a_link_title_leaves_the_blanks_at_the_edges_of_the_link_text():
    assert search._strip_links('a [ b ](http://x "t") c') == "a  b  t c"
    assert search._strip_links('[\nline\n](http://x "t")') == "\nline\n t"
    assert search._strip_links('[same ](http://x "same")') == "same "
    assert search._strip_links('x[ ](http://x "t")y') == "x t y"  # the title is all it says


def test_the_title_of_a_link_does_not_run_into_the_next_word():
    assert plain_text('[go](https://d/c.htm "Elsewhere")next') == "go Elsewhere next"
    assert plain_text('[x ![i](https://d/i.png)](https://d/a.htm "T")y') == "x i T y"
    assert plain_text('[go](https://d/c.htm "Elsewhere"). Next') == "go Elsewhere. Next"


def test_an_image_without_alt_text_keeps_the_words_around_it_apart():
    # Two real pages say "you see a![](.../hamburger-icon.png)icon", which was indexed as "aicon".
    assert plain_text("you see a![](https://d/i.png)icon in") == "you see a icon in"
    assert plain_text("b[![](https://d/e.png)c](https://d/a.htm)d") == "b cd"
    assert plain_text("b[](https://d/a.htm)d") == "b d"  # a link that shows nothing, likewise
    assert plain_text("a ![](https://d/e.png) b") == "a  b"  # no blank where none is needed
    md = 'x[![](https://d/e.png)![](https://d/f.png "t")(](https://d/a.htm)'
    assert plain_text(md) == "x t("


def test_only_a_bare_fence_line_closes_a_fence():
    code = "```markdown\n- ```\n<table>\n[x](https://d/x.htm)\n    ```\n```"
    assert plain_text(code + "\nafter [y](https://d/y.htm)") == code + "\nafter y"
    # a closing fence may be indented like the opening one in a list, not arbitrarily
    listed = "- ```sql\n  select 1\n  ```\n[z](https://d/z.htm)"
    assert plain_text(listed) == "- ```sql\n  select 1\n  ```\nz"


def test_a_link_target_longer_than_any_real_one_is_left_alone():
    long = "[a](https://d/" + "x" * 2500 + ")"
    assert plain_text(long) == long
    assert plain_text("[a](https://d/" + "x" * 1500 + ")") == "a"
    # the length counts, also where the target holds a group in parentheses
    grouped = "[x](http://a(" + "b" * 5000 + ")) end"
    assert plain_text(grouped) == grouped
    assert plain_text("[x](http://a(" + "b" * 1500 + ")) end") == "x end"
    assert plain_text("[x](http://" + "a" * 1998 + "()) end") == "x end"
    edge = "[x](http://" + "a" * 1999 + "()) end"
    assert plain_text(edge) == edge


def test_an_opening_fence_is_indented_by_blanks_or_tabs_and_by_nothing_else():
    # in a list item a fence is indented like the item's text, by any number of columns
    listed = "1. item\n\n        ```\n<tr>\n        ```\n<td>"
    assert plain_text(listed) == "1. item\n\n        ```\n<tr>\n        ```"
    assert plain_text("x\n\t~~~\n<tr>\n\t~~~\n<td>") == "x\n\t~~~\n<tr>\n\t~~~"
    for space in ("\xa0", "\x0c", "\r", "\u2003"):
        assert plain_text(f"x\n{space}```\n<tr>\ny") == f"x\n{space}```\ny"
        assert plain_text(f"x\n{space}- ```\n<tr>\ny") == f"x\n{space}- ```\ny"
        assert plain_text(f"x\n-{space}```\n<tr>\ny") == f"x\n-{space}```\ny"


def test_a_closing_fence_is_followed_by_blanks_or_tabs_and_by_nothing_else():
    assert plain_text("```\n<tr>\n``` \t\n<td>\nz") == "```\n<tr>\n``` \t\nz"
    for space in ("\xa0", "\x0c", "\r", "\u2003"):
        still_open = f"```\n<tr>\n```{space}\n<td>\nz"
        assert plain_text(still_open) == still_open
        still_open = f"```\n<tr>\n{space}```\n<td>\nz"
        assert plain_text(still_open) == still_open


def test_a_fence_opened_on_a_list_line_does_not_hide_later_table_lines():
    md = "- ```sql\n  select 1\n  ```\n\n<table>\n<tr>\n<td>\n\ncell\n\n</td>\n</tr>\n</table>"
    assert plain_text(md) == "- ```sql\n  select 1\n  ```\n\n\ncell"


def test_the_lines_of_an_indented_code_table_are_dropped_too():
    # 16 real pages have code tables inside list items, indented like the item's text
    md = "- item\n\n  <table>\n  <tr>\n  <td>\n\n  cell\n\n  </td>\n  </tr>\n  </table>\n"
    assert plain_text(md) == "- item\n\n\n  cell"


def test_every_scheme_of_the_rule_is_a_link_in_any_letter_case():
    md = (
        "[a](tel:+41123) [b](mailto:x@y.z) [c](ftp://h/f) [d](file:///tmp/x) "
        "[e](HTTPS://H/X) [f](Mailto:q@r.s) [g](JavaScript:void(0)) [h](https://h/y)"
    )
    assert plain_text(md) == "a b c d e f g h"
    assert plain_text("[a](gopher://h/x) [b](ssh://h)") == "[a](gopher://h/x) [b](ssh://h)"


def test_a_tilde_fence_may_hold_tildes_in_its_info_string():
    md = "~~~ a~b\n<tr>\n[x](https://d/x.htm)\n~~~\n<td>"
    assert plain_text(md) == "~~~ a~b\n<tr>\n[x](https://d/x.htm)\n~~~"


def test_plain_text_drops_the_html_lines_of_a_code_table_but_not_inside_a_fence():
    md = (
        '<table>\n<tr>\n<td rowspan="2">\n\nCell text\n\n</td>\n<td></td>\n</tr>\n</table>\n\n'
        "```xml\n<table>\n<tr>\n```\n"
    )
    assert plain_text(md) == "Cell text\n\n\n```xml\n<table>\n<tr>\n```"


def test_plain_text_keeps_a_table_tag_with_other_attributes():
    assert plain_text('<table class="x">') == '<table class="x">'


def test_digest_ignores_the_fetch_date_but_not_the_content(cfg):
    d = doc("x", "T", "Body")
    digests = []
    for when in ("2026-09-30", "2026-10-01"):
        write_outputs([d], cfg.output, name="N", description="", when=when)
        (record,) = search.read_pages(cfg.output)
        digests.append(record.digest)
    digest = digests[0]
    assert digests == [digest, digest]
    assert replace(record, body="Body!").digest != digest
    assert replace(record, title="T2").digest != digest
    assert replace(record, path="A").digest != digest
    assert replace(record, url="https://other").digest != digest


# --------------------------------------------------------------------------- index file


def test_build_index_indexes_every_page_and_marks_the_file_as_its_own(built):
    target = built.output.output_dir / "index.sqlite"
    assert is_search_index(target)
    with SearchIndex(built.output, built.search) as index:
        assert index.page_count() == len(DOCS)
        assert index.has_page("pages/abs/abrs/prevent_endless_loops.md")
        assert not index.has_page("pages/abs/nope.md")
        assert index.tokenizer == built.search.tokenizer


def test_a_second_build_changes_nothing_and_does_not_touch_the_file(built):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes(), target.stat().st_mtime_ns, target.stat().st_ino
    stats = build_index(built.output, built.search)
    assert (stats.pages, stats.unchanged, stats.changed) == (len(DOCS), len(DOCS), 0)
    assert not stats.rebuilt
    assert (target.read_bytes(), target.stat().st_mtime_ns, target.stat().st_ino) == before


def test_the_index_holds_the_plain_text_of_a_page_not_its_markdown(cfg):
    md = (
        "See [the guide](https://docs.avaloq.com/abs/payments/swift_guide.htm) for more.\n\n"
        "<table>\n<tr>\n<td>\n\n```sql\nselect 1\n```\n\n</td>\n</tr>\n</table>\n"
    )
    write_outputs([doc("p", "Payments", md)], cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    with SearchIndex(cfg.output, cfg.search) as index:
        (body,) = index._conn.execute("SELECT body FROM pages_fts").fetchone()
        assert body == plain_text(md)
        assert files(index.search("guide")) == ["pages/abs/p.md"]
        for word in ("swift_guide", "htm", "docs", "td", "table"):
            assert index.search(word).hits == [], word


def test_a_build_on_another_day_re_indexes_nothing(built):
    write_outputs(DOCS, built.output, name="N", description="", when="2026-12-24")
    stats = build_index(built.output, built.search)
    assert (stats.unchanged, stats.changed) == (len(DOCS), 0)


def test_build_index_follows_added_changed_and_removed_pages(built):
    docs = [d for d in DOCS if "pre_processor" not in d.url]
    docs[2] = doc("abrs/prevent_endless_loops", "Prevent Endless Loops", "Rewritten: watchdog.")
    docs.append(doc("new/page", "Brand new", "A unicorn page."))
    write_outputs(docs, built.output, name="N", description="", when="2026-09-30")
    stats = build_index(built.output, built.search)
    assert (stats.added, stats.updated, stats.removed) == (1, 1, 1)
    assert stats.unchanged == len(DOCS) - 2
    assert stats.pages == len(DOCS)
    assert files(find(built, "unicorn")) == ["pages/abs/new/page.md"]
    assert files(find(built, "watchdog")) == ["pages/abs/abrs/prevent_endless_loops.md"]
    assert find(built, "compiled").hits == []  # only the removed page said "compiled"
    assert find(built, "forever").hits == []  # the old text of the changed page is gone


def test_an_updated_index_answers_exactly_like_one_built_from_nothing(built, tmp_path):
    docs = [*DOCS[1:], doc("new/page", "Loop basics", "A loop runs. Loops everywhere.")]
    docs[1] = doc("abrs/prevent_endless_loops", "Prevent Endless Loops", "Loop loop loop.")
    write_outputs(docs, built.output, name="N", description="", when="2026-09-30")
    build_index(built.output, built.search)  # updated in place
    fresh = replace(built.output, output_dir=tmp_path / "fresh")
    write_outputs(docs, fresh, name="N", description="", when="2026-09-30")
    build_index(fresh, built.search)
    for query in ("loop", "avq.aml_prn parameter", "payment order endless", "documentation"):
        with SearchIndex(built.output, built.search) as a, SearchIndex(fresh, built.search) as b:
            left, right = a.search(query), b.search(query)
        assert [(h.file, h.score, h.snippet) for h in left.hits] == [
            (h.file, h.score, h.snippet) for h in right.hits
        ]
        assert left.hits, query


def test_a_changed_tokenizer_rebuilds_the_index(built):
    assert find(built, "loops").hits  # porter: "loops" finds "loop"
    exact = replace(built.search, tokenizer="unicode61")
    stats = build_index(built.output, exact)
    assert stats.rebuilt and stats.added == len(DOCS)
    with SearchIndex(built.output, exact) as index:
        assert index.tokenizer == "unicode61"
        assert files(index.search("loops")) == ["pages/abs/abrs/prevent_endless_loops.md"]
        assert len(index.search("loop").hits) == 2


def test_a_rebuild_in_place_gives_the_space_of_the_old_tables_back(cfg, tmp_path):
    docs = [doc(f"p{n}", f"Page {n}", f"word{n} " + "text " * 3000) for n in range(60)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    build_index(cfg.output, cfg.search)
    fresh = target.stat().st_size
    build_index(cfg.output, replace(cfg.search, tokenizer="trigram"))  # a much larger index
    assert target.stat().st_size > fresh
    build_index(cfg.output, cfg.search)  # and back: the file must not keep the trigram size
    assert target.stat().st_size == fresh
    conn = sqlite3.connect(target)
    assert conn.execute("PRAGMA freelist_count").fetchone() == (0,)
    conn.close()
    assert build_index(cfg.output, cfg.search).changed == 0
    assert files(find(cfg, "word7")) == ["pages/abs/p7.md"]


def test_a_rebuild_whose_compaction_fails_is_still_complete(cfg, monkeypatch, caplog):
    docs = [doc(f"p{n}", f"Page {n}", f"word{n} " + "text " * 3000) for n in range(60)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, replace(cfg.search, tokenizer="trigram"))
    real = sqlite3.connect

    class NoVacuum(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "VACUUM":
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=NoVacuum, **k))
    with caplog.at_level(logging.WARNING):
        stats = build_index(cfg.output, cfg.search)  # back to the shipped tokenizer
    assert stats.rebuilt and stats.added == len(docs)
    assert "could not be compacted (database or disk is full)" in caplog.text
    monkeypatch.undo()
    assert files(find(cfg, "word7")) == ["pages/abs/p7.md"]
    assert build_index(cfg.output, cfg.search).changed == 0


def test_build_index_without_pages_fails_and_keeps_the_old_index(built):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    for _, path in search.page_files(built.output):
        path.unlink()
    with pytest.raises(SearchError, match="nothing to index"):
        build_index(built.output, built.search)
    assert target.read_bytes() == before


def test_pages_that_vanish_during_the_build_do_not_empty_the_index(built, monkeypatch):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    real = search.read_pages
    calls = []

    def vanishing(out):
        calls.append(1)
        return real(out) if len(calls) == 1 else iter(())  # there at the first look, then gone

    monkeypatch.setattr(search, "read_pages", vanishing)
    with pytest.raises(SearchError, match="nothing to index"):
        build_index(built.output, built.search)
    assert len(calls) >= 2
    assert target.read_bytes() == before


def test_build_index_without_a_pages_directory_fails(cfg):
    with pytest.raises(SearchError, match="no page files"):
        build_index(cfg.output, cfg.search)


def test_a_failure_in_the_middle_leaves_the_index_as_it_was(built, monkeypatch):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    real = search.read_pages

    def failing(out):
        for number, record in enumerate(real(out)):
            if number == 3:
                raise RuntimeError("disk trouble")
            yield replace(record, body="changed " + record.body)

    monkeypatch.setattr(search, "read_pages", failing)
    with pytest.raises(RuntimeError, match="disk trouble"):
        build_index(built.output, built.search)
    monkeypatch.undo()
    assert target.read_bytes() == before
    assert build_index(built.output, built.search).changed == 0


def test_files_that_are_not_pages_are_skipped_and_reported(built, tmp_path):
    pages = built.output.output_dir / "pages"
    (pages / "notes.md").write_text("my own notes about loops", encoding="utf-8")
    (pages / "binary.md").write_bytes(b"\xff\xfe\x00broken")
    # a page with the right header whose text is not UTF-8 (a byte of another encoding)
    page = render_page(doc("latin", "Latin page", "caf\xe9 zebra"), "x").encode("latin-1")
    (pages / "latin.md").write_bytes(page)
    (pages / "notes.txt").write_text("not a page file at all", encoding="utf-8")
    stats = build_index(built.output, built.search)
    assert stats.skipped == ["pages/binary.md", "pages/latin.md", "pages/notes.md"]
    assert stats.pages == len(DOCS)
    assert find(built, "zebra").hits == []  # a page that is not valid text is not indexed


def test_a_symbolic_link_among_the_pages_is_not_followed(built, tmp_path):
    """Kept apart from the test above: where symbolic links cannot be made this one is
    skipped, and the checks above must still run."""
    pages = built.output.output_dir / "pages"
    outside = tmp_path / "outside.md"
    outside.write_text(render_page(doc("o", "Outside", "secret zebra"), "x"), encoding="utf-8")
    (pages / "link.md").symlink_to(outside)
    stats = build_index(built.output, built.search)
    assert stats.skipped == [] and stats.pages == len(DOCS)
    assert find(built, "zebra").hits == []


def test_the_index_is_not_written_over_a_file_of_someone_else(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    target = cfg.output.output_dir / "index.sqlite"
    target.write_text("my notes", encoding="utf-8")
    with pytest.raises(OutputError, match="not a search index this tool wrote"):
        build_index(cfg.output, cfg.search)
    assert target.read_text(encoding="utf-8") == "my notes"


def test_the_index_is_not_written_over_another_sqlite_database(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    target = cfg.output.output_dir / "index.sqlite"
    conn = sqlite3.connect(target)
    conn.execute("CREATE TABLE mine (x)")
    conn.commit()
    conn.close()
    before = target.read_bytes()
    assert not is_search_index(target)
    with pytest.raises(OutputError, match="not a search index this tool wrote"):
        build_index(cfg.output, cfg.search)
    assert target.read_bytes() == before


@pytest.mark.parametrize("name", ["index.sqlite", "index.sqlite-journal", "index.sqlite-wal"])
def test_the_index_is_not_written_through_a_symbolic_link(cfg, tmp_path, name):
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"")
    (cfg.output.output_dir / name).symlink_to(outside)
    with pytest.raises(OutputError, match="symbolic link"):
        build_index(cfg.output, cfg.search)
    assert outside.read_bytes() == b""


def test_a_link_at_the_wal_name_to_a_file_with_content_is_a_link_not_wal_mode(built, tmp_path):
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x" * 5000)
    (built.output.output_dir / "index.sqlite-wal").symlink_to(outside)
    assert search.index_state(built.output.output_dir / "index.sqlite")[0] == search.OWN
    with pytest.raises(SearchError, match="index.sqlite-wal is a symbolic link or not a file"):
        SearchIndex(built.output, built.search)


def test_a_directory_in_the_place_of_the_index_is_refused(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    (cfg.output.output_dir / "index.sqlite").mkdir()
    with pytest.raises(OutputError, match="not a file"):
        check_index_target(cfg.output, cfg.search)


def test_an_empty_file_left_by_an_interrupted_first_build_is_taken_over(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    (cfg.output.output_dir / "index.sqlite").write_bytes(b"")
    assert build_index(cfg.output, cfg.search).added == len(DOCS)


KILLED_FIRST_BUILD = """
import os, sys
from pathlib import Path
from avaloqdoc import search
from avaloqdoc.config import load_config

cfg = load_config(sys.argv[1], root=Path(sys.argv[2]))
real = search.read_pages

def dying(out):
    for number, record in enumerate(real(out)):
        if number == 150:
            os._exit(9)
        yield record

search.read_pages = dying
search.build_index(cfg.output, cfg.search, allow_empty=True, rebuild="--rebuild" in sys.argv)
"""


@pytest.mark.parametrize("rebuild", [False, True])
def test_a_killed_first_build_leaves_a_file_the_next_build_accepts(cfg, caplog, rebuild):
    docs = [doc(f"p{n}", f"Page {n}", f"original{n} " + "loop text " * 2000) for n in range(200)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    if rebuild:  # `index --rebuild` deletes the old index and is then a first build
        build_index(cfg.output, cfg.search)
    argv = [sys.executable, "-c", KILLED_FIRST_BUILD, str(ROOT / "config" / "avaloq.yaml")]
    killed = subprocess.run(
        [*argv, str(cfg.root), *(["--rebuild"] * rebuild)], cwd=ROOT, check=False
    )
    assert killed.returncode == 9
    if target.stat().st_size < 1_000_000:
        pytest.skip(f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: the kill left nothing to test")
    assert is_search_index(target)
    check_index_target(cfg.output, cfg.search)  # `build` would go on
    with caplog.at_level(logging.WARNING):
        with pytest.raises(SearchError, match="no earlier complete index.*run `avaloqdoc index`"):
            SearchIndex(cfg.output, cfg.search)
    assert "back at its last complete state" not in caplog.text  # there is none to be back at
    assert clean_targets(cfg).count(target) == 1
    stats = build_index(cfg.output, cfg.search)
    assert stats.added == 200 and stats.rebuilt
    assert files(find(cfg, "original7")) == ["pages/abs/p7.md"]


def _leave_the_journal_of_the_mark(target):
    """The state after a kill while the mark of a new file was being committed: the mark is
    in the file, the journal of that small transaction is still next to it."""
    journal = target.with_name(target.name + "-journal")
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("PRAGMA synchronous = OFF")  # the journal header is complete from the start
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(f"PRAGMA application_id = {search.APPLICATION_ID}")
    saved = journal.read_bytes()
    conn.execute("COMMIT")
    conn.close()
    journal.write_bytes(saved)
    assert is_search_index(target) and target.stat().st_size > 0
    # Make sure this is that state: on a copy, SQLite takes the mark back when it opens it.
    copy = target.parent / "copy-of-state"
    copy.mkdir()
    shutil.copy(target, copy / target.name)
    shutil.copy(journal, copy / journal.name)
    conn = sqlite3.connect(copy / target.name)
    assert conn.execute("PRAGMA application_id").fetchone()[0] == 0
    conn.close()
    shutil.rmtree(copy)


def test_a_kill_while_a_new_file_is_being_marked_does_not_leave_an_unmarked_index(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    _leave_the_journal_of_the_mark(target)
    assert clean_targets(cfg).count(target) == 1
    stats = build_index(cfg.output, cfg.search)  # SQLite undoes the mark; it is set again
    assert stats.added == len(DOCS)
    assert is_search_index(target)
    assert build_index(cfg.output, cfg.search).changed == 0
    assert find(cfg, "forever").hits


def test_search_on_a_file_whose_mark_was_not_committed_says_to_run_index(cfg):
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    _leave_the_journal_of_the_mark(target)
    with pytest.raises(SearchError, match="no earlier complete index.*run `avaloqdoc index`"):
        SearchIndex(cfg.output, cfg.search)
    assert target.stat().st_size == 0  # SQLite took the uncommitted mark back
    with pytest.raises(SearchError, match="is empty.*run `avaloqdoc index`"):
        SearchIndex(cfg.output, cfg.search)
    assert build_index(cfg.output, cfg.search).added == len(DOCS)
    assert is_search_index(target)


def test_a_database_of_someone_else_is_not_marked_even_if_the_header_check_was_passed(
    cfg, tmp_path
):
    other = tmp_path / "other.sqlite"
    conn = sqlite3.connect(other, isolation_level=None)
    conn.execute("CREATE TABLE mine (x)")
    with pytest.raises(OutputError, match="a database this tool did not write"):
        search._mark_as_own(conn, other)
    assert conn.execute("PRAGMA application_id").fetchone()[0] == 0
    conn.close()


@needs_permissions
def test_an_index_that_may_not_be_written_is_reported_as_such(built):
    target = built.output.output_dir / "index.sqlite"
    page = built.output.output_dir / "pages/abs/home.md"
    page.write_text(page.read_text(encoding="utf-8") + "more\n", encoding="utf-8")
    target.chmod(0o444)
    try:
        with pytest.raises(OutputError, match="not writable for this user"):
            build_index(built.output, built.search)
    finally:
        target.chmod(0o644)
    assert build_index(built.output, built.search).updated == 1


def test_a_new_index_file_is_marked_before_it_is_filled(cfg, monkeypatch):
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    seen = []
    real = search._sync

    def watching(conn, *args):
        seen.append(is_search_index(target))
        return real(conn, *args)

    monkeypatch.setattr(search, "_sync", watching)
    build_index(cfg.output, cfg.search)
    target.unlink()
    target.write_bytes(b"")  # an empty file is taken over and marked as well
    build_index(cfg.output, cfg.search)
    assert seen == [True, True]


def test_index_without_pages_creates_nothing(cfg):
    assert not cfg.output.output_dir.exists()
    with pytest.raises(SearchError, match="no page files"):
        build_index(cfg.output, cfg.search)
    assert not cfg.output.output_dir.exists()
    (cfg.output.output_dir / "pages").mkdir(parents=True)
    (cfg.output.output_dir / "pages" / "notes.md").write_text("not a page", encoding="utf-8")
    with pytest.raises(
        SearchError, match=r"no page files .*\(1 files there are not pages this tool"
    ):
        build_index(cfg.output, cfg.search, rebuild=True)
    assert sorted(p.name for p in cfg.output.output_dir.iterdir()) == ["pages"]


def test_rebuild_without_pages_keeps_the_index_it_would_have_deleted(built):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    for _, path in search.page_files(built.output):
        path.unlink()
    with pytest.raises(SearchError, match="left as it was"):
        build_index(built.output, built.search, rebuild=True)
    assert target.read_bytes() == before
    assert find(built, "forever").hits


def test_a_damaged_index_of_this_tool_is_built_again_from_the_pages(built, caplog):
    target = built.output.output_dir / "index.sqlite"
    data = bytearray(target.read_bytes())
    data[100:] = b"\x07" * (len(data) - 100)
    target.write_bytes(bytes(data))
    with caplog.at_level(logging.WARNING):
        stats = build_index(built.output, built.search)
    assert "is damaged" in caplog.text and "building it again from the page files" in caplog.text
    assert stats.replaced and stats.rebuilt and stats.added == len(DOCS)
    assert find(built, "forever").hits
    again = build_index(built.output, built.search)
    assert not again.replaced and again.changed == 0


def test_an_index_whose_check_reports_a_problem_is_built_again(built, monkeypatch, caplog):
    real = sqlite3.connect
    asked = []

    class Checked(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("PRAGMA quick_check") and not asked:
                asked.append(sql)
                return real(":memory:").execute("SELECT 'row 3 missing from index x'")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=Checked, **k))
    with caplog.at_level(logging.WARNING):
        stats = build_index(built.output, built.search)
    assert asked and "row 3 missing from index x" in caplog.text
    assert stats.replaced and stats.added == len(DOCS)


def test_a_damaged_index_is_not_deleted_when_there_are_no_pages_to_build_from(built):
    target = built.output.output_dir / "index.sqlite"
    data = bytearray(target.read_bytes())
    data[100:] = b"\x07" * (len(data) - 100)
    target.write_bytes(bytes(data))
    for _, path in search.page_files(built.output):
        path.unlink()
    with pytest.raises(SearchError, match="no page files"):
        build_index(built.output, built.search)
    assert target.read_bytes() == bytes(data)


def test_the_real_error_is_reported_when_sqlite_has_already_rolled_back(built, monkeypatch):
    def full_disk(conn, *args):
        conn.execute("ROLLBACK")  # what SQLite does by itself when the disk is full
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(search, "_sync", full_disk)
    with pytest.raises(SearchError, match="disk is full; the index is as it was before"):
        build_index(built.output, built.search)


def test_an_index_that_cannot_be_deleted_is_an_error_not_a_traceback(built, monkeypatch):
    def locked(self, *args, **kwargs):
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(Path, "unlink", locked)
    with pytest.raises(SearchError, match="cannot delete the search index"):
        remove_index(built.output, built.search)


def test_an_index_that_another_process_is_writing_is_not_deleted(built, monkeypatch):
    monkeypatch.setattr(search, "_BUSY_SECONDS", 0.2)
    target = built.output.output_dir / "index.sqlite"
    journal = built.output.output_dir / "index.sqlite-journal"
    writer = sqlite3.connect(target, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO meta(key, value) VALUES ('theirs', 'kept')")
        assert journal.exists()
        with pytest.raises(SearchError, match="in use by another avaloqdoc process"):
            build_index(built.output, built.search, rebuild=True)
        with pytest.raises(SearchError, match="in use by another avaloqdoc process"):
            remove_index(built.output, built.search)
        assert journal.exists() and is_search_index(target)
        writer.execute("COMMIT")  # and what the other process commits arrives
    finally:
        writer.close()
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT value FROM meta WHERE key = 'theirs'").fetchone() == ("kept",)
    conn.close()
    assert build_index(built.output, built.search, rebuild=True).replaced


def test_deleting_waits_for_a_writer_that_is_about_to_finish(built, monkeypatch):
    import threading

    monkeypatch.setattr(search, "_BUSY_SECONDS", 30.0)
    target = built.output.output_dir / "index.sqlite"
    writer = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO meta(key, value) VALUES ('theirs', 'x')")
    finishing = threading.Timer(0.3, lambda: (writer.execute("COMMIT"), writer.close()))
    finishing.start()
    try:
        assert remove_index(built.output, built.search) is True
    finally:
        finishing.join()
    assert not target.exists()


def test_a_writer_that_arrives_while_a_search_undoes_a_killed_build_is_in_use_not_a_repair(
    built, monkeypatch
):
    answers = ["attempt to write a readonly database", "database is locked"]

    def opening(self, write):
        raise sqlite3.OperationalError(answers.pop(0))

    monkeypatch.setattr(SearchIndex, "_open", opening)
    with pytest.raises(SearchError, match="in use by another avaloqdoc process"):
        SearchIndex(built.output, built.search)
    assert answers == []


def test_the_write_lock_is_held_while_the_index_is_checked(built, monkeypatch):
    """`index --rebuild` of another process deleted the file while this one ran its check,
    which held no lock; both then failed and blamed the permissions."""
    monkeypatch.setattr(search, "_BUSY_SECONDS", 0.2)
    target = built.output.output_dir / "index.sqlite"
    page = built.output.output_dir / "pages/abs/home.md"
    page.write_text(page.read_text(encoding="utf-8") + "more\n", encoding="utf-8")
    real_check = search._check
    asked = []

    def checking(conn):
        with pytest.raises(SearchError, match="in use by another avaloqdoc process"):
            remove_index(built.output, built.search)  # the other process, at this moment
        asked.append(target.exists())
        real_check(conn)

    monkeypatch.setattr(search, "_check", checking)
    assert build_index(built.output, built.search).updated == 1
    assert asked == [True]


@needs_open_files_to_be_deletable
def test_an_index_replaced_under_a_starting_writer_is_reported_not_written(built, monkeypatch):
    target = built.output.output_dir / "index.sqlite"
    spare = built.output.output_dir / "spare.sqlite"
    shutil.copy(target, spare)
    real = search._leave_wal_mode  # runs after the connection is open and before the lock

    def swapping(conn, path):
        real(conn, path)
        target.unlink()
        shutil.copy(spare, target)  # another process put a new file at the name

    monkeypatch.setattr(search, "_leave_wal_mode", swapping)
    with pytest.raises(SearchError, match="removed or replaced by another process"):
        build_index(built.output, built.search)
    assert target.read_bytes() == spare.read_bytes()  # the replacement was not written to
    monkeypatch.undo()
    # the same between the mark's commit and the second lock
    real_mark = search._mark_as_own

    def marking_then_swapped(conn, path):
        real_mark(conn, path)
        target.unlink()
        shutil.copy(spare, target)

    monkeypatch.setattr(search, "_mark_as_own", marking_then_swapped)
    with pytest.raises(SearchError, match="removed or replaced by another process"):
        build_index(built.output, built.search)
    assert target.read_bytes() == spare.read_bytes()
    monkeypatch.undo()
    assert build_index(built.output, built.search).changed == 0
    assert find(built, "forever").hits


@needs_open_files_to_be_deletable
def test_a_remover_whose_file_was_replaced_before_its_lock_deletes_nothing(built, monkeypatch):
    """Two `index --rebuild` at once: the second had opened the file before the first unlinked
    it, got its lock on a file without a name, and then deleted the first one's new file and
    its live journal (round 6)."""
    target = built.output.output_dir / "index.sqlite"
    spare = built.output.output_dir / "spare.sqlite"
    shutil.copy(target, spare)
    real = search._connect_existing

    def opened_then_replaced(path, *, write):
        conn = real(path, write=write)
        target.unlink()  # the other remover, between this one's open and its lock
        shutil.copy(spare, target)
        return conn

    monkeypatch.setattr(search, "_connect_existing", opened_then_replaced)
    before = target.read_bytes()
    with pytest.raises(SearchError, match="removed or replaced by another process"):
        remove_index(built.output, built.search)
    assert target.read_bytes() == spare.read_bytes() == before  # the new file is untouched
    monkeypatch.undo()
    assert remove_index(built.output, built.search) is True


@needs_open_files_to_be_deletable
def test_a_remover_holds_the_write_lock_while_it_unlinks(built, monkeypatch):
    target = built.output.output_dir / "index.sqlite"
    real = Path.unlink
    seen = []

    def unlinking(self, *args, **kwargs):
        if self == target:  # at this moment no other writer may get the lock
            other = sqlite3.connect(target, isolation_level=None, timeout=0.05)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
            other.close()
            seen.append(True)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlinking)
    assert remove_index(built.output, built.search) is True
    assert seen == [True] and not target.exists()


def test_the_connection_of_a_remover_never_creates_the_file(cfg):
    cfg.output.output_dir.mkdir(parents=True)
    target = cfg.output.output_dir / "index.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        search._connect_existing(target, write=True)
    assert not target.exists()


def test_a_file_already_removed_by_another_remover_is_said_so(built, monkeypatch):
    real = Path.unlink

    def gone(self, *args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", str(self))

    monkeypatch.setattr(Path, "unlink", gone)
    with pytest.raises(SearchError, match="removed or replaced by another process"):
        remove_index(built.output, built.search)
    monkeypatch.setattr(Path, "unlink", real)


@needs_open_files_to_be_deletable
def test_an_index_replaced_while_it_is_being_checked_or_filled_is_not_a_permission_problem(
    built, monkeypatch
):
    """The first write after the lock goes through FTS5, which reports a plain "readonly"
    for a file that lost its name, not the DBMOVED detail (round 6)."""
    target = built.output.output_dir / "index.sqlite"
    spare = built.output.output_dir / "spare.sqlite"
    shutil.copy(target, spare)
    page = built.output.output_dir / "pages/abs/home.md"
    page.write_text(page.read_text(encoding="utf-8") + "more\n", encoding="utf-8")
    real = search._check

    def swapping(conn):
        real(conn)
        target.unlink()  # `rm` or an rsync of the output, while this process holds the lock
        shutil.copy(spare, target)

    monkeypatch.setattr(search, "_check", swapping)
    with pytest.raises(SearchError, match="removed or replaced by another process") as err:
        build_index(built.output, built.search)
    assert "permissions" not in str(err.value)
    assert target.read_bytes() == spare.read_bytes()  # nothing was written into the new file


def test_where_an_open_file_cannot_be_deleted_rebuild_gives_up_its_lock_and_deletes(
    built, windows_file_rules
):
    """Windows, issue #38: `index --rebuild` and the repair of a damaged index deleted the
    file through the connection that held the lock, which Windows refuses (WinError 32). The
    remover closes that connection and tries again."""
    target = built.output.output_dir / "index.sqlite"
    before = target.stat().st_mtime_ns
    assert search.remove_index(built.output, built.search) is True
    assert not target.exists()
    stats = build_index(built.output, built.search, rebuild=True)
    assert stats.pages == len(DOCS) and target.stat().st_mtime_ns >= before
    with SearchIndex(built.output, built.search) as index:
        assert index.page_count() == len(DOCS)


def test_where_an_open_file_cannot_be_deleted_a_reader_keeps_the_index_and_the_message_says_so(
    built, windows_file_rules
):
    """There a search that is running does keep the index from being deleted. The refusal is
    reported as what it is, and the index is left whole."""
    target = built.output.output_dir / "index.sqlite"
    with SearchIndex(built.output, built.search) as index:
        assert index.page_count() == len(DOCS)
        with pytest.raises(search.SearchError) as caught:
            search.remove_index(built.output, built.search)
        message = str(caught.value)
        # then the system's own words for the refusal, in the system's language
        assert re.match(re.escape(f"cannot delete the search index {target} (") + r".+\)", message)
        assert "no other avaloqdoc process is using the index" in message
        assert index.search("forever").hits  # still usable by the reader
    assert target.exists()
    assert search.remove_index(built.output, built.search) is True  # the reader has left


@needs_open_files_to_be_deletable
def test_a_reader_does_not_keep_the_index_from_being_deleted(built):
    with SearchIndex(built.output, built.search) as index:
        index._conn.execute("BEGIN")
        assert index.page_count() == len(DOCS)  # a read transaction is open
        assert remove_index(built.output, built.search) is True


def test_an_index_in_wal_mode_that_another_program_has_open_is_reported(built, monkeypatch):
    monkeypatch.setattr(search, "_BUSY_SECONDS", 0.2)
    target = built.output.output_dir / "index.sqlite"
    other = sqlite3.connect(target, isolation_level=None)
    other.execute("PRAGMA journal_mode = WAL")
    other.execute("BEGIN")
    other.execute("SELECT count(*) FROM pages").fetchall()  # it is reading
    try:
        with pytest.raises(SearchError, match="in WAL mode and cannot be switched back while"):
            build_index(built.output, built.search)
    finally:
        other.close()
    assert search.index_state(target)[0] == search.OWN_WAL
    assert build_index(built.output, built.search).changed == 0
    assert search.index_state(target)[0] == search.OWN
    assert find(built, "forever").hits


def test_damage_to_the_full_text_data_is_found_where_quick_check_does_not_look(
    built, monkeypatch, caplog
):
    # Before SQLite 3.44 `quick_check` does not ask FTS5; then FTS5's own check must find it.
    target = built.output.output_dir / "index.sqlite"
    conn = sqlite3.connect(target, isolation_level=None)
    conn.execute("DELETE FROM pages_fts_docsize WHERE id = (SELECT max(id) FROM pages_fts_docsize)")
    conn.close()
    real = sqlite3.connect

    class Older(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("PRAGMA quick_check"):
                return real(":memory:").execute("SELECT 'ok'")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=Older, **k))
    with caplog.at_level(logging.WARNING):
        stats = build_index(built.output, built.search)
    assert "is damaged (database disk image is malformed)" in caplog.text
    assert stats.replaced and stats.added == len(DOCS)
    assert build_index(built.output, built.search).changed == 0


def test_the_check_of_the_index_writes_nothing(built):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes(), target.stat().st_mtime_ns
    conn = sqlite3.connect(target, isolation_level=None)
    search._check(conn)
    conn.close()
    assert (target.read_bytes(), target.stat().st_mtime_ns) == before
    assert sorted(p.name for p in target.parent.iterdir() if p.name.startswith("index.")) == [
        "index.sqlite"
    ]


def test_a_tokenizer_in_the_config_that_this_sqlite_lacks_is_an_error_that_keeps_the_index(built):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    unknown = replace(built.search, tokenizer="nonsense")
    for rebuild in (False, True):
        with pytest.raises(SearchError, match="search.tokenizer 'nonsense' is not usable"):
            build_index(built.output, unknown, rebuild=rebuild)
    with pytest.raises(SearchError, match="search.tokenizer 'nonsense' is not usable"):
        check_index_target(built.output, unknown)
    assert target.read_bytes() == before


def test_remove_index_deletes_only_an_index_of_this_tool(built):
    target = built.output.output_dir / "index.sqlite"
    journal = built.output.output_dir / "index.sqlite-journal"
    journal.write_bytes(b"x")
    assert remove_index(built.output, built.search) is True
    assert not target.exists() and not journal.exists()
    target.write_text("not ours", encoding="utf-8")
    assert remove_index(built.output, built.search) is False
    assert target.exists()


# --------------------------------------------------------------------------- queries


def test_query_words_keep_identifiers_whole_and_drop_stop_words_and_repeats():
    assert query_words("What does the base parameter avq.aml_prn configure?") == [
        "base",
        "parameter",
        "avq.aml_prn",
        "configure",
    ]
    assert query_words("(it.log_begin), doc$order; loop Loop LOOP") == [
        "it.log_begin",
        "doc$order",
        "loop",
    ]
    assert query_words("how do I do this") == ["how", "do", "I", "this"]  # nothing else left
    assert query_words("?? -- !!") == []
    assert query_words("") == []


def test_the_stop_word_list_is_the_one_the_record_counts():
    # 87 English function words (record, D5); measured there: top-5 27 of 32 with the list,
    # 25 without. A word taken out or added changes the queries, so the list is pinned.
    assert len(search.STOPWORDS) == 87
    assert {"a", "the", "how", "do", "i", "you", "your", "within", "without"} <= search.STOPWORDS
    assert not {"loop", "parameter", "not", "no"} & search.STOPWORDS  # "not"/"no" carry meaning


def test_match_expression_quotes_every_word():
    assert match_expression('say "hello" world') == '"say" OR "hello" OR "world"'
    assert match_expression('a"b') == '"a""b"'
    assert match_expression("...") is None


def test_a_nul_character_in_a_query_separates_words(built):
    assert match_expression("loop\x00forever") == '"loop" OR "forever"'
    assert files(find(built, "zzz\x00forever")) == ["pages/abs/abrs/prevent_endless_loops.md"]


def test_a_byte_of_the_command_line_that_is_not_utf8_separates_words(built, run, capsys):
    # Python hands an undecodable byte of argv over as a lone surrogate.
    assert match_expression("loop\udcffforever \udcff") == '"loop" OR "forever"'
    result = find(built, "zzz\udcffforever")
    assert files(result) == ["pages/abs/abrs/prevent_endless_loops.md"]
    assert result.query == "zzz forever"
    assert run(["search", "zzz\udcffforever"]) == 0
    assert "1. Prevent Endless Loops" in capsys.readouterr().out


@pytest.mark.parametrize(
    "query",
    [
        "loop AND NOT forever",
        "NEAR(loop forever)",
        'title:loop "unbalanced',
        "loop* ^forever",
        "loop OR",
        "(loop",
        "a:b:c - + *",
        "col:loop {title path}:x",
        "'single' `back` <angle> [square]",
    ],
)
def test_nothing_a_user_types_is_read_as_query_syntax(built, query):
    find(built, query)  # must not raise


def test_an_identifier_matches_where_its_parts_stand_together(built):
    result = find(built, "avq.aml_prn")
    assert files(result) == [
        "pages/abs/aml/base_parameter_avq-aml_prn.md",
        "pages/abs/aml/concepts.md",
    ]
    assert "[avq.aml_prn]" in result.hits[1].snippet
    # the scattered parts "avq", "prn", "aml" of the second page are not marked
    assert result.hits[1].snippet.count("[") == 1


def test_a_word_in_the_title_outranks_the_same_word_in_a_body(built):
    assert files(find(built, "endless"))[0] == "pages/abs/abrs/prevent_endless_loops.md"
    body_first = replace(built.search, weight_title=0.0, weight_path=0.0)
    with SearchIndex(built.output, body_first) as index:  # same index file, no rebuild
        assert files(index.search("endless"))[0] == "pages/abs/payments/orders.md"


def test_a_word_in_the_breadcrumb_path_counts(built):
    result = find(built, "compliance")
    assert {h.file for h in result.hits} == {
        "pages/abs/aml/base_parameter_avq-aml_prn.md",
        "pages/abs/aml/concepts.md",
    }
    no_path = replace(built.search, weight_path=0.0)
    with SearchIndex(built.output, no_path) as index:
        assert all(hit.score == 0 for hit in index.search("compliance").hits)


def test_results_carry_title_path_file_url_and_a_one_line_excerpt(built):
    (hit,) = find(built, "forever").hits
    assert hit.as_dict() == {
        "rank": 1,
        "title": "Prevent Endless Loops",
        "path": "ABR/S > Customization guidelines",
        "file": "pages/abs/abrs/prevent_endless_loops.md",
        "url": "https://docs.avaloq.com/abs/abrs/prevent_endless_loops.htm",
        "snippet": "Every loop needs an exit condition so that it cannot run [forever].",
        "score": round(hit.score, 6),
    }
    assert hit.score < 0


def test_limit_and_total(built):
    result = find(built, "loop order parameter documentation", limit=2)
    assert len(result.hits) == 2 and result.total == 6
    assert [h.rank for h in result.hits] == [1, 2]
    with pytest.raises(SearchError, match="limit"):
        find(built, "loop", limit=0)


def test_the_default_limit_comes_from_the_config(built):
    one = replace(built.search, limit=1)
    with SearchIndex(built.output, one) as index:
        assert len(index.search("loop order parameter").hits) == 1


def test_a_query_without_a_word_is_an_error(built):
    with pytest.raises(SearchError, match="no word"):
        find(built, "?!")


@pytest.mark.parametrize(
    "section",
    ["ABR/S", "abr/s", "Customization guidelines", "ABR/S > Customization guidelines"],
)
def test_section_filter_matches_like_crawl_section(built, section):
    result = find(built, "loop order", sections=[section])
    assert set(files(result)) == {
        "pages/abs/abrs/prevent_endless_loops.md",
        "pages/abs/abrs/pre_processor.md",
    }
    assert result.total == 2


def test_section_filter_takes_several_names_and_a_page_title(built):
    result = find(built, "loop order", sections=["Payments", "Prevent Endless Loops"])
    assert set(files(result)) == {
        "pages/abs/payments/orders.md",
        "pages/abs/abrs/prevent_endless_loops.md",
    }


def test_a_path_must_be_consecutive_levels(built):
    with pytest.raises(SearchError, match="no page is under"):
        find(built, "loop", sections=["Compliance & Legal Reporting > Customizing AML"])


def test_an_unknown_section_is_an_error_that_lists_the_top_level_sections(built):
    with pytest.raises(SearchError) as err:
        find(built, "loop", sections=["Paymints"])
    message = str(err.value)
    assert "no page is under the section 'paymints'" in message
    assert "ABR/S; Compliance & Legal Reporting; Payments" in message


def test_an_empty_section_name_is_an_error(built):
    with pytest.raises(SearchError, match="invalid section filter"):
        find(built, "loop", sections=["Payments > "])


def test_a_section_without_a_match_gives_no_hits_not_an_error(built):
    result = find(built, "consolidator", sections=["Payments"])
    assert result.hits == [] and result.total == 0


# --------------------------------------------------------------------------- opening


def test_opening_without_an_index_says_how_to_make_one(cfg):
    with pytest.raises(SearchError, match="no search index at .*run `avaloqdoc build`"):
        SearchIndex(cfg.output, cfg.search)


def test_opening_an_empty_file_says_to_run_index(cfg):
    cfg.output.output_dir.mkdir(parents=True)
    (cfg.output.output_dir / "index.sqlite").write_bytes(b"")
    with pytest.raises(SearchError, match="is empty.*run `avaloqdoc index`"):
        SearchIndex(cfg.output, cfg.search)


def test_opening_a_file_of_someone_else_is_refused(cfg):
    cfg.output.output_dir.mkdir(parents=True)
    (cfg.output.output_dir / "index.sqlite").write_text("notes", encoding="utf-8")
    with pytest.raises(SearchError, match="not a search index this tool wrote.*avaloqdoc index"):
        SearchIndex(cfg.output, cfg.search)


def test_opening_an_index_of_another_schema_version_asks_for_a_rebuild(built):
    target = built.output.output_dir / "index.sqlite"
    conn = sqlite3.connect(target)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(SearchError, match="another version.*avaloqdoc index"):
        SearchIndex(built.output, built.search)
    stats = build_index(built.output, built.search)  # and `index` does rebuild it
    assert stats.rebuilt and stats.added == len(DOCS)
    assert find(built, "forever").hits


def test_a_damaged_index_is_reported_with_the_command_that_repairs_it(built):
    target = built.output.output_dir / "index.sqlite"
    data = bytearray(target.read_bytes())
    data[100:] = b"\x07" * (len(data) - 100)  # header intact, every page garbage
    target.write_bytes(bytes(data))
    with pytest.raises(SearchError, match="is damaged.*run `avaloqdoc index`"):
        with SearchIndex(built.output, built.search) as index:
            index.search("loop")


def test_searching_with_another_tokenizer_in_the_config_warns_and_uses_the_index(built, caplog):
    other = replace(built.search, tokenizer="unicode61")
    with caplog.at_level(logging.WARNING):
        with SearchIndex(built.output, other) as index:
            assert index.search("loops").hits  # still the porter index
    assert "Run `avaloqdoc index` to apply the change" in caplog.text


def test_the_index_is_opened_read_only(built):
    with SearchIndex(built.output, built.search) as index:
        assert index._conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            index._conn.execute("DELETE FROM pages")
        index._conn.execute("PRAGMA query_only = OFF")  # the file itself is opened read-only
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            index._conn.execute("DELETE FROM pages")


def test_search_works_on_an_index_file_without_write_permission(built):
    target = built.output.output_dir / "index.sqlite"
    target.chmod(0o444)
    try:
        assert find(built, "forever").hits
    finally:
        target.chmod(0o644)


KILLED_BUILD = """
import os, sys
from dataclasses import replace
from pathlib import Path
from avaloqdoc import search
from avaloqdoc.config import load_config

cfg = load_config(sys.argv[1], root=Path(sys.argv[2]))
real = search.read_pages

def dying(out):
    for number, record in enumerate(real(out)):
        if number == 150:
            os._exit(9)  # no rollback, no close: what a killed process leaves
        yield replace(record, body="rewritten " + record.body)

search.read_pages = dying
search.build_index(cfg.output, cfg.search)
"""


def test_search_recovers_the_last_complete_index_after_a_killed_build(cfg, tmp_path, caplog):
    docs = [doc(f"p{n}", f"Page {n}", f"original{n} " + "loop text " * 2000) for n in range(200)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    killed = subprocess.run(
        [sys.executable, "-c", KILLED_BUILD, str(ROOT / "config" / "avaloq.yaml"), str(cfg.root)],
        cwd=ROOT,
        check=False,
    )
    assert killed.returncode == 9
    journal = cfg.output.output_dir / "index.sqlite-journal"
    if not journal.exists():
        pytest.skip(f"{conftest.SQLITE_KEPT_IT_IN_MEMORY}: the kill left no journal")
    with caplog.at_level(logging.WARNING):
        with SearchIndex(cfg.output, cfg.search) as index:
            assert index.page_count() == 200
            assert index.search("rewritten").hits == []
            assert files(index.search("original7")) == ["pages/abs/p7.md"]
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                index._conn.execute("DELETE FROM pages")
    assert "interrupted build" in caplog.text
    assert not journal.exists()
    caplog.clear()
    with SearchIndex(cfg.output, cfg.search):
        pass
    assert "interrupted build" not in caplog.text  # repaired once, then silent
    assert build_index(cfg.output, cfg.search).changed == 0


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("database is locked", "in use by another avaloqdoc process"),
        ("no such module: fts5", "no FTS5 full-text module"),
        ("database disk image is malformed", "is damaged.*run `avaloqdoc index`"),
        ("vtable constructor failed: pages_fts", "is damaged.*run `avaloqdoc index`"),
        ("unable to open database file", "cannot read.*not readable for this user"),
        ("disk I/O error", "file system reported an error reading the search index"),
        ("no such tokenizer: newtok", "was built with a tokenizer.*run `avaloqdoc index`,"),
        (
            "file is not a database\nsecond line",
            "is damaged \\(file is not a database second line\\)",
        ),
        ("too many SQL variables", "if this persists, run `avaloqdoc index --rebuild`"),
    ],
)
def test_sqlite_errors_while_reading_say_what_to_do(built, error, message):
    text = search._sqlite_message(built.output.output_dir / "index.sqlite", sqlite3.Error(error))
    assert re.search(message, text), text


def test_a_file_moved_away_under_a_connection_is_not_a_permission_problem(built):
    moved = sqlite3.OperationalError("attempt to write a readonly database")
    moved.sqlite_errorname = "SQLITE_READONLY_DBMOVED"
    text = search._sqlite_message(built.output.output_dir / "index.sqlite", moved, writing=True)
    assert "removed or replaced by another process" in text and "permissions" not in text
    decode = UnicodeDecodeError("utf-8", b"\xf9", 0, 1, "invalid start byte")
    text = search._sqlite_message(built.output.output_dir / "index.sqlite", decode)
    assert "is damaged (the text of its schema holds bytes that are not UTF-8)" in text
    io_error = sqlite3.OperationalError("disk I/O error")
    io_error.sqlite_errorname = "SQLITE_IOERR_DELETE_NOENT"
    text = search._sqlite_message(built.output.output_dir / "index.sqlite", io_error, writing=True)
    assert "file system reported an error writing the search index" in text
    assert "check the disk and the directory" in text and "permissions" not in text


def test_a_directory_linked_into_the_pages_is_not_indexed(built, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.md").write_text(
        render_page(doc("s", "Secret", "zebra crossing"), "x"), encoding="utf-8"
    )
    (built.output.output_dir / "pages" / "linked").symlink_to(outside, target_is_directory=True)
    stats = build_index(built.output, built.search)
    assert stats.pages == len(DOCS) and stats.changed == 0
    assert find(built, "zebra").hits == []


# --------------------------------------------------------------------------- evaluation


def golden_file(tmp_path, text):
    path = tmp_path / "golden.yaml"
    path.write_text(text, encoding="utf-8")
    return path


GOLDEN = """
- id: aml
  type: identifier
  query: "avq.aml_prn"
  expect: [pages/abs/aml/base_parameter_avq-aml_prn.md]
- id: second
  type: identifier
  query: "loop"
  expect: pages/abs/abrs/pre_processor.md
- id: forever
  type: concept
  gap: medium
  query: "how do I stop a loop that would run forever"
  expect:
    - pages/abs/nope.md
    - pages/abs/abrs/prevent_endless_loops.md
  notes: free text
- id: miss
  type: concept
  query: "welcome"
  section: Payments
  expect: [pages/abs/home.md]
- id: gone
  type: concept
  query: "anything"
  expect: [pages/abs/moved_away.md]
"""


def test_load_golden_reads_every_field(tmp_path):
    queries = load_golden(golden_file(tmp_path, GOLDEN))
    assert [q.id for q in queries] == ["aml", "second", "forever", "miss", "gone"]
    assert queries[1].expect == ("pages/abs/abrs/pre_processor.md",)
    assert queries[2].gap == "medium" and queries[0].gap == ""
    assert queries[3].sections == ("Payments",)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "must be a list"),
        ("a: 1", "must be a list"),
        ("- just text", "must be a mapping"),
        ("- {type: concept, query: q, expect: [a]}", "`id` must be"),
        (
            "- {id: a, type: concept, query: q, expect: [a]}\n"
            "- {id: a, type: concept, query: q, expect: [a]}",
            "query 2 \\(a\\): the id is used twice",
        ),
        ("- {id: a, type: other, query: q, expect: [a]}", "`type` must be one of"),
        ("- {id: a, type: concept, query: '?', expect: [a]}", "`query` must be"),
        ("- {id: a, type: concept, query: q}", "`expect` must list"),
        ("- {id: a, type: concept, query: q, expect: []}", "`expect` must list"),
        ("- {id: a, type: concept, query: q, expect: [1]}", "`expect` must list"),
        ("- {id: a, type: concept, query: q, expect: [a], section: 3}", "`section` must be"),
        ("- {id: a, type: concept, query: q, expect: [a], gap: huge}", "`gap` must be"),
        ("- {id: a, type: concept, query: q, expect: [a], sectoin: P}", "unknown key sectoin"),
        ("- {id: a, type: concept\n  bad yaml: [", "not valid YAML"),
    ],
)
def test_load_golden_rejects_a_malformed_file(tmp_path, text, message):
    with pytest.raises(SearchError, match=message):
        load_golden(golden_file(tmp_path, text))


@pytest.mark.parametrize(
    "item",
    [
        r'{id: "a\udcff", type: concept, query: q, expect: [a]}',
        r'{id: a, type: concept, query: "q\0x", expect: [a]}',
        r'{id: a, type: concept, query: q, expect: ["pages/\udcff.md"]}',
        r'{id: a, type: concept, query: q, expect: [a], section: "S\udcff"}',
        r'{id: a, type: concept, query: q, expect: [a], notes: "n\udcff"}',
        r'{id: a, type: concept, query: q, expect: [a], notes: {k: "n\udcff"}}',
        r'{id: a, type: concept, query: q, expect: [a], notes: [["n\udcff"]]}',
        r'{id: a, type: concept, query: q, expect: [a], notes: {"k\udcff": 1}}',
    ],
)
def test_load_golden_rejects_text_that_cannot_be_looked_up(tmp_path, item):
    # A lone surrogate (from a byte that was not UTF-8) cannot be stored or compared.
    path = tmp_path / "golden.yaml"
    path.write_text("- " + item + "\n", encoding="ascii")
    with pytest.raises(SearchError, match="holds a character that is not valid text"):
        load_golden(path)


def test_load_golden_reports_a_missing_file(tmp_path):
    with pytest.raises(SearchError, match="cannot read the golden query file"):
        load_golden(tmp_path / "absent.yaml")


def test_evaluate_ranks_the_first_expected_page(built, tmp_path):
    with SearchIndex(built.output, built.search) as index:
        rows = evaluate(index, load_golden(golden_file(tmp_path, GOLDEN)))
        report = eval_report(rows, index.page_count())
    assert [(r.query.id, r.rank, r.judged) for r in rows] == [
        ("aml", 1, True),
        ("second", 2, True),
        ("forever", 1, True),
        ("miss", None, True),  # the section filter hides the only page that matches
        ("gone", None, False),  # the expected page is not in this index
    ]
    assert hit_rates(rows) == {
        "identifier": (2, 0.5, 1.0),
        "concept": (2, 0.5, 0.5),
        "all": (4, 0.5, 0.75),
    }
    lines = report.splitlines()
    assert "index of 6 pages" in lines[0]
    assert "1         identifier -       aml" in lines
    assert "2         identifier -       second" in lines
    assert "came first: pages/abs/abrs/prevent_endless_loops.md" in lines[5]
    assert "miss      concept    -       miss" in lines
    assert "came first: (no result at all)" in report
    assert "no page   concept    -       gone" in lines
    assert "identifier         2    50.0%   100.0%" in lines
    assert "concept            2    50.0%    50.0%" in lines
    assert "all                4    50.0%    75.0%" in lines
    assert "Not counted: 1 queries" in report


def test_a_page_below_the_fifth_place_is_not_a_top_five_hit(cfg, tmp_path):
    docs = [doc(f"p{n}", f"Loop {n}", "loop " * (9 - n)) for n in range(8)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    order = files(find(cfg, "loop"))
    text = "".join(
        f"- {{id: q{place}, type: concept, query: loop, expect: [{order[place - 1]}]}}\n"
        for place in (1, 5, 6)
    )
    with SearchIndex(cfg.output, cfg.search) as index:
        rows = evaluate(index, load_golden(golden_file(tmp_path, text)))
    assert [r.rank for r in rows] == [1, 5, 6]
    assert hit_rates(rows)["concept"] == (3, 1 / 3, 2 / 3)


def test_evaluate_names_the_query_with_an_unknown_section(built, tmp_path):
    text = "- {id: bad, type: concept, query: loop, section: Nowhere, expect: [pages/abs/home.md]}"
    with SearchIndex(built.output, built.search) as index:
        with pytest.raises(SearchError, match="golden query bad: no page is under"):
            evaluate(index, load_golden(golden_file(tmp_path, text)))


def test_hit_rates_leave_out_a_type_without_a_judged_query(built, tmp_path):
    text = "- {id: a, type: concept, query: forever, expect: [pages/abs/moved.md]}"
    with SearchIndex(built.output, built.search) as index:
        rows = evaluate(index, load_golden(golden_file(tmp_path, text)))
    assert hit_rates(rows) == {}
    assert "Not counted: 1 queries" in eval_report(rows, 6)


# --------------------------------------------------------------------------- commands


@pytest.fixture
def run(built, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    return cli.main


def test_search_command_prints_title_path_file_and_excerpt(run, built, capsys):
    assert run(["search", "how", "do", "I", "stop", "a", "loop", "running", "forever"]) == 0
    out = capsys.readouterr().out
    page = built.output.output_dir / "pages/abs/abrs/prevent_endless_loops.md"
    assert out.startswith('2 pages for "how do I stop a loop running forever", best first')
    assert "Text is an excerpt of the page; words that match are in [brackets]." in out
    assert "To read a page, open its File." in out
    assert "1. Prevent Endless Loops" in out
    assert "   Path: ABR/S > Customization guidelines" in out
    assert f"   File: {page}" in out
    assert "   Text: Every [loop] needs an exit condition" in out
    assert page.is_file()


def test_search_command_limit_section_and_top_level_pages(run, capsys):
    assert run(["search", "loop order", "--section", "abr/s", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith('1 page under section abr/s for "loop order", best first.')
    assert "\n2. " not in out
    assert "search again with more specific words" in out  # there were more matches
    assert run(["search", "welcome"]) == 0
    out = capsys.readouterr().out
    assert "   Path: (top level)" in out
    assert "search again with more specific words" not in out


def test_search_command_without_a_match_says_what_to_try(run, capsys):
    assert run(["search", "xylophone"]) == 0
    out = capsys.readouterr().out
    assert out.startswith('No page matches "xylophone".')
    assert "without --section" not in out
    assert run(["search", "consolidator", "--section", "Payments"]) == 0
    out = capsys.readouterr().out
    assert 'No page under section payments matches "consolidator".' in out
    assert "Or search again without --section." in out


def test_search_command_json(run, built, capsys):
    assert run(["search", "forever", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"] == "forever" and payload["total"] == 1
    assert payload["output_dir"] == str(built.output.output_dir)
    assert payload["sections"] == []
    (hit,) = payload["results"]
    assert hit["file"] == "pages/abs/abrs/prevent_endless_loops.md"
    assert set(hit) == {"rank", "title", "path", "file", "url", "snippet", "score"}
    assert run(["search", "loop", "--json", "--limit", "1"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 2 and len(payload["results"]) == 1  # total counts beyond the limit


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["search"], "nothing to search for"),
        (["search", "  "], "nothing to search for"),
        (["search", "?"], "no word to search for"),
        (["search", "loop", "--section", "Nowhere"], "no page is under the section"),
        (["search", "loop", "--limit", "0"], "limit must be 1 or more"),
        (["search", "loop", "--eval", "x.yaml"], "--eval FILE runs the queries of FILE"),
        (["search", "--eval", "x.yaml", "--section", "Payments"], "--eval FILE runs the queries"),
        (["search", "--eval", "x.yaml", "--limit", "3"], "--eval FILE runs the queries"),
        (["search", "--eval", "x.yaml", "--json"], "--eval FILE runs the queries"),
        (["search", "--eval", "x.yaml", ""], "--eval FILE runs the queries"),
        (["search", "--eval", "", "loop"], "--eval needs the path"),
        (["search", "--eval", " "], "--eval needs the path"),
        (["search", "--eval", "absent.yaml"], "cannot read the golden query file"),
    ],
)
def test_search_command_errors_exit_1_with_a_message(run, capsys, argv, message):
    assert run(argv) == cli.EXIT_ERROR
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""


def test_search_command_without_an_index_exits_1(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    assert cli.main(["search", "loop"]) == cli.EXIT_ERROR
    assert "no search index at" in capsys.readouterr().err


def test_search_command_writes_no_log_file_and_creates_no_data_directory(run, built, capsys):
    assert run(["search", "loop"]) == 0
    assert not built.paths.log_dir.exists()
    assert not built.paths.log_dir.parent.exists()


def test_search_command_eval_prints_the_hit_rates(run, tmp_path, capsys):
    assert run(["search", "--eval", str(golden_file(tmp_path, GOLDEN))]) == 0
    out = capsys.readouterr().out
    assert "identifier         2    50.0%   100.0%" in out
    assert "Not counted: 1 queries" in out


def test_index_command_updates_and_rebuilds(run, built, capsys):
    target = built.output.output_dir / "index.sqlite"
    assert run(["index"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == str(target)
    assert "6 pages (0 added, 0 updated, 0 removed, 6 unchanged)" in captured.err
    assert "Removed the old search index" not in captured.err
    assert run(["index", "--rebuild"]) == 0
    err = capsys.readouterr().err
    assert "Removed the old search index" in err
    assert "6 pages (6 added, 0 updated, 0 removed, 0 unchanged), built anew" in err
    assert is_search_index(target)


def test_index_command_needs_no_crawl_data(run, built):
    assert not built.paths.state_file.exists() and not built.paths.raw_dir.exists()
    (built.output.output_dir / "index.sqlite").unlink()
    assert run(["index"]) == 0
    assert find(built, "forever").hits
    assert not built.paths.log_dir.parent.exists()  # and creates no data/ directory


def test_index_command_reports_files_that_are_not_pages(run, built, capsys):
    (built.output.output_dir / "pages" / "notes.md").write_text("mine", encoding="utf-8")
    assert run(["index"]) == 0
    assert "1 files under" in capsys.readouterr().err


def test_index_command_fails_without_pages_and_over_a_foreign_file(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    assert cli.main(["index"]) == cli.EXIT_ERROR
    assert "no page files under" in capsys.readouterr().err
    assert not cfg.output.output_dir.exists()
    assert cli.main(["index", "--rebuild"]) == cli.EXIT_ERROR
    assert "no page files under" in capsys.readouterr().err
    assert not cfg.output.output_dir.exists()
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    target = cfg.output.output_dir / "index.sqlite"
    target.write_text("mine", encoding="utf-8")
    assert cli.main(["index", "--rebuild"]) == cli.EXIT_ERROR  # --rebuild deletes only its own
    assert "not a search index this tool wrote" in capsys.readouterr().err
    assert target.read_text(encoding="utf-8") == "mine"


class _Damaged:
    """A connection to an index with a broken page: opening worked, reading does not."""

    def execute(self, *args):
        raise sqlite3.DatabaseError("database disk image is malformed")

    def close(self):
        pass


def test_a_page_that_turns_out_damaged_later_is_an_error_not_a_traceback(built, tmp_path):
    with SearchIndex(built.output, built.search) as index:
        index._conn.close()
        index._conn = _Damaged()
        for call in (index.page_count, index.top_sections, lambda: index.has_page("x")):
            with pytest.raises(SearchError, match="is damaged.*run `avaloqdoc index`"):
                call()
        with pytest.raises(SearchError, match="is damaged.*run `avaloqdoc index`"):
            index.check()
        with pytest.raises(SearchError, match="is damaged.*run `avaloqdoc index`"):
            evaluate(index, load_golden(golden_file(tmp_path, GOLDEN)))


def test_status_and_eval_report_a_damaged_index_without_a_traceback(
    run, built, monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr(
        SearchIndex,
        "_rows",
        lambda self, *a: (_ for _ in ()).throw(
            SearchError(search._sqlite_message(self.path, sqlite3.DatabaseError("malformed")))
        ),
    )
    assert run(["status"]) == 0
    assert "(not usable: the search index" in capsys.readouterr().out
    assert run(["search", "--eval", str(golden_file(tmp_path, GOLDEN))]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "run `avaloqdoc index`" in err and "unhandled error" not in err


def test_status_finds_damage_that_counting_the_pages_does_not(run, built, monkeypatch, capsys):
    real = SearchIndex._rows

    def checked(self, sql, parameters=()):
        if sql.startswith("PRAGMA quick_check"):  # as SQLite words it: over two lines
            return [
                ("*** in database main ***\nTree 7 page 12: btreeInitPage() returns error code 11",)
            ]
        return real(self, sql, parameters)

    monkeypatch.setattr(SearchIndex, "_rows", checked)
    assert run(["status"]) == 0
    line = capsys.readouterr().out.splitlines()[-1]  # one line, advice included
    assert line.startswith("search:") and "not usable" in line
    assert "is damaged (*** in database main *** Tree 7 page 12" in line
    assert "run `avaloqdoc index`" in line


def test_a_value_that_is_not_text_is_an_error_not_a_traceback(built):
    with SearchIndex(built.output, built.search) as index:
        with pytest.raises(SearchError, match="not valid text"):
            index.has_page("pages/abs/\udcff.md")


def test_the_help_says_that_status_shows_the_search_index():
    assert "the state of the search index" in " ".join(cli.build_parser().format_help().split())


def test_status_describes_the_search_index(run, built, capsys):
    assert run(["status"]) == 0
    assert "index.sqlite (6 pages, tokenizer 'porter unicode61" in capsys.readouterr().out
    assert not built.paths.log_dir.parent.exists()  # status creates no data/ directory
    (built.output.output_dir / "index.sqlite").unlink()
    assert run(["status"]) == 0
    assert "index.sqlite (missing: run build or index)" in capsys.readouterr().out
    (built.output.output_dir / "index.sqlite").write_text("mine", encoding="utf-8")
    assert run(["status"]) == 0
    assert "(not usable: " in capsys.readouterr().out


# --------------------------------------------------------------------------- build


def topic(title, text):
    return (
        "<html><head><title>x</title></head><body><div id='mc-main-content'>"
        f"<h1>{title}</h1><p>{text}</p></div></body></html>"
    )


@pytest.fixture
def crawled_state(cfg, monkeypatch):
    """(config, manifest pages, function that writes a manifest) for `main(["build"])`."""
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    cfg.paths.raw_dir.mkdir(parents=True)
    pages = {}
    for name, title, text, crumbs in (
        (
            "loops",
            "Prevent Endless Loops",
            "Every loop needs an exit condition, always.",
            ["ABR/S"],
        ),
        (
            "orders",
            "Payment orders",
            "A payment order is booked at the end of the day.",
            ["Payments"],
        ),
    ):
        raw = cfg.paths.raw_dir / f"{name}.html"
        raw.write_text(topic(title, text), encoding="utf-8")
        pages[f"https://docs.avaloq.com/abs/{name}.htm"] = {
            "raw_path": raw.relative_to(cfg.root).as_posix(),
            "toc_path": crumbs,
            "toc_title": title,
        }

    def write_state(entries):
        cfg.paths.state_file.write_text(
            json.dumps({"last_run": "2026-09-30T00:00:00", "roots": {}, "pages": entries}),
            encoding="utf-8",
        )

    write_state(pages)
    return cfg, pages, write_state


def test_build_writes_the_search_index_of_the_pages_it_wrote(crawled_state, capsys):
    cfg, _, _ = crawled_state
    assert cli.main(["build"]) == cli.EXIT_OK
    assert "2 pages (2 added, 0 updated, 0 removed, 0 unchanged), built anew" in (
        capsys.readouterr().err
    )
    (hit,) = find(cfg, "exit condition").hits
    assert (hit.file, hit.title, hit.path) == (
        "pages/abs/loops.md",
        "Prevent Endless Loops",
        "ABR/S",
    )
    assert (cfg.output.output_dir / hit.file).is_file()
    assert cli.main(["build"]) == cli.EXIT_OK
    assert "2 pages (0 added, 0 updated, 0 removed, 2 unchanged)" in capsys.readouterr().err


def test_build_takes_a_page_that_left_the_manifest_out_of_the_index(crawled_state):
    cfg, pages, write_state = crawled_state
    assert cli.main(["build"]) == cli.EXIT_OK
    del pages["https://docs.avaloq.com/abs/orders.htm"]
    write_state(pages)
    assert cli.main(["build"]) == cli.EXIT_OK
    assert find(cfg, "payment").hits == []
    with SearchIndex(cfg.output, cfg.search) as index:
        assert index.page_count() == 1


def test_build_of_no_pages_leaves_an_index_of_no_pages(crawled_state, capsys):
    cfg, pages, write_state = crawled_state
    assert cli.main(["build"]) == cli.EXIT_OK
    write_state({url: {"final_url": url} for url in pages})  # nothing has raw HTML any more
    assert cli.main(["build"]) == cli.EXIT_OK
    with SearchIndex(cfg.output, cfg.search) as index:
        assert index.page_count() == 0
        assert index.search("loop").hits == []


def test_build_refuses_before_writing_anything_if_the_index_target_is_not_its_own(
    crawled_state, capsys
):
    cfg, _, _ = crawled_state
    cfg.output.output_dir.mkdir(parents=True)
    target = cfg.output.output_dir / "index.sqlite"
    target.write_text("my notes", encoding="utf-8")
    assert cli.main(["build"]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "not a search index this tool wrote" in err
    assert "then run `avaloqdoc build`" in err and "run `avaloqdoc index`" not in err
    assert sorted(p.name for p in cfg.output.output_dir.iterdir()) == ["index.sqlite"]
    assert target.read_text(encoding="utf-8") == "my notes"


# --------------------------------------------------------------------------- clean


def test_clean_removes_the_search_index_unless_the_indexes_are_kept(built):
    target = built.output.output_dir / "index.sqlite"
    journal = built.output.output_dir / "index.sqlite-journal"
    journal.write_bytes(b"x")
    assert target in clean_targets(built)
    assert journal in clean_targets(built)
    kept = clean_targets(built, keep_index=True)
    assert target not in kept and journal not in kept


def test_clean_leaves_a_file_of_someone_else_in_the_place_of_the_index(cfg, monkeypatch, capsys):
    cfg.output.output_dir.mkdir(parents=True)
    target = cfg.output.output_dir / "index.sqlite"
    target.write_text("mine", encoding="utf-8")
    (cfg.output.output_dir / "index.sqlite-journal").write_text("mine too", encoding="utf-8")
    assert clean_targets(cfg) == []
    (cfg.output.output_dir / "llms.txt").write_text("x", encoding="utf-8")  # something to list
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    assert cli.main(["clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "left alone: output/index.sqlite (not a search index this tool wrote)" in out
    (cfg.paths.raw_dir / "x.html").parent.mkdir(parents=True)  # something `--keep-index` cleans
    (cfg.paths.raw_dir / "x.html").write_text("<p>x</p>", encoding="utf-8")
    assert cli.main(["clean", "--dry-run", "--keep-index"]) == 0
    out = capsys.readouterr().out
    assert "data/raw/" in out and "left alone" not in out
    assert not cfg.paths.log_dir.exists()  # a dry run writes no log file


# --------------------------------------------------------------------------- more cases


def test_equal_scores_keep_their_order_after_an_update(cfg):
    names = ("a", "b", "c")
    write_outputs(
        [doc(n, "Same", "identical text") for n in names],
        cfg.output,
        name="N",
        description="",
        when="x",
    )
    build_index(cfg.output, cfg.search)
    # "a" changes in a way that keeps its score for "identical": it gets the highest rowid
    write_outputs(
        [
            doc("a", "Same", "identical words"),
            *[doc(n, "Same", "identical text") for n in names[1:]],
        ],
        cfg.output,
        name="N",
        description="",
        when="x",
    )
    build_index(cfg.output, cfg.search)
    assert files(find(cfg, "identical")) == ["pages/abs/a.md", "pages/abs/b.md", "pages/abs/c.md"]


def test_a_failure_during_a_tokenizer_change_keeps_the_old_index(built, monkeypatch):
    target = built.output.output_dir / "index.sqlite"
    before = target.read_bytes()
    real = search.read_pages

    def failing(out):
        for number, record in enumerate(real(out)):
            if number == 3:
                raise RuntimeError("disk trouble")
            yield record

    monkeypatch.setattr(search, "read_pages", failing)
    with pytest.raises(RuntimeError):
        build_index(built.output, replace(built.search, tokenizer="unicode61"))
    monkeypatch.undo()
    assert target.read_bytes() == before
    assert len(find(built, "loops").hits) == 2  # still the porter index


def test_the_excerpt_is_one_line(cfg):
    write_outputs(
        [doc("x", "T", "alpha\n\nbeta gamma\n- delta")],
        cfg.output,
        name="N",
        description="",
        when="x",
    )
    build_index(cfg.output, cfg.search)
    (hit,) = find(cfg, "gamma").hits
    assert hit.snippet == "alpha beta [gamma] - delta"


def test_the_excerpt_length_comes_from_the_config(cfg):
    write_outputs(
        [doc("x", "T", " ".join(f"w{n}" for n in range(60)) + " target")],
        cfg.output,
        name="N",
        description="",
        when="x",
    )
    build_index(cfg.output, cfg.search)
    short = replace(cfg.search, snippet_tokens=3)
    with SearchIndex(cfg.output, short) as index:
        (hit,) = index.search("target").hits
    assert hit.snippet == "... w58 w59 [target]"


def test_the_excerpt_is_from_the_body(cfg):
    write_outputs(
        [doc("x", "Zebra crossing", "Body text about roads. zebra once.")],
        cfg.output,
        name="N",
        description="",
        when="x",
    )
    build_index(cfg.output, cfg.search)
    (hit,) = find(cfg, "crossing").hits  # only the title says "crossing"
    assert hit.snippet.startswith("Body text about roads")


def test_evaluation_looks_twenty_deep_whatever_the_limit(cfg, tmp_path):
    docs = [doc(f"p{n:02}", f"Loop {n}", "loop " * (30 - n)) for n in range(25)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    order = files(find(cfg, "loop", limit=25))
    text = "".join(
        f"- {{id: q{p}, type: concept, query: loop, expect: [{order[p - 1]}]}}\n" for p in (20, 21)
    )
    small = replace(cfg.search, limit=1)
    with SearchIndex(cfg.output, small) as index:
        rows = evaluate(index, load_golden(golden_file(tmp_path, text)))
    assert [r.rank for r in rows] == [20, None]


def test_plain_text_drops_header_cells_and_colspans():
    md = '<table>\n<tr>\n<th colspan="2">\n\nHead\n\n</th>\n<th></th>\n</tr>\n</table>'
    assert plain_text(md) == "Head"


def test_plain_text_fences_follow_commonmark():
    md = "~~~\n<table>\n~~~\n<tr>\n````\n```\n<td>\n````\n<table>"
    assert plain_text(md) == "~~~\n<table>\n~~~\n````\n```\n<td>\n````"


def test_a_longer_fence_closes_and_another_character_does_not():
    assert plain_text("```\n<tr>\n````\n<td>") == "```\n<tr>\n````"
    assert plain_text("```\n~~~\n<tr>\n```\n<td>") == "```\n~~~\n<tr>\n```"


def test_skipped_files_are_reported_in_file_name_order(built):
    pages = built.output.output_dir / "pages"
    (pages / "zz.md").write_text("mine", encoding="utf-8")
    (pages / "abs" / "aa.md").write_text("mine", encoding="utf-8")
    assert build_index(built.output, built.search).skipped == ["pages/abs/aa.md", "pages/zz.md"]


def test_the_index_is_not_written_through_a_link_at_the_shm_name(cfg, tmp_path):
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    outside = tmp_path / "o"
    outside.write_bytes(b"")
    (cfg.output.output_dir / "index.sqlite-shm").symlink_to(outside)
    with pytest.raises(OutputError, match="symbolic link"):
        build_index(cfg.output, cfg.search)


def test_clean_leaves_a_directory_at_the_journal_name(built, monkeypatch, capsys):
    d = built.output.output_dir / "index.sqlite-journal"
    d.mkdir()
    assert d not in clean_targets(built)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    assert cli.main(["clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "left alone: output/index.sqlite-journal (a symbolic link or not a file)" in out
    assert d.is_dir()


def test_clean_leaves_a_link_at_the_wal_name(built, monkeypatch, capsys):
    other = built.output.output_dir / "other.bin"
    other.write_bytes(b"theirs")
    link = built.output.output_dir / "index.sqlite-wal"
    link.symlink_to(other)
    assert link not in clean_targets(built)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    assert cli.main(["clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "left alone: output/index.sqlite-wal (a symbolic link or not a file)" in out
    assert other.read_bytes() == b"theirs"


def test_search_json_keeps_non_ascii_text_readable(built, monkeypatch, capsys):
    write_outputs(
        [doc("u", "Zürich", "Überweisung café")], built.output, name="N", description="", when="x"
    )
    build_index(built.output, built.search)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    assert cli.main(["search", "café", "--json"]) == 0
    assert '"title": "Zürich"' in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        "# Title\nx\nSource: u\nFetched: x\n\nbody",
        "# Title\n\nSource: u\nFetched: x\nPath: A > B\nbody",
    ],
)
def test_parse_page_rejects_more_malformed_headers(text):
    assert parse_page(text) is None


def test_an_underscore_is_not_a_word(built):
    with pytest.raises(SearchError, match="no word"):
        find(built, "_ __")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[]", "must be a list"),
        ("- {id: a, type: concept, query: q, expect: ['  ']}", "`expect` must list"),
        ("- {id: a, type: concept, query: q, expect: [a], section: [1]}", "`section` must be"),
        ("- {id: a, type: concept, query: q, expect: [a], section: 0}", "`section` must be"),
        ("- {id: a, type: concept, query: q, expect: [a], gap: []}", "`gap` must be"),
        ("- {id: a, type: concept, query: q, expect: [a], gap: 0}", "`gap` must be"),
        ("- id: a\n  type: concept\n  query: q\n  expect: [a]\n  expect: [b]\n", "given twice"),
        ("- {id: a, id: b, type: concept, query: q, expect: [a]}", "given twice"),
        ("- {id: a, type: concept, query: q, expect: [a], ? [1, 2]\n  : z}", "cannot be a key"),
        ("- {id: a, type: concept, query: q, expect: [a], notes: 5}", "`notes` must be a text"),
        ("- {id: a, type: concept, query: q, expect: [a], section: '>'}", "`section`: invalid"),
        (
            "- {id: a, type: concept, query: q, expect: [a], section: [Payments, '']}",
            "`section`: invalid",
        ),
    ],
)
def test_load_golden_rejects_more(tmp_path, text, message):
    with pytest.raises(SearchError, match=message):
        load_golden(golden_file(tmp_path, text))


def test_load_golden_takes_yaml_merge_keys_as_safe_load_does(tmp_path):
    text = "- &base {type: concept, query: q, expect: [a]}\n- {id: a, <<: *base}\n- {id: b, <<: *base}\n"
    with pytest.raises(SearchError, match="query 1: `id` must be"):  # the anchor itself has no id
        load_golden(golden_file(tmp_path, text))
    text = "- &base {id: a, type: concept, query: q, expect: [a]}\n- {<<: *base, id: b}\n"
    assert [q.id for q in load_golden(golden_file(tmp_path, text))] == ["a", "b"]


def test_a_golden_file_that_is_not_utf8_is_an_error_not_a_traceback(tmp_path):
    path = tmp_path / "golden.yaml"
    path.write_bytes("- {id: a, type: concept, query: caf\xe9, expect: [a]}\n".encode("latin-1"))
    with pytest.raises(SearchError, match="not valid YAML"):
        load_golden(path)


def test_load_golden_strips_blanks_and_takes_an_empty_section_or_gap_as_none(tmp_path):
    text = "- {id: a, type: concept, query: q, expect: [' pages/x.md '], section: '', gap: ~}"
    (query,) = load_golden(golden_file(tmp_path, text))
    assert query.expect == ("pages/x.md",) and query.sections == () and query.gap == ""


@pytest.mark.parametrize(
    ("error", "message"),
    [
        ("database is locked", "in use by another avaloqdoc process"),
        ("database is busy", "in use by another avaloqdoc process"),
        ("no such module: fts5", "no FTS5 full-text module"),
        # damage that is still there after the index was built anew
        (
            "database disk image is malformed",
            r"sqlite is damaged \(database disk image is malformed\) and could not be replaced; "
            "delete the file",
        ),
        (
            "file is not a database",
            r"sqlite is damaged \(file is not a database\) and could not be replaced; delete",
        ),
        (
            "vtable constructor failed: pages_fts",
            r"sqlite is damaged \(vtable constructor failed: pages_fts\) and could not be replaced",
        ),
        (
            "no such tokenizer: newtok",
            r"sqlite was built with a tokenizer that this Python's SQLite does not have "
            r"\(no such tokenizer: newtok\) and could not be replaced",
        ),
        (
            "some error SQLite may report one day",
            "if this persists, run `avaloqdoc index --rebuild`",
        ),
        ("database or disk is full", "the index is as it was before"),
        ("attempt to write a readonly database", "cannot write.*not writable for this user"),
        ("unable to open database file", "cannot write.*not writable for this user"),
        ("disk I/O error", "file system reported an error writing the search index"),
    ],
)
def test_sqlite_errors_while_writing_say_what_to_do(built, monkeypatch, error, message):
    def boom(*a, **k):
        raise sqlite3.OperationalError(error)

    monkeypatch.setattr(search, "_sync", boom)
    with pytest.raises(SearchError, match=message):
        build_index(built.output, built.search)


def test_search_prints_utf8_on_a_narrow_console(built, monkeypatch):
    write_outputs(
        [doc("u", "Zürich – Straße", "Überweisung café")],
        built.output,
        name="N",
        description="",
        when="x",
    )
    build_index(built.output, built.search)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    assert cli.main(["search", "café"]) == 0
    sys.stdout.flush()
    assert "Zürich – Straße" in raw.getvalue().decode("utf-8")


def test_build_reports_an_index_error_without_a_traceback(crawled_state, monkeypatch, capsys):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(search, "_sync", boom)
    assert cli.main(["build"]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "in use by another avaloqdoc process" in err
    assert "unhandled error" not in err


def test_digest_separates_fields(cfg):
    write_outputs([doc("x", "T", "Body")], cfg.output, name="N", description="", when="x")
    (record,) = search.read_pages(cfg.output)
    moved = replace(record, title=record.title + "h", url=record.url[1:])
    assert moved.digest != record.digest


def test_top_sections_sorted_ignoring_case(cfg):
    docs = [doc("a", "A", "loop", ("Beta",)), doc("b", "B", "loop", ("alpha",))]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    with pytest.raises(SearchError, match="sections are: alpha; Beta"):
        find(cfg, "loop", sections=["nope"])


def test_search_does_not_open_an_index_through_a_symbolic_link(built, tmp_path):
    target = built.output.output_dir / "index.sqlite"
    moved = tmp_path / "elsewhere.sqlite"
    target.rename(moved)
    target.symlink_to(moved)
    with pytest.raises(SearchError, match="is a symbolic link or not a file"):
        SearchIndex(built.output, built.search)


def test_operators_in_a_query_are_words_not_syntax(built):
    # As FTS5 syntax this would exclude the page that says "forever"; as words it finds it.
    assert "pages/abs/abrs/prevent_endless_loops.md" in files(find(built, "loop AND NOT forever"))
    assert files(find(built, "NOT forever")) == ["pages/abs/abrs/prevent_endless_loops.md"]
    # Not a column filter: one word, so the phrase "title forever", which no page has.
    assert find(built, "title:forever").hits == []
    assert find(built, "body:loop").hits == []
    assert find(built, "fore*").hits == []  # no prefix search either


def test_a_limit_beyond_what_one_statement_can_bind_still_gets_every_excerpt(cfg):
    docs = [doc(f"p{n:04}", f"Page {n}", f"loop number{n}") for n in range(1200)]
    write_outputs(docs, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    with SearchIndex(cfg.output, cfg.search) as index:
        # SQLite's own limit is 32,766 variables; lowered here so that 1,200 pages pass it
        index._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 600)
        result = index.search("loop", limit=40_000)
    assert len(result.hits) == 1200
    assert all("[loop]" in hit.snippet for hit in result.hits)


@pytest.mark.parametrize("command", [["index"], ["status"], ["search", "forever"]])
def test_a_path_the_console_cannot_encode_is_no_traceback(tmp_path, monkeypatch, command):
    root = tmp_path / "文件"
    root.mkdir()
    cfg = load_config(ROOT / "config" / "avaloq.yaml", root=root)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    write_outputs(DOCS, cfg.output, name="N", description="", when="x")
    build_index(cfg.output, cfg.search)
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert cli.main(command) == 0
    sys.stdout.flush()
    assert b"index.sqlite" in raw.getvalue() or b"Prevent Endless Loops" in raw.getvalue()


def test_clean_reports_a_file_it_may_not_delete(built, monkeypatch, capsys):
    from avaloqdoc import clean

    def denied(paths, prune_under=None):
        raise PermissionError(13, "Permission denied", str(paths[0]))

    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    monkeypatch.setattr(clean, "remove", denied)
    assert cli.main(["clean", "--yes"]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "could not delete everything" in err and "unhandled error" not in err


def test_build_says_so_before_writing_anything_if_sqlite_has_no_fts5(
    crawled_state, monkeypatch, capsys
):
    cfg, _, _ = crawled_state

    def no_fts5(*args):
        raise SearchError(search._sqlite_message(cfg.root, sqlite3.Error("no such module: fts5")))

    monkeypatch.setattr(search, "require_fts5", no_fts5)
    assert cli.main(["build"]) == cli.EXIT_ERROR
    assert "no FTS5 full-text module" in capsys.readouterr().err
    assert not cfg.output.output_dir.exists()


def test_require_fts5_passes_here_and_names_the_module_when_it_is_missing(monkeypatch):
    search.require_fts5()
    real = sqlite3.connect

    class NoFts(sqlite3.Connection):
        def execute(self, sql, *args):
            if "fts5" in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=NoFts, **k))
    with pytest.raises(SearchError, match="no FTS5 full-text module"):
        search.require_fts5()


def test_a_refused_deletion_is_a_message_also_when_the_index_could_not_be_opened(
    built, monkeypatch
):
    """The retry closes the remover's connection; when there is none (the file could not be
    opened at all) the refusal is reported as it is, not as a crash."""
    target = built.output.output_dir / "index.sqlite"

    def cannot_open(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")

    def refused(self, *a, **k):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(search, "_connect_existing", cannot_open)
    monkeypatch.setattr(Path, "unlink", refused)
    with pytest.raises(SearchError, match="cannot delete the search index"):
        search.remove_index(built.output, built.search)
    assert target.exists()


def test_an_index_without_a_stored_tokenizer_is_not_taken_for_a_missing_tokenizer(built):
    target = built.output.output_dir / "index.sqlite"
    with contextlib.closing(sqlite3.connect(target, isolation_level=None)) as conn:
        conn.execute("DELETE FROM meta WHERE key = 'tokenizer'")
    full = sqlite3.OperationalError("database or disk is full")
    assert search._lacks_the_tokenizer_of(target, full) is False
    assert "the index is as it was before" in search._sqlite_message(target, full, writing=True)
    with contextlib.closing(sqlite3.connect(target, isolation_level=None)) as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES ('tokenizer', x'00ff')")  # not text
    assert search._lacks_the_tokenizer_of(target, full) is False


def test_a_busy_index_is_not_opened_again_to_ask_for_its_tokenizer(built, monkeypatch):
    """A locked index answers "in use" at once: asking for its tokenizer would wait for the
    lock a second time, and could call a busy index one with an unknown tokenizer."""
    target = built.output.output_dir / "index.sqlite"
    monkeypatch.setattr(
        search, "_connect_existing", lambda *a, **k: pytest.fail("the index was opened again")
    )
    for words in ("database is locked", "database is busy"):
        busy = sqlite3.OperationalError(words)
        assert search._lacks_the_tokenizer_of(target, busy) is False
        assert "in use by another avaloqdoc process" in search._sqlite_message(target, busy)


def test_an_sqlite_without_fts5_is_not_taken_for_a_missing_tokenizer(built, monkeypatch):
    """The tokenizer of an index is tried on an FTS5 table in memory. Where FTS5 itself is
    missing that try fails for every tokenizer, and must not be read as "this one is not
    known here": the message about the missing module is the right one."""
    real = sqlite3.connect
    target = built.output.output_dir / "index.sqlite"

    class NoFts(sqlite3.Connection):
        def execute(self, sql, *args):
            if "fts5" in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real(*a, factory=NoFts, **k))
    vague = sqlite3.OperationalError("SQL logic error")
    assert search._lacks_the_tokenizer_of(target, vague) is False
    assert "tokenizer" not in search._sqlite_message(target, vague)


def test_a_path_sqlite_cannot_take_as_a_uri_is_opened_plainly_and_still_not_written(
    built, monkeypatch
):
    real = sqlite3.connect
    calls = []

    def connect(database, *args, **kwargs):
        calls.append(kwargs.get("uri", False))
        if kwargs.get("uri"):  # what SQLite says to file://server/share/... on Windows
            raise sqlite3.OperationalError("invalid uri authority: server")
        return real(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with SearchIndex(built.output, built.search) as index:
        assert files(index.search("forever")) == ["pages/abs/abrs/prevent_endless_loops.md"]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            index._conn.execute("DELETE FROM pages")
    assert calls == [True, False]


def test_a_page_file_whose_name_is_not_text_is_skipped_not_a_crash(built, monkeypatch):
    real = search.page_files

    def with_odd_name(out):
        pages = real(out)
        return [("pages/abs/odd\udcff.md", pages[0][1]), *pages]

    monkeypatch.setattr(search, "page_files", with_odd_name)
    stats = build_index(built.output, built.search)
    assert stats.skipped == ["pages/abs/odd\\udcff.md"]
    assert stats.pages == len(DOCS)


def test_pages_in_a_directory_that_may_not_be_read_are_an_error_not_a_traceback(built, monkeypatch):
    def denied(self, pattern):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "rglob", denied)
    with pytest.raises(SearchError, match="cannot read the page files"):
        build_index(built.output, built.search)


# --------------------------------------------------------------------------- config


def config_with(tmp_path, search_yaml):
    text = (ROOT / "config" / "avaloq.yaml").read_text(encoding="utf-8")
    head = text.split("\nsearch:\n")[0]
    path = tmp_path / "config" / "avaloq.yaml"
    path.parent.mkdir()
    path.write_text(head + "\n" + search_yaml, encoding="utf-8")
    return path


def test_the_shipped_config_sets_the_search_defaults(cfg):
    assert cfg.search.index_file == "index.sqlite"
    assert cfg.search.tokenizer == "porter unicode61 remove_diacritics 2"
    assert (cfg.search.weight_title, cfg.search.weight_path, cfg.search.weight_body) == (
        10.0,
        5.0,
        1.0,
    )
    assert (cfg.search.snippet_tokens, cfg.search.limit) == (32, 20)


def test_a_config_without_a_search_section_gets_the_same_defaults(tmp_path, cfg):
    assert load_config(config_with(tmp_path, "")).search == cfg.search


def test_search_settings_are_read_from_the_config(tmp_path):
    loaded = load_config(
        config_with(
            tmp_path,
            "search:\n  index_file: find.db\n  tokenizer: \"unicode61 tokenchars '_'\"\n"
            "  weights: {title: 2, body: 0.5}\n  snippet_tokens: 10\n  limit: 5\n",
        )
    ).search
    assert loaded.index_file == "find.db"
    assert loaded.tokenizer == "unicode61 tokenchars '_'"
    assert (loaded.weight_title, loaded.weight_path, loaded.weight_body) == (2.0, 5.0, 0.5)
    assert (loaded.snippet_tokens, loaded.limit) == (10, 5)


@pytest.mark.parametrize(
    ("search_yaml", "message"),
    [
        ("search: text\n", "`search` must be a mapping"),
        ("search: [1]\n", "`search` must be a mapping"),
        ("search:\n  tokenizer: nonsense\n", "search.tokenizer.*'nonsense' is not usable"),
        ("search:\n  tokenizer: ''\n", "search.tokenizer"),
        ("search:\n  tokenizer: 5\n", "search.tokenizer"),
        ("search:\n  index_file: sub/index.sqlite\n", "plain file name"),
        ("search:\n  index_file: ../index.sqlite\n", "plain file name"),
        ("search:\n  index_file: ..\n", "plain file name"),
        ("search:\n  index_file: ''\n", "plain file name"),
        ("search:\n  index_file: 5\n", "plain file name"),
        ("search:\n  index_file: 'a\\\\b'\n", "plain file name"),
        ('search:\n  index_file: "a\\0b"\n', "plain file name"),
        ("search:\n  index_file: 'a:b'\n", "plain file name"),
        ("search:\n  index_file: 'index.sqlite '\n", "plain file name"),
        ("search:\n  index_file: 'index.'\n", "plain file name"),
        ("search:\n  index_file: CON\n", "plain file name"),
        ("search:\n  index_file: nul.sqlite\n", "plain file name"),
        ("search:\n  index_file: .hidden\n", "plain file name"),
        ("search:\n  index_file: LLMS.txt\n", "already uses"),
        ("search:\n  index_file: llms-full.txt\n", "already uses"),
        ("search:\n  index_file: index.md\n", "ends like a page file"),
        ("search:\n  index_file: index.MD\n", "ends like a page file"),
        ("search:\n  index_file: " + "a" * 100 + ".sqlite\n", "at most 100 characters"),
        ("search:\n  tokeniser: trigram\n", "unknown keys \\['tokeniser'\\]"),
        ("search:\n  tokenizer: \"unicode61 categories ''\"\n", "does not find the word"),
        ("search:\n  index_file: Pages\n", "plain file name with an extension"),
        ("search:\n  index_file: payments\n", "plain file name with an extension"),
        ("search:\n  weights: [1, 2, 3]\n", "must be a mapping"),
        ("search:\n  weights: {titel: 3}\n", "unknown keys \\['titel'\\]"),
        ("search:\n  weights: 0\n", "must be a mapping"),
        ("search:\n  weights: ''\n", "must be a mapping"),
        ("search:\n  weights: {title: -1}\n", "search.weights.title.*between 0 and 1000"),
        ("search:\n  weights: {path: 1001}\n", "search.weights.path.*between 0 and 1000"),
        ("search:\n  weights: {body: 1.0e+300}\n", "search.weights.body.*between 0 and 1000"),
        ("search:\n  weights: {title: true}\n", "search.weights.title.*number"),
        ("search:\n  weights: {body: .nan}\n", "search.weights.body.*number"),
        ("search:\n  weights: {title: 0, path: 0, body: 0}\n", "at least one"),
        ("search:\n  snippet_tokens: 0\n", "between 1 and 64"),
        ("search:\n  snippet_tokens: 65\n", "between 1 and 64"),
        ("search:\n  snippet_tokens: 2.5\n", "whole number"),
        ("search:\n  limit: 0\n", "search.limit"),
    ],
)
def test_bad_search_settings_are_config_errors(tmp_path, search_yaml, message):
    with pytest.raises(ConfigError, match=message):
        load_config(config_with(tmp_path, search_yaml))


def test_where_an_open_file_cannot_be_deleted_a_process_that_arrives_before_the_second_try_keeps_it(
    built, windows_file_rules, monkeypatch
):
    """The remover gives up its lock before it tries the deletion again. A process that opens
    the index in that moment keeps it, as Windows keeps any open file: the command ends with
    a message and the index is whole."""
    target = built.output.output_dir / "index.sqlite"
    real_unlink = Path.unlink
    arrived = []

    def unlink(self, *args, **kwargs):
        try:
            return real_unlink(self, *args, **kwargs)
        except PermissionError:
            if self == target and not arrived:  # the first refusal: another process opens it
                arrived.append(sqlite3.connect(target))
            raise

    monkeypatch.setattr(Path, "unlink", unlink)
    try:
        with pytest.raises(SearchError, match="cannot delete the search index"):
            remove_index(built.output, built.search)
        assert len(arrived) == 1 and is_search_index(target)
        assert arrived[0].execute("SELECT count(*) FROM pages").fetchone() == (len(DOCS),)
    finally:
        for conn in arrived:
            conn.close()
    assert remove_index(built.output, built.search) is True  # that process has left


def test_a_tokenizer_with_quotes_in_its_name_is_not_taken_for_a_missing_one(cfg):
    """The tokenizer the index names is tried as it is stored, quotes and all."""
    quoted = replace(cfg.search, tokenizer="unicode61 tokenchars '-_'")
    write_outputs(DOCS, cfg.output, name="N", description="", when="2026-09-30")
    build_index(cfg.output, quoted)
    target = cfg.output.output_dir / "index.sqlite"
    error = sqlite3.OperationalError("SQL logic error")
    assert search._lacks_the_tokenizer_of(target, error) is False


def test_clean_shows_no_path_in_another_way_than_from_the_project_root(built, monkeypatch, capsys):
    """`shown_from` gives forward slashes on every system (tried with Windows paths in
    test_portability.py); every path `clean` prints goes through it."""
    (built.output.output_dir / "index.sqlite-journal").mkdir()
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: built)
    monkeypatch.setattr(cli, "shown_from", lambda root, path: f"<{path.name}>")
    assert cli.main(["clean", "--dry-run"]) == 0
    out = capsys.readouterr().out
    listed = [line for line in out.splitlines() if line.startswith(("  ", "left alone: "))]
    assert len(listed) >= 3 and "left alone: <index.sqlite-journal> (" in out
    assert all(re.fullmatch(r"(  |left alone: )<[^<>/\\]+>/?( \(.*\))?", line) for line in listed)
