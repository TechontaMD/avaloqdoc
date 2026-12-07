from avaloqdoc.crawl import extract_links, is_allowed, normalize_url


def test_normalize_resolves_and_drops_fragment():
    base = "https://docs.avaloq.com/a/b.html"
    assert normalize_url("../c.html#sec", base) == "https://docs.avaloq.com/c.html"
    assert normalize_url("#top", base) == base
    assert normalize_url("HTTPS://DOCS.AVALOQ.COM:443/x", base) == "https://docs.avaloq.com/x"


def test_normalize_rejects_non_http():
    base = "https://docs.avaloq.com/"
    assert normalize_url("mailto:x@y", base) is None
    assert normalize_url("javascript:void(0)", base) is None
    assert normalize_url("", base) is None


def test_allow_deny(cfg):
    assert is_allowed("https://docs.avaloq.com/topics/x.html", cfg)
    assert not is_allowed("https://www.avaloq.com/", cfg)
    assert not is_allowed("https://docs.avaloq.com/files/manual.pdf", cfg)
    assert not is_allowed("https://docs.avaloq.com/search?q=x", cfg)


def test_extract_links_dedupes_and_filters(cfg):
    html = """
    <a href="/one.html">1</a><a href="/one.html#x">1 again</a>
    <a href="https://other.example/">out</a><a href="/img.png">img</a>
    <a href="two.html">2</a>
    """
    links = extract_links(html, "https://docs.avaloq.com/dir/", cfg)
    assert links == ["https://docs.avaloq.com/one.html", "https://docs.avaloq.com/dir/two.html"]


def test_normalize_drop_query():
    base = "https://docs.avaloq.com/abs/x.htm"
    u = "Getting_started.htm?TocPath=Avaloq%20Documentation%7C_____0"
    assert (
        normalize_url(u, base, drop_query=True) == "https://docs.avaloq.com/abs/Getting_started.htm"
    )
    assert normalize_url(u, base).endswith("?TocPath=Avaloq%20Documentation%7C_____0")


def test_repo_config_denies_flare_runtime_and_spa(cfg):
    assert not is_allowed("https://docs.avaloq.com/abs/Data/Tocs/X.js", cfg)
    assert not is_allowed("https://docs.avaloq.com/open-audit/", cfg)
    assert not is_allowed("https://docs.avaloq.com/feedback/feedback.php", cfg)
    assert is_allowed("https://docs.avaloq.com/abs/1000-Example-Terms/Categories.htm", cfg)
