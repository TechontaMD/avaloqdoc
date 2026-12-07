"""Rate-limit safety: throttle detection, backoff, self-stop, time budget, jitter.

Runs fully offline: the Playwright context is replaced by a scripted fake and the
crawler's sleep hook records instead of sleeping.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

import pytest

from avaloqdoc.config import ConfigError, load_config
from avaloqdoc.crawl import Crawler, is_throttled, retry_after_seconds
from avaloqdoc.state import State

BASE = "https://docs.example.test"
PAGE = "<html><body><h1>Topic</h1><p>" + "x" * 100 + "</p></body></html>"
CHALLENGE = (
    '<html><head><title>Just a moment...</title><script src="/cdn-cgi/challenge-platform/x.js">'
)


def _cfg(tmp_path: Path, **site: object):
    lines = [
        "site:",
        "  name: t",
        f"  base_url: {BASE}",
        f"  seeds: [{BASE}/a.html, {BASE}/b.html, {BASE}/c.html]",
        "  follow_links: false",
        "  delay_seconds: 1.0",
        "  delay_jitter: 0.5",
        "  backoff_initial_s: 30",
        "  backoff_max_s: 600",
        "  max_throttle_stops: 3",
        "  max_consecutive_errors: 3",
    ]
    lines += [f"  {k}: {v}" for k, v in site.items()]
    lines += ["flare:", "  roots: []"]
    p = tmp_path / "c.yaml"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return load_config(p, root=tmp_path)


class FakeResponse:
    def __init__(self, url: str, status: int, html: str | None = PAGE, headers=None):
        self.url = url
        self.status = status
        self._html = html
        self.headers = {"content-type": "text/html; charset=utf-8", **(headers or {})}

    def text(self) -> str:
        return self._html or ""


class FakeRequest:
    """Scripted responses per URL; `None` entries raise like a network failure."""

    def __init__(self, script: dict[str, list]):
        self.script = {k: deque(v) for k, v in script.items()}
        self.calls: list[str] = []

    def get(self, url: str, headers=None, timeout=None):
        self.calls.append(url)
        item = self.script[url].popleft()
        if item is None:
            from playwright.sync_api import Error as PlaywrightError

            raise PlaywrightError("connection reset")
        return item


class FakeCtx:
    def __init__(self, request: FakeRequest):
        self.request = request


class FakePage:
    url = BASE + "/"


def _crawler(cfg, script):
    req = FakeRequest(script)
    c = Crawler(cfg, FakeCtx(req), FakePage(), State())
    sleeps: list[float] = []
    c._sleep = sleeps.append
    return c, req, sleeps


def _ok(url: str) -> FakeResponse:
    return FakeResponse(url, 200)


# ── helpers ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "status,headers,html,expected",
    [
        (429, {}, None, True),
        (503, {}, None, True),
        (403, {"cf-mitigated": "challenge"}, None, True),
        (403, {"CF-Mitigated": "challenge"}, None, True),
        (200, {}, CHALLENGE, True),
        (403, {}, CHALLENGE, True),
        (200, {}, PAGE, False),
        (404, {}, None, False),
        (403, {}, None, False),
        (304, {}, None, False),
        (500, {}, None, False),
    ],
)
def test_is_throttled(status, headers, html, expected):
    assert is_throttled(status, headers, html) is expected


def test_retry_after_parsing():
    assert retry_after_seconds({"Retry-After": "42"}, 600) == 42
    assert retry_after_seconds({"retry-after": " 7 "}, 600) == 7
    assert retry_after_seconds({"Retry-After": "9999"}, 600) == 600
    assert retry_after_seconds({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 600) is None
    assert retry_after_seconds({}, 600) is None


# ── loop behaviour ───────────────────────────────────────────────────────────


def test_429_requeues_front_and_honours_retry_after(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg,
        {
            a: [FakeResponse(a, 429, None, {"Retry-After": "12"}), _ok(a)],
            b: [_ok(b)],
            c: [_ok(c)],
        },
    )
    stats = crawler.run()
    assert req.calls == [a, a, b, c]  # same URL retried first
    assert stats.throttled == 1 and stats.fetched == 3 and stats.complete
    assert stats.stop_reason == ""
    assert sleeps[0] == 12  # Retry-After wins over exponential backoff
    assert crawler.state.pages[a]["status"] == 200  # the 429 itself was never recorded
    assert crawler._consecutive_throttles == 0 and crawler._backoff_s == 30
    assert crawler._delay_s == 2.0  # base delay stays raised after recovery


def test_backoff_doubles_and_raises_base_delay(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg,
        {
            a: [FakeResponse(a, 429, None), FakeResponse(a, 503, None), _ok(a)],
            b: [_ok(b)],
            c: [_ok(c)],
        },
    )
    stats = crawler.run()
    assert stats.throttled == 2 and stats.fetched == 3
    assert sleeps[:2] == [30, 60]
    assert crawler._delay_s == 4.0
    # politeness sleeps after the recovery use the raised delay plus jitter
    for s in sleeps[2:]:
        assert 4.0 <= s <= 4.5


def test_consecutive_throttles_stop_run_resumably(tmp_path):
    cfg = _cfg(tmp_path)  # max_throttle_stops: 3
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg, {a: [FakeResponse(a, 429, None)] * 3, b: [_ok(b)], c: [_ok(c)]}
    )
    stats = crawler.run()
    assert stats.stop_reason == "throttled"
    assert stats.throttled == 3 and stats.fetched == 0 and not stats.complete
    assert req.calls == [a, a, a]
    assert a not in crawler.state.pages
    assert cfg.paths.state_file.exists()  # state saved on graceful stop
    assert crawler._queue[0][0] == a and len(crawler._queue) == 3


def test_challenge_page_with_200_is_throttle(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg, {a: [FakeResponse(a, 200, CHALLENGE), _ok(a)], b: [_ok(b)], c: [_ok(c)]}
    )
    stats = crawler.run()
    assert stats.throttled == 1 and stats.fetched == 3
    assert crawler.state.pages[a]["hash"]  # the real page was stored, not the challenge


def test_consecutive_errors_stop_run(tmp_path):
    """Errors on different URLs in a row mean an outage: back off, then stop. A single failed
    URL is not retried in this run (old behaviour), so one bad URL cannot halt the crawl."""
    cfg = _cfg(tmp_path)  # max_consecutive_errors: 3
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(cfg, {a: [None], b: [FakeResponse(b, 502, None)], c: [None]})
    stats = crawler.run()
    assert stats.stop_reason == "errors"
    assert stats.errors == 3 and stats.fetched == 0 and not stats.complete
    assert req.calls == [a, b, c]
    assert sleeps == [30, 60]  # backoff between errors, none after the final one
    assert not crawler.state.pages  # nothing recorded; all three are refetched next run


def test_single_error_is_skipped_and_counter_resets(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(cfg, {a: [None], b: [_ok(b)], c: [_ok(c)]})
    stats = crawler.run()
    assert stats.errors == 1 and stats.fetched == 2 and stats.stop_reason == ""
    assert crawler._consecutive_errors == 0 and a not in crawler.state.pages


def test_5xx_does_not_evict_cached_page(tmp_path):
    cfg = _cfg(tmp_path, max_consecutive_errors=10)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    raw = tmp_path / "data/raw/old.html"
    raw.parent.mkdir(parents=True)
    raw.write_text(PAGE, encoding="utf-8")
    state = State(pages={a: {"raw_path": "data/raw/old.html", "hash": "h", "status": 200}})
    req = FakeRequest({a: [FakeResponse(a, 500, None)], b: [_ok(b)], c: [_ok(c)]})
    crawler = Crawler(cfg, FakeCtx(req), FakePage(), state)
    crawler._sleep = lambda s: None
    stats = crawler.run()
    assert stats.errors == 1 and stats.fetched == 2
    assert crawler.state.pages[a]["raw_path"] == "data/raw/old.html"
    assert crawler.state.pages[a]["status"] == 200


def test_time_budget_stops_run(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    clock = {"t": 1000.0}
    monkeypatch.setattr("avaloqdoc.crawl.time.monotonic", lambda: clock["t"])
    crawler, req, sleeps = _crawler(cfg, {a: [_ok(a)], b: [_ok(b)], c: [_ok(c)]})

    def sleep(s: float) -> None:
        clock["t"] += 100  # each pause burns more than the budget
        sleeps.append(s)

    crawler._sleep = sleep
    stats = crawler.run(max_minutes=1)
    assert stats.stop_reason == "time budget"
    assert stats.fetched == 1 and not stats.complete
    assert [u for u, _, _ in crawler._queue] == [b, c]


def test_max_minutes_zero_means_unlimited(tmp_path):
    cfg = _cfg(tmp_path, max_run_minutes=0)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(cfg, {a: [_ok(a)], b: [_ok(b)], c: [_ok(c)]})
    stats = crawler.run(max_minutes=0)
    assert stats.complete and stats.stop_reason == ""


def test_politeness_sleep_is_jittered(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(cfg, {a: [_ok(a)], b: [_ok(b)], c: [_ok(c)]})
    crawler.run()
    assert len(sleeps) == 3
    assert all(1.0 <= s <= 1.5 for s in sleeps)


# ── config ───────────────────────────────────────────────────────────────────


def test_config_defaults(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(f"site:\n  name: x\n  base_url: {BASE}\n  seeds: [{BASE}/]\n", encoding="utf-8")
    cfg = load_config(p, root=tmp_path)
    s = cfg.site
    assert (s.delay_seconds, s.delay_jitter) == (1.0, 1.0)
    assert (s.backoff_initial_s, s.backoff_max_s) == (30, 600)
    assert (s.max_throttle_stops, s.max_consecutive_errors, s.max_run_minutes) == (5, 10, 0)


@pytest.mark.parametrize(
    "extra,match",
    [
        ("backoff_initial_s: 100\n  backoff_max_s: 50", "backoff_max_s"),
        ("max_throttle_stops: 0", "max_throttle_stops"),
        ("max_run_minutes: -1", "max_run_minutes"),
        ("delay_jitter: -0.1", "delay_jitter"),
    ],
)
def test_config_rejects_bad_limits(tmp_path, extra, match):
    p = tmp_path / "c.yaml"
    p.write_text(
        f"site:\n  name: x\n  base_url: {BASE}\n  seeds: [{BASE}/]\n  {extra}\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=match):
        load_config(p, root=tmp_path)


def test_repo_config_delay_is_polite(cfg):
    assert cfg.site.delay_seconds >= 1.0


# ── fixes from the independent review ────────────────────────────────────────


def test_ordinary_prose_is_not_a_challenge():
    html = (
        "<html><head><title>Running a batch | Avaloq</title></head><body>"
        '<div id="mc-main-content"><h1>Running a batch</h1>'
        "<p>Confirm and wait just a moment while the batch is initialised (cf-chl is not here)."
        "</p></div></body></html>"
    )
    assert is_throttled(200, {}, html) is False
    assert is_throttled(200, {}, "<html><head><title>Just a moment...</title>") is True
    assert is_throttled(200, {"cf-mitigated": "challenge"}, PAGE) is True
    assert is_throttled(404, {"cf-mitigated": "challenge"}, "gone") is False


def test_negative_retry_after_is_clamped():
    assert retry_after_seconds({"Retry-After": "-5"}, 600) == 0.0


def test_one_url_cannot_starve_the_run(tmp_path):
    """Three throttle answers for the same URL drop it for this run; the crawl goes on and the
    root is left incomplete so the URL is retried next run."""
    cfg = _cfg(tmp_path, max_throttle_stops=10)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg, {a: [FakeResponse(a, 429, None)] * 3, b: [_ok(b)], c: [_ok(c)]}
    )
    stats = crawler.run()
    assert req.calls == [a, a, a, b, c]
    assert (stats.throttled, stats.dropped, stats.errors, stats.fetched) == (3, 1, 1, 2)
    assert stats.stop_reason == "" and stats.complete is False
    assert a not in crawler.state.pages


def test_raised_base_delay_caps_at_backoff_initial(tmp_path):
    cfg = _cfg(tmp_path, backoff_initial_s=4, max_throttle_stops=10)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(
        cfg,
        {
            a: [FakeResponse(a, 429, None)] * 2 + [_ok(a)],
            b: [FakeResponse(b, 429, None)] * 2 + [_ok(b)],
            c: [_ok(c)],
        },
    )
    crawler.run()
    assert crawler._delay_s == 4.0  # 1 → 2 → 4 → 4 → 4, never beyond backoff_initial_s


def test_backoff_never_sleeps_past_the_deadline(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    clock = {"t": 0.0}
    monkeypatch.setattr("avaloqdoc.crawl.time.monotonic", lambda: clock["t"])
    crawler, req, sleeps = _crawler(
        cfg, {a: [FakeResponse(a, 429, None, {"Retry-After": "500"})], b: [_ok(b)], c: [_ok(c)]}
    )

    def sleep(sec: float) -> None:
        clock["t"] += sec
        sleeps.append(sec)

    crawler._sleep = sleep
    stats = crawler.run(max_minutes=1)  # 60 s budget, Retry-After asks for 500 s
    assert sleeps == [60.0]
    assert stats.stop_reason == "time budget" and req.calls == [a]


def test_page_limit_sets_stop_reason(tmp_path):
    cfg = _cfg(tmp_path)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")
    crawler, req, sleeps = _crawler(cfg, {a: [_ok(a)], b: [_ok(b)], c: [_ok(c)]})
    stats = crawler.run(max_pages=1)
    assert stats.stop_reason == "page limit" and stats.fetched == 1 and not stats.complete
    assert crawler.state.last_run  # a page-limit run is a normal end, not a self-stop


def test_toc_throttle_backs_off_then_retries(tmp_path, monkeypatch):
    from avaloqdoc.flare import FlareThrottled, TocEntry, TocInfo

    cfg = _cfg(tmp_path)
    root = f"{BASE}/abs/ABS_webhelp.htm"
    object.__setattr__(cfg.flare, "roots", [root])
    info = TocInfo(root, f"{BASE}/abs/Data/Tocs/T.js", "1")
    monkeypatch.setattr("avaloqdoc.crawl.discover_toc", lambda page, url, wait: info)
    attempts = {"n": 0}

    def fake_load_toc(request, info_, pause=None, auth_redirect=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise FlareThrottled(info_.toc_js_url, 429, {"Retry-After": "7"})
        return [TocEntry(f"{BASE}/a.html", "A", ["Root"])]

    monkeypatch.setattr("avaloqdoc.crawl.load_toc", fake_load_toc)
    a, b, c = (f"{BASE}/{n}.html" for n in "abc")  # a from the TOC; b, c are plain seeds
    crawler, req, sleeps = _crawler(cfg, {a: [_ok(a)], b: [_ok(b)], c: [_ok(c)], root: [_ok(root)]})
    stats = crawler.run()
    assert attempts["n"] == 3
    assert sleeps[:2] == [7, 7]
    assert stats.throttled == 2 and stats.stop_reason == "" and stats.complete
    assert crawler.state.roots[root]["complete"] is True


def test_toc_throttle_can_stop_the_run(tmp_path, monkeypatch):
    from avaloqdoc.flare import FlareThrottled, TocInfo

    cfg = _cfg(tmp_path)  # max_throttle_stops: 3
    root = f"{BASE}/abs/ABS_webhelp.htm"
    object.__setattr__(cfg.flare, "roots", [root])
    info = TocInfo(root, f"{BASE}/abs/Data/Tocs/T.js", "1")
    monkeypatch.setattr("avaloqdoc.crawl.discover_toc", lambda page, url, wait: info)

    def always_throttled(request, info_, pause=None, auth_redirect=None):
        raise FlareThrottled(info_.toc_js_url, 503, {})

    monkeypatch.setattr("avaloqdoc.crawl.load_toc", always_throttled)
    crawler, req, sleeps = _crawler(cfg, {})
    stats = crawler.run()
    assert stats.stop_reason == "throttled" and stats.throttled == 3 and stats.fetched == 0
    assert req.calls == []  # the root was not crawled as a plain seed
    assert root not in crawler.state.roots
