"""Independent contract tests for `avaloqdoc.flare` and `avaloqdoc.crawl`.

Everything here is offline: Playwright's `Page`, `BrowserContext` and
`APIRequestContext` are replaced by the small fakes below, and every path is
rooted in `tmp_path` via the `cfg` fixture from conftest.
"""

from __future__ import annotations

import hashlib
import re
import signal
from dataclasses import replace

import pytest
from playwright.sync_api import Error as PlaywrightError

from avaloqdoc.auth import AuthError
from avaloqdoc.crawl import (
    Crawler,
    Fetched,
    extract_links,
    is_allowed,
    normalize_url,
    raw_path_for,
)
from avaloqdoc.flare import (
    FlareError,
    TocEntry,
    TocInfo,
    build_entries,
    discover_toc,
    is_excluded,
    load_toc,
    matches_sections,
    normalize_sections,
    parse_toc_chunk,
    parse_toc_root,
    wanted_position,
)
from avaloqdoc.state import State

# ── fakes ───────────────────────────────────────────────────────────────────


class FakeResponse:
    """Stand-in for a Playwright APIResponse."""

    def __init__(self, url, status=200, body="", content_type="text/html", last_modified=None):
        self.url = url
        self.status = status
        self._body = body
        self.headers = {"content-type": content_type}
        if last_modified:
            self.headers["last-modified"] = last_modified

    def text(self):
        return self._body


