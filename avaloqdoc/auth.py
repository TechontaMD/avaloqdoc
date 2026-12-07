"""Browser session handling.

docs.avaloq.com is fronted by Cloudflare Access, which delegates to Avaloq's
Keycloak (OpenID Connect). We drive a real Chromium with a *persistent profile*
so the Cloudflare session cookie survives between runs. When it expires we
re-run the Keycloak form login with credentials from the environment; an OTP
step is handled with a TOTP secret if provided, otherwise the user must run
`login` in a headed browser.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from urllib.parse import urljoin

from playwright.sync_api import BrowserContext, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from avaloqdoc.config import Config

log = logging.getLogger(__name__)

_sleep = time.sleep  # swapped in tests

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class AuthError(RuntimeError):
    """Login could not be completed unattended."""


class SiteUnavailable(RuntimeError):
    """The site did not answer the session check (5xx, throttling, timeouts, browser errors).
    Not a login problem: the crawler stops resumably, the CLI exits 1, nobody has to `login`."""


# Markers of a Cloudflare challenge page served with a 200/403 instead of a proper 429. They are
# Cloudflare-specific on purpose: ordinary prose such as "just a moment" must not match.
_CHALLENGE_MARKERS = ("/cdn-cgi/challenge-platform", "cf-chl-", "cf_chl_", "<title>just a moment")
_CHALLENGE_SCAN = 4000  # challenge pages are tiny; the markers sit in <head>


def is_throttled(status: int | None, headers: dict[str, str], html: str | None) -> bool:
    """True when the response means "slow down": 429, 503, any response Cloudflare marks with
    `cf-mitigated`, or a challenge page body. Real 4xx (404, 410, plain 403) are not throttling."""
    if status in (429, 503):
        return True
    if status in (200, 403, None) and any(k.lower() == "cf-mitigated" for k in headers):
        return True
    if html and status in (200, 403, None):
        head = html[:_CHALLENGE_SCAN].lower()
        return any(m in head for m in _CHALLENGE_MARKERS)
    return False


@contextmanager
def browser_context(cfg: Config, headless: bool) -> Iterator[BrowserContext]:
    """Open the persistent Chromium profile that stores the login session."""
    cfg.auth.profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(cfg.auth.profile_dir),
            headless=headless,
            viewport={"width": 1400, "height": 1000},
            user_agent=USER_AGENT,
            ignore_default_args=["--enable-automation"],
            channel=cfg.auth.browser_channel,
        )
        ctx.set_default_timeout(cfg.site.page_timeout_ms)
        _restore_cookies(ctx, cfg)
        try:
            yield ctx
        finally:
            ctx.close()


def _restore_cookies(ctx: BrowserContext, cfg: Config) -> None:
    """Re-inject cookies saved by `save_session`.

    Cloudflare Access issues a *session* cookie (no expiry), which Chromium
    drops when the profile closes, so the persistent profile alone does not
    keep us logged in between runs.
    """
    path = cfg.auth.storage_state
    if not path.exists():
        return
    try:
        cookies = json.loads(path.read_text(encoding="utf-8")).get("cookies", [])
        if cookies:
            ctx.add_cookies(cookies)
            log.debug("Restored %d cookies from %s", len(cookies), path)
    except (OSError, ValueError, PlaywrightError) as exc:
        log.warning("Could not restore cookies from %s: %s", path, exc)


def save_session(ctx: BrowserContext, cfg: Config) -> None:
    """Persist cookies (incl. session cookies) so the next run skips login."""
    path = cfg.auth.storage_state
    path.parent.mkdir(parents=True, exist_ok=True)
    ctx.storage_state(path=str(path))
    path.chmod(0o600)
    log.debug("Saved session state to %s", path)


def is_auth_redirect(url: str, cfg: Config) -> bool:
    """True if `url` belongs to the login chain rather than the docs site."""
    return any(marker in url for marker in cfg.auth.auth_host_markers)


def retry_after_seconds(headers: dict[str, str], cap: float) -> float | None:
    """Integer `Retry-After` in seconds, clamped to [0, cap]; None if absent or an HTTP-date."""
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                return min(max(float(int(v.strip())), 0.0), cap)
            except ValueError:
                return None
    return None


def on_site(url: str, cfg: Config) -> bool:
    base = cfg.site.base_url
    same_site = url == base or url.startswith((base + "/", base + "?", base + "#"))
    return same_site and not is_auth_redirect(url, cfg)


def ensure_logged_in(
    page: Page,
    cfg: Config,
    *,
    interactive: bool,
    until: float | None = None,
    min_interval_s: float = 0.0,
    before_login: Callable[[], None] | None = None,
) -> bool:
    """Make sure `page` has a valid docs session, logging in if needed. Returns True when a
    login was performed, False when the stored session was still valid. `before_login` runs
    only when a real login is about to start (the crawler paces repeated logins with it).

    Args:
        page: A page from the persistent context.
        cfg: Loaded config.
        interactive: If True, wait for a human to finish the login in the
            (headed) browser when unattended login is not possible.
        until: `time.monotonic()` deadline (the crawler's time budget) that the session
            check must not sleep past; None = no budget.
        min_interval_s: lower bound for the spacing of session-check polls (the crawler
            passes its current, possibly raised, politeness delay).

    Raises:
        AuthError: unattended login impossible or failed, or the login did not stick.
        SiteUnavailable: the site did not answer the session check (not a login problem).
    """
    page.goto(cfg.auth.login_url, wait_until="domcontentloaded")
    if on_site(page.url, cfg):
        _verify_session(page, cfg, until=until, min_interval_s=min_interval_s)
        log.info("Session valid (%s)", page.url)
        save_session(page.context, cfg)
        return False
    log.info("Not authenticated, landed on %s", page.url)

    if before_login:
        before_login()
    _pass_cloudflare_access(page)
    _keycloak_form(page, cfg, interactive=interactive)
    _wait_until_on_site(page, cfg, interactive=interactive)
    # Save first: these cookies come from a real login (possibly a human's MFA); the
    # Cloudflare cookie is dropped with the profile, so a failed check must not lose them.
    # They are re-verified by the next run's fast path anyway.
    save_session(page.context, cfg)
    _verify_session(page, cfg, until=until, min_interval_s=min_interval_s)
    save_session(page.context, cfg)  # again: the check may have waited for the cookie to land
    log.info("Login complete (%s)", page.url)
    return True


def _verify_session(
    page: Page, cfg: Config, *, until: float | None = None, min_interval_s: float = 0.0
) -> None:
    """Prove the session on the channel the crawler actually fetches with.

    The browser URL alone is not proof: the Cloudflare Access callback
    (`/cdn-cgi/access/authorized`) sets the session cookie and redirects, and on
    2026-09-25 the shared request context was retried before that cookie landed and
    bounced back to the IdP. So poll `context.request` against the site (redirects NOT
    followed, so the IdP is never touched) until it answers without an auth redirect.

    Outcomes per poll: authenticated (2xx, or a 3xx whose `Location` is on the docs site)
    → done; anything into the login chain, an off-site redirect, 401/403 → not authenticated
    yet ("denied"): poll again every `max(delay_seconds, min_interval_s, 3)` s and refuse with
    `AuthError` once `auth.verify_timeout_s` of denied answers is used up (refuse, never
    guess); a 5xx, 429/503, Cloudflare challenge, timeout or other request failure →
    transient: wait `Retry-After` (else `backoff_initial_s`); neither that pause nor the slow
    poll itself consumes the auth budget, and after `site.max_throttle_stops` transients or
    `site.backoff_max_s` of transient waiting in total `SiteUnavailable` is raised (so the
    check is bounded even without a crawler deadline). Nothing sleeps past `until`.
    """
    site, auth = cfg.site, cfg.auth
    request = page.context.request
    interval = max(site.delay_seconds, min_interval_s, 3.0)
    deadline = time.monotonic() + auth.verify_timeout_s
    transients, transient_wait_total = 0, 0.0
    log.info("Verifying session through the request channel (%s)", auth.login_url)
    while True:
        headers: dict[str, str] = {}
        started = time.monotonic()
        try:
            r = request.get(auth.login_url, max_redirects=0, timeout=site.page_timeout_ms)
            headers = {k.lower(): v for k, v in dict(r.headers).items()}
            location = headers.get("location", "")
            detail = f"HTTP {r.status} at {r.url}" + (f" -> {location}" if location else "")
            body = r.text() if r.status in (200, 403) else None
        except PlaywrightError as exc:
            outcome, detail = "transient", f"request failed: {str(exc).splitlines()[0]}"
        else:
            if is_throttled(r.status, headers, body) or r.status >= 500:
                outcome = "transient"
            elif r.status < 300 and not is_auth_redirect(r.url, cfg):
                outcome = "ok"
            elif 300 <= r.status < 400:
                target = urljoin(auth.login_url, location) if location else ""
                outcome = "ok" if target and on_site(target, cfg) else "denied"
            elif r.status in (401, 403):
                outcome = "denied"
            else:
                outcome = "transient"  # e.g. 404 on the site root: not a login problem
        if outcome == "ok":
            return
        if outcome == "transient":
            transients += 1
            if transients >= site.max_throttle_stops:
                raise SiteUnavailable(f"Site did not answer the session check ({detail})")
            wait = retry_after_seconds(headers, site.backoff_max_s)
            wait = site.backoff_initial_s if wait is None else wait
            transient_wait_total += wait
            if transient_wait_total > site.backoff_max_s:
                raise SiteUnavailable(f"Site kept the session check waiting too long ({detail})")
            # neither the slow poll nor the politeness pause consumes the auth budget
            deadline += (time.monotonic() - started) + wait
        else:
            wait = interval
            if time.monotonic() + wait >= deadline:
                raise AuthError(f"Login did not stick ({detail})")
        if until is not None and time.monotonic() + wait >= until:
            raise SiteUnavailable(f"Time budget exhausted during the session check ({detail})")
        log.debug("session not verified yet (%s); next poll in %.0fs", detail, wait)
        _sleep(wait)


def _pass_cloudflare_access(page: Page) -> None:
    """Cloudflare Access shows an IdP chooser when it cannot auto-redirect."""
    if "cloudflareaccess.com" not in page.url:
        return
    link = page.locator('a[href*="openid-connect"], a[href*="auth.service.avaloq.com"]').first
    try:
        if link.count() and link.is_visible():
            link.click()
            page.wait_for_load_state("domcontentloaded")
    except PlaywrightTimeout:
        log.warning("IdP link click timed out; continuing")


def _keycloak_form(page: Page, cfg: Config, *, interactive: bool) -> None:
    a = cfg.auth
    try:
        page.wait_for_selector(a.username_selector, timeout=15000)
    except PlaywrightTimeout:
        log.info("No Keycloak form visible at %s", page.url)
        return

    user = os.environ.get(a.username_env, "")
    pwd = os.environ.get(a.password_env, "")
    if not (user and pwd):
        if interactive:
            log.info("No credentials in env; please log in within the browser window.")
            return
        raise AuthError(
            f"Session expired and {a.username_env}/{a.password_env} are not set. "
            "Run `python -m avaloqdoc login` once in a headed browser."
        )

    log.info("Submitting Keycloak credentials for %s", user)
    try:
        page.fill(a.username_selector, user)
        page.fill(a.password_selector, pwd)
        page.click(a.submit_selector)
    except PlaywrightError as exc:  # the IdP changed, not the network: a human must look
        raise AuthError(
            f"Keycloak form could not be filled (selectors changed? {a.username_selector}, "
            f"{a.password_selector}, {a.submit_selector}): {str(exc).splitlines()[0]}"
        ) from exc

    # Optional second factor.
    try:
        page.wait_for_selector(a.otp_selector, timeout=6000)
    except PlaywrightTimeout:
        return
    secret = os.environ.get(a.totp_secret_env, "")
    if secret:
        import pyotp  # optional dependency

        log.info("OTP requested; answering with TOTP")
        try:
            page.fill(a.otp_selector, pyotp.TOTP(secret).now())
            page.click(a.submit_selector)
        except PlaywrightError as exc:
            raise AuthError(f"OTP form could not be filled: {str(exc).splitlines()[0]}") from exc
    elif interactive:
        log.info("OTP requested; please enter it in the browser window.")
    else:
        raise AuthError(
            f"OTP required but {a.totp_secret_env} is not set. "
            "Run `python -m avaloqdoc login` to complete MFA interactively."
        )


def _wait_until_on_site(page: Page, cfg: Config, *, interactive: bool) -> None:
    deadline = time.monotonic() + (cfg.auth.interactive_timeout_s if interactive else 90)
    last_url = ""
    while time.monotonic() < deadline:
        url = page.url
        if url != last_url:
            log.debug("at %s", url)
            last_url = url
        if on_site(url, cfg):
            return
        err = page.locator("#input-error, .kc-feedback-text, .alert-error, .pf-m-danger").first
        try:
            if err.count() and err.is_visible():
                raise AuthError(f"Identity provider rejected login: {err.inner_text().strip()}")
        except PlaywrightTimeout:
            pass
        page.wait_for_timeout(1000)
    raise AuthError(f"Timed out waiting for login to finish (stuck at {page.url})")
