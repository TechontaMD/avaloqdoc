"""Independent tests for everything around the rate-limiting loop.

Scope: the new `site.*` config keys, the `--max-minutes` CLI wiring, the `pause`
hook in `flare.load_toc`, the `Fetched.headers` record, and the two pure helpers
(`is_throttled`, `retry_after_seconds`). The loop's own throttle/backoff/self-stop
behaviour is covered elsewhere.

Offline only: Playwright's `BrowserContext`, `Page` and `APIRequestContext` are
replaced by the fakes below and every path lives under ``tmp_path``.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from avaloqdoc.cli import EXIT_AUTH, EXIT_ERROR, EXIT_OK, main
from avaloqdoc.config import ConfigError, load_config
from avaloqdoc.crawl import Crawler, CrawlStats, Fetched, is_throttled, retry_after_seconds
from avaloqdoc.flare import FlareError, TocInfo, load_toc
from avaloqdoc.state import State

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_CONFIG = REPO_ROOT / "config" / "avaloq.yaml"

MINIMAL = "site:\n  name: x\n  base_url: https://a/\n  seeds: [https://a/]\n"

DOCS = "https://docs.avaloq.com"
ROOT_URL = f"{DOCS}/abs/ABS_webhelp.htm"
TOC_JS = f"{DOCS}/abs/Data/Tocs/T.js"
ONE, TWO = f"{DOCS}/abs/a/one.htm", f"{DOCS}/abs/a/two.htm"

TOC_ROOT_2CHUNKS = "define({numchunks:2,prefix:'T_Chunk',tree:{n:[{i:1,c:0},{i:2,c:1}]}});"
TOC_CHUNK_0 = "define({'a/one.htm':{i:[1],t:['One'],b:['']}});"
TOC_CHUNK_1 = "define({'a/two.htm':{i:[2],t:['Two'],b:['']}});"


@pytest.fixture(autouse=True)
def _close_log_handlers():
    """`main()` installs a FileHandler on the root logger; don't leak it into other tests."""
    yield
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
        handler.close()


def _yaml(tmp_path: Path, body: str, name: str = "c.yaml") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _load(tmp_path: Path, extra: str = ""):
    return load_config(_yaml(tmp_path, MINIMAL + extra), root=tmp_path)


# ── fakes ───────────────────────────────────────────────────────────────────


class FakeResponse:
    """Stand-in for a Playwright APIResponse."""

    def __init__(self, url, status=200, body="", content_type="text/html", headers=None):
        self.url = url
        self.status = status
        self._body = body
        self.headers = {"content-type": content_type}
        self.headers.update(headers or {})

    def text(self):
        return self._body


class FakeRequestContext:
    """Stand-in for `context.request`; `routes` maps URL → FakeResponse."""

    def __init__(self, routes=None, log=None):
        self.routes = dict(routes or {})
        self.calls = []
        self.log = log if log is not None else []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        self.log.append(("GET", url))
        return self.routes.get(url) or FakeResponse(url, 404, "not found")


class FakeContext:
    def __init__(self, request):
        self.request = request

    def new_page(self):
        return FakePage()


class FakePage:
    """Only what `_fetch_browser` and the CLI touch."""

    def __init__(self, url=ROOT_URL, response=None, content="<html></html>"):
        self.url = url
        self._response = response
        self._content = content

    def goto(self, url, wait_until=None):
        self.url = url
        return self._response

    def wait_for_timeout(self, ms):
        return None

    def content(self):
        return self._content


class TocPage(FakePage):
    """A page whose scripts advertise a Flare TOC, for `discover_toc`."""

    def eval_on_selector_all(self, selector, script):
        return ["Data/Tocs/T.js?t=100"]


def crawler_for(cfg, routes=None, *, state=None, page=None):
    """A Crawler with no politeness sleeping, wired to fake HTTP."""
    cfg2 = replace(
        replace(cfg, site=replace(cfg.site, delay_seconds=0.0, delay_jitter=0.0, seeds=[])),
        flare=replace(cfg.flare, roots=[]),
    )
    req = FakeRequestContext(routes)
    c = Crawler(cfg2, FakeContext(req), page or FakePage(), state or State())
    c._sleep = lambda _s: None
    c._delay_s = 0.0
    return cfg2, c, req


# ══ config: defaults, coercion, validation ══════════════════════════════════