class FakeRequestContext:
    """Stand-in for `context.request`; `routes` maps URL → FakeResponse|callable."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []  # (url, headers)

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(url, 404, "not found")
        if callable(route):
            return route(url, dict(headers or {}))
        return route


class FakeContext:
    def __init__(self, request):
        self.request = request


class FakePage:
    """Stand-in for a Playwright Page: only goto/url/eval_on_selector_all are used."""

    def __init__(self, scripts=None, url="about:blank", landing=None):
        self._scripts = list(scripts or [])
        self.url = url
        self._landing = landing  # URL the browser "ends up on" after goto
        self.goto_calls = []

    def goto(self, url, wait_until=None):
        self.goto_calls.append((url, wait_until))
        self.url = self._landing or url
        return None

    def eval_on_selector_all(self, selector, script):
        assert selector == "script[src]"
        return list(self._scripts)


DOCS = "https://docs.avaloq.com"
ROOT_URL = f"{DOCS}/abs/ABS_webhelp.htm"
TOC_JS = f"{DOCS}/abs/Data/Tocs/T.js"
CHUNK_JS = f"{DOCS}/abs/Data/Tocs/T_Chunk0.js"
HOME, ONE, TWO = f"{DOCS}/abs/Home.htm", f"{DOCS}/abs/a/one.htm", f"{DOCS}/abs/a/two.htm"

TOC_ROOT_JS = "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:[{i:1,c:0},{i:2,c:0}]}]}});"
TOC_CHUNK_JS = (
    "define({'Home.htm':{i:[0],t:['Home'],b:['']},"
    "'a/one.htm':{i:[1],t:['One'],b:['']},"
    "'a/two.htm':{i:[2],t:['Two'],b:['']}});"
)


def page_html(title="Topic", links=()):
    body = "".join(f'<a href="{href}">x</a>' for href in links)
    return (
        f"<html><head><title>{title} | doc</title></head><body><h1>{title}</h1>{body}</body></html>"
    )


def tune(cfg, **site):
    """Copy `cfg` with SiteConfig overrides (frozen dataclasses)."""
    return replace(cfg, site=replace(cfg.site, **site))


def quiet(cfg, **site):
    """Config for crawler tests: no politeness delay, no Flare roots, no seeds."""
    site.setdefault("delay_seconds", 0.0)
    site.setdefault("delay_jitter", 0.0)  # no real sleeps in crawler tests
    site.setdefault("seeds", [])
    return replace(tune(cfg, **site), flare=replace(cfg.flare, roots=[]))


@pytest.fixture(autouse=True)
def _never_really_sleeps(no_real_sleep):
    """Every test of this file runs under `no_real_sleep` (tests/conftest.py)."""


@pytest.fixture
def cfg(cfg):
    """The repo config with the fetch mode pinned: the fakes of this file answer the request
    channel, and an operator may switch the shipped `site.fetch_mode` to "browser"."""
    return replace(cfg, site=replace(cfg.site, fetch_mode="http"))


def send_sigint():
    """Deliver SIGINT to this process in a way that works on every system. On Windows
    `os.kill(os.getpid(), signal.SIGINT)` is no signal: it terminates the process, and with
    it the whole test run."""
    signal.raise_signal(signal.SIGINT)


def toc_routes(extra=None, root_js=TOC_ROOT_JS, chunk_js=TOC_CHUNK_JS):
    routes = {
        TOC_JS: FakeResponse(TOC_JS, 200, root_js, "application/javascript"),
        CHUNK_JS: FakeResponse(CHUNK_JS, 200, chunk_js, "application/javascript"),
    }
    routes.update(extra or {})
    return routes


def flare_crawler(cfg, routes, stamp="100", state=None, sections=None):
    """A Crawler wired to one Flare root whose TOC is served by `routes`."""
    cfg = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=list(sections or [])),
    )
    src = f"Data/Tocs/T.js?t={stamp}" if stamp else "Data/Tocs/T.js"
    page = FakePage(scripts=[f"Data/Tocs/T_Chunk0.js?t={stamp}", src])
    req = FakeRequestContext(routes)
    return cfg, Crawler(cfg, FakeContext(req), page, state or State()), req


# ══ flare.py ════════════════════════════════════════════════════════════════


def test_discover_toc_reads_stamp_and_skips_chunk_scripts():
    page = FakePage(
        scripts=["../js/other.js", "Data/Tocs/T_Chunk0.js?t=1699", "Data/Tocs/T.js?t=1699"],
        url=ROOT_URL,
    )
    info = discover_toc(page, ROOT_URL, "networkidle")
    assert info == TocInfo(ROOT_URL, TOC_JS, "1699")
    assert page.goto_calls == [(ROOT_URL, "networkidle")]


def test_discover_toc_without_stamp_returns_empty_string():
    page = FakePage(scripts=["Data/Tocs/T.js"], url=ROOT_URL)
    info = discover_toc(page, ROOT_URL, "load")
    assert info is not None and info.stamp == ""
    assert info.toc_js_url == TOC_JS


def test_discover_toc_resolves_relative_src_against_final_url():
    # The TOC <script> may sit above the root's directory; urljoin uses page.url.
    page = FakePage(scripts=["../Data/Tocs/T.js?t=7"], url=ROOT_URL, landing=ROOT_URL)
    info = discover_toc(page, ROOT_URL, "load")
    assert info.toc_js_url == f"{DOCS}/Data/Tocs/T.js"
    assert info.stamp == "7"


def test_discover_toc_none_when_no_toc_script():
    page = FakePage(scripts=["/js/app.js", None], url=ROOT_URL)
    assert discover_toc(page, ROOT_URL, "load") is None


@pytest.mark.parametrize("src", ["Data/Tocs/T.js?t=abc", "Data/Tocs/T.js?t=100&v=2"])
def test_discover_toc_is_blind_to_non_numeric_or_extra_query(src):
    """FRAGILE: the `$`-anchored numeric `?t=` is the only shape recognised."""
    page = FakePage(scripts=[src], url=ROOT_URL)
    assert discover_toc(page, ROOT_URL, "load") is None


def test_parse_toc_root_nested_tree_and_bom():
    n, prefix, tree = parse_toc_root("﻿" + TOC_ROOT_JS)
    assert (n, prefix) == (1, "T_Chunk")
    assert [c["i"] for c in tree["n"][0]["n"]] == [1, 2]


def test_parse_toc_root_requires_numchunks_prefix_and_tree():
    with pytest.raises(FlareError, match="numchunks"):
        parse_toc_root("define({prefix:'P',tree:{n:[]}});")
    with pytest.raises(FlareError, match="numchunks"):
        parse_toc_root("define({numchunks:1,prefix:'P'});")
    with pytest.raises(FlareError, match="define"):
        parse_toc_root("define({numchunks:1,prefix:'P',tree:{n:[]}")


def test_parse_toc_root_requires_tree_to_be_the_last_key():
    """FRAGILE: `tree:` must come last; anything after it lands inside the JSON slice."""
    with pytest.raises(FlareError, match="not parseable"):
        parse_toc_root("define({tree:{n:[]},numchunks:1,prefix:'P'});")


def test_parse_toc_root_breaks_on_whitespace_before_keys():
    """FRAGILE: the key-quoting regex needs `{`/`,` immediately before the key."""
    with pytest.raises(FlareError, match="not parseable"):
        parse_toc_root("define({numchunks:1,prefix:'P',tree:{ n: [] }});")


def test_parse_toc_chunk_multi_index_and_title_fallbacks():
    text = (
        "define({'a.htm':{i:[1,2],t:['A','A2'],b:['','']},"
        "'b.htm':{i:[3,4],t:['B'],b:['']},"
        "'c.htm':{i:[5],t:[],b:[]}});"
    )
    nodes = parse_toc_chunk(text)
    assert nodes[1] == ("a.htm", "A")
    assert nodes[2] == ("a.htm", "A2")
    assert nodes[3] == nodes[4] == ("b.htm", "B")  # short title array reuses titles[0]
    assert nodes[5] == ("c.htm", "c.htm")  # no titles at all → the path is the title


def test_parse_toc_chunk_decodes_escapes_in_paths_and_titles():
    text = "define({'a/x\\u0026y.htm':{i:[1],t:['Tab\\there \\x41'],b:['']}});"
    # \t is decoded, then folded to a plain space with the rest of the title (clean_name).
    assert parse_toc_chunk(text)[1] == ("a/x&y.htm", "Tab here A")


def test_parse_toc_chunk_last_entry_wins_for_a_repeated_index():
    text = "define({'a.htm':{i:[1],t:['A'],b:['']},'b.htm':{i:[1],t:['B'],b:['']}});"
    assert parse_toc_chunk(text)[1] == ("b.htm", "B")


def test_parse_toc_chunk_silently_ignores_unexpected_shapes():
    """FRAGILE: no match → empty dict, no error; the TOC just looks unresolved."""
    assert parse_toc_chunk("define({'a.htm': {i: [1], t: ['A'], b: ['']}});") == {}
    assert parse_toc_chunk("define({'a.htm':{i:[],t:['A'],b:['']}});") == {}
    assert parse_toc_chunk("") == {}


def test_parse_toc_chunk_malformed_indices_raise_flare_error():
    with pytest.raises(FlareError):
        parse_toc_chunk("define({'a.htm':{i:[1,],t:['A'],b:['']}});")


def test_build_entries_nested_breadcrumbs_and_base():
    _, _, tree = parse_toc_root(TOC_ROOT_JS)
    entries = build_entries(ROOT_URL, tree, parse_toc_chunk(TOC_CHUNK_JS))
    assert [(e.url, e.title, e.path) for e in entries] == [
        (HOME, "Home", []),
        (ONE, "One", ["Home"]),
        (TWO, "Two", ["Home"]),
    ]


def test_build_entries_dedupes_by_url_keeping_the_first_breadcrumb():
    tree = {"n": [{"i": 1, "n": [{"i": 2}]}, {"i": 3}]}
    nodes = {1: ("a.htm", "A"), 2: ("dup.htm", "Deep"), 3: ("dup.htm#frag", "Shallow")}
    entries = build_entries(ROOT_URL, tree, nodes)
    dup = [e for e in entries if e.url == f"{DOCS}/abs/dup.htm"]
    assert len(dup) == 1  # the #frag variant is the same page
    assert dup[0].path == ["A"] and dup[0].title == "Deep"


def test_build_entries_unresolved_node_becomes_a_question_mark_ancestor(caplog):
    tree = {"n": [{"i": 99, "n": [{"i": 1}]}, {"c": 0}]}
    entries = build_entries(ROOT_URL, tree, {1: ("child.htm", "Child")})
    assert [(e.url, e.path) for e in entries] == [(f"{DOCS}/abs/child.htm", ["?"])]
    assert "2 TOC nodes had no chunk entry" in caplog.text


def test_build_entries_keeps_absolute_urls_and_strips_leading_slash():
    tree = {"n": [{"i": 1}, {"i": 2}]}
    nodes = {1: ("https://other.example/x.htm", "Ext"), 2: ("/deep/y.htm", "Abs")}
    urls = [e.url for e in build_entries(ROOT_URL, tree, nodes)]
    # NOTE: a site-absolute TOC path is joined to the ROOT's directory, not the host root.
    assert urls == ["https://other.example/x.htm", f"{DOCS}/abs/deep/y.htm"]


def test_build_entries_tolerates_empty_tree():
    assert build_entries(ROOT_URL, {}, {}) == []
    assert build_entries(ROOT_URL, {"n": []}, {1: ("a.htm", "A")}) == []


def test_normalize_sections_dedupes_sorts_and_rejects_empty_levels():
    assert normalize_sections(None) == []
    assert normalize_sections(["Payments", "payments", "  PAYMENTS  "]) == ["payments"]
    assert normalize_sections(["A>B", " a  >  b "]) == ["a > b"]
    for bad in ("", ">", "A >", "> B", "A >> B"):
        with pytest.raises(FlareError):
            normalize_sections([bad])
    assert normalize_sections(["b", "a"]) == ["a", "b"]


def test_matches_sections_single_name_hits_any_level_or_the_title():
    e = TocEntry(url="u", title="Overview", path=["Avaloq Core", "Payments", "SEPA"])
    assert matches_sections(e, [])
    assert matches_sections(e, normalize_sections(["SEPA"]))
    assert matches_sections(e, normalize_sections(["overview"]))
    assert matches_sections(e, normalize_sections(["avaloq core"]))
    assert not matches_sections(e, normalize_sections(["sep"]))  # whole level, not a substring


def test_matches_sections_non_unique_names_need_a_path():
    a = TocEntry(url="a", title="Overview", path=["Core", "Payments", "Setup"])
    b = TocEntry(url="b", title="Overview", path=["Core", "Lending", "Setup"])
    plain = normalize_sections(["Setup"])
    assert matches_sections(a, plain) and matches_sections(b, plain)
    path = normalize_sections(["Payments > Setup"])
    assert matches_sections(a, path) and not matches_sections(b, path)


def test_matches_sections_path_longer_than_the_breadcrumb_never_matches():
    e = TocEntry(url="u", title="T", path=["A"])
    assert not matches_sections(e, normalize_sections(["A > T > extra"]))
    assert matches_sections(e, normalize_sections(["A > T"]))


def test_matches_sections_requires_pre_normalised_filters():
    """FRAGILE: the filter side is not lower-cased here — callers must normalise first."""
    e = TocEntry(url="u", title="Overview", path=["Payments"])
    assert not matches_sections(e, ["Payments"])
    assert matches_sections(e, ["payments"])


def test_load_toc_fetches_root_then_every_chunk():
    req = FakeRequestContext(
        toc_routes(
            root_js="define({numchunks:2,prefix:'T_Chunk',tree:{n:[{i:0},{i:1}]}});",
            chunk_js="define({'Home.htm':{i:[0],t:['Home'],b:['']}});",
        )
        | {
            f"{DOCS}/abs/Data/Tocs/T_Chunk1.js": FakeResponse(
                "x", 200, "define({'a/one.htm':{i:[1],t:['One'],b:['']}});"
            )
        }
    )
    entries = load_toc(req, TocInfo(ROOT_URL, TOC_JS, "100"))
    assert [e.url for e in entries] == [HOME, ONE]
    assert [c[0] for c in req.calls] == [TOC_JS, CHUNK_JS, f"{DOCS}/abs/Data/Tocs/T_Chunk1.js"]


def test_load_toc_raises_on_http_error():
    req = FakeRequestContext({TOC_JS: FakeResponse(TOC_JS, 403, "")})
    with pytest.raises(FlareError, match="HTTP 403"):
        load_toc(req, TocInfo(ROOT_URL, TOC_JS, "1"))
    req = FakeRequestContext(toc_routes({CHUNK_JS: FakeResponse(CHUNK_JS, 500, "")}))
    with pytest.raises(FlareError, match="HTTP 500"):
        load_toc(req, TocInfo(ROOT_URL, TOC_JS, "1"))


# ══ crawl.py: pure helpers ══════════════════════════════════════════════════


def test_normalize_url_scheme_host_port_and_path():
    base = f"{DOCS}/abs/x.htm"
    assert normalize_url("//other.example/Y", base) == "https://other.example/Y"
    assert normalize_url("http://docs.avaloq.com:80/x", base) == "http://docs.avaloq.com/x"
    assert normalize_url("https://DOCS.avaloq.com:8080/x", base) == "https://docs.avaloq.com:8080/x"
    assert normalize_url("https://docs.avaloq.com", base) == f"{DOCS}/"  # empty path → "/"
    assert normalize_url("  /a/b.htm  ", base) == f"{DOCS}/a/b.htm"
    assert normalize_url("ftp://docs.avaloq.com/x", base) is None
    assert normalize_url("DATA:text/html,x", base) is None  # caught by the scheme check
    assert normalize_url("   ", base) is None


def test_normalize_url_fragment_and_query_switches():
    base = f"{DOCS}/abs/x.htm"
    u = "y.htm?TocPath=A%7C_____0#sec"
    assert normalize_url(u, base) == f"{DOCS}/abs/y.htm?TocPath=A%7C_____0"
    assert normalize_url(u, base, drop_query=True) == f"{DOCS}/abs/y.htm"
    assert normalize_url(u, base, keep_fragment=True) == f"{DOCS}/abs/y.htm?TocPath=A%7C_____0#sec"
    assert normalize_url(u, base, keep_fragment=True, drop_query=True) == f"{DOCS}/abs/y.htm#sec"
    assert normalize_url("#top", base, keep_fragment=True) == f"{DOCS}/abs/x.htm#top"


def test_is_allowed_needs_an_allow_hit_and_no_deny_hit(cfg):
    only_docs = tune(cfg, allow=[re.compile(r"/abs/")], deny=[])
    assert is_allowed(f"{DOCS}/abs/x.htm", only_docs)
    assert is_allowed("https://elsewhere.test/abs/x.htm", only_docs)  # allow has no host anchor
    assert not is_allowed(f"{DOCS}/glossary/x.htm", only_docs)
    assert not is_allowed(f"{DOCS}/abs/Data/Tocs/T.js", cfg)  # repo deny wins over allow


def test_extract_links_keeps_document_order_and_uses_the_given_base(cfg):
    html = """
      <a href="b.htm">b</a><a>no href</a><a href="../c.htm">c</a>
      <a href="b.htm?TocPath=1">dup after drop_query</a><a href="#top">self</a>
      <a href="mailto:x@y">mail</a>
    """
    links = extract_links(html, f"{DOCS}/abs/deep/x.htm", cfg)
    # drop_query=true in the repo config collapses the ?TocPath= duplicate;
    # NOTE: a bare in-page anchor yields the page itself as a "link".
    assert links == [
        f"{DOCS}/abs/deep/b.htm",
        f"{DOCS}/abs/c.htm",
        f"{DOCS}/abs/deep/x.htm",
    ]


def test_raw_path_for_is_a_stable_sha1_under_raw_dir(cfg):
    digest = hashlib.sha1(ONE.encode("utf-8")).hexdigest()
    assert raw_path_for(ONE, cfg) == f"data/raw/{digest}.html"
    assert raw_path_for(ONE, cfg) != raw_path_for(TWO, cfg)
    assert (cfg.root / raw_path_for(ONE, cfg)).parent == cfg.paths.raw_dir


def test_raw_path_for_requires_raw_dir_inside_root(cfg, tmp_path):
    """FRAGILE: a raw_dir outside the project root raises ValueError, not a config error."""
    outside = replace(cfg, paths=replace(cfg.paths, raw_dir=tmp_path.parent / "elsewhere"))
    with pytest.raises(ValueError):
        raw_path_for(ONE, outside)


# ══ crawl.py: Crawler ═══════════════════════════════════════════════════════


def test_already_current_conditions(cfg, tmp_path):
    c = Crawler(cfg, FakeContext(FakeRequestContext()), FakePage(), State())
    rel = raw_path_for(ONE, cfg)
    (cfg.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg.root / rel).write_text("<html></html>", encoding="utf-8")
    meta = {"root": ROOT_URL, "stamp": "100"}
    c.state.pages[ONE] = {"stamp": "100", "raw_path": rel}

    assert c._already_current(ONE, meta, False) is True
    assert c._already_current(ONE, meta, True) is False  # --force
    assert c._already_current(ONE, None, False) is False
    assert c._already_current(ONE, {"root": ROOT_URL}, False) is False  # no stamp in meta
    assert c._already_current(TWO, meta, False) is False  # unknown page
    c.state.pages[ONE]["stamp"] = "99"
    assert c._already_current(ONE, meta, False) is False  # republished
    c.state.pages[ONE] = {"stamp": "100"}
    assert c._already_current(ONE, meta, False) is False  # no raw_path
    c.state.pages[ONE] = {"stamp": "100", "raw_path": "data/raw/gone.html"}
    assert c._already_current(ONE, meta, False) is False  # raw file deleted


def test_a_fetched_page_is_stored_with_the_line_ends_it_came_with(cfg):
    """Read as bytes: on Windows a text file written without `newline="\\n"` gets CR LF, and
    read back as text it would look unchanged."""
    lines = page_html("One").replace("><", ">\n<") + "\n"
    assert lines.count("\n") > 5
    routes = toc_routes(
        {
            ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
            HOME: FakeResponse(HOME, 200, page_html("Home")),
            ONE: FakeResponse(ONE, 200, lines),
            TWO: FakeResponse(TWO, 200, page_html("Two")),
        }
    )
    cfg2, crawler, req = flare_crawler(cfg, routes)
    assert crawler.run().changed == 4
    stored = cfg2.root / crawler.state.pages[ONE]["raw_path"]
    assert stored.read_bytes() == lines.encode("utf-8")
    assert b"\r" not in cfg2.paths.state_file.read_bytes()


def test_run_seeds_from_toc_and_records_state(cfg):
    routes = toc_routes(
        {
            ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
            HOME: FakeResponse(
                HOME, 200, page_html("Home"), last_modified="Mon, 01 Sep 2025 00:00:00 GMT"
            ),
            ONE: FakeResponse(ONE, 200, page_html("One")),
            TWO: FakeResponse(TWO, 200, page_html("Two")),
        }
    )
    cfg2, crawler, req = flare_crawler(cfg, routes)
    stats = crawler.run()

    assert (stats.fetched, stats.changed, stats.errors, stats.complete) == (4, 4, 0, True)
    assert set(crawler.state.pages) == {ROOT_URL, HOME, ONE, TWO}
    one = crawler.state.pages[ONE]
    assert one["toc_title"] == "One" and one["toc_path"] == ["Home"] and one["stamp"] == "100"
    assert one["title"] == "One" and one["depth"] == 0
    assert (cfg2.root / one["raw_path"]).read_text(encoding="utf-8") == page_html("One")
    root_state = crawler.state.roots[ROOT_URL]
    assert root_state["stamp"] == "100" and root_state["complete"] is True
    assert root_state["entries"] == 3 and root_state["selected"] == 3
    assert crawler.state.last_run == crawler.state.pages[ONE]["checked_at"]
    assert cfg2.paths.state_file.exists()


def test_run_skips_a_root_whose_stamp_is_unchanged_and_complete(cfg):
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": True, "sections": []}})
    cfg2, crawler, req = flare_crawler(cfg, toc_routes(), state=state)
    stats = crawler.run()
    assert stats.roots_skipped == 1 and stats.fetched == 0
    assert req.calls == []  # the TOC itself is not even downloaded


def test_run_recrawls_when_the_stored_section_filter_differs(cfg):
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": True, "sections": ["payments"]}})
    routes = toc_routes({ONE: FakeResponse(ONE, 200, page_html("One"))})
    cfg2, crawler, req = flare_crawler(cfg, routes, state=state)
    stats = crawler.run(sections=["One"])
    assert stats.roots_skipped == 0
    assert crawler.state.roots[ROOT_URL]["sections"] == ["one"]
    # A section crawl takes only matching topics and does not seed the root page.
    assert set(crawler.state.pages) == {ONE}
    assert crawler.state.roots[ROOT_URL]["selected"] == 1


def test_run_recrawls_when_the_previous_run_was_incomplete(cfg):
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": False, "sections": []}})
    routes = toc_routes(
        {u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, ONE, TWO)}
    )
    cfg2, crawler, req = flare_crawler(cfg, routes, state=state)
    stats = crawler.run()
    assert stats.roots_skipped == 0 and stats.fetched == 4


def test_run_force_ignores_both_the_root_stamp_and_page_resume(cfg):
    routes = toc_routes(
        {u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, ONE, TWO)}
    )
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": True, "sections": []}})
    cfg2, crawler, req = flare_crawler(cfg, routes, state=state)
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("t"), encoding="utf-8")
    state.pages[ONE] = {"stamp": "100", "raw_path": rel}
    stats = crawler.run(force=True)
    assert stats.roots_skipped == 0 and stats.resumed == 0 and stats.fetched == 4


def test_run_resumes_by_skipping_pages_carrying_the_current_stamp(cfg):
    routes = toc_routes(
        {u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, ONE, TWO)}
    )
    cfg2, crawler, req = flare_crawler(cfg, routes)
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("t"), encoding="utf-8")
    crawler.state.pages[ONE] = {"stamp": "100", "raw_path": rel}
    stats = crawler.run()
    assert stats.resumed == 1 and stats.fetched == 3
    assert ONE not in [c[0] for c in req.calls]


def test_run_stops_at_max_pages_and_leaves_the_root_incomplete(cfg):
    routes = toc_routes(
        {u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, ONE, TWO)}
    )
    cfg2, crawler, req = flare_crawler(cfg, routes)
    stats = crawler.run(max_pages=2)
    assert stats.fetched == 2 and stats.complete is False
    assert crawler.state.roots[ROOT_URL]["complete"] is False
    assert len(crawler._queue) == 2  # the rest is still queued for the next run


def test_run_follows_links_only_when_no_section_filter(cfg):
    extra = f"{DOCS}/abs/a/linked.htm"
    routes = toc_routes(
        {
            ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
            HOME: FakeResponse(HOME, 200, page_html("Home")),
            TWO: FakeResponse(TWO, 200, page_html("Two")),
            ONE: FakeResponse(ONE, 200, page_html("One", links=["linked.htm"])),
            extra: FakeResponse(extra, 200, page_html("Linked")),
        }
    )
    # `follow_links` is set here, not taken from config/avaloq.yaml: the shipped value was
    # turned off on 2026-09-25 and this test failed from then on (issue #9).
    following = tune(cfg, follow_links=True, max_depth=3)
    cfg2, crawler, req = flare_crawler(following, routes)
    crawler.run()
    assert extra in crawler.state.pages and crawler.state.pages[extra]["depth"] == 1

    cfg3, crawler2, req2 = flare_crawler(following, routes, sections=["One"])
    crawler2.run()
    assert set(crawler2.state.pages) == {ONE}  # TOC is authoritative for a section crawl

    cfg4, crawler3, req3 = flare_crawler(tune(cfg, follow_links=False, max_depth=3), routes)
    crawler3.run()
    assert extra not in crawler3.state.pages and ONE in crawler3.state.pages


@pytest.mark.parametrize(
    ("follow_links", "sections", "followed"),
    [(True, None, True), (False, None, False), (True, ["One"], False)],
    ids=["links on", "links off", "section crawl"],
)
def test_a_resumed_page_hands_on_its_links_only_when_links_are_followed(
    cfg, follow_links, sections, followed
):
    """A page that is not fetched again (it carries the current stamp) is read from its raw
    file for its links. That must obey the same rule as a fetched page."""
    extra = f"{DOCS}/abs/a/linked.htm"
    routes = toc_routes(
        {u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, TWO, extra)}
    )
    cfg2, crawler, req = flare_crawler(
        tune(cfg, follow_links=follow_links, max_depth=3), routes, sections=sections
    )
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("One", links=["linked.htm"]), encoding="utf-8")
    crawler.state.pages[ONE] = {"stamp": "100", "raw_path": rel}
    stats = crawler.run()
    assert stats.resumed == 1 and ONE not in [c[0] for c in req.calls]
    assert (extra in crawler.state.pages) is followed
    if followed:
        assert crawler.state.pages[extra]["depth"] == 1  # one below the resumed page
    assert (extra in [c[0] for c in req.calls]) is followed


@pytest.mark.parametrize("one_is_resumed", [False, True], ids=["fetched", "resumed"])
def test_links_are_followed_down_to_max_depth_and_no_further(cfg, one_is_resumed):
    """ONE (a TOC topic, depth 0) links to X, X links to Y. With `max_depth: 1` X is fetched
    at depth 1 and its own links are not followed, whether ONE is fetched or resumed."""
    x, y = f"{DOCS}/abs/a/x.htm", f"{DOCS}/abs/a/y.htm"
    one_html = page_html("One", links=["x.htm"])
    routes = toc_routes(
        {
            ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
            HOME: FakeResponse(HOME, 200, page_html("Home")),
            TWO: FakeResponse(TWO, 200, page_html("Two")),
            ONE: FakeResponse(ONE, 200, one_html),
            x: FakeResponse(x, 200, page_html("X", links=["y.htm"])),
            y: FakeResponse(y, 200, page_html("Y")),
        }
    )

    def crawl(max_depth):
        cfg2, crawler, req = flare_crawler(
            tune(cfg, follow_links=True, max_depth=max_depth), routes
        )
        if one_is_resumed:
            rel = raw_path_for(ONE, cfg2)
            (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (cfg2.root / rel).write_text(one_html, encoding="utf-8")
            crawler.state.pages[ONE] = {"stamp": "100", "raw_path": rel}
        stats = crawler.run()
        assert stats.resumed == (1 if one_is_resumed else 0)
        return crawler.state.pages, [c[0] for c in req.calls]

    pages, asked = crawl(max_depth=1)
    assert pages[x]["depth"] == 1
    assert y not in pages and y not in asked

    pages, asked = crawl(max_depth=0)  # ONE itself is at the limit: its links are not followed
    assert x not in pages and x not in asked

    pages, asked = crawl(max_depth=2)  # one level more reaches Y
    assert pages[y]["depth"] == 2


def test_304_revalidation_keeps_the_stored_page(cfg):
    lm = "Mon, 01 Sep 2025 00:00:00 GMT"
    cfg2 = quiet(cfg, seeds=[ONE])
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("One"), encoding="utf-8")
    state = State(
        pages={ONE: {"raw_path": rel, "last_modified": lm, "hash": "old", "title": "One"}}
    )
    req = FakeRequestContext({ONE: FakeResponse(ONE, 304, "", "text/html")})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), state)
    stats = crawler.run()
    assert (stats.fetched, stats.unchanged, stats.changed) == (1, 1, 0)
    assert req.calls[0][1] == {"If-Modified-Since": lm}
    entry = crawler.state.pages[ONE]
    assert entry["hash"] == "old" and entry["raw_path"] == rel and entry["title"] == "One"
    assert "fetched_at" not in entry and entry["checked_at"] == crawler.state.last_run


def test_no_conditional_request_without_a_stored_raw_file(cfg):
    cfg2 = quiet(cfg, seeds=[ONE])
    state = State(pages={ONE: {"raw_path": "data/raw/gone.html", "last_modified": "x"}})
    req = FakeRequestContext({ONE: FakeResponse(ONE, 200, page_html("One"))})
    Crawler(cfg2, FakeContext(req), FakePage(), state).run()
    assert req.calls[0][1] == {}


def test_error_and_non_html_responses_are_skipped_not_stored(cfg):
    zipped = f"{DOCS}/abs/a/file.htm"
    cfg2 = quiet(cfg, seeds=[ONE, zipped])
    req = FakeRequestContext(
        {
            ONE: FakeResponse(ONE, 404, "gone"),
            zipped: FakeResponse(zipped, 200, "{}", "application/json"),
        }
    )
    state = State(pages={ONE: {"raw_path": "data/raw/stale.html"}})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), state)
    stats = crawler.run()
    assert stats.skipped == 2 and stats.changed == 0 and stats.fetched == 2
    assert "raw_path" not in crawler.state.pages[ONE]
    assert crawler.state.pages[ONE]["status"] == 404
    assert crawler.state.pages[zipped]["content_type"] == "application/json"


def test_unchanged_body_is_not_rewritten_but_a_missing_raw_file_is(cfg):
    cfg2 = quiet(cfg, seeds=[ONE])
    html = page_html("One")
    digest = hashlib.sha256(html.encode("utf-8")).hexdigest()
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(html, encoding="utf-8")
    state = State(pages={ONE: {"hash": digest, "raw_path": rel, "title": "One"}})
    req = FakeRequestContext({ONE: FakeResponse(ONE, 200, html)})
    stats = Crawler(cfg2, FakeContext(req), FakePage(), state).run()
    assert (stats.changed, stats.unchanged) == (0, 1)

    (cfg2.root / rel).unlink()
    state2 = State(pages={ONE: {"hash": digest, "raw_path": rel, "title": "One"}})
    stats2 = Crawler(cfg2, FakeContext(req), FakePage(), state2).run()
    assert stats2.changed == 1 and (cfg2.root / rel).exists()


def test_duplicate_final_url_is_stored_twice(cfg):
    """Two request URLs redirecting to one page are kept as two entries/raw files."""
    alias = f"{DOCS}/abs/a/alias.htm"
    cfg2 = quiet(cfg, seeds=[ONE, alias])
    html = page_html("One")
    req = FakeRequestContext(
        {ONE: FakeResponse(ONE, 200, html), alias: FakeResponse(ONE, 200, html)}
    )
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), State())
    stats = crawler.run()
    assert stats.changed == 2
    assert crawler.state.pages[alias]["final_url"] == crawler.state.pages[ONE]["final_url"] == ONE
    raws = {crawler.state.pages[u]["raw_path"] for u in (ONE, alias)}
    assert len(raws) == 2  # NOTE: no de-duplication by final_url, so the body is stored twice


def test_title_is_refreshed_when_the_page_changes(cfg):
    cfg2 = quiet(cfg, seeds=[ONE])
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("Old"), encoding="utf-8")
    state = State(pages={ONE: {"hash": "stale", "raw_path": rel, "title": "Old title"}})
    req = FakeRequestContext({ONE: FakeResponse(ONE, 200, page_html("New title"))})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), state)
    stats = crawler.run()
    assert stats.changed == 1
    assert crawler.state.pages[ONE]["title"] == "New title"


def test_root_with_a_failed_toc_is_not_marked_complete(cfg):
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": False, "sections": []}})
    routes = {
        TOC_JS: FakeResponse(TOC_JS, 500, ""),
        ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
    }
    cfg2, crawler, req = flare_crawler(cfg, routes, state=state)
    stats = crawler.run()
    assert stats.errors == 1 and stats.fetched == 1  # root crawled as a plain seed
    assert crawler.state.roots[ROOT_URL]["complete"] is False


def test_root_without_a_toc_script_is_crawled_as_a_plain_seed(cfg):
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL]),
    )
    req = FakeRequestContext({ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp"))})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(scripts=[]), State())
    stats = crawler.run()
    assert stats.fetched == 1 and ROOT_URL in crawler.state.pages
    assert ROOT_URL not in crawler.state.roots  # nothing to stamp


def test_denied_and_duplicate_urls_are_never_enqueued(cfg):
    denied = f"{DOCS}/search?q=x"
    cfg2 = quiet(cfg, seeds=[ONE, ONE, denied, "https://other.example/x.htm"])
    req = FakeRequestContext({ONE: FakeResponse(ONE, 200, page_html("One"))})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), State())
    stats = crawler.run()
    assert stats.fetched == 1 and [c[0] for c in req.calls] == [ONE]


# ── auth / signals ──────────────────────────────────────────────────────────

AUTH_URL = "https://avaloq-common.cloudflareaccess.com/cdn-cgi/access/login"


def test_fetch_retries_once_after_an_unattended_relogin(cfg, monkeypatch):
    cfg2 = quiet(cfg, seeds=[ONE])
    calls = {"n": 0, "login": 0}

    def route(url, headers):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(AUTH_URL, 200, "<html>login</html>")
        return FakeResponse(ONE, 200, page_html("One"))

    monkeypatch.setattr(
        "avaloqdoc.crawl.ensure_logged_in",
        lambda page, cfg, **kw: calls.__setitem__("login", calls["login"] + 1),
    )
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext({ONE: route})), FakePage(), State())
    stats = crawler.run()
    assert calls["login"] == 1 and stats.fetched == 1 and stats.changed == 1
    assert crawler._relogins == 1


def test_second_auth_redirect_drops_the_url_and_keeps_the_run_alive(cfg, monkeypatch):
    cfg2 = quiet(cfg, seeds=[ONE])
    logins = []
    monkeypatch.setattr(
        "avaloqdoc.crawl.ensure_logged_in", lambda page, cfg, **kw: logins.append(1)
    )
    req = FakeRequestContext({ONE: FakeResponse(AUTH_URL, 200, "<html>login</html>")})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), State())
    crawler._sleep = lambda s: None
    stats = crawler.run()  # the URL, not the session, is the problem: dropped, run goes on
    assert len(logins) == 1 and stats.fetched == 0
    assert (stats.errors, stats.dropped, stats.complete) == (1, 1, False)


def test_relogin_cap_reached_does_not_log_in_again(cfg, monkeypatch):
    """At the cap the session is still asked (the URL may be denied on its own), but a login
    that is needed is refused by the hook before it starts, and the state is saved."""
    cfg2 = quiet(cfg, seeds=[ONE])
    started = []

    def login_needed(page, cfg, **kw):
        kw["before_login"]()  # what `ensure_logged_in` does when the session is gone
        started.append(1)
        return True

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", login_needed)
    req = FakeRequestContext({ONE: FakeResponse(AUTH_URL, 200, "")})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(), State())
    crawler._relogins = cfg2.site.max_relogins_per_run
    with pytest.raises(AuthError, match="re-login limit"):
        crawler.run()
    assert started == [] and cfg2.paths.state_file.exists()


def test_sigint_finishes_the_page_saves_state_and_restores_handlers(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, HOME])
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), FakePage(), State())
    before = signal.getsignal(signal.SIGINT)

    def fake_fetch(url):
        send_sigint()
        assert crawler._stop is True  # the handler ran, but the page is finished first
        return Fetched(url, 200, page_html("One"), "text/html", None)

    crawler._fetch = fake_fetch
    stats = crawler.run()
    assert stats.fetched == 1 and stats.complete is False
    assert len(crawler._queue) == 2
    assert crawler.state.last_run is None  # not a completed run
    assert cfg2.paths.state_file.exists()
    assert signal.getsignal(signal.SIGINT) is before


def test_second_signal_interrupts_immediately(cfg):
    """The first signal only asks for a stop and the fetch in progress goes on; the second
    interrupts it at once, and the state is still saved. `seen` tells this apart from a run
    with no handler installed, where Python's own SIGINT handler interrupts at the first
    signal: the test used to pass in that case too (issue #9)."""
    cfg2 = quiet(cfg, seeds=[ONE, TWO])
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), FakePage(), State())
    before = signal.getsignal(signal.SIGINT)
    seen = []

    def fake_fetch(url):
        send_sigint()
        seen.append(("after the first", crawler._stop))
        send_sigint()  # the crawler's handler raises KeyboardInterrupt
        seen.append("after the second")
        return Fetched(url, 200, page_html("One"), "text/html", None)

    crawler._fetch = fake_fetch
    stats = crawler.run()  # KeyboardInterrupt is swallowed by run()
    assert seen == [("after the first", True)]
    assert stats.fetched == 0 and crawler.state.pages == {}
    assert stats.stop_reason == "signal" and stats.complete is False
    assert cfg2.paths.state_file.exists()  # "Interrupted hard; saving state"
    assert signal.getsignal(signal.SIGINT) is before


