"""Unattended re-login, end to end but offline.

auth.py: a login is only trusted once the shared request context fetches the site without an
auth redirect (`_verify_session`). crawl.py: re-logins are capped and paced per run, a root's
TOC discovery and TOC files get one re-login each, and the manifest is saved before any
`AuthError` leaves the crawler. Signal handlers are live during TOC seeding.
"""

from __future__ import annotations

import signal
import time
from dataclasses import replace

import pytest

from avaloqdoc import auth as auth_mod
from avaloqdoc.auth import AuthError, ensure_logged_in
from avaloqdoc.config import ConfigError, load_config
from avaloqdoc.crawl import Crawler
from avaloqdoc.state import State

DOCS = "https://docs.avaloq.com"
HOME = f"{DOCS}/"
AUTH_URL = "https://avaloq-common.cloudflareaccess.com/cdn-cgi/access/login"
CALLBACK = f"{DOCS}/cdn-cgi/access/authorized?nonce=1&state=2"
ROOT_URL = f"{DOCS}/abs/ABS_webhelp.htm"
ROOT_B = f"{DOCS}/glossary/Glossary.htm"
TOC_JS = f"{DOCS}/abs/Data/Tocs/T.js"
CHUNK_JS = f"{DOCS}/abs/Data/Tocs/T_Chunk0.js"
TOC_JS_B = f"{DOCS}/glossary/Data/Tocs/G.js"
ONE, TWO, THREE = (f"{DOCS}/abs/a/{n}.htm" for n in ("one", "two", "three"))
TOC_ROOT_JS = "define({numchunks:1,prefix:'T_Chunk',tree:{n:[{i:0,c:0}]}});"
TOC_CHUNK_JS = "define({'a/one.htm':{i:[0],t:['One'],b:['']}});"
LOGIN_HTML = "<html><body>login</body></html>"


# ── fakes ───────────────────────────────────────────────────────────────────


class FakeResponse:
    def __init__(self, url, status=200, body="", headers=None):
        self.url = url
        self.status = status
        self._body = body
        self.headers = {"content-type": "text/html", **(headers or {})}

    def text(self):
        return self._body


class FakeRequestContext:
    """`routes`: URL → FakeResponse | callable(url, headers) | list of responses (consumed in
    order, the last one repeats)."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []
        self.max_redirects = []

    def get(self, url, headers=None, timeout=None, max_redirects=None):
        self.calls.append(url)
        self.max_redirects.append(max_redirects)
        assert len(self.calls) <= 200, "runaway poll loop (a bound in the code under test is gone)"
        route = self.routes.get(url)
        if route is None:
            return FakeResponse(url, 404, "not found")
        if isinstance(route, list):
            return route.pop(0) if len(route) > 1 else route[0]
        if callable(route):
            return route(url, dict(headers or {}))
        return route


class FakeContext:
    def __init__(self, request):
        self.request = request

    def storage_state(self, path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{}")


class FakePage:
    """`landings`: URL → final URL, or a list consumed per goto (last one repeats)."""

    def __init__(self, request=None, landings=None, scripts=None, url="about:blank"):
        self.context = FakeContext(request or FakeRequestContext())
        self.url = url
        self._landings = dict(landings or {})
        self._scripts = list(scripts or ["Data/Tocs/T.js?t=100"])
        self.goto_calls = []

    def goto(self, url, wait_until=None):
        self.goto_calls.append(url)
        landing = self._landings.get(url, url)
        if isinstance(landing, list):
            landing = landing.pop(0) if len(landing) > 1 else landing[0]
        self.url = landing

    def eval_on_selector_all(self, selector, script):
        return list(self._scripts)

    def wait_for_timeout(self, ms):
        pass


class Clock:
    """Fake monotonic clock advanced by the patched sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


PINNED_SITE = dict(
    fetch_mode="http",
    delay_seconds=1.0,
    delay_jitter=0.0,
    backoff_initial_s=30.0,
    backoff_max_s=600.0,
    max_throttle_stops=5,
    max_relogins_per_run=5,
)
PINNED_AUTH = dict(login_url=HOME, verify_timeout_s=30.0)


@pytest.fixture
def cfg(cfg):
    """The repo config with every value these tests reason about pinned (an operator tuning
    `config/avaloq.yaml` must not change what the tests assert)."""
    return replace(
        cfg, site=replace(cfg.site, **PINNED_SITE), auth=replace(cfg.auth, **PINNED_AUTH)
    )


@pytest.fixture(autouse=True)
def _never_really_sleeps(no_real_sleep):
    """Every test of this file runs under `no_real_sleep` (tests/conftest.py)."""


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(time, "monotonic", c)
    monkeypatch.setattr(auth_mod, "_sleep", c.sleep)
    return c


@pytest.fixture
def saves(monkeypatch):
    calls = []
    monkeypatch.setattr(auth_mod, "save_session", lambda ctx, cfg: calls.append(1))
    return calls


def ok(url=HOME):
    return FakeResponse(url, 200, "<html>docs</html>")


def bounced(to=AUTH_URL):
    """What the request channel sees when not authenticated: a 302 into the login chain."""
    return FakeResponse(HOME, 302, "", {"location": to})


def followed_bounce():
    """What the crawler's page fetches see (redirects followed): a login page at the IdP."""
    return FakeResponse(AUTH_URL, 200, LOGIN_HTML)


def crawl_cfg(cfg, roots=(), seeds=(), **site):
    site.setdefault("delay_seconds", 0.0)
    return replace(
        cfg,
        site=replace(cfg.site, seeds=list(seeds), **site),
        flare=replace(cfg.flare, roots=list(roots)),
    )


def real_login(logins, result=True):
    """Stub for `ensure_logged_in` that behaves like a real login: runs the pace hook first."""

    def stub(page, cfg, **kw):
        if kw.get("before_login"):
            kw["before_login"]()
        logins.append(1)
        return result

    return stub