def test_rate_limit_defaults(tmp_path):
    s = _load(tmp_path).site
    assert s.delay_seconds == 1.0
    assert s.delay_jitter == 1.0
    assert s.backoff_initial_s == 30
    assert s.backoff_max_s == 600
    assert s.max_throttle_stops == 5
    assert s.max_consecutive_errors == 10
    assert s.max_run_minutes == 0


def test_rate_limit_values_are_coerced_from_yaml_scalars(tmp_path):
    body = (
        "  delay_seconds: '2'\n"
        "  delay_jitter: 3\n"
        "  backoff_initial_s: '15.5'\n"
        "  backoff_max_s: 900\n"
        "  max_throttle_stops: '7'\n"
        "  max_consecutive_errors: 4\n"
        "  max_run_minutes: '90'\n"
    )
    s = _load(tmp_path, body).site
    assert (s.delay_seconds, s.delay_jitter) == (2.0, 3.0)
    assert (s.backoff_initial_s, s.backoff_max_s) == (15.5, 900.0)
    assert (s.max_throttle_stops, s.max_consecutive_errors) == (7, 4)
    assert s.max_run_minutes == 90.0
    assert isinstance(s.delay_jitter, float) and isinstance(s.max_throttle_stops, int)


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ("  delay_seconds: -1\n", "delay_seconds"),
        ("  delay_jitter: -0.5\n", "delay_jitter"),
        ("  backoff_initial_s: 0\n", "backoff_initial_s"),
        ("  backoff_initial_s: -5\n", "backoff_initial_s"),
        ("  backoff_max_s: 10\n", "backoff_max_s"),  # < the default backoff_initial_s of 30
        ("  backoff_initial_s: 60\n  backoff_max_s: 30\n", "backoff_max_s"),
        ("  max_throttle_stops: 0\n", "max_throttle_stops"),
        ("  max_consecutive_errors: 0\n", "max_consecutive_errors"),
        ("  max_consecutive_errors: -3\n", "max_consecutive_errors"),
        ("  max_run_minutes: -1\n", "max_run_minutes"),
        ("  max_relogins_per_run: 0\n", "max_relogins_per_run"),
        ("auth:\n  verify_timeout_s: 0\n", "verify_timeout_s"),
        ("auth:\n  verify_timeout_s: -3\n", "verify_timeout_s"),
    ],
    ids=[
        "negative-delay",
        "negative-jitter",
        "zero-backoff-initial",
        "negative-backoff-initial",
        "backoff-max-below-default-initial",
        "backoff-max-below-initial",
        "zero-throttle-stops",
        "zero-consecutive-errors",
        "negative-consecutive-errors",
        "negative-run-minutes",
        "zero-relogins",
        "zero-verify-timeout",
        "negative-verify-timeout",
    ],
)
def test_out_of_range_values_raise_config_error_naming_the_key(tmp_path, extra, needle):
    with pytest.raises(ConfigError, match=needle):
        _load(tmp_path, extra)


@pytest.mark.parametrize(
    "key",
    [
        "delay_seconds",
        "delay_jitter",
        "backoff_initial_s",
        "backoff_max_s",
        "max_throttle_stops",
        "max_consecutive_errors",
        "max_run_minutes",
    ],
)
def test_non_numeric_values_raise_config_error_not_value_error(tmp_path, key):
    """`load_config` wraps int()/float() failures, as it already does for `max_pages`."""
    with pytest.raises(ConfigError):
        _load(tmp_path, f"  {key}: soon\n")


def test_shipped_config_is_polite(tmp_path):
    cfg = load_config(REPO_CONFIG, root=tmp_path)
    s = cfg.site
    assert s.delay_seconds >= 1, "CLAUDE.md: keep delay_seconds >= 1"
    assert s.delay_jitter >= 0
    assert 0 < s.backoff_initial_s <= s.backoff_max_s
    assert s.max_throttle_stops >= 1 and s.max_consecutive_errors >= 1
    assert s.max_run_minutes >= 0


# ══ CLI wiring ══════════════════════════════════════════════════════════════