def test_a_keyboard_interrupt_from_anywhere_is_a_stop_not_a_finished_run(cfg):
    """`run` turns any KeyboardInterrupt into a stop, also one that did not come through its
    own handler: the state is saved and the run is not recorded as complete."""
    cfg2 = quiet(cfg, seeds=[ONE, TWO])
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), FakePage(), State())

    def fake_fetch(url):
        raise KeyboardInterrupt

    crawler._fetch = fake_fetch
    stats = crawler.run()
    assert stats.stop_reason == "signal" and stats.complete is False
    assert crawler.state.last_run is None and cfg2.paths.state_file.exists()


def test_fetch_failure_counts_as_an_error_and_keeps_going(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO])
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), FakePage(), State())

    def fake_fetch(url):
        return None if url == ONE else Fetched(url, 200, page_html("Two"), "text/html", None)

    crawler._fetch = fake_fetch
    crawler._sleep = lambda s: None
    stats = crawler.run()
    # the dropped URL keeps the run incomplete so the next run retries it
    assert (stats.errors, stats.fetched, stats.dropped, stats.complete) == (1, 1, 1, False)
    assert ONE not in crawler.state.pages


def test_auth_redirect_while_opening_a_flare_root_relogs_in_once_then_skips_it(cfg, monkeypatch):
    """One unattended re-login is attempted for the root; a second redirect skips the root."""
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL]),
    )
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    page = FakePage(scripts=["Data/Tocs/T.js?t=100"], landing=AUTH_URL)
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext(toc_routes())), page, State())
    stats = crawler.run()
    assert len(logins) == 1 and len(page.goto_calls) == 2
    assert stats.errors == 1 and stats.fetched == 0 and ROOT_URL not in crawler.state.roots


