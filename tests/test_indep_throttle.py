"""Independent contract tests for the crawler's rate-limit safety.

Written against the documented contract only:
`docs/operations.md` 3.3 (`--max-minutes`), 3.5 (rate limiting and backoff), 7 (exit codes)
and 9 (config table); `docs/architecture.md` 2.2; the comments in `config/avaloq.yaml`.

Everything is offline: Playwright's `Page`, `BrowserContext` and `APIRequestContext` are
replaced by the small fakes below, `Crawler._sleep` is swapped for a recorder and
`time.monotonic` is a fake clock. Paths come from the `cfg` fixture (rooted in tmp_path).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import random
import signal
import time
from dataclasses import replace

import pytest

from avaloqdoc import cli as cli_mod
from avaloqdoc import crawl as crawl_mod
from avaloqdoc.crawl import (
    Crawler,
    CrawlStats,
    Fetched,
    is_throttled,
    raw_path_for,
    retry_after_seconds,
)
from avaloqdoc.flare import TocInfo, load_toc
from avaloqdoc.state import State

# ── fakes ───────────────────────────────────────────────────────────────────


class FakeResponse:
    """Stand-in for a Playwright APIResponse."""

    def __init__(
        self, url, status=200, body="", content_type="text/html", last_modified=None, headers=None
    ):
        self.url = url
        self.status = status
        self._body = body
        self.headers = {"content-type": content_type}
        if last_modified:
            self.headers["last-modified"] = last_modified
        self.headers.update(headers or {})

    def text(self):
        return self._body


class FakeRequestContext:
    """Stand-in for `context.request`; `routes` maps URL → FakeResponse|callable."""

    def __init__(self, routes=None, log=None):
        self.routes = dict(routes or {})
        self.calls = []  # (url, headers)
        self.log = log if log is not None else []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        self.log.append(("get", url))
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
        self._landing = landing
        self.goto_calls = []

    def goto(self, url, wait_until=None):
        self.goto_calls.append((url, wait_until))
        self.url = self._landing or url
        return None

    def eval_on_selector_all(self, selector, script):
        assert selector == "script[src]"
        return list(self._scripts)


class FakeFetcher:
    """Replacement for `Crawler._fetch`: a scripted result list per URL (last one repeats)."""

    def __init__(self, script, default=None):
        self.script = {u: list(v) for u, v in script.items()}
        self.default = default
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        seq = self.script.get(url)
        if seq is None:
            return self.default(url) if callable(self.default) else self.default
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        return item(url) if callable(item) else item


class Clock:
    """Fake `time.monotonic`; reading it never advances it."""

    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


DOCS = "https://docs.avaloq.com"
ROOT_URL = f"{DOCS}/abs/ABS_webhelp.htm"
TOC_JS = f"{DOCS}/abs/Data/Tocs/T.js"
HOME, ONE, TWO = f"{DOCS}/abs/Home.htm", f"{DOCS}/abs/a/one.htm", f"{DOCS}/abs/a/two.htm"
THREE, FOUR = f"{DOCS}/abs/a/three.htm", f"{DOCS}/abs/a/four.htm"

CHALLENGE = (
    "<html><head><title>Just a moment...</title></head>"
    "<body><script src='/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1'></script></body></html>"
)


def page_html(title="Topic"):
    return (
        f"<html><head><title>{title}</title></head><body><h1>{title}</h1><p>text</p></body></html>"
    )


@pytest.fixture(autouse=True)
def _never_really_sleeps(no_real_sleep):
    """Every test of this file runs under `no_real_sleep` (tests/conftest.py)."""


@pytest.fixture
def cfg(cfg):
    """The repo config with the fetch mode pinned: the fakes of this file answer the request
    channel, and an operator may switch the shipped `site.fetch_mode` to "browser"."""
    return replace(cfg, site=replace(cfg.site, fetch_mode="http"))


def tune(cfg, **site):
    return replace(cfg, site=replace(cfg.site, **site))


def quiet(cfg, **site):
    """Crawler config with no browser work: no Flare roots, no seeds, no jitter."""
    site.setdefault("delay_seconds", 0.0)
    site.setdefault("delay_jitter", 0.0)
    site.setdefault("seeds", [])
    return replace(tune(cfg, **site), flare=replace(cfg.flare, roots=[], sections=[]))


def make_crawler(cfg, state=None, routes=None, page=None):
    req = FakeRequestContext(routes)
    crawler = Crawler(cfg, FakeContext(req), page or FakePage(), state or State())
    sleeps = []
    crawler._sleep = sleeps.append
    return crawler, sleeps, req


def ok(url, body=None):
    return Fetched(url, 200, body if body is not None else page_html(url), "text/html", None, {})


def throttled(url, status=429, headers=None):
    return Fetched(url, status, None, "text/html", None, dict(headers or {}))


def boom(url, status=500):
    return Fetched(url, status, None, "text/html", None, {})


def cached(cfg, url, html, state, **extra):
    """Pre-seed a raw file + manifest entry for `url`."""
    rel = raw_path_for(url, cfg)
    (cfg.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg.root / rel).write_text(html, encoding="utf-8")
    entry = {
        "raw_path": rel,
        "hash": hashlib.sha256(html.encode("utf-8")).hexdigest(),
        "title": "cached",
        "last_modified": "Mon, 01 Sep 2025 00:00:00 GMT",
    }
    entry.update(extra)
    state.pages[url] = entry
    return rel


# ══ is_throttled ════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "status,headers,html,expected",
    [
        # documented: 429, 503, 403+cf-mitigated, challenge body
        (429, {}, None, True),
        (429, {}, page_html(), True),
        (503, {}, None, True),
        (503, {}, page_html(), True),
        (403, {"cf-mitigated": "challenge"}, None, True),
        (403, {"cf-mitigated": ""}, None, True),
        (200, {}, CHALLENGE, True),
        (403, {}, CHALLENGE, True),
        (200, {}, "<html>cf-chl-bypass</html>", True),
        (200, {}, "<html>CF-CHL-BYPASS</html>", True),  # body match is case-insensitive
        (200, {}, '<html><script src="/cdn-cgi/Challenge-Platform/x.js"></html>', True),
        # documented: real 4xx and ordinary responses are not throttling
        (200, {}, page_html(), False),
        (200, {}, None, False),
        (304, {}, None, False),
        (403, {}, page_html(), False),
        (403, {}, None, False),
        (404, {}, "not found", False),
        (410, {}, "gone", False),
        (500, {}, page_html(), False),
        (502, {}, None, False),
        (None, {}, page_html(), False),
    ],
)
def test_is_throttled_truth_table(status, headers, html, expected):
    assert is_throttled(status, headers, html) is expected


@pytest.mark.parametrize("key", ["cf-mitigated", "CF-Mitigated", "CF-MITIGATED"])
def test_is_throttled_header_lookup_is_case_insensitive(key):
    assert is_throttled(403, {key: "challenge"}, None) is True


def test_cf_mitigated_header_does_not_turn_a_404_into_a_throttle():
    assert is_throttled(404, {"cf-mitigated": "challenge"}, "gone") is False


def test_challenge_marker_is_only_looked_for_in_the_head_of_the_body():
    """Contract: a challenge page is detected by markers; the scan is bounded to the first
    part of the body, so a marker buried further down is deliberately ignored."""
    assert is_throttled(200, {}, "x" * 3900 + "cf-chl-" + "</html>") is True
    assert is_throttled(200, {}, "x" * 4100 + "cf-chl-" + "</html>") is False


def test_500_with_a_challenge_body_stays_an_error_not_a_throttle():
    """Only 200/403 bodies are inspected; a 5xx must take the error path (section 3.5)."""
    assert is_throttled(500, {}, CHALLENGE) is False


def test_a_topic_whose_prose_contains_just_a_moment_is_crawled_normally(cfg):
    """3.5 treats "a Cloudflare challenge page" as throttled, not any page containing the
    English phrase "just a moment". A false positive here is permanent: the topic is put
    back at the FRONT of the queue on every attempt, so it burns `max_throttle_stops`
    backoffs and then stops every future run at the same page."""
    html = (
        "<html><head><title>Batch posting</title></head><body><h1>Batch posting</h1>"
        "<p>Wait just a moment until the batch has finished, then refresh the list.</p>"
        "</body></html>"
    )
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=2, backoff_initial_s=1)
    crawler, _, _ = make_crawler(cfg2, routes={ONE: FakeResponse(ONE, 200, html)})
    stats = crawler.run()
    assert (stats.throttled, stats.fetched, stats.stop_reason) == (0, 1, "")
    assert ONE in crawler.state.pages
    assert is_throttled(200, {}, html) is False


# ══ retry_after_seconds ═════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "value,expected",
    [
        ("30", 30.0),
        (" 30 ", 30.0),  # whitespace tolerated
        ("\t7\n", 7.0),
        ("0", 0.0),
        ("120", 120.0),
        ("9999", 600.0),  # capped
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),  # HTTP-date form
        ("", None),
        ("abc", None),
        ("30.5", None),  # documented as an integer field
        ("30, 60", None),
    ],
)
def test_retry_after_seconds_parsing(value, expected):
    assert retry_after_seconds({"Retry-After": value}, 600) == expected


@pytest.mark.parametrize("key", ["retry-after", "Retry-After", "RETRY-AFTER"])
def test_retry_after_header_name_is_case_insensitive(key):
    assert retry_after_seconds({key: "12"}, 600) == 12.0


def test_retry_after_missing_is_none():
    assert retry_after_seconds({}, 600) is None
    assert retry_after_seconds({"content-type": "text/html"}, 600) is None


def test_retry_after_is_capped_at_the_backoff_maximum():
    assert retry_after_seconds({"Retry-After": "86400"}, 600) == 600.0
    assert retry_after_seconds({"Retry-After": "86400"}, 30) == 30.0


def test_negative_retry_after_never_becomes_a_negative_sleep(cfg):
    """A hostile/buggy `Retry-After: -5` must not produce a negative pause: the real
    `time.sleep` raises ValueError for one, which would abort the run (and lose the state
    save that every documented stop performs)."""
    assert retry_after_seconds({"Retry-After": "-5"}, 600) >= 0
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=5, backoff_initial_s=10, backoff_max_s=100)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE, 429, {"Retry-After": "-5"}), ok(ONE)]})
    crawler.run()
    assert all(s >= 0 for s in sleeps), sleeps


# ══ throttle handling in the crawl loop ═════════════════════════════════════


def test_throttled_url_is_retried_first_and_nothing_is_recorded(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], backoff_initial_s=10, backoff_max_s=100)
    crawler, sleeps, _ = make_crawler(cfg2)
    fetch = FakeFetcher({ONE: [throttled(ONE), ok(ONE)], TWO: [ok(TWO)]})
    crawler._fetch = fetch
    stats = crawler.run()
    assert fetch.calls == [ONE, ONE, TWO]  # same URL first, before the rest of the queue
    assert (stats.throttled, stats.fetched, stats.errors) == (1, 2, 0)
    assert stats.stop_reason == "" and stats.complete is True
    assert sleeps[0] == 10.0  # the backoff, not the politeness delay


def test_the_seen_set_does_not_block_the_requeued_url(cfg):
    cfg2 = quiet(cfg, seeds=[ONE])
    crawler, _, _ = make_crawler(cfg2)
    fetch = FakeFetcher({ONE: [throttled(ONE), ok(ONE)]})
    crawler._fetch = fetch
    crawler.run()
    assert ONE in crawler._seen  # still marked seen…
    assert fetch.calls.count(ONE) == 2  # …yet fetched again


def test_a_throttled_page_is_never_written_to_state_or_disk(cfg):
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=1)
    crawler, _, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE)]})
    stats = crawler.run()
    assert ONE not in crawler.state.pages
    assert not (cfg2.root / raw_path_for(ONE, cfg2)).exists()
    assert stats.changed == 0 and stats.fetched == 0 and stats.skipped == 0


@pytest.mark.parametrize(
    "res",
    [
        lambda u: throttled(u, 429),
        lambda u: throttled(u, 503),
        lambda u: throttled(u, 403, {"cf-mitigated": "challenge"}),
        lambda u: Fetched(u, 200, CHALLENGE, "text/html", None, {}),
        lambda u: Fetched(u, 403, CHALLENGE, "text/html", None, {}),
    ],
)
def test_a_throttle_response_never_evicts_the_cached_copy(cfg, res):
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=1)
    state = State()
    rel = cached(cfg2, ONE, page_html("One"), state)
    crawler, _, _ = make_crawler(cfg2, state=state)
    crawler._fetch = FakeFetcher({ONE: [res(ONE)]})
    crawler.run()
    entry = crawler.state.pages[ONE]
    assert entry["raw_path"] == rel and (cfg2.root / rel).exists()
    assert entry["hash"] == hashlib.sha256(page_html("One").encode("utf-8")).hexdigest()


def test_a_challenge_page_served_with_200_is_not_stored_as_content(cfg):
    """It has a 200 and an HTML content type, so without the challenge check it would be
    hashed and written to data/raw as if it were the topic."""
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=1)
    crawler, _, _ = make_crawler(cfg2, routes={ONE: FakeResponse(ONE, 200, CHALLENGE, "text/html")})
    stats = crawler.run()
    assert stats.throttled == 1 and stats.changed == 0
    assert ONE not in crawler.state.pages
    assert not (cfg2.root / raw_path_for(ONE, cfg2)).exists()


def test_503_counts_as_a_throttle_not_an_error(cfg):
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=3, max_consecutive_errors=1)
    crawler, _, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE, 503), ok(ONE)]})
    stats = crawler.run()
    # max_consecutive_errors is 1: if a 503 were an error the run would have stopped.
    assert (stats.throttled, stats.errors, stats.fetched) == (1, 0, 1)
    assert stats.stop_reason == ""


def test_retry_after_is_honoured_instead_of_the_exponential_backoff(cfg):
    """End to end through `_fetch_http`, so the response headers really reach the backoff."""
    cfg2 = quiet(cfg, seeds=[ONE], backoff_initial_s=30, backoff_max_s=600)
    calls = {"n": 0}

    def route(url, headers):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(url, 429, "", "text/html", headers={"Retry-After": "7"})
        return FakeResponse(url, 200, page_html("One"))

    crawler, sleeps, _ = make_crawler(cfg2, routes={ONE: route})
    stats = crawler.run()
    assert stats.fetched == 1 and stats.throttled == 1
    assert sleeps[0] == 7.0


def test_retry_after_larger_than_the_cap_is_capped(cfg):
    cfg2 = quiet(cfg, seeds=[ONE], backoff_initial_s=10, backoff_max_s=25, max_throttle_stops=2)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE, 429, {"Retry-After": "86400"})]})
    crawler.run()
    assert sleeps[0] == 25.0


def test_retry_after_zero_is_honoured_and_not_replaced_by_the_backoff(cfg):
    cfg2 = quiet(cfg, seeds=[ONE], backoff_initial_s=30, backoff_max_s=600)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE, 429, {"Retry-After": "0"}), ok(ONE)]})
    crawler.run()
    assert sleeps[0] == 0.0


def test_backoff_doubles_and_both_it_and_the_base_delay_stop_at_their_caps(cfg):
    """Backoff doubles up to backoff_max_s; the base delay doubles up to backoff_initial_s.
    One URL is retried at most 3 times, then dropped so it cannot starve the run."""
    cfg2 = quiet(
        cfg,
        seeds=[ONE, TWO],
        delay_seconds=1.0,
        delay_jitter=0.0,
        backoff_initial_s=10,
        backoff_max_s=25,
        max_throttle_stops=6,
    )
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE)] * 3, TWO: [throttled(TWO)] * 2 + [ok(TWO)]})
    stats = crawler.run()
    assert (stats.fetched, stats.throttled, stats.dropped, stats.complete) == (1, 5, 1, False)
    # 5 backoffs: 10, 20, then pinned at backoff_max_s; then the base delay, capped at 10.
    assert sleeps == [10.0, 20.0, 25.0, 25.0, 25.0, 10.0]


def test_success_resets_the_backoff_but_the_raised_base_delay_stays(cfg):
    cfg2 = quiet(
        cfg,
        seeds=[ONE, TWO],
        delay_seconds=1.0,
        delay_jitter=0.0,
        backoff_initial_s=10,
        backoff_max_s=1000,
        max_throttle_stops=5,
    )
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher(
        {ONE: [throttled(ONE), throttled(ONE), ok(ONE)], TWO: [throttled(TWO), ok(TWO)]}
    )
    stats = crawler.run()
    assert stats.fetched == 2 and stats.throttled == 3
    # backoff 10, 20 → success resets it to 10 for TWO; the base delay only ever grows.
    assert sleeps == [10.0, 20.0, 4.0, 10.0, 8.0]


@pytest.mark.parametrize("status", [200, 304, 404])
def test_any_success_resets_the_consecutive_throttle_counter(cfg, status):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, THREE], max_throttle_stops=2, backoff_initial_s=1)
    crawler, _, _ = make_crawler(cfg2)
    between = (
        ok(TWO)
        if status == 200
        else Fetched(TWO, status, None if status == 304 else "gone", "text/html", None, {})
    )
    crawler._fetch = FakeFetcher(
        {ONE: [throttled(ONE), ok(ONE)], TWO: [between], THREE: [throttled(THREE), ok(THREE)]}
    )
    stats = crawler.run()
    assert stats.stop_reason == "" and stats.throttled == 2
    assert stats.complete is True


def test_self_stop_after_max_throttle_stops(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], max_throttle_stops=3, backoff_initial_s=10)
    crawler, sleeps, _ = make_crawler(cfg2)
    fetch = FakeFetcher({ONE: [throttled(ONE)]}, default=lambda u: ok(u))
    crawler._fetch = fetch
    stats = crawler.run()  # returns normally, no exception
    assert fetch.calls == [ONE, ONE, ONE]
    assert (stats.throttled, stats.stop_reason, stats.complete) == (3, "throttled", False)
    assert stats.fetched == 0
    assert [u for u, _, _ in crawler._queue] == [ONE, TWO]  # resumable, ONE still first
    assert cfg2.paths.state_file.exists()  # state saved
    assert crawler.state.pages == {} and crawler.state.last_run is None
    assert sleeps == [10.0, 20.0]  # no sleep before giving up


def test_max_throttle_stops_of_one_gives_up_on_the_first_throttle(cfg):
    cfg2 = quiet(cfg, seeds=[ONE], max_throttle_stops=1, backoff_initial_s=30)
    crawler, sleeps, _ = make_crawler(cfg2)
    fetch = FakeFetcher({ONE: [throttled(ONE)]})
    crawler._fetch = fetch
    stats = crawler.run()
    assert fetch.calls == [ONE] and sleeps == []
    assert stats.stop_reason == "throttled" and stats.throttled == 1


def test_a_throttle_on_the_very_last_queued_url_leaves_it_queued(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], max_throttle_stops=1)
    crawler, _, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [ok(ONE)], TWO: [throttled(TWO)]})
    stats = crawler.run()
    assert stats.fetched == 1 and stats.stop_reason == "throttled"
    assert [u for u, _, _ in crawler._queue] == [TWO]
    assert stats.complete is False


def test_a_throttled_retry_does_not_consume_the_page_limit(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], max_throttle_stops=5, backoff_initial_s=1)
    crawler, _, _ = make_crawler(cfg2)
    fetch = FakeFetcher({ONE: [throttled(ONE), throttled(ONE), ok(ONE)], TWO: [ok(TWO)]})
    crawler._fetch = fetch
    stats = crawler.run(max_pages=1)
    assert fetch.calls == [ONE, ONE, ONE]  # the retries are not "pages"
    assert stats.fetched == 1 and stats.throttled == 2
    assert [u for u, _, _ in crawler._queue] == [TWO]
    assert stats.complete is False


def test_pages_fetched_before_a_throttle_stop_survive_in_the_manifest(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, THREE], max_throttle_stops=1)
    crawler, _, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [ok(ONE)], TWO: [throttled(TWO)], THREE: [ok(THREE)]})
    stats = crawler.run()
    assert stats.stop_reason == "throttled" and stats.fetched == 1
    saved = State.load(cfg2.paths.state_file)
    assert set(saved.pages) == {ONE}
    assert saved.last_run is None  # the run did not complete
    assert [u for u, _, _ in crawler._queue] == [TWO, THREE]


def test_a_throttle_stop_does_not_mark_the_flare_root_complete(cfg):
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[], max_throttle_stops=1),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=[]),
    )
    page = FakePage(scripts=["Data/Tocs/T.js?t=77"])
    crawler, _, _ = make_crawler(cfg2, routes=toc_routes(), page=page)
    crawler._fetch = FakeFetcher({}, default=lambda u: throttled(u))
    stats = crawler.run()
    assert stats.stop_reason == "throttled" and stats.complete is False
    root_entry = crawler.state.roots[ROOT_URL]
    assert root_entry["complete"] is False and root_entry["stamp"] == "77"
    assert State.load(cfg2.paths.state_file).roots[ROOT_URL]["complete"] is False


def test_the_next_run_resumes_a_root_that_a_throttle_stop_left_incomplete(cfg):
    """ "The next run resumes where it stopped" (3.5): an unchanged publish stamp must not
    let the root be skipped while its last crawl was cut short."""
    cfg2 = replace(
        tune(cfg, delay_seconds=0.0, delay_jitter=0.0, seeds=[], max_throttle_stops=1),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=[]),
    )
    state = State()
    first, _, _ = make_crawler(
        cfg2, state=state, routes=toc_routes(), page=FakePage(scripts=["Data/Tocs/T.js?t=77"])
    )
    first._fetch = FakeFetcher({}, default=lambda u: throttled(u))
    assert first.run().stop_reason == "throttled"

    second, _, _ = make_crawler(
        cfg2,
        state=State.load(cfg2.paths.state_file),
        routes=toc_routes(),
        page=FakePage(scripts=["Data/Tocs/T.js?t=77"]),
    )
    fetch = FakeFetcher({}, default=lambda u: ok(u))
    second._fetch = fetch
    stats = second.run()
    assert stats.roots_skipped == 0  # same stamp, but the last crawl was incomplete
    assert set(fetch.calls) == {ROOT_URL, HOME, ONE}
    assert stats.complete is True
    assert second.state.roots[ROOT_URL]["complete"] is True


# ══ consecutive errors ══════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "results",
    [
        [None, None, None],
        [None, lambda u: boom(u, 500), lambda u: boom(u, 502)],
        [lambda u: boom(u, 504), None, lambda u: boom(u, 500)],
    ],
)
def test_consecutive_errors_on_different_urls_stop_the_run(cfg, results):
    urls = [ONE, TWO, THREE, FOUR]
    cfg2 = quiet(cfg, seeds=urls, max_consecutive_errors=3, backoff_initial_s=10)
    crawler, sleeps, _ = make_crawler(cfg2)
    script = {}
    for url, res in zip(urls, results, strict=False):
        script[url] = [res(url) if callable(res) else res]
    fetch = FakeFetcher(script, default=lambda u: ok(u))
    crawler._fetch = fetch
    stats = crawler.run()
    assert fetch.calls == [ONE, TWO, THREE]
    assert (stats.errors, stats.stop_reason, stats.complete) == (3, "errors", False)
    assert stats.fetched == 0
    assert [u for u, _, _ in crawler._queue] == [THREE, FOUR]  # THREE retried next run
    assert sleeps == [10.0, 20.0]  # a pause between them, none before giving up
    assert cfg2.paths.state_file.exists()


def test_a_lone_error_only_skips_that_url(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], max_consecutive_errors=10, backoff_initial_s=5)
    crawler, _, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [None], TWO: [ok(TWO)]})
    stats = crawler.run()
    # a dropped URL leaves the run incomplete so the next run retries it
    assert (stats.errors, stats.fetched, stats.dropped, stats.complete) == (1, 1, 1, False)
    assert stats.stop_reason == ""
    assert ONE not in crawler.state.pages
    assert list(crawler._queue) == []


@pytest.mark.parametrize("status", [500, 502, 504])
def test_a_5xx_never_evicts_the_cached_copy(cfg, status):
    cfg2 = quiet(cfg, seeds=[ONE], max_consecutive_errors=10, backoff_initial_s=1)
    state = State()
    rel = cached(cfg2, ONE, page_html("One"), state)
    before = dict(state.pages[ONE])
    crawler, _, _ = make_crawler(cfg2, state=state)
    crawler._fetch = FakeFetcher({ONE: [boom(ONE, status)]})
    stats = crawler.run()
    assert stats.errors == 1 and stats.skipped == 0
    assert crawler.state.pages[ONE] == before
    assert (cfg2.root / rel).exists()


@pytest.mark.parametrize("status", [200, 304, 404])
def test_any_success_resets_the_consecutive_error_counter(cfg, status):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, THREE], max_consecutive_errors=2, backoff_initial_s=1)
    crawler, _, _ = make_crawler(cfg2)
    between = (
        ok(TWO)
        if status == 200
        else Fetched(TWO, status, None if status == 304 else "gone", "text/html", None, {})
    )
    crawler._fetch = FakeFetcher({ONE: [None], TWO: [between], THREE: [boom(THREE, 500)]})
    stats = crawler.run()
    assert stats.stop_reason == "" and stats.errors == 2
    assert stats.complete is False  # two URLs were dropped; they are retried next run


# ══ wall-clock budget ═══════════════════════════════════════════════════════


def _timed_crawler(cfg, monkeypatch, seconds_per_page=30.0, urls=(ONE, TWO, THREE, FOUR), **site):
    cfg2 = quiet(cfg, seeds=list(urls), **site)
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    crawler, _, _ = make_crawler(cfg2)

    def fetch(url):
        fetch.calls.append(url)
        clock.advance(seconds_per_page)
        return ok(url)

    fetch.calls = []
    crawler._fetch = fetch
    return cfg2, crawler, clock, fetch


def test_max_minutes_argument_stops_the_run_before_the_next_page(cfg, monkeypatch):
    cfg2, crawler, _, fetch = _timed_crawler(cfg, monkeypatch, 30.0)
    stats = crawler.run(max_minutes=1)
    assert fetch.calls == [ONE, TWO]  # checked before each page, 60s budget
    assert (stats.fetched, stats.stop_reason, stats.complete) == (2, "time budget", False)
    assert [u for u, _, _ in crawler._queue] == [THREE, FOUR]
    assert cfg2.paths.state_file.exists()
    assert crawler.state.last_run is None


def test_site_max_run_minutes_applies_when_the_flag_is_absent(cfg, monkeypatch):
    _, crawler, _, fetch = _timed_crawler(cfg, monkeypatch, 30.0, max_run_minutes=1)
    stats = crawler.run()
    assert fetch.calls == [ONE, TWO]
    assert stats.stop_reason == "time budget"


def test_max_minutes_overrides_site_max_run_minutes(cfg, monkeypatch):
    _, crawler, _, fetch = _timed_crawler(cfg, monkeypatch, 30.0, max_run_minutes=60)
    stats = crawler.run(max_minutes=1)
    assert fetch.calls == [ONE, TWO]
    assert stats.stop_reason == "time budget"


def test_max_minutes_zero_means_unlimited_even_with_a_configured_budget(cfg, monkeypatch):
    _, crawler, _, fetch = _timed_crawler(cfg, monkeypatch, 600.0, max_run_minutes=1)
    stats = crawler.run(max_minutes=0)
    assert fetch.calls == [ONE, TWO, THREE, FOUR]
    assert (stats.stop_reason, stats.complete) == ("", True)


def test_zero_budget_everywhere_is_unlimited(cfg, monkeypatch):
    _, crawler, _, fetch = _timed_crawler(cfg, monkeypatch, 3600.0, max_run_minutes=0)
    stats = crawler.run()
    assert len(fetch.calls) == 4 and stats.complete is True


def test_the_budget_includes_toc_loading(cfg, monkeypatch):
    """`--max-minutes` is wall-clock and "includes TOC loading", so a TOC that eats the whole
    budget must stop the run before the first page instead of crawling on."""
    cfg2 = replace(
        tune(cfg, delay_seconds=60.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=[]),
    )
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    page = FakePage(scripts=["Data/Tocs/T.js?t=77"])
    crawler, _, _ = make_crawler(cfg2, routes=toc_routes(), page=page)
    crawler._sleep = clock.advance  # the politeness pauses are the wall clock here
    fetch = FakeFetcher({}, default=lambda u: ok(u))
    crawler._fetch = fetch
    stats = crawler.run(max_minutes=1)  # 2 TOC chunk pauses = 120s > 60s
    assert fetch.calls == []
    assert (stats.stop_reason, stats.complete, stats.fetched) == ("time budget", False, 0)
    assert len(crawler._queue) > 0
    assert cfg2.paths.state_file.exists()


# ══ politeness sleep ════════════════════════════════════════════════════════


def test_politeness_sleep_is_the_delay_plus_zero_to_jitter(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, THREE, FOUR], delay_seconds=1.5, delay_jitter=1.0)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({}, default=lambda u: ok(u))
    random.seed(1234)
    crawler.run()
    assert len(sleeps) == 4
    assert all(1.5 <= s <= 2.5 for s in sleeps), sleeps
    assert len(set(sleeps)) > 1  # not evenly spaced


def test_zero_jitter_sleeps_exactly_the_delay(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO], delay_seconds=2.0, delay_jitter=0.0)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({}, default=lambda u: ok(u))
    crawler.run()
    assert sleeps == [2.0, 2.0]


def test_jitter_is_drawn_from_zero_to_delay_jitter(cfg, monkeypatch):
    cfg2 = quiet(cfg, seeds=[ONE], delay_seconds=1.0, delay_jitter=3.0)
    seen = []
    monkeypatch.setattr(crawl_mod.random, "uniform", lambda a, b: seen.append((a, b)) or 0.25)
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({}, default=lambda u: ok(u))
    crawler.run()
    assert seen == [(0, 3.0)]
    assert sleeps == [1.25]


def test_the_raised_base_delay_is_used_for_the_politeness_sleep_afterwards(cfg):
    cfg2 = quiet(
        cfg,
        seeds=[ONE, TWO],
        delay_seconds=1.0,
        delay_jitter=0.0,
        backoff_initial_s=5,
        backoff_max_s=600,
        max_throttle_stops=5,
    )
    crawler, sleeps, _ = make_crawler(cfg2)
    crawler._fetch = FakeFetcher({ONE: [throttled(ONE), ok(ONE)], TWO: [ok(TWO)]})
    crawler.run()
    assert sleeps == [5.0, 2.0, 2.0]  # backoff, then every later page waits the doubled delay


# ══ TOC pacing ══════════════════════════════════════════════════════════════

TOC_ROOT_JS = "define({numchunks:2,prefix:'T_Chunk',tree:{n:[{i:0,c:0},{i:1,c:0}]}});"
TOC_CHUNK0_JS = "define({'Home.htm':{i:[0],t:['Home'],b:['']}});"
TOC_CHUNK1_JS = "define({'a/one.htm':{i:[1],t:['One'],b:['']}});"


def toc_routes():
    base = f"{DOCS}/abs/Data/Tocs/"
    return {
        TOC_JS: FakeResponse(TOC_JS, 200, TOC_ROOT_JS, "application/javascript"),
        f"{base}T_Chunk0.js": FakeResponse(
            f"{base}T_Chunk0.js", 200, TOC_CHUNK0_JS, "application/javascript"
        ),
        f"{base}T_Chunk1.js": FakeResponse(
            f"{base}T_Chunk1.js", 200, TOC_CHUNK1_JS, "application/javascript"
        ),
    }


def test_load_toc_pauses_between_chunks_but_not_before_the_root():
    log = []
    req = FakeRequestContext(toc_routes(), log=log)
    entries = load_toc(req, TocInfo(ROOT_URL, TOC_JS, "77"), pause=lambda: log.append(("pause",)))
    assert len(entries) == 2
    assert log[0] == ("get", TOC_JS)  # no pause before the very first request
    assert [e[0] for e in log] == ["get", "pause", "get", "pause", "get"]
    assert sum(1 for e in log if e[0] == "pause") == 2  # one per chunk


def test_load_toc_works_without_a_pause_hook():
    req = FakeRequestContext(toc_routes())
    assert len(load_toc(req, TocInfo(ROOT_URL, TOC_JS, "77"))) == 2


def test_the_crawler_paces_toc_chunk_fetches_with_its_own_politeness_sleep(cfg):
    cfg2 = replace(
        tune(cfg, delay_seconds=1.0, delay_jitter=0.0, seeds=[]),
        flare=replace(cfg.flare, roots=[ROOT_URL], sections=[]),
    )
    page = FakePage(scripts=["Data/Tocs/T.js?t=77"])
    crawler, sleeps, _ = make_crawler(cfg2, routes=toc_routes(), page=page)
    crawler._fetch = FakeFetcher({}, default=lambda u: ok(u))
    crawler.run()
    assert sleeps[:2] == [1.0, 1.0]  # the two TOC chunk pauses


# ══ signals ═════════════════════════════════════════════════════════════════


def send_sigint():
    """Deliver SIGINT to this process in a way that works on every system. On Windows
    `os.kill(os.getpid(), signal.SIGINT)` is no signal: it terminates the process, and with
    it the whole test run."""
    signal.raise_signal(signal.SIGINT)


def test_a_signal_sets_stop_reason_signal_and_saves_state(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO, THREE])
    crawler, _, _ = make_crawler(cfg2)

    def fetch(url):
        send_sigint()
        return ok(url)

    crawler._fetch = fetch
    stats = crawler.run()
    assert stats.stop_reason == "signal"
    assert (stats.fetched, stats.complete) == (1, False)
    assert len(crawler._queue) == 2 and cfg2.paths.state_file.exists()


def test_a_hard_second_signal_still_reports_a_signal_stop(cfg):
    cfg2 = quiet(cfg, seeds=[ONE, TWO])
    crawler, _, _ = make_crawler(cfg2)

    seen = []

    def fetch(url):
        send_sigint()
        seen.append("after the first")  # not reached when no handler is installed
        send_sigint()
        raise AssertionError("unreachable")

    crawler._fetch = fetch
    stats = crawler.run()
    assert seen == ["after the first"]
    assert stats.stop_reason == "signal" and stats.complete is False


# ══ exit codes (operations.md section 7) ════════════════════════════════════


@contextlib.contextmanager
def _fake_browser_context(cfg, headless=True):
    yield FakeContext(FakeRequestContext())


def _run_cmd_crawl(cfg, monkeypatch, stats, **args):
    class StubCrawler:
        def __init__(self, *a, **kw):
            pass

        def run(self, *a, **kw):
            return stats

    monkeypatch.setattr("avaloqdoc.auth.browser_context", _fake_browser_context)
    monkeypatch.setattr("avaloqdoc.auth.ensure_logged_in", lambda page, cfg, **kw: None)
    monkeypatch.setattr(FakeContext, "new_page", lambda self: FakePage(), raising=False)
    monkeypatch.setattr(crawl_mod, "Crawler", StubCrawler)
    ns = argparse.Namespace(
        max_pages=None, max_minutes=None, force=False, section=None, headed=False
    )
    for k, v in args.items():
        setattr(ns, k, v)
    return cli_mod.cmd_crawl(cfg, ns)


@pytest.mark.parametrize("reason", ["throttled", "errors", "time budget", "signal"])
def test_a_self_stop_before_the_first_page_still_exits_zero(cfg, monkeypatch, reason):
    """Section 7: exit 0 "also after a handled Ctrl+C, a throttle/error self-stop, or
    --max-minutes"; the next run resumes. Only a real failure is exit 1."""
    stats = CrawlStats(stop_reason=reason, throttled=5 if reason == "throttled" else 0)
    assert _run_cmd_crawl(cfg, monkeypatch, stats) == 0


def test_a_normal_run_that_fetched_nothing_still_exits_one(cfg, monkeypatch):
    assert _run_cmd_crawl(cfg, monkeypatch, CrawlStats(complete=True)) == 1