def _patch_crawl(monkeypatch, cfg, stats=None):
    """Make `cmd_crawl` runnable offline; returns the record of what reached `Crawler.run`."""
    rec: dict = {}

    @contextlib.contextmanager
    def fake_browser_context(_cfg, headless=True):
        rec["headless"] = headless
        yield FakeContext(FakeRequestContext())

    class FakeCrawler:
        def __init__(self, cfg_, ctx, page, state):
            rec["built"] = (cfg_ is cfg, isinstance(state, State))

        def run(self, max_pages=None, *, force=False, sections=None, max_minutes=None):
            rec["run"] = {
                "max_pages": max_pages,
                "force": force,
                "sections": sections,
                "max_minutes": max_minutes,
            }
            return stats if stats is not None else CrawlStats(fetched=3, changed=1)

    monkeypatch.setattr("avaloqdoc.cli.load_config", lambda path: cfg)
    monkeypatch.setattr("avaloqdoc.auth.browser_context", fake_browser_context)
    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", lambda page, cfg_, **kw: None)
    monkeypatch.setattr("avaloqdoc.crawl.Crawler", FakeCrawler)
    return rec


def test_max_minutes_reaches_crawler_run_as_a_float(cfg, monkeypatch):
    rec = _patch_crawl(monkeypatch, cfg)
    assert main(["crawl", "--max-minutes", "12.5"]) == EXIT_OK
    assert rec["run"]["max_minutes"] == 12.5
    assert isinstance(rec["run"]["max_minutes"], float)


def test_max_minutes_is_none_when_the_flag_is_absent(cfg, monkeypatch):
    rec = _patch_crawl(monkeypatch, cfg)
    assert main(["crawl"]) == EXIT_OK
    assert rec["run"]["max_minutes"] is None  # None, not 0 → the YAML value wins


def test_run_subcommand_also_accepts_max_minutes(cfg, monkeypatch):
    rec = _patch_crawl(monkeypatch, cfg)
    main(["run", "--max-minutes", "90", "--max-pages", "5", "--force"])
    assert rec["run"] == {"max_pages": 5, "force": True, "sections": None, "max_minutes": 90.0}