def test_unopenable_flare_root_is_an_error_not_a_crash(cfg):
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL]),
    )

    class BrokenPage(FakePage):
        def goto(self, url, wait_until=None):
            raise PlaywrightError("net::ERR_ABORTED\nat goto")

    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), BrokenPage(), State())
    stats = crawler.run()
    assert stats.errors == 1 and stats.fetched == 0 and stats.complete is True


def test_skipped_complete_root_keeps_its_flag_when_another_seed_cuts_the_run_short(cfg):
    """A root skipped on an unchanged stamp must not be demoted by the global queue state."""
    state = State(roots={ROOT_URL: {"stamp": "100", "complete": True, "sections": []}})
    routes = {ONE: FakeResponse(ONE, 200, page_html("One")), TWO: FakeResponse(TWO, 200, "")}
    cfg2, crawler, _ = flare_crawler(cfg, routes, state=state)
    cfg2 = tune(cfg2, seeds=[ONE, TWO])
    crawler = Crawler(cfg2, crawler.ctx, crawler.page, state)
    stats = crawler.run(max_pages=1)
    assert stats.roots_skipped == 1 and not stats.complete  # TWO is still queued
    assert crawler.state.roots[ROOT_URL]["complete"] is True


# --- flare.exclude_sections (decision D0, 2026-09-30) -----------------------------------------