def page_route(url, first_bounces=1):
    """Answer `url` with an auth redirect `first_bounces` times, then the page."""
    seen = {"n": 0}

    def route(u, headers):
        seen["n"] += 1
        return (
            followed_bounce() if seen["n"] <= first_bounces else FakeResponse(u, 200, "<h1>p</h1>")
        )

    return route


def toc_routes(root_js=None, chunk_js=None):
    return {
        TOC_JS: root_js or ok_js(TOC_JS, TOC_ROOT_JS),
        CHUNK_JS: chunk_js or ok_js(CHUNK_JS, TOC_CHUNK_JS),
    }


def ok_js(url, body):
    return FakeResponse(url, 200, body, {"content-type": "application/javascript"})


# ── _verify_session (auth.py) ────────────────────────────────────────────────


def test_verify_session_polls_until_the_request_channel_is_authenticated(cfg, clock):
    """T1: a login that has not propagated yet is polled, not trusted (the 2026-09-25 race)."""
    req = FakeRequestContext({HOME: [bounced(), bounced(), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert req.calls == [HOME, HOME, HOME]
    assert clock.sleeps == [3.0, 3.0]  # max(delay_seconds, 3 s) between polls, never faster
    assert req.max_redirects == [0, 0, 0]  # never follow into the IdP


def test_verify_session_refuses_after_the_deadline(cfg, clock):
    """T2: never authenticated → AuthError, bounded number of polls, no IdP requests."""
    req = FakeRequestContext({HOME: bounced()})
    with pytest.raises(AuthError, match="did not stick"):
        auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 10 and set(req.calls) == {HOME}  # 30 s budget / 3 s spacing
    assert clock.now - 1000.0 <= cfg.auth.verify_timeout_s


def test_verify_session_honours_retry_after_on_throttle(cfg, clock):
    """T12: a 429 is a politeness pause, not a failed verification."""
    req = FakeRequestContext({HOME: [FakeResponse(HOME, 429, "", {"Retry-After": "5"}), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert clock.sleeps == [5.0] and len(req.calls) == 2


def test_throttle_pauses_do_not_consume_the_verification_budget(cfg, clock):
    """A 28 s Retry-After must not eat the 30 s budget: the denied polls after it still get it."""
    req = FakeRequestContext(
        {HOME: [FakeResponse(HOME, 429, "", {"Retry-After": "28"}), bounced(), bounced(), ok()]}
    )
    auth_mod._verify_session(FakePage(req), cfg)
    assert clock.sleeps == [28.0, 3.0, 3.0] and len(req.calls) == 4


def test_verify_session_throttle_without_retry_after_uses_backoff_initial(cfg, clock):
    req = FakeRequestContext({HOME: [FakeResponse(HOME, 503, ""), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert clock.sleeps == [cfg.site.backoff_initial_s]


def test_verify_session_gives_up_when_throttled_forever(cfg, clock):
    req = FakeRequestContext({HOME: FakeResponse(HOME, 429, "", {"Retry-After": "1"})})
    with pytest.raises(auth_mod.SiteUnavailable, match="did not answer"):
        auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == cfg.site.max_throttle_stops  # same budget as the crawler's stop


def test_verify_session_treats_the_access_callback_as_not_authenticated(cfg, clock):
    """The docs-host callback URL is part of the login chain (D1)."""
    req = FakeRequestContext({HOME: [bounced(to=CALLBACK), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 2


@pytest.mark.parametrize(
    "denied",
    [
        FakeResponse(HOME, 401, ""),
        FakeResponse(HOME, 403, "forbidden"),
        FakeResponse(HOME, 302, ""),
    ],
    ids=["401", "plain-403", "302-without-location"],
)
def test_verify_session_treats_denials_as_not_authenticated(cfg, clock, denied):
    req = FakeRequestContext({HOME: [denied, ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 2 and clock.sleeps == [3.0]


def test_verify_session_accepts_an_on_site_redirect(cfg, clock):
    """`/` may 302 to a landing page on the docs host: that is an authenticated answer."""
    req = FakeRequestContext({HOME: FakeResponse(HOME, 302, "", {"location": f"{DOCS}/abs/x.htm"})})
    auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 1 and clock.sleeps == []


@pytest.mark.parametrize(
    "transient",
    [
        FakeResponse(HOME, 502, "bad gateway"),
        FakeResponse(HOME, 403, "", {"cf-mitigated": "challenge"}),
        FakeResponse(HOME, 404, "gone"),
    ],
    ids=["502", "403-challenge", "404"],
)
def test_verify_session_backs_off_on_transient_answers(cfg, clock, transient):
    """A site problem is not a login problem: back off like a throttle, then succeed."""
    req = FakeRequestContext({HOME: [transient, ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert clock.sleeps == [cfg.site.backoff_initial_s] and len(req.calls) == 2


def test_verify_session_timeout_is_transient_and_bounded_by_the_budget(cfg, clock):
    from playwright.sync_api import Error as PlaywrightError

    seen = {"n": 0}

    def route(u, headers):
        seen["n"] += 1
        if seen["n"] == 1:
            raise PlaywrightError("Timeout 30000ms exceeded")
        return ok()

    req = FakeRequestContext({HOME: route})
    auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 2 and clock.sleeps == [cfg.site.backoff_initial_s]


def test_verify_session_raises_site_unavailable_when_the_site_never_answers(cfg, clock):
    req = FakeRequestContext({HOME: FakeResponse(HOME, 502, "")})
    with pytest.raises(auth_mod.SiteUnavailable, match="did not answer"):
        auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == cfg.site.max_throttle_stops


def test_verify_session_never_sleeps_past_the_crawler_budget(cfg, clock):
    req = FakeRequestContext({HOME: FakeResponse(HOME, 429, "", {"Retry-After": "600"})})
    with pytest.raises(auth_mod.SiteUnavailable, match="budget"):
        auth_mod._verify_session(FakePage(req), cfg, until=clock.now + 100)
    assert clock.sleeps == []  # 600 s would overrun the 100 s budget: refuse instead


def test_verify_session_spacing_honours_the_crawlers_raised_delay(cfg, clock):
    req = FakeRequestContext({HOME: [bounced(), ok()]})
    auth_mod._verify_session(FakePage(req), cfg, min_interval_s=8.0)
    assert clock.sleeps == [8.0]


def test_verify_session_polls_with_the_page_timeout(cfg, clock):
    seen = {}

    class Spy(FakeRequestContext):
        def get(self, url, headers=None, timeout=None, max_redirects=None):
            seen.setdefault("timeouts", []).append(timeout)
            return super().get(url, headers, timeout, max_redirects)

    auth_mod._verify_session(FakePage(Spy({HOME: ok()})), cfg)
    assert seen["timeouts"] == [cfg.site.page_timeout_ms]


def test_slow_transient_poll_does_not_eat_the_auth_budget(cfg, clock):
    """A 30 s timeout followed by the 174 ms race must still end in success, not exit 2."""
    from playwright.sync_api import Error as PlaywrightError

    seen = {"n": 0}

    def route(u, headers):
        seen["n"] += 1
        if seen["n"] == 1:
            clock.now += 30.0  # the request itself took the whole budget
            raise PlaywrightError("Timeout 30000ms exceeded")
        return bounced() if seen["n"] < 4 else ok()

    auth_mod._verify_session(FakePage(FakeRequestContext({HOME: route})), cfg)
    assert seen["n"] == 4 and clock.sleeps == [cfg.site.backoff_initial_s, 3.0, 3.0]


def test_verify_session_total_transient_waiting_is_bounded_without_a_crawler_deadline(cfg, clock):
    """Bounded even with no `until`: launchd's ExitTimeOut relies on it."""
    req = FakeRequestContext({HOME: FakeResponse(HOME, 429, "", {"Retry-After": "600"})})
    with pytest.raises(auth_mod.SiteUnavailable, match="too long"):
        auth_mod._verify_session(FakePage(req), cfg)
    assert sum(clock.sleeps) <= cfg.site.backoff_max_s


@pytest.mark.parametrize(
    "target",
    ["https://www.avaloq.com/", "//evil.example/x", "https://docs.avaloq.com.evil.example/"],
)
def test_verify_session_refuses_an_off_site_redirect(cfg, clock, target):
    """Refuse, never guess: a redirect to an unknown host is not proof of a session."""
    req = FakeRequestContext({HOME: [FakeResponse(HOME, 302, "", {"location": target}), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert len(req.calls) == 2 and clock.sleeps == [3.0]


# ── ensure_logged_in fast path ───────────────────────────────────────────────


def test_session_valid_fast_path_is_verified_through_the_request_channel(cfg, clock, saves):
    """T11: the browser landing on-site is not proof; the request channel must agree."""
    req = FakeRequestContext({HOME: [bounced(), ok()]})
    performed = ensure_logged_in(FakePage(req, landings={HOME: HOME}), cfg, interactive=False)
    assert performed is False and req.calls == [HOME, HOME] and saves == [1]


def test_session_valid_fast_path_refuses_and_does_not_save_an_unverified_session(cfg, clock, saves):
    req = FakeRequestContext({HOME: bounced()})
    with pytest.raises(AuthError, match="did not stick"):
        ensure_logged_in(FakePage(req, landings={HOME: HOME}), cfg, interactive=False)
    assert saves == []


def test_post_login_path_verifies_through_the_request_channel(cfg, clock, saves, monkeypatch):
    """The 06:04 path: after the Keycloak form the request channel is polled before "complete"."""
    monkeypatch.setattr(auth_mod, "_pass_cloudflare_access", lambda page: None)
    monkeypatch.setattr(auth_mod, "_keycloak_form", lambda page, cfg, interactive: None)
    monkeypatch.setattr(auth_mod, "_wait_until_on_site", lambda page, cfg, interactive: None)
    req = FakeRequestContext({HOME: [bounced(to=CALLBACK), ok()]})
    performed = ensure_logged_in(FakePage(req, landings={HOME: AUTH_URL}), cfg, interactive=False)
    assert performed is True
    assert req.calls == [HOME, HOME] and clock.sleeps == [3.0]
    assert saves == [1, 1]  # before the check (keep a human's MFA) and after (fresh cookie)


def test_completed_login_is_saved_even_when_verification_fails(cfg, clock, saves, monkeypatch):
    """A headed login (maybe with MFA) is kept; the next run re-verifies it."""
    monkeypatch.setattr(auth_mod, "_pass_cloudflare_access", lambda page: None)
    monkeypatch.setattr(auth_mod, "_keycloak_form", lambda page, cfg, interactive: None)
    monkeypatch.setattr(auth_mod, "_wait_until_on_site", lambda page, cfg, interactive: None)
    req = FakeRequestContext({HOME: bounced()})
    with pytest.raises(AuthError, match="did not stick"):
        ensure_logged_in(FakePage(req, landings={HOME: AUTH_URL}), cfg, interactive=True)
    assert saves == [1]


def test_changed_keycloak_selectors_are_a_login_failure_not_site_trouble(cfg, monkeypatch):
    """A broken form means a human must fix the YAML (exit 2), never "retry tonight" forever."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    monkeypatch.setenv(cfg.auth.username_env, "u")
    monkeypatch.setenv(cfg.auth.password_env, "p")

    class FormPage(FakePage):
        def wait_for_selector(self, selector, timeout=None):
            if selector != cfg.auth.username_selector:
                raise PlaywrightTimeout("no such element")

        def fill(self, selector, value):
            pass

        def click(self, selector):
            raise PlaywrightError("Timeout 30000ms exceeded.\nwaiting for locator('#kc-login')")

    with pytest.raises(AuthError, match="selectors changed"):
        auth_mod._keycloak_form(FormPage(), cfg, interactive=False)


class OtpPage(FakePage):
    """A login page that shows the credential form and then the form of the second factor.
    `fails_at` names the step of the second factor that Playwright cannot do."""

    def __init__(self, cfg, fails_at=None):
        super().__init__()
        self._auth = cfg.auth
        self._fails_at = fails_at
        self.filled = []
        self.clicks = 0

    def wait_for_selector(self, selector, timeout=None):
        return None  # both forms are there

    def fill(self, selector, value):
        if selector == self._auth.otp_selector and self._fails_at == "fill":
            raise auth_mod.PlaywrightError("Timeout 30000ms exceeded.\nwaiting for locator('#otp')")
        self.filled.append((selector, value))

    def click(self, selector):
        self.clicks += 1
        if self.clicks == 2 and self._fails_at == "click":  # 1: the credentials, 2: the code
            raise auth_mod.PlaywrightError("Timeout 30000ms exceeded.\nwaiting for locator")


@pytest.fixture
def totp(cfg, monkeypatch):
    """Credentials and a TOTP secret in the environment, and a stand-in for `pyotp` (an
    optional dependency that is not installed): every secret gives the code 123456."""
    import sys
    import types

    monkeypatch.setenv(cfg.auth.username_env, "u")
    monkeypatch.setenv(cfg.auth.password_env, "p")
    monkeypatch.setenv(cfg.auth.totp_secret_env, "JBSWY3DPEHPK3PXP")
    fake = types.SimpleNamespace(TOTP=lambda secret: types.SimpleNamespace(now=lambda: "123456"))
    monkeypatch.setitem(sys.modules, "pyotp", fake)


def test_the_second_factor_is_answered_with_the_totp_code(cfg, totp):
    page = OtpPage(cfg)
    auth_mod._keycloak_form(page, cfg, interactive=False)
    assert page.filled[-1] == (cfg.auth.otp_selector, "123456")
    assert page.clicks == 2  # the credentials were submitted, then the code


@pytest.mark.parametrize("step", ["fill", "click"])
def test_a_failing_otp_form_is_a_login_failure_not_site_trouble(cfg, totp, step):
    """Issue #9: the form of the second factor can change like the first one. A Playwright
    error while answering it is an `AuthError` (exit 2, a human must look), never a browser
    error that reads as "the site was slow, try again later"."""
    with pytest.raises(AuthError, match=r"^OTP form could not be filled: Timeout 30000ms"):
        auth_mod._keycloak_form(OtpPage(cfg, fails_at=step), cfg, interactive=False)


def test_an_otp_request_without_a_secret_is_a_login_failure_when_unattended(cfg, totp, monkeypatch):
    monkeypatch.delenv(cfg.auth.totp_secret_env)
    page = OtpPage(cfg)
    with pytest.raises(AuthError, match="OTP required but .* is not set"):
        auth_mod._keycloak_form(page, cfg, interactive=False)
    assert page.clicks == 1  # only the credentials were submitted
    attended = OtpPage(cfg)
    auth_mod._keycloak_form(attended, cfg, interactive=True)  # a human enters it: no error
    assert attended.clicks == 1 and cfg.auth.otp_selector not in dict(attended.filled)


def test_a_browser_error_while_waiting_for_the_otp_form_is_not_read_as_no_otp(cfg, totp):
    """Only a timeout means "no second factor was asked". Any other Playwright error at that
    wait (a closed page) must come out, not be taken for a finished login."""

    class ClosedPage(OtpPage):
        def wait_for_selector(self, selector, timeout=None):
            if selector == self._auth.otp_selector:
                raise auth_mod.PlaywrightError("Target page, context or browser has been closed")

    with pytest.raises(auth_mod.PlaywrightError, match="has been closed"):
        auth_mod._keycloak_form(ClosedPage(cfg), cfg, interactive=False)

    class NoOtpPage(OtpPage):
        def wait_for_selector(self, selector, timeout=None):
            if selector == self._auth.otp_selector:
                raise auth_mod.PlaywrightTimeout("Timeout 6000ms exceeded.")

    page = NoOtpPage(cfg)
    auth_mod._keycloak_form(page, cfg, interactive=False)  # no second factor: done
    assert page.clicks == 1


# ── crawler: cap, pacing, save-before-raise ──────────────────────────────────


def test_each_expiry_gets_its_own_relogin_up_to_the_cap(cfg, monkeypatch):
    """T4 + T18: three expiries → three logins; the 2nd and 3rd are paced by backoff_initial_s."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO, THREE])
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real_login(logins))
    req = FakeRequestContext({u: page_route(u) for u in (ONE, TWO, THREE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert len(logins) == 3 and stats.fetched == 3 and crawler._relogins == 3
    assert [s for s in sleeps if s] == [cfg2.site.backoff_initial_s] * 2


def test_relogin_cap_stops_the_run_and_keeps_fetched_pages(cfg, monkeypatch):
    """T5: at the cap a login that is needed is refused before it starts (the hook raises);
    the manifest holds every fetched page."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO, THREE], max_relogins_per_run=2)
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real_login(logins))
    req = FakeRequestContext({u: page_route(u) for u in (ONE, TWO, THREE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    crawler._sleep = lambda s: None
    with pytest.raises(AuthError, match="re-login limit of 2"):
        crawler.run()
    assert len(logins) == 2
    saved = State.load(cfg2.paths.state_file)
    assert set(saved.pages) == {ONE, TWO} and all(p.get("raw_path") for p in saved.pages.values())


def test_failed_relogin_saves_state_before_raising(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO])

    def failing_login(*a, **k):
        raise AuthError("Login did not stick (HTTP 200 at login)")

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", failing_login)
    req = FakeRequestContext({ONE: ok(ONE), TWO: page_route(TWO, first_bounces=99)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    with pytest.raises(AuthError, match="did not stick"):
        crawler.run()
    assert set(State.load(cfg2.paths.state_file).pages) == {ONE}


def test_relogin_hands_the_budget_and_delay_to_the_session_check(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    seen = {}
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda page, cfg, **kw: seen.update(kw))
    req = FakeRequestContext({ONE: page_route(ONE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    crawler._delay_s = 7.5
    crawler._sleep = lambda s: None
    crawler.run(max_minutes=10)
    assert seen["interactive"] is False and seen["min_interval_s"] == 7.5
    assert seen["until"] == crawler._deadline and seen["until"] is not None


def test_site_unavailable_during_relogin_stops_resumably_with_state_saved(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO])

    def down(*a, **k):
        raise auth_mod.SiteUnavailable("Site did not answer the session check (HTTP 502)")

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", down)
    req = FakeRequestContext({ONE: ok(ONE), TWO: page_route(TWO)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    stats = crawler.run()  # no exception: exit 0, rerun resumes
    assert stats.stop_reason == "site unavailable" and stats.fetched == 1
    assert set(State.load(cfg2.paths.state_file).pages) == {ONE}


def test_browser_error_during_relogin_is_site_trouble_not_a_login_failure(cfg, monkeypatch):
    from playwright.sync_api import Error as PlaywrightError

    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO])

    def broken(*a, **k):
        raise PlaywrightError("Timeout 45000ms exceeded.\nnavigating to login")

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", broken)
    req = FakeRequestContext({ONE: ok(ONE), TWO: page_route(TWO)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    stats = crawler.run()
    assert stats.stop_reason == "site unavailable"
    assert set(State.load(cfg2.paths.state_file).pages) == {ONE}


def test_pause_before_a_repeat_relogin_stays_inside_the_time_budget(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO])
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real_login([]))
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)  # frozen: the budget never expires
    req = FakeRequestContext({u: page_route(u) for u in (ONE, TWO)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run(max_minutes=0.05)  # 3 s budget, backoff_initial_s is 30
    assert crawler._relogins == 2 and stats.fetched == 2
    assert max(sleeps) <= 3.0 and 0 < crawler._paused_s <= 3.0


def test_url_denied_on_a_valid_session_is_dropped_without_counting_or_backing_off(cfg, monkeypatch):
    """A subtree behind another Access policy must not eat the re-login cap or slow the run."""
    urls = [f"{DOCS}/abs/b/{n}.htm" for n in range(8)]
    cfg2 = crawl_cfg(cfg, seeds=[*urls, ONE])
    logins = []

    def session_still_valid(*a, **k):
        logins.append(1)
        return False  # fast path: nothing to log in

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", session_still_valid)
    req = FakeRequestContext({**{u: followed_bounce() for u in urls}, ONE: ok(ONE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()  # no AuthError although 8 > max_relogins_per_run
    assert len(logins) == 8 and crawler._relogins == 0
    assert (stats.dropped, stats.errors, stats.fetched) == (8, 8, 1)
    assert crawler._delay_s == cfg2.site.delay_seconds and all(x == 0 for x in sleeps)
    assert stats.stop_reason == "" and stats.complete is False


@pytest.mark.parametrize("fetch_mode", ["http", "browser"])
def test_denied_urls_do_not_count_towards_the_error_stop(cfg, monkeypatch, fetch_mode):
    """A URL denied on a valid session is no sign of site distress. With real errors before
    and after them, the denied URLs must not bring the run nearer to `max_consecutive_errors`:
    here two real errors and three denied URLs stay below a limit of three."""
    denied = [f"{DOCS}/abs/b/{n}.htm" for n in range(3)]
    cfg2 = crawl_cfg(
        cfg,
        seeds=[ONE, *denied, TWO],
        fetch_mode=fetch_mode,
        render_wait_ms=0,
        max_consecutive_errors=3,
    )
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: False)
    server_error = FakeResponse(ONE, 500, "boom")
    req = FakeRequestContext(
        {
            ONE: server_error,
            TWO: FakeResponse(TWO, 500, "boom"),
            **{u: followed_bounce() for u in denied},
        }
    )

    class Page(FakePage):  # for browser mode: the same answers through `goto`
        def goto(self, url, wait_until=None):
            super().goto(url, wait_until)
            self.url = AUTH_URL if url in denied else url
            return server_error

        def content(self):
            return "boom"

    crawler = Crawler(cfg2, FakeContext(req), Page(req), State())
    crawler._sleep = lambda s: None
    stats = crawler.run()
    assert (stats.errors, stats.dropped, stats.fetched) == (5, 5, 0)
    assert crawler._consecutive_errors == 2 and stats.stop_reason == ""  # not "errors"


def test_denied_urls_after_a_real_relogin_are_not_paused(cfg, monkeypatch):
    """The 30 s pace applies to repeated real logins only, never to a URL denied on its own."""
    denied = [f"{DOCS}/abs/b/{n}.htm" for n in range(4)]
    cfg2 = crawl_cfg(cfg, seeds=[ONE, *denied])
    logins = []

    def first_real_then_valid(page, cfg, **kw):
        performed = not logins  # the first call is a real login, later ones find it valid
        if performed and kw.get("before_login"):
            kw["before_login"]()
        logins.append(performed)
        return performed

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", first_real_then_valid)
    req = FakeRequestContext({ONE: page_route(ONE), **{u: followed_bounce() for u in denied}})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert logins == [True, False, False, False, False] and crawler._relogins == 1
    assert (stats.fetched, stats.dropped) == (1, 4)
    assert all(x == 0 for x in sleeps) and crawler._paused_s == 0.0


def test_a_second_real_relogin_is_paced_through_the_hook(cfg, monkeypatch):
    """The other half of the test above: the pace is not gone, it runs when `ensure_logged_in`
    says a real login starts, and only from the second login of a run on."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO])
    hooks = []

    def real(page, cfg, **kw):
        hooks.append(kw.get("before_login"))
        kw["before_login"]()
        return True

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real)
    req = FakeRequestContext({ONE: page_route(ONE), TWO: page_route(TWO)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert stats.fetched == 2 and crawler._relogins == 2 and all(callable(h) for h in hooks)
    assert [x for x in sleeps if x] == [cfg2.site.backoff_initial_s]  # before the 2nd, not the 1st
    assert crawler._paused_s == cfg2.site.backoff_initial_s


@pytest.fixture
def login_steps(monkeypatch, saves):
    """The real `ensure_logged_in`, with the three browser steps of a login replaced by
    recorders. Returns the list they write to; "credentials" marks a login that started."""
    events = []
    monkeypatch.setattr(auth_mod, "_pass_cloudflare_access", lambda page: events.append("idp"))
    monkeypatch.setattr(
        auth_mod, "_keycloak_form", lambda page, cfg, interactive: events.append("credentials")
    )
    monkeypatch.setattr(auth_mod, "_wait_until_on_site", lambda page, cfg, interactive: None)
    return events


def test_ensure_logged_in_calls_the_hook_only_for_a_real_login_and_before_it(cfg, login_steps):
    """Issue #9, the auth.py half: the hook must not run when the session is still valid (that
    was the defect: a pause for every denied URL), and it must run before the login starts."""
    hook = lambda: login_steps.append("hook")  # noqa: E731

    valid = FakePage(FakeRequestContext({HOME: ok()}), landings={HOME: HOME})
    assert ensure_logged_in(valid, cfg, interactive=False, before_login=hook) is False
    assert login_steps == [] and valid.goto_calls == [HOME]

    expired = FakePage(FakeRequestContext({HOME: ok()}), landings={HOME: AUTH_URL})
    assert ensure_logged_in(expired, cfg, interactive=False, before_login=hook) is True
    assert login_steps == ["hook", "idp", "credentials"] and expired.goto_calls == [HOME]

    del login_steps[:]
    assert ensure_logged_in(expired, cfg, interactive=False) is True  # the hook is optional
    assert login_steps == ["idp", "credentials"]


def test_real_session_check_paces_real_logins_and_nothing_else(cfg, login_steps):
    """The crawler and the real `ensure_logged_in` together: two expiries, then three URLs
    denied while the session works. One pause, before the second login."""
    denied = [f"{DOCS}/abs/b/{n}.htm" for n in range(3)]
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO, *denied])
    req = FakeRequestContext(
        {
            HOME: ok(),
            ONE: page_route(ONE),
            TWO: page_route(TWO),
            **{u: followed_bounce() for u in denied},
        }
    )
    # the session check lands on the IdP twice (two expiries), then on the site
    page = FakePage(req, landings={HOME: [AUTH_URL, AUTH_URL, HOME]})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert (stats.fetched, stats.dropped, crawler._relogins) == (2, 3, 2)
    assert login_steps == ["idp", "credentials"] * 2 and len(page.goto_calls) == 5
    assert [x for x in sleeps if x] == [cfg2.site.backoff_initial_s]
    assert crawler._paused_s == cfg2.site.backoff_initial_s


def test_a_url_denied_on_a_valid_session_is_dropped_even_at_the_relogin_cap(cfg, login_steps):
    """ "A URL denied while the session works is dropped, never exit 2": also when the run has
    used all its re-logins. Only a login that is needed is refused at the cap."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO], max_relogins_per_run=1)
    req = FakeRequestContext({HOME: ok(), ONE: followed_bounce(), TWO: ok(TWO)})
    page = FakePage(req, landings={HOME: HOME})  # the session works
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    crawler._sleep = lambda s: None
    crawler._relogins = 1  # the cap, reached by an earlier real re-login of this run
    stats = crawler.run()  # no AuthError
    assert (stats.dropped, stats.fetched, crawler._relogins) == (1, 1, 1)
    assert login_steps == [] and TWO in crawler.state.pages

    cfg2.paths.state_file.unlink()
    expired = FakePage(req, landings={HOME: AUTH_URL})  # now the session is really gone
    crawler2 = Crawler(crawl_cfg(cfg2, seeds=[ONE]), FakeContext(req), expired, State())
    crawler2._relogins = 1
    with pytest.raises(AuthError, match="re-login limit of 1 reached"):
        crawler2.run()
    assert login_steps == [] and cfg2.paths.state_file.exists()  # refused before it started


def test_no_login_starts_when_the_pause_used_up_the_time_budget(cfg, login_steps, clock):
    """The pause before a second login is clipped to the budget; when it ends at the budget's
    end, the login must not start after it."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    req = FakeRequestContext({HOME: ok()})
    page = FakePage(req, landings={HOME: AUTH_URL})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    crawler._sleep = clock.sleep
    crawler._relogins = 1
    crawler._deadline = clock.now + 10  # less than backoff_initial_s (30)
    assert crawler._relogin(ONE, 1) is False
    assert clock.sleeps == [10] and crawler._paused_s == 10 and crawler._time_up()
    assert login_steps == [] and crawler._relogins == 1


def test_no_negative_pause_when_the_budget_ran_out_while_the_session_was_asked(
    cfg, login_steps, clock
):
    """`_relogin` looks at the budget on entry; a slow answer of the login page can pass the
    deadline after that. The pause is then zero, never negative (the real `time.sleep` raises
    on a negative value and the run would end in a crash), and no login starts."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    req = FakeRequestContext({HOME: ok()})

    class SlowLoginPage(FakePage):
        def goto(self, url, wait_until=None):
            super().goto(url, wait_until)
            clock.now += 60  # the navigation took a minute

    page = SlowLoginPage(req, landings={HOME: AUTH_URL})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    crawler._sleep = clock.sleep
    crawler._relogins = 1
    crawler._deadline = clock.now + 10
    assert crawler._relogin(ONE, 1) is False
    assert clock.sleeps == [0.0] and crawler._paused_s == 0.0
    assert login_steps == [] and crawler._relogins == 1


def test_no_login_starts_when_a_signal_arrived_during_the_pause(cfg, login_steps):
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    req = FakeRequestContext({HOME: ok()})
    page = FakePage(req, landings={HOME: AUTH_URL})
    crawler = Crawler(cfg2, FakeContext(req), page, State())

    def interrupted_sleep(seconds):
        crawler._stop = True  # what the signal handler does

    crawler._sleep = interrupted_sleep
    crawler._relogins = 1
    assert crawler._relogin(ONE, 1) is False
    assert login_steps == [] and crawler._relogins == 1

    crawler._stop = False  # no signal this time: the login goes ahead after the pause
    crawler._sleep = lambda seconds: None
    assert crawler._relogin(ONE, 1) is True
    assert login_steps == ["idp", "credentials"] and crawler._relogins == 2


@pytest.mark.parametrize("relogins_before", [0, 1], ids=["first login", "later login"])
def test_no_login_starts_when_a_signal_arrived_during_the_session_check(
    cfg, login_steps, relogins_before
):
    """The stop is looked at when the login is about to start, with or without a pause before
    it: the first login of a run is no exception."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    req = FakeRequestContext({HOME: ok()})

    class SignalDuringGoto(FakePage):
        def goto(self, url, wait_until=None):
            super().goto(url, wait_until)
            crawler._stop = True  # what the signal handler does

    page = SignalDuringGoto(req, landings={HOME: AUTH_URL})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    crawler._sleep = lambda seconds: None
    crawler._relogins = relogins_before
    assert crawler._relogin(ONE, 1) is False
    assert login_steps == [] and crawler._relogins == relogins_before


class BrowserPage(FakePage):
    """For `fetch_mode: browser`: `goto` answers like Playwright, with a response object."""

    class Response:
        status = 200
        headers = {"content-type": "text/html"}

    def goto(self, url, wait_until=None):
        super().goto(url, wait_until)
        return self.Response()

    def content(self):
        return "<html><body><h1>page</h1></body></html>"


def test_browser_mode_drops_a_url_denied_on_a_valid_session_like_http_mode(cfg, monkeypatch):
    """Issue #9: `_fetch_browser` leaves by `_AuthDrop` as `_fetch_http` does. Returning None
    instead would count each denied URL as a network error: the run would back off and stop
    itself after `max_consecutive_errors` of them."""
    denied = [f"{DOCS}/abs/b/{n}.htm" for n in range(4)]
    cfg2 = crawl_cfg(
        cfg,
        seeds=[*denied, ONE],
        fetch_mode="browser",
        render_wait_ms=0,
        max_consecutive_errors=3,
    )
    logins = []

    def session_still_valid(*a, **k):
        logins.append(1)
        return False

    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", session_still_valid)
    page = BrowserPage(landings={u: AUTH_URL for u in denied})
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert len(logins) == 4 and crawler._relogins == 0
    assert (stats.dropped, stats.errors, stats.fetched) == (4, 4, 1)
    assert crawler._consecutive_errors == 0 and all(x == 0 for x in sleeps)
    assert crawler._delay_s == cfg2.site.delay_seconds and stats.stop_reason == ""
    assert ONE in crawler.state.pages and not set(denied) & set(crawler.state.pages)


def test_browser_mode_drops_a_url_still_redirected_after_a_real_relogin(cfg, monkeypatch):
    """One re-login per URL in browser mode too: a page that still lands on the login chain
    after a login that worked is dropped as an auth drop. A second login for it would use up
    the cap, and a plain None would count as site trouble."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE, TWO], fetch_mode="browser", render_wait_ms=0)
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real_login(logins))
    page = BrowserPage(landings={ONE: AUTH_URL})  # ONE never gets past the login chain
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    sleeps = []
    crawler._sleep = sleeps.append
    stats = crawler.run()
    assert logins == [1] and crawler._relogins == 1
    assert (stats.errors, stats.dropped, stats.fetched) == (1, 1, 1)
    assert crawler._consecutive_errors == 0 and all(x == 0 for x in sleeps)
    assert page.goto_calls == [ONE, ONE, TWO]


def test_browser_mode_retries_the_url_once_after_a_real_relogin(cfg, monkeypatch):
    """The session ended: one re-login, then the same URL is fetched again and kept."""
    cfg2 = crawl_cfg(cfg, seeds=[ONE], fetch_mode="browser", render_wait_ms=0)
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", real_login(logins))
    page = BrowserPage(landings={ONE: [AUTH_URL, ONE]})
    crawler = Crawler(cfg2, FakeContext(FakeRequestContext()), page, State())
    crawler._sleep = lambda s: None
    stats = crawler.run()
    assert logins == [1] and crawler._relogins == 1
    assert (stats.fetched, stats.dropped) == (1, 0) and page.goto_calls == [ONE, ONE]


def test_relogin_is_skipped_when_the_time_budget_is_gone(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    monkeypatch.setattr(
        "avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: pytest.fail("no login out of budget")
    )
    req = FakeRequestContext({ONE: followed_bounce()})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    crawler._deadline = time.monotonic() - 1
    assert crawler._relogin(ONE, 1) is False


def test_body_read_failure_is_transient(cfg, clock):
    from playwright.sync_api import Error as PlaywrightError

    class Broken(FakeResponse):
        def text(self):
            raise PlaywrightError("Response body is unavailable")

    req = FakeRequestContext({HOME: [Broken(HOME, 200, ""), ok()]})
    auth_mod._verify_session(FakePage(req), cfg)
    assert clock.sleeps == [cfg.site.backoff_initial_s] and len(req.calls) == 2


def test_relogin_is_skipped_while_stopping(cfg, monkeypatch):
    cfg2 = crawl_cfg(cfg, seeds=[ONE])
    monkeypatch.setattr(
        "avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: pytest.fail("no login while stopping")
    )
    req = FakeRequestContext({ONE: followed_bounce()})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    crawler._stop = True
    assert crawler._relogin(ONE, 1) is False


# ── crawler: TOC seeding ─────────────────────────────────────────────────────


def test_root_open_redirect_relogs_in_and_retries(cfg, monkeypatch):
    """T7: the Flare root landing on the IdP is recovered with one re-login."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL])
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    req = FakeRequestContext({**toc_routes(), ONE: ok(ONE)})
    page = FakePage(req, landings={ROOT_URL: [AUTH_URL, ROOT_URL]})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    stats = crawler.run()
    assert len(logins) == 1 and stats.changed == 1 and stats.complete  # + the 404 root page
    assert crawler.state.roots[ROOT_URL]["stamp"] == "100"


def test_root_redirecting_twice_is_skipped_and_the_run_goes_on(cfg, monkeypatch):
    """T8 (rev): the root, not the session, is the problem: skipped, root A still crawled."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL, ROOT_B])
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    req = FakeRequestContext({**toc_routes(), ONE: ok(ONE)})
    page = FakePage(req, landings={ROOT_B: AUTH_URL})
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    stats = crawler.run()
    assert len(logins) == 1 and stats.errors == 1 and stats.changed == 1
    saved = State.load(cfg2.paths.state_file)
    assert saved.roots[ROOT_URL]["stamp"] == "100" and ROOT_B not in saved.roots


def test_toc_chunk_answered_by_the_login_page_triggers_a_relogin(cfg, monkeypatch):
    """T15: an expired session during chunk fetching is not a broken TOC file."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL])
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    chunk = [FakeResponse(AUTH_URL, 200, LOGIN_HTML), ok_js(CHUNK_JS, TOC_CHUNK_JS)]
    req = FakeRequestContext({**toc_routes(chunk_js=chunk), ONE: ok(ONE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    stats = crawler.run()
    assert len(logins) == 1 and stats.errors == 0 and stats.changed == 1
    assert req.calls.count(CHUNK_JS) == 2


def test_toc_root_redirecting_twice_skips_the_root(cfg, monkeypatch):
    """T16 (rev)."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL])
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    req = FakeRequestContext({TOC_JS: FakeResponse(AUTH_URL, 200, LOGIN_HTML)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    stats = crawler.run()
    assert len(logins) == 1 and stats.errors == 1 and ROOT_URL not in crawler.state.roots
    assert ROOT_URL not in req.calls  # not re-queued as a plain seed: no second re-login/drop


def test_toc_throttle_and_auth_redirect_counters_are_independent(cfg, monkeypatch):
    """T17: two throttles, then a login page, then success — neither budget trips the other
    (max_throttle_stops is 3, so an auth redirect counted as a throttle would halt the run)."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL], max_throttle_stops=3)
    logins = []
    monkeypatch.setattr("avaloqdoc.crawl.ensure_logged_in", lambda *a, **k: logins.append(1))
    root = [
        FakeResponse(TOC_JS, 429, "", {"Retry-After": "1"}),
        FakeResponse(TOC_JS, 503, ""),
        FakeResponse(AUTH_URL, 200, LOGIN_HTML),
        ok_js(TOC_JS, TOC_ROOT_JS),
    ]
    req = FakeRequestContext({**toc_routes(root_js=root), ONE: ok(ONE)})
    crawler = Crawler(cfg2, FakeContext(req), FakePage(req), State())
    crawler._sleep = lambda s: None
    stats = crawler.run()
    assert stats.throttled == 2 and len(logins) == 1 and stats.stop_reason == ""
    assert stats.changed == 1 and stats.complete


def test_signal_during_toc_seeding_stops_gracefully(cfg):
    """T14: handlers are live before seeding; SIGINT there saves state and exits cleanly."""
    cfg2 = crawl_cfg(cfg, roots=[ROOT_URL, ROOT_B])
    req = FakeRequestContext({**toc_routes(), ONE: ok(ONE)})

    before = signal.getsignal(signal.SIGINT)
    before_term = signal.getsignal(signal.SIGTERM)

    class SignallingPage(FakePage):
        def goto(self, url, wait_until=None):
            super().goto(url, wait_until)
            if url == ROOT_URL:
                # A real signal would abort pytest itself on a regression; call the handler
                # the crawler installed instead, and fail plainly if it is not installed yet.
                handler = signal.getsignal(signal.SIGTERM)
                assert handler is not before_term and callable(handler), (
                    "crawler handlers are not installed during TOC seeding"
                )
                handler(signal.SIGTERM, None)

    page = SignallingPage(req)
    crawler = Crawler(cfg2, FakeContext(req), page, State())
    stats = crawler.run()
    assert stats.stop_reason == "signal" and stats.fetched == 0
    assert page.goto_calls == [ROOT_URL]  # root B never opened
    assert cfg2.paths.state_file.exists()
    assert signal.getsignal(signal.SIGINT) is before
    assert signal.getsignal(signal.SIGTERM) is before_term


# ── config (T13) ─────────────────────────────────────────────────────────────


def test_new_keys_default_when_absent(tmp_path):
    body = "site:\n  name: x\n  base_url: https://a/\n  seeds: [https://a/]\n"
    (tmp_path / "c.yaml").write_text(body, encoding="utf-8")
    c = load_config(tmp_path / "c.yaml", root=tmp_path)
    assert (c.site.max_relogins_per_run, c.auth.verify_timeout_s) == (5, 30.0)
    # D1 must not depend on the YAML: the docs.avaloq.com login chain is the default
    assert c.auth.auth_host_markers == [
        "cloudflareaccess.com",
        "auth.service.avaloq.com",
        "/cdn-cgi/access/",
    ]


def test_nan_verify_timeout_is_rejected(tmp_path):
    body = "site:\n  name: x\n  base_url: https://a/\n  seeds: [https://a/]\nauth:\n  verify_timeout_s: .nan\n"
    (tmp_path / "c.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(ConfigError, match="verify_timeout_s"):
        load_config(tmp_path / "c.yaml", root=tmp_path)


def test_repo_config_sets_the_new_keys(tmp_path):
    from pathlib import Path

    repo_yaml = Path(__file__).resolve().parent.parent / "config" / "avaloq.yaml"
    c = load_config(repo_yaml, root=tmp_path)  # the real YAML, not the pinned fixture
    assert c.site.max_relogins_per_run == 5 and c.auth.verify_timeout_s == 30.0
    assert "/cdn-cgi/access/" in c.auth.auth_host_markers


def test_max_relogins_of_one_is_the_lowest_allowed(tmp_path):
    body = "site:\n  name: x\n  base_url: https://a/\n  seeds: [https://a/]\n  max_relogins_per_run: 1\n"
    (tmp_path / "c.yaml").write_text(body, encoding="utf-8")
    assert load_config(tmp_path / "c.yaml", root=tmp_path).site.max_relogins_per_run == 1
    (tmp_path / "d.yaml").write_text(body.replace(": 1\n", ": 0\n"), encoding="utf-8")
    with pytest.raises(ConfigError, match="max_relogins_per_run"):
        load_config(tmp_path / "d.yaml", root=tmp_path)