def test_fake_crawler_matches_the_real_run_signature():
    """Guards the CLI tests above: if `Crawler.run` changes, this fake must change too."""
    sig = inspect.signature(Crawler.run)
    assert list(sig.parameters) == ["self", "max_pages", "force", "sections", "max_minutes"]
    assert sig.parameters["max_minutes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["max_minutes"].default is None


def test_real_run_accepts_max_minutes_and_arms_the_deadline(cfg):
    _cfg2, crawler, _req = crawler_for(cfg)
    stats = crawler.run(max_minutes=10)
    assert crawler._deadline is not None
    assert stats.stop_reason == "" and stats.complete is True


def test_zero_max_minutes_means_unlimited(cfg):
    _cfg2, crawler, _req = crawler_for(cfg)
    crawler.run(max_minutes=0)
    assert crawler._deadline is None


def test_final_log_line_reports_throttled_and_stop_reason(cfg, monkeypatch, capsys):
    stats = CrawlStats(fetched=7, throttled=3, errors=1, stop_reason="throttled")
    _patch_crawl(monkeypatch, cfg, stats)
    main(["crawl"])
    err = capsys.readouterr().err
    assert "Crawl done:" in err
    assert "throttled=3" in err
    assert "stop_reason=throttled" in err


def test_final_log_line_says_none_when_no_stop_reason(cfg, monkeypatch, capsys):
    _patch_crawl(monkeypatch, cfg, CrawlStats(fetched=2))
    main(["crawl"])
    assert "stop_reason=none" in capsys.readouterr().err


def test_throttle_self_stop_before_the_first_page_still_exits_zero(cfg, monkeypatch, capsys):
    """docs/operations.md §7: a throttle/error self-stop is exit 0, 'rerun to resume'."""
    stats = CrawlStats(fetched=0, throttled=5, stop_reason="throttled")
    _patch_crawl(monkeypatch, cfg, stats)
    rc = main(["crawl"])
    assert "stop_reason=throttled" in capsys.readouterr().err
    assert rc == EXIT_OK


def test_negative_max_minutes_is_rejected_like_the_config_key(cfg, monkeypatch):
    """`site.max_run_minutes: -1` is a ConfigError; the flag must not silently mean 'unlimited'."""
    rec = _patch_crawl(monkeypatch, cfg)
    rc = main(["crawl", "--max-minutes", "-5"])
    assert rc == EXIT_ERROR, f"accepted a negative budget: {rec.get('run')}"


# ══ flare.load_toc(pause=...) ═══════════════════════════════════════════════


def _toc_routes(chunk1=TOC_CHUNK_1):
    base = f"{DOCS}/abs/Data/Tocs/"
    return {
        TOC_JS: FakeResponse(TOC_JS, 200, TOC_ROOT_2CHUNKS, "application/javascript"),
        f"{base}T_Chunk0.js": FakeResponse(
            f"{base}T_Chunk0.js", 200, TOC_CHUNK_0, "application/javascript"
        ),
        f"{base}T_Chunk1.js": FakeResponse(f"{base}T_Chunk1.js", 200, chunk1, "text/javascript"),
    }


def test_load_toc_pauses_once_per_chunk_and_never_before_the_root_fetch():
    events: list = []
    req = FakeRequestContext(_toc_routes(), log=events)
    info = TocInfo(ROOT_URL, TOC_JS, "100")
    entries = load_toc(req, info, pause=lambda: events.append(("PAUSE", None)))
    assert [kind for kind, _ in events] == ["GET", "PAUSE", "GET", "PAUSE", "GET"]
    assert events[0][1] == TOC_JS  # root first, unpaced
    assert {e.url for e in entries} == {ONE, TWO}


def test_load_toc_without_pause_still_works_for_existing_callers():
    req = FakeRequestContext(_toc_routes())
    entries = load_toc(req, TocInfo(ROOT_URL, TOC_JS, "100"))
    assert len(entries) == 2
    entries2 = load_toc(req, TocInfo(ROOT_URL, TOC_JS, "100"), pause=None)
    assert len(entries2) == 2


def test_load_toc_still_raises_on_a_bad_chunk_even_with_a_pause():
    routes = _toc_routes()
    base = f"{DOCS}/abs/Data/Tocs/"
    routes[f"{base}T_Chunk1.js"] = FakeResponse(f"{base}T_Chunk1.js", 503, "busy")
    calls = []
    req = FakeRequestContext(routes)
    with pytest.raises(FlareError, match="HTTP 503"):
        load_toc(req, TocInfo(ROOT_URL, TOC_JS, "100"), pause=lambda: calls.append(1))
    assert len(calls) == 2  # paced right up to the failing request


def test_load_toc_root_failure_pauses_not_at_all():
    req = FakeRequestContext({TOC_JS: FakeResponse(TOC_JS, 429, "slow down")})
    calls = []
    with pytest.raises(FlareError, match="HTTP 429"):
        load_toc(req, TocInfo(ROOT_URL, TOC_JS, "100"), pause=lambda: calls.append(1))
    assert calls == []


def test_crawler_hands_its_own_pause_to_load_toc(cfg, monkeypatch):
    """TOC chunk fetches must be paced by the crawler's (possibly raised) delay."""
    seen = {}

    def spy(request, info, pause=None, auth_redirect=None):
        seen["pause"] = pause
        return []

    monkeypatch.setattr("avaloqdoc.crawl.load_toc", spy)
    cfg2 = replace(
        replace(cfg, site=replace(cfg.site, delay_seconds=0.0, delay_jitter=0.0, seeds=[])),
        flare=replace(cfg.flare, roots=[ROOT_URL]),
    )
    page = TocPage()
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    crawler._sleep = lambda _s: None
    crawler._seed_flare_roots("now", False, CrawlStats(), [])
    assert seen["pause"] == crawler._pause


# ══ Fetched / _fetch_http / _fetch_browser ══════════════════════════════════


def test_fetched_headers_default_to_a_private_empty_dict():
    a = Fetched("u", 200, None, "text/html", None)
    b = Fetched("u", 200, None, "text/html", None)
    assert a.headers == {} and b.headers == {}
    a.headers["x"] = "1"
    assert b.headers == {}, "default_factory missing → instances share one dict"


def test_fetch_http_copies_the_response_headers(cfg):
    resp = FakeResponse(ONE, 200, "<html>hi</html>", headers={"Retry-After": "7", "CF-Ray": "abc"})
    _cfg2, crawler, req = crawler_for(cfg, {ONE: resp})
    res = crawler._fetch_http(ONE)
    assert res.headers["Retry-After"] == "7" and res.headers["CF-Ray"] == "abc"
    assert res.headers["content-type"] == "text/html"
    res.headers["mutated"] = "yes"
    assert "mutated" not in resp.headers  # a copy, not the live response mapping
    assert req.calls[0][0] == ONE


def test_fetch_http_reads_the_body_of_a_403_so_a_challenge_can_be_spotted(cfg):
    body = "<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>"
    resp = FakeResponse(ONE, 403, body, headers={"cf-mitigated": "challenge"})
    _cfg2, crawler, _req = crawler_for(cfg, {ONE: resp})
    res = crawler._fetch_http(ONE)
    assert res.status == 403 and res.html == body
    assert is_throttled(res.status, res.headers, res.html) is True


@pytest.mark.parametrize("status", [400, 404, 410, 500, 503])
def test_fetch_http_does_not_read_the_body_of_other_error_responses(cfg, status):
    resp = FakeResponse(ONE, status, "<html>error page</html>")
    _cfg2, crawler, _req = crawler_for(cfg, {ONE: resp})
    res = crawler._fetch_http(ONE)
    assert res.status == status and res.html is None
    assert res.headers["content-type"] == "text/html"


def test_fetch_http_304_keeps_headers_and_the_previous_last_modified(cfg):
    _cfg2, crawler, _req = crawler_for(cfg, {ONE: FakeResponse(ONE, 304, "", headers={"Age": "3"})})
    rel = f"data/raw/{'0' * 40}.html"
    (cfg.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg.root / rel).write_text("<html></html>", encoding="utf-8")
    crawler.state.pages[ONE] = {"last_modified": "Mon, 01 Sep 2025 00:00:00 GMT", "raw_path": rel}
    res = crawler._fetch_http(ONE)
    assert res.status == 304 and res.html is None
    assert res.last_modified == "Mon, 01 Sep 2025 00:00:00 GMT"
    assert res.headers["Age"] == "3"


def test_fetch_browser_gives_empty_headers_when_there_is_no_response(cfg):
    page = FakePage(url=ONE, response=None, content="<html><h1>x</h1></html>")
    cfg2 = replace(cfg, site=replace(cfg.site, fetch_mode="browser", render_wait_ms=0))
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    res = crawler._fetch_browser(ONE)
    assert res.status is None and res.headers == {}
    assert is_throttled(res.status, res.headers, res.html) is False


def test_fetch_browser_copies_the_response_headers(cfg):
    class Resp:
        status = 429
        headers = {"content-type": "text/html", "retry-after": "60"}

    page = FakePage(url=ONE, response=Resp(), content="<html>slow down</html>")
    cfg2 = replace(cfg, site=replace(cfg.site, fetch_mode="browser", render_wait_ms=0))
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    res = crawler._fetch_browser(ONE)
    assert res.headers["retry-after"] == "60"
    assert retry_after_seconds(res.headers, 600) == 60.0


# ══ helpers: retry_after_seconds / is_throttled ═════════════════════════════


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"content-type": "text/html"}, None),
        ({"Retry-After": "120"}, 120.0),
        ({"retry-after": "  90 "}, 90.0),
        ({"RETRY-AFTER": "5000"}, 600.0),  # capped
        ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),  # HTTP-date form
        ({"Retry-After": "1.5"}, None),  # not an integer
        ({"Retry-After": ""}, None),
    ],
    ids=[
        "none",
        "other-headers",
        "plain",
        "case-and-space",
        "capped",
        "http-date",
        "float",
        "empty",
    ],
)
def test_retry_after_seconds(headers, expected):
    assert retry_after_seconds(headers, 600) == expected