def _excluding(cfg, names, **site):
    site.setdefault("delay_jitter", 0.0)  # no real sleeps
    return replace(tune(cfg, **site), flare=replace(cfg.flare, exclude_sections=list(names)))


def test_excluded_section_is_not_queued_and_a_link_to_it_is_ignored(cfg, caplog):
    routes = toc_routes(
        {
            ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
            HOME: FakeResponse(HOME, 200, page_html("Home")),
            TWO: FakeResponse(TWO, 200, page_html("Two", links=["one.htm"])),
            ONE: FakeResponse(ONE, 200, page_html("One")),
        }
    )
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["One"], follow_links=True), routes)
    with caplog.at_level("INFO"):
        stats = crawler.run()
    assert set(crawler.state.pages) == {ROOT_URL, HOME, TWO}
    assert ONE not in [url for url, _headers in req.calls]  # never requested
    root = crawler.state.roots[ROOT_URL]
    assert (root["exclude"], root["excluded"], root["selected"]) == (["one"], 1, 2)
    assert stats.complete and "leave out 1 topics" in caplog.text


def test_exclusion_wins_over_a_section_filter(cfg):
    routes = toc_routes({u: FakeResponse(u, 200, page_html("t")) for u in (HOME, ONE, TWO)})
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["One"]), routes, sections=["Home"])
    crawler.run()  # "Home" selects Home and both topics below it
    assert set(crawler.state.pages) == {HOME, TWO}


def test_stamp_skip_holds_for_a_wider_exclusion_only(cfg):
    done = {"stamp": "100", "complete": True, "sections": []}
    # the last complete crawl excluded nothing; excluding more now needs no fetch
    state = State(roots={ROOT_URL: dict(done)})
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["One"]), toc_routes(), state=state)
    assert crawler.run().roots_skipped == 1 and req.calls == []
    # it excluded One and Two; Two is wanted again, so the root must be walked
    state = State(roots={ROOT_URL: dict(done, exclude=["one", "two"])})
    routes = toc_routes({u: FakeResponse(u, 200, page_html("t")) for u in (ROOT_URL, HOME, TWO)})
    cfg3, crawler2, req2 = flare_crawler(_excluding(cfg, ["One"]), routes, state=state)
    assert crawler2.run().roots_skipped == 0 and TWO in crawler2.state.pages


# --- findings of the independent review, 2026-09-30 ------------------------------------------

# Home > [PDF Documentation > one.htm, Payments > [one.htm, two.htm]]: one.htm is listed twice.
SHARED_ROOT_JS = (
    "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:["
    "{i:1,c:0,n:[{i:2,c:0}]},{i:3,c:0,n:[{i:4,c:0},{i:5,c:0}]}]}]}});"
)
SHARED_CHUNK_JS = (
    "define({'Home.htm':{i:[0],t:['Home'],b:['']},'pdf.htm':{i:[1],t:['PDF Documentation'],b:['']},"
    "'a/one.htm':{i:[2,4],t:['One','One'],b:['','']},'pay.htm':{i:[3],t:['Payments'],b:['']},"
    "'a/two.htm':{i:[5],t:['Two'],b:['']}});"
)
PDF, PAY = f"{DOCS}/abs/pdf.htm", f"{DOCS}/abs/pay.htm"


def _pages(*urls):
    return {u: FakeResponse(u, 200, page_html("t")) for u in urls}


def test_is_excluded_with_an_empty_list_excludes_nothing():
    assert not is_excluded(["PDF Documentation"], "Stub", [])
    assert is_excluded(["PDF Documentation"], "Stub", ["pdf documentation"])
    assert is_excluded([], "PDF Documentation", ["pdf documentation"])  # by title


def test_crawl_without_any_exclusion_fetches_every_topic(cfg):
    routes = toc_routes(_pages(ROOT_URL, HOME, ONE, TWO))
    cfg2, crawler, req = flare_crawler(_excluding(cfg, []), routes)
    stats = crawler.run()
    assert set(crawler.state.pages) == {ROOT_URL, HOME, ONE, TWO} and stats.complete
    root = crawler.state.roots[ROOT_URL]
    assert (root["exclude"], root["excluded"], root["excluded_urls"]) == ([], 0, [])


def test_build_entries_keeps_every_toc_position_of_a_url():
    _n, _prefix, tree = parse_toc_root(SHARED_ROOT_JS)
    entries = build_entries(ROOT_URL, tree, parse_toc_chunk(SHARED_CHUNK_JS))
    one = next(e for e in entries if e.url == ONE)
    assert one.path == ["Home", "PDF Documentation"]  # the first position is the entry
    assert one.alternates == [(["Home", "Payments"], "One")]
    assert one.positions() == [
        (["Home", "PDF Documentation"], "One"),
        (["Home", "Payments"], "One"),
    ]
    assert wanted_position(one, ["pdf documentation"]) == (["Home", "Payments"], "One")
    assert wanted_position(one, ["pdf documentation", "payments"]) is None
    assert wanted_position(one, []) == (["Home", "PDF Documentation"], "One")
    assert len([e for e in entries if e.url == ONE]) == 1  # still one entry per URL


def test_topic_also_listed_under_a_wanted_section_is_crawled_whatever_the_toc_order(cfg):
    routes = toc_routes(
        _pages(ROOT_URL, HOME, ONE, TWO, PDF, PAY), root_js=SHARED_ROOT_JS, chunk_js=SHARED_CHUNK_JS
    )
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["PDF Documentation"]), routes)
    stats = crawler.run()
    assert ONE in crawler.state.pages and stats.complete
    # it is stored under the position that is wanted, so `build` keeps it too
    assert crawler.state.pages[ONE]["toc_path"] == ["Home", "Payments"]
    assert PDF not in crawler.state.pages  # the section's own page is excluded by its title
    root = crawler.state.roots[ROOT_URL]
    assert root["excluded"] == 1 and root["excluded_urls"] == [PDF]


def test_excluded_query_variant_does_not_block_the_wanted_topic(cfg):
    """`?x=1` is dropped, so the excluded and the wanted TOC path are one URL."""
    chunk = SHARED_CHUNK_JS.replace(
        "'a/one.htm':{i:[2,4],t:['One','One'],b:['','']}",
        "'a/one.htm?x=1':{i:[2],t:['One'],b:['']},'a/one.htm':{i:[4],t:['One'],b:['']}",
    )
    routes = toc_routes(
        _pages(ROOT_URL, HOME, ONE, TWO, PDF, PAY), root_js=SHARED_ROOT_JS, chunk_js=chunk
    )
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["PDF Documentation"]), routes)
    stats = crawler.run()
    assert ONE in crawler.state.pages and stats.complete
    assert crawler.state.pages[ONE]["toc_path"] == ["Home", "Payments"]
    assert ONE not in crawler.state.roots[ROOT_URL]["excluded_urls"]


SEED = f"{DOCS}/abs/seed.htm"


def _following(cfg, routes, state):
    """One Flare root at stamp 100, link-following on, and a seed page that links to ONE."""
    cfg = replace(
        tune(
            cfg,
            delay_seconds=0.0,
            delay_jitter=0.0,
            seeds=[SEED],
            follow_links=True,
            max_depth=3,
        ),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=[], exclude_sections=["One"]),
    )
    page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
    req = FakeRequestContext(routes)
    return Crawler(cfg, FakeContext(req), page, state), req


def test_link_to_an_excluded_topic_is_ignored_when_the_root_is_stamp_skipped(cfg):
    done = {"stamp": "100", "complete": True, "sections": [], "exclude": ["one"]}
    seed = {SEED: FakeResponse(SEED, 200, page_html("Seed", links=["a/one.htm"]))}
    routes = toc_routes({**seed, **_pages(ONE)})

    # the last walk recorded which URLs it excluded: the link is not followed
    state = State(roots={ROOT_URL: dict(done, excluded_urls=[ONE])})
    crawler, req = _following(cfg, routes, state)
    stats = crawler.run()
    assert stats.roots_skipped == 1
    assert SEED in crawler.state.pages and ONE not in crawler.state.pages

    # control: without that record the same link is followed
    crawler2, _req2 = _following(cfg, routes, State(roots={ROOT_URL: dict(done)}))
    crawler2.run()
    assert ONE in crawler2.state.pages


def test_link_to_an_excluded_topic_is_ignored_when_the_toc_cannot_be_loaded(cfg):
    prev = {
        "stamp": "99",
        "complete": True,
        "sections": [],
        "exclude": ["one"],
        "excluded_urls": [ONE],
    }
    routes = {  # no TOC files: HTTP 404
        SEED: FakeResponse(SEED, 200, page_html("Seed", links=["a/one.htm"])),
        ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
        ONE: FakeResponse(ONE, 200, page_html("One")),
    }
    crawler, req = _following(cfg, routes, State(roots={ROOT_URL: prev}))
    crawler.run()
    assert SEED in crawler.state.pages and ONE not in crawler.state.pages


def test_resumed_page_takes_the_current_toc_position_and_root(cfg):
    cfg2, crawler, req = flare_crawler(cfg, toc_routes(_pages(ROOT_URL, HOME, TWO)))
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("One"), encoding="utf-8")
    crawler.state.pages[ONE] = {
        "raw_path": rel,
        "stamp": "100",
        "root": ROOT_URL + "/",
        "toc_path": ["Somewhere else"],
        "toc_title": "Old title",
    }
    stats = crawler.run()
    assert stats.resumed == 1 and ONE not in [url for url, _h in req.calls]
    entry = crawler.state.pages[ONE]
    assert (entry["root"], entry["toc_path"], entry["toc_title"]) == (ROOT_URL, ["Home"], "One")
    assert entry["raw_path"] == rel


# --- second review round, 2026-09-30 ----------------------------------------------------------

# Home > [PDF Documentation > one, Guide > one, Extra > [one, two]]
THREE_ROOT_JS = (
    "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:["
    "{i:1,c:0,n:[{i:2,c:0}]},{i:3,c:0,n:[{i:4,c:0}]},{i:5,c:0,n:[{i:6,c:0},{i:7,c:0}]}]}]}});"
)
THREE_CHUNK_JS = (
    "define({'Home.htm':{i:[0],t:['Home'],b:['']},'pdf.htm':{i:[1],t:['PDF Documentation'],b:['']},"
    "'a/one.htm':{i:[2,4,6],t:['One','One','One'],b:['','','']},'guide.htm':{i:[3],t:['Guide'],b:['']},"
    "'extra.htm':{i:[5],t:['Extra'],b:['']},'a/two.htm':{i:[7],t:['Two'],b:['']}});"
)
GUIDE, EXTRA = f"{DOCS}/abs/guide.htm", f"{DOCS}/abs/extra.htm"


def _three(cfg, exclude, sections=None, state=None, stamp="100"):
    routes = toc_routes(
        _pages(ROOT_URL, HOME, ONE, TWO, PDF, GUIDE, EXTRA),
        root_js=THREE_ROOT_JS,
        chunk_js=THREE_CHUNK_JS,
    )
    return flare_crawler(
        _excluding(cfg, exclude), routes, sections=sections, state=state, stamp=stamp
    )


@pytest.mark.parametrize(
    ("sections", "exclude", "expected_path"),
    [
        (["Guide"], ["PDF Documentation"], ["Home", "Guide"]),
        (["Extra"], ["Guide"], ["Home", "Extra"]),
        (["Extra"], [], ["Home", "Extra"]),
        (["Guide"], [], ["Home", "Guide"]),
    ],
)
def test_section_crawl_takes_a_topic_at_any_position_inside_the_section(
    cfg, sections, exclude, expected_path
):
    cfg2, crawler, req = _three(cfg, exclude, sections=sections)
    crawler.run()
    assert ONE in crawler.state.pages
    assert crawler.state.pages[ONE]["toc_path"] == expected_path


def test_section_crawl_does_not_take_a_topic_whose_only_position_in_the_section_is_excluded(cfg):
    cfg2, crawler, req = _three(cfg, ["Guide"], sections=["Guide"])
    crawler.run()
    assert ONE not in crawler.state.pages  # it is listed elsewhere, but not in this section
    assert crawler.state.roots[ROOT_URL]["excluded_urls"] == [GUIDE]  # ONE is not excluded as such


def test_page_record_keeps_the_other_toc_positions(cfg):
    cfg2, crawler, req = _three(cfg, ["PDF Documentation"])
    crawler.run()
    entry = crawler.state.pages[ONE]
    assert entry["toc_path"] == ["Home", "Guide"]
    assert entry["toc_alt"] == [[["Home", "PDF Documentation"], "One"], [["Home", "Extra"], "One"]]
    assert "toc_alt" not in crawler.state.pages[TWO]  # one position: nothing to record


def test_topic_that_moved_under_an_excluded_section_is_recorded_as_such(cfg):
    """It is not fetched again, so its record must be updated or `build` would keep it."""
    cfg2, crawler, req = flare_crawler(
        _excluding(cfg, ["PDF Documentation"]), toc_routes(_pages(ROOT_URL, HOME, ONE, TWO))
    )
    crawler.run()
    assert crawler.state.pages[ONE]["toc_path"] == ["Home"]
    moved = (
        "define({'Home.htm':{i:[0],t:['Home'],b:['']},'pdf.htm':{i:[1],t:['PDF Documentation'],b:['']},"
        "'a/one.htm':{i:[2],t:['One'],b:['']},'a/two.htm':{i:[3],t:['Two'],b:['']}});"
    )
    tree = "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:[{i:1,c:0,n:[{i:2,c:0}]},{i:3,c:0}]}]}});"
    routes = toc_routes(_pages(ROOT_URL, HOME, ONE, TWO, PDF), root_js=tree, chunk_js=moved)
    cfg3, crawler2, req2 = flare_crawler(
        _excluding(cfg, ["PDF Documentation"]), routes, state=crawler.state, stamp="200"
    )
    crawler2.run()
    assert ONE not in [url for url, _h in req2.calls]
    entry = crawler2.state.pages[ONE]
    assert entry["toc_path"] == ["Home", "PDF Documentation"] and "toc_alt" not in entry
    assert is_excluded(entry["toc_path"], entry["toc_title"], ["pdf documentation"])
    assert crawler2.state.roots[ROOT_URL]["excluded"] == 2  # URLs: the section page and ONE