def test_retry_after_seconds_never_returns_a_negative_sleep():
    """`time.sleep(-5)` raises ValueError, which would abort the run without saving state."""
    value = retry_after_seconds({"Retry-After": "-5"}, 600)
    assert value is None or value >= 0


@pytest.mark.parametrize(
    ("status", "headers", "html", "expected"),
    [
        (429, {}, None, True),
        (503, {}, None, True),
        (403, {"cf-mitigated": "challenge"}, None, True),
        (403, {"CF-Mitigated": "challenge"}, None, True),  # header names are case-insensitive
        (403, {}, "<html>forbidden</html>", False),  # a plain 403 is not throttling
        (404, {}, None, False),
        (410, {}, None, False),
        (500, {}, None, False),
        (304, {}, None, False),
        (200, {}, "<html>topic</html>", False),
        (200, {}, "<html><title>Just a moment...</title>cf-chl</html>", True),
        (
            200,
            {},
            "<html>x<script src='/cdn-cgi/challenge-platform/h/b/orchestrate'></script>",
            True,
        ),
        (None, {}, None, False),
    ],
)
def test_is_throttled(status, headers, html, expected):
    assert is_throttled(status, headers, html) is expected


LEGIT_PAGE_WITH_MARKER = (
    "<html><head><title>Running a batch | Avaloq Core</title></head><body>"
    "<div id='mc-main-content'><h1>Running a batch</h1>"
    "<p>Confirm the dialog and wait just a moment while the batch is initialised, "
    "then check the job log.</p></div></body></html>"
)