def test_url_excluded_by_one_root_is_still_fetched_for_a_root_that_wants_it(cfg):
    other_root = f"{DOCS}/core/R63/ABS_webhelp.htm"
    other_toc, other_chunk = (
        f"{DOCS}/core/R63/Data/Tocs/T.js",
        f"{DOCS}/core/R63/Data/Tocs/T_Chunk0.js",
    )
    shared = f"{DOCS}/shared/x.htm"
    tree = "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:[{i:1,c:0}]}]}});"
    abs_chunk = (
        "define({'pdf.htm':{i:[0],t:['PDF Documentation'],b:['']},"
        f"'{shared}':{{i:[1],t:['X'],b:['']}}}});"
    )
    core_chunk = (
        f"define({{'guide.htm':{{i:[0],t:['Guide'],b:['']}},'{shared}':{{i:[1],t:['X'],b:['']}}}});"
    )
    js = "application/javascript"
    routes = {
        TOC_JS: FakeResponse(TOC_JS, 200, tree, js),
        CHUNK_JS: FakeResponse(CHUNK_JS, 200, abs_chunk, js),
        other_toc: FakeResponse(other_toc, 200, tree, js),
        other_chunk: FakeResponse(other_chunk, 200, core_chunk, js),
        **_pages(ROOT_URL, other_root, shared, PDF, f"{DOCS}/core/R63/guide.htm"),
    }
    for roots in ([ROOT_URL, other_root], [other_root, ROOT_URL]):
        cfg2 = replace(
            tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
            flare=replace(
                cfg.flare, roots=roots, sections=[], exclude_sections=["PDF Documentation"]
            ),
        )
        page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
        crawler = Crawler(cfg2, FakeContext(FakeRequestContext(routes)), page, State())
        crawler.run()
        assert shared in crawler.state.pages, roots
        assert crawler.state.pages[shared]["toc_path"] == ["Guide"], roots


def test_stamp_skip_after_widening_the_exclusion_still_blocks_links_to_the_new_section(cfg):
    seed = {SEED: FakeResponse(SEED, 200, page_html("Seed", links=["a/two.htm"]))}
    routes = toc_routes({**seed, **_pages(ROOT_URL, HOME, ONE, TWO)})
    first, _req = _following(cfg, routes, State())  # excludes "One"
    first.run()
    assert TWO in first.state.pages
    # "Two" is excluded as well now; the stamp is unchanged, so the root is skipped
    cfg2 = replace(first.cfg, flare=replace(first.cfg.flare, exclude_sections=["One", "Two"]))
    page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
    req = FakeRequestContext(routes)
    second = Crawler(cfg2, FakeContext(req), page, first.state)
    stats = second.run()
    assert stats.roots_skipped == 1
    assert TWO not in [url for url, _h in req.calls]  # the seed's link to it is not followed


def test_root_page_is_still_crawled_when_the_toc_fails_even_if_it_was_once_excluded(cfg):
    prev = {
        "stamp": "99",
        "complete": True,
        "sections": [],
        "exclude": ["one"],
        "excluded_urls": [ROOT_URL],
    }
    routes = {ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp"))}  # no TOC files
    cfg2, crawler, req = flare_crawler(
        _excluding(cfg, ["One"]), routes, state=State(roots={ROOT_URL: prev})
    )
    crawler.run()
    assert ROOT_URL in crawler.state.pages  # the plain-seed fallback still runs


def test_respelled_root_reuses_the_record_of_the_same_root(cfg):
    old = ROOT_URL + "/"
    state = State(roots={old: {"stamp": "100", "complete": True, "sections": []}})
    cfg2, crawler, req = flare_crawler(_excluding(cfg, []), toc_routes(), state=state)
    stats = crawler.run()
    assert stats.roots_skipped == 1 and req.calls == []


# --- third review round, 2026-09-30 -----------------------------------------------------------

# Home > [Payments > one.htm, PDF Documentation > one.htm?TocPath=x]: one URL after normalising
VARIANT_ROOT_JS = (
    "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:["
    "{i:1,c:0,n:[{i:2,c:0}]},{i:3,c:0,n:[{i:4,c:0}]}]}]}});"
)
VARIANT_CHUNK_JS = (
    "define({'Home.htm':{i:[0],t:['Home'],b:['']},'pay.htm':{i:[1],t:['Payments'],b:['']},"
    "'a/one.htm':{i:[2],t:['One'],b:['']},'pdf.htm':{i:[3],t:['PDF Documentation'],b:['']},"
    "'a/one.htm?TocPath=x':{i:[4],t:['One copy'],b:['']}});"
)
STORED_ONE = {
    "raw_path": "data/raw/one.html",
    "stamp": "1",
    "toc_path": ["Home", "Payments"],
    "toc_title": "One",
}


@pytest.mark.parametrize("sections", [None, ["Lending"]], ids=["stopped-early", "section-crawl"])
def test_record_of_a_wanted_topic_is_not_rewritten_by_an_excluded_toc_spelling(cfg, sections):
    """The excluded spelling and the wanted one are the same URL; the topic is not excluded."""
    routes = toc_routes(
        _pages(ROOT_URL, HOME, ONE, PAY, PDF), root_js=VARIANT_ROOT_JS, chunk_js=VARIANT_CHUNK_JS
    )
    state = State(pages={ONE: dict(STORED_ONE, root=ROOT_URL)})
    cfg2, crawler, req = flare_crawler(
        _excluding(cfg, ["PDF Documentation"]), routes, state=state, sections=sections
    )
    crawler.run(max_pages=1)  # stops before ONE could be fetched again
    entry = crawler.state.pages[ONE]
    assert (entry["toc_path"], entry["toc_title"]) == (["Home", "Payments"], "One")
    assert ONE not in crawler.state.roots[ROOT_URL]["excluded_urls"]


def test_record_owned_by_another_root_is_not_rewritten(cfg):
    other_root = f"{DOCS}/core/R63/ABS_webhelp.htm"
    state = State(pages={ONE: dict(STORED_ONE, root=other_root)})
    chunk = (
        "define({'Home.htm':{i:[0],t:['Home'],b:['']},'pdf.htm':{i:[1],t:['PDF Documentation'],b:['']},"
        "'a/one.htm':{i:[2],t:['One copy'],b:['']}});"
    )
    tree = (
        "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:[{i:1,c:0,n:[{i:2,c:0}]}]}]}});"
    )
    routes = toc_routes(_pages(ROOT_URL, HOME, PDF), root_js=tree, chunk_js=chunk)
    cfg2, crawler, req = flare_crawler(_excluding(cfg, ["PDF Documentation"]), routes, state=state)
    crawler.run()
    entry = crawler.state.pages[ONE]  # this root excludes the URL, but the page is not its own
    assert (entry["root"], entry["toc_path"]) == (other_root, ["Home", "Payments"])
    assert ONE in crawler.state.roots[ROOT_URL]["excluded_urls"]


def test_one_root_listed_under_two_spellings_is_crawled_once_without_a_crash(cfg, caplog):
    routes = toc_routes(_pages(ROOT_URL, HOME, ONE, TWO))
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
        flare=replace(
            cfg.flare, roots=[ROOT_URL, ROOT_URL + "/"], sections=[], exclude_sections=[]
        ),
    )
    page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext(routes)), page, State())
    with caplog.at_level("WARNING"):
        stats = crawler.run()
    assert stats.complete and set(crawler.state.roots) == {ROOT_URL}
    assert crawler.state.roots[ROOT_URL]["complete"] is True
    assert "is the same root as" in caplog.text


def test_toc_failure_after_widening_the_exclusion_blocks_stored_pages_of_the_new_section(cfg):
    prev = {
        "stamp": "99",
        "complete": True,
        "sections": [],
        "exclude": ["one"],
        "excluded_urls": [],
    }
    stored = {
        TWO: {
            "raw_path": "data/raw/two.html",
            "stamp": "99",
            "root": ROOT_URL,
            "toc_path": ["Home"],
            "toc_title": "Two",
        }
    }
    routes = {  # no TOC files
        SEED: FakeResponse(SEED, 200, page_html("Seed", links=["a/two.htm"])),
        ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
        TWO: FakeResponse(TWO, 200, page_html("Two")),
    }
    crawler, req = _following(cfg, routes, State(roots={ROOT_URL: prev}, pages=stored))
    cfg2 = replace(crawler.cfg, flare=replace(crawler.cfg.flare, exclude_sections=["One", "Two"]))
    page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
    req2 = FakeRequestContext(routes)
    crawler2 = Crawler(cfg2, FakeContext(req2), page, State(roots={ROOT_URL: prev}, pages=stored))
    crawler2.run()
    assert TWO not in [url for url, _h in req2.calls]


@pytest.mark.parametrize("already_current", [True, False], ids=["resumed", "fetched-again"])
def test_other_positions_are_forgotten_when_the_topic_is_listed_only_once_now(cfg, already_current):
    cfg2, crawler, req = flare_crawler(cfg, toc_routes(_pages(ROOT_URL, HOME, ONE, TWO)))
    rel = raw_path_for(ONE, cfg2)
    (cfg2.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg2.root / rel).write_text(page_html("One"), encoding="utf-8")
    crawler.state.pages[ONE] = {
        "raw_path": rel,
        "stamp": "100" if already_current else "99",
        "root": ROOT_URL,
        "toc_path": ["Home"],
        "toc_title": "One",
        "toc_alt": [[["Home", "Somewhere it used to be listed"], "One"]],
    }
    stats = crawler.run()
    assert stats.resumed == (1 if already_current else 0)
    entry = crawler.state.pages[ONE]
    assert "toc_alt" not in entry and entry["toc_path"] == ["Home"]


# --- fourth review round, 2026-09-30: every TOC shape against a plain statement of the rule ---

X = f"{DOCS}/abs/x.htm"
SPELLINGS = ["x.htm", "x.htm?a=1", "x.htm#frag"]  # one URL once the query and fragment are dropped


def _spelling_toc(order, placement):
    """A TOC `Home > [sections in `order`]`; spelling k of x.htm is listed under placement[k]."""
    nodes = {0: ("Home.htm", "Home")}
    children, index = [], 1
    tree_positions = []  # positions of X in the order the TOC lists them
    for section in order:
        sec_index, index = index, index + 1
        nodes[sec_index] = (f"{section.lower()}.htm", section)
        kids = []
        for k, spelling in enumerate(SPELLINGS):
            if placement[k] == section:
                nodes[index] = (spelling, f"X{k}")
                kids.append(f"{{i:{index},c:0}}")
                tree_positions.append((["Home", section], f"X{k}"))
                index += 1
        children.append(f"{{i:{sec_index},c:0,n:[{','.join(kids)}]}}")
    root_js = (
        "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:["
        + ",".join(children)
        + "]}]}});"
    )
    chunk_js = (
        "define({"
        + ",".join(
            f"'{path}':{{i:[{i}],t:['{title}'],b:['']}}" for i, (path, title) in nodes.items()
        )
        + "});"
    )
    return root_js, chunk_js, tree_positions


def _expected(tree_positions, sections, exclude):
    """The rule, stated per URL: (is an excluded topic, position to store or None, the others)."""

    def excluded(position):
        return position[0][-1] in exclude

    def in_filter(position):
        return not sections or position[0][-1] in sections

    is_excluded_topic = all(excluded(p) for p in tree_positions)
    chosen = next((p for p in tree_positions if in_filter(p) and not excluded(p)), None)
    others = [p for p in tree_positions if p != chosen]
    return is_excluded_topic, chosen, others


def test_every_spelling_order_and_filter_gives_the_outcome_the_rule_states(cfg):
    import itertools

    sections_all = ["E", "W1", "W2"]
    checked = 0
    for order in itertools.permutations(sections_all):
        for placement in itertools.product(sections_all, repeat=3):
            root_js, chunk_js, tree_positions = _spelling_toc(order, placement)
            pages = [ROOT_URL, HOME, X] + [f"{DOCS}/abs/{sec.lower()}.htm" for sec in sections_all]
            routes = toc_routes(_pages(*pages), root_js=root_js, chunk_js=chunk_js)
            for sections, exclude in [
                (None, []),
                (None, ["E"]),
                (None, ["E", "W2"]),
                (["W1"], []),
                (["W1"], ["E"]),
                (["W2"], ["W2"]),
            ]:
                cfg2, crawler, _req = flare_crawler(
                    _excluding(cfg, exclude), routes, sections=sections
                )
                crawler.run()
                what = (order, placement, sections, exclude)
                is_excluded_topic, chosen, others = _expected(tree_positions, sections, exclude)
                record = crawler.state.pages.get(X)
                assert (X in crawler.state.roots[ROOT_URL]["excluded_urls"]) == is_excluded_topic, (
                    what
                )
                if chosen is None:
                    assert record is None, what
                else:
                    assert record is not None, what
                    assert (record["toc_path"], record["toc_title"]) == chosen, what
                    stored = [(path, title) for path, title in record.get("toc_alt", [])]
                    assert stored == others, what
                checked += 1
    assert checked == 6 * 27 * 6


def test_a_root_given_twice_is_rendered_and_walked_once(cfg):
    routes = toc_routes(_pages(ROOT_URL, HOME, ONE, TWO))
    for second in (ROOT_URL, ROOT_URL + "/", ROOT_URL.replace("docs.", "DOCS.")):
        cfg2 = replace(
            tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[]),
            flare=replace(cfg.flare, roots=[ROOT_URL, second], sections=[], exclude_sections=[]),
        )
        page = FakePage(scripts=["Data/Tocs/T_Chunk0.js?t=100", "Data/Tocs/T.js?t=100"])
        req = FakeRequestContext(routes)
        crawler = Crawler(cfg2, FakeContext(req), page, State())
        stats = crawler.run()
        assert stats.complete and list(crawler.state.roots) == [ROOT_URL], second
        assert len(page.goto_calls) == 1, second  # the root page is rendered once
        assert [url for url, _h in req.calls].count(TOC_JS) == 1, second  # the TOC is loaded once


def test_toc_failure_keeps_what_the_last_walk_excluded_even_after_the_list_was_narrowed(cfg):
    """Better not fetched this run than fetched through a link without a TOC position."""
    prev = {
        "stamp": "99",
        "complete": True,
        "sections": [],
        "exclude": ["one", "two"],
        "excluded_urls": [ONE, TWO],
    }
    routes = {  # no TOC files
        SEED: FakeResponse(SEED, 200, page_html("Seed", links=["a/one.htm", "a/two.htm"])),
        ROOT_URL: FakeResponse(ROOT_URL, 200, page_html("Webhelp")),
        **_pages(ONE, TWO),
    }
    crawler, req = _following(cfg, routes, State(roots={ROOT_URL: prev}))  # excludes only "One" now
    crawler.run()
    fetched = [url for url, _h in req.calls]
    assert ONE not in fetched and TWO not in fetched and SEED in fetched


# --- fifth review round, 2026-09-30: the root page listed in its own TOC ----------------------


def _root_in_toc(section):
    """Home > [<section> > ABS_webhelp.htm, one.htm]."""
    tree = (
        "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0,n:["
        "{i:1,c:0,n:[{i:2,c:0}]},{i:3,c:0}]}]}});"
    )
    chunk = (
        "define({'Home.htm':{i:[0],t:['Home'],b:['']},"
        f"'sec.htm':{{i:[1],t:['{section}'],b:['']}},"
        "'ABS_webhelp.htm':{i:[2],t:['Start here'],b:['']},'a/one.htm':{i:[3],t:['One'],b:['']}});"
    )
    sec = f"{DOCS}/abs/sec.htm"
    return toc_routes(_pages(ROOT_URL, HOME, ONE, sec), root_js=tree, chunk_js=chunk)


def test_root_page_listed_in_its_own_toc_is_a_topic_like_any_other(cfg):
    cfg2, crawler, req = flare_crawler(
        _excluding(cfg, ["PDF Documentation"]), _root_in_toc("Guide")
    )
    crawler.run()
    entry = crawler.state.pages[ROOT_URL]
    assert (entry["toc_path"], entry["toc_title"]) == (["Home", "Guide"], "Start here")
    assert [url for url, _h in req.calls].count(ROOT_URL) == 1  # fetched once, not twice

    cfg3, crawler2, req2 = flare_crawler(
        _excluding(cfg, ["PDF Documentation"]), _root_in_toc("PDF Documentation")
    )
    crawler2.run()  # listed only under an excluded section: excluded, like any topic
    assert ROOT_URL not in crawler2.state.pages
    assert ROOT_URL in crawler2.state.roots[ROOT_URL]["excluded_urls"]


def test_root_page_takes_its_position_when_it_moves_out_of_an_excluded_section(cfg):
    excluding = _excluding(cfg, ["PDF Documentation"])
    cfg2, first, _req = flare_crawler(excluding, _root_in_toc("Guide"))
    first.run()
    cfg3, second, _req2 = flare_crawler(
        excluding, _root_in_toc("PDF Documentation"), state=first.state, stamp="200"
    )
    second.run()  # now excluded: the record says so, the page is not fetched again
    assert second.state.pages[ROOT_URL]["toc_path"] == ["Home", "PDF Documentation"]
    cfg4, third, _req3 = flare_crawler(
        excluding, _root_in_toc("Guide"), state=second.state, stamp="300"
    )
    third.run()  # wanted again: fetched, and stored under the position it has now
    entry = third.state.pages[ROOT_URL]
    assert (entry["toc_path"], entry["stamp"]) == (["Home", "Guide"], "300")
    assert ROOT_URL not in third.state.roots[ROOT_URL]["excluded_urls"]


def test_root_page_outside_the_toc_is_crawled_as_the_entry_page_without_a_position(cfg):
    state = State(
        pages={
            ROOT_URL: {
                "raw_path": "data/raw/root.html",
                "stamp": "1",
                "root": ROOT_URL,
                "toc_path": ["Home", "Where it used to be"],
                "toc_title": "Start here",
                "toc_alt": [[["Home", "Elsewhere"], "Start here"]],
            }
        }
    )
    cfg2, crawler, req = flare_crawler(
        cfg, toc_routes(_pages(ROOT_URL, HOME, ONE, TWO)), state=state
    )
    crawler.run()
    entry = crawler.state.pages[ROOT_URL]
    assert entry["root"] == ROOT_URL and entry["stamp"] == "100"
    assert not {"toc_path", "toc_title", "toc_alt"} & set(entry)  # no stale position is kept