def test_a_normal_topic_containing_the_words_just_a_moment_is_not_throttling():
    """'just a moment' is ordinary English prose; only a real challenge page has cf markers."""
    assert is_throttled(200, {"content-type": "text/html"}, LEGIT_PAGE_WITH_MARKER) is False


def test_a_topic_misread_as_a_challenge_blocks_the_whole_crawl(cfg):
    """The false positive is not self-healing: the page is requeued at the FRONT, so it is
    retried immediately, never succeeds, and stops the run — on this and on every rerun."""
    cfg2, crawler, req = crawler_for(cfg, {ONE: FakeResponse(ONE, 200, LEGIT_PAGE_WITH_MARKER)})
    crawler._enqueue(ONE, 0, None)
    crawler._enqueue(TWO, 0, None)
    req.routes[TWO] = FakeResponse(TWO, 200, "<html><h1>Two</h1></html>")
    stats = crawler.run()
    assert stats.fetched == 2, f"stalled on the first page (stop_reason={stats.stop_reason!r})"


# ── exit codes around the start-up session check ─────────────────────────────


def test_run_exits_2_and_skips_build_when_unattended_login_fails(cfg, monkeypatch):
    from avaloqdoc.auth import AuthError

    _patch_crawl(monkeypatch, cfg)

    def refuse(*a, **k):
        raise AuthError("Login did not stick (HTTP 302 at https://docs.avaloq.com/ -> idp)")

    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", refuse)
    monkeypatch.setattr("avaloqdoc.cli.cmd_build", lambda cfg, args: pytest.fail("no build"))
    assert main(["run"]) == EXIT_AUTH


def test_run_exits_1_when_the_site_cannot_answer_the_session_check(cfg, monkeypatch, capsys):
    from avaloqdoc.auth import SiteUnavailable

    _patch_crawl(monkeypatch, cfg)

    def down(*a, **k):
        raise SiteUnavailable("Site did not answer the session check (HTTP 502)")

    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", down)
    monkeypatch.setattr("avaloqdoc.cli.cmd_build", lambda cfg, args: pytest.fail("no build"))
    assert main(["run"]) == EXIT_ERROR  # not "run login": nothing a human must do
    err = capsys.readouterr().err
    assert "try again later" in err and "unhandled error" not in err  # cmd_crawl's own clause


def test_run_exits_1_on_a_browser_error_at_start_up(cfg, monkeypatch, capsys):
    from playwright.sync_api import Error as PlaywrightError

    _patch_crawl(monkeypatch, cfg)

    def broken(*a, **k):
        raise PlaywrightError("Timeout 45000ms exceeded.\nnavigating to https://docs.avaloq.com/")

    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", broken)
    monkeypatch.setattr("avaloqdoc.cli.cmd_build", lambda cfg, args: pytest.fail("no build"))
    assert main(["run"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "browser error during login" in err and "unhandled error" not in err


def test_login_exits_1_with_a_message_on_a_browser_error(cfg, monkeypatch, capsys):
    from playwright.sync_api import Error as PlaywrightError

    _patch_crawl(monkeypatch, cfg)

    def broken(*a, **k):
        raise PlaywrightError("net::ERR_CONNECTION_RESET")

    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", broken)
    assert main(["login", "--headless"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert "browser error during login" in err and "unhandled error" not in err


def test_run_exits_2_and_skips_build_when_the_session_is_lost_mid_crawl(cfg, monkeypatch):
    """T9 end to end: AuthError out of Crawler.run → exit 2, no build."""
    from avaloqdoc.auth import AuthError

    _patch_crawl(monkeypatch, cfg)

    class LosesSession:
        def __init__(self, *a, **k):
            pass

        def run(self, *a, **k):
            raise AuthError("Session lost at x; re-login limit of 5 reached")

    monkeypatch.setattr("avaloqdoc.crawl.Crawler", LosesSession)
    monkeypatch.setattr("avaloqdoc.cli.cmd_build", lambda cfg, args: pytest.fail("no build"))
    assert main(["run"]) == EXIT_AUTH


def test_bad_exclude_sections_is_rejected_before_a_browser_is_opened(cfg, monkeypatch, capsys):
    cfg2 = replace(cfg, flare=replace(cfg.flare, exclude_sections=["Payments > "]))
    rec = _patch_crawl(monkeypatch, cfg2)
    assert main(["crawl"]) == EXIT_ERROR
    assert "invalid section filter" in capsys.readouterr().err
    assert "headless" not in rec and "run" not in rec  # nothing was started
